from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import shutil
import xml.sax.saxutils as xmlutils
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import aiofiles
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.auth import get_current_user
from app.csp import site_csp
from app.pagination import DEFAULT_PAGE_SIZE, paginate, pagination_prefix
from app.dependencies import get_db_session, get_optional_user
from app.models import (
    ChangelogEntry,
    Fangame,
    FangameStatus,
    FangameVersion,
    GameEngine,
    OnlinePlayBuild,
    Submission,
    SubmissionStatus,
    User,
    VersionStatus,
    now_utc,
)
from app.schemas import SubmissionCreate
from app.services.changelog import (
    build_summary,
    group_changelog_entries,
    log_change,
    prepare_changelog_entries,
)
from app.services.chunked_uploads import (
    discard_upload,
    get_completed_upload,
)
from app.services.email import send_email
from app.services.filesystem import (
    _safe_realpath,
    compute_checksums,
    get_archive_file,
    list_archive_directory,
    sanitize_archive_path,
)
from app.services.metrics import refresh_archive_metrics
from app.services.online_play_service import (
    sanitize_online_game_name,
    sync_existing_online_builds,
)
from app.services.torrent import get_master_torrent_info, master_torrent_path, regenerate_master_torrent

router = APIRouter(tags=["public"])


def _format_bytes(n: int | None) -> str:
    if n is None:
        return "—"
    for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PiB"


# Files in the directory browser may be very large. Prefer the checksums already
# stored on FangameVersion rows; otherwise refuse to hash files larger than this.
_MAX_FILE_INFO_HASH_BYTES = 256 * 1024 * 1024  # 256 MiB


def _version_checksums_for_path(
    db: Session, target: Path
) -> tuple[str | None, str | None] | None:
    """Return stored (md5, sha256) if target matches a version's archived file."""
    try:
        rel = target.relative_to(settings.archive_root_dir).as_posix()
    except ValueError:
        return None
    stmt = select(FangameVersion).where(
        FangameVersion.file_path == rel,
        FangameVersion.md5.is_not(None),
        FangameVersion.sha256.is_not(None),
    )
    version = db.execute(stmt).scalar_one_or_none()
    if version:
        return version.md5, version.sha256
    return None


def _checksums_with_size_cap(target: Path) -> tuple[str | None, str | None]:
    """Compute checksums only for files below the on-demand hashing cap."""
    if target.stat().st_size > _MAX_FILE_INFO_HASH_BYTES:
        return None, None
    return compute_checksums(target)


def _row_for_version(game: Fangame, version: FangameVersion) -> dict:
    download_link = None
    if version.file_path:
        download_link = f"/download/{version.file_path}"
    elif version.download_url:
        download_link = version.download_url
    return {
        "game_id": game.id,
        "version_id": version.id,
        "title": game.title,
        "alt_titles": game.alt_titles,
        "author": game.author,
        "engine": version.engine or game.engine,
        "version": version.version,
        "language": version.language,
        "is_translation": version.is_translation,
        "release_year": version.release_year or game.release_year,
        "file_size": version.file_size,
        "file_size_human": _format_bytes(version.file_size),
        "status": version.status.value,
        "download_link": download_link,
    }


def _spreadsheet_cell(value: object) -> str:
    """Return a CSV-safe string, prefixing formula-triggering characters with '."""
    text = "" if value is None else str(value)
    if text and text[0] in {"=", "+", "-", "@", "\t", "\r"}:
        text = "'" + text
    return text


def _spreadsheet_rows(games: list[Fangame]) -> list[dict]:
    rows: list[dict] = []
    for game in games:
        for v in game.versions:
            rows.append(_row_for_version(game, v))
        if not game.versions:
            rows.append(
                {
                    "game_id": game.id,
                    "version_id": None,
                    "title": game.title,
                    "alt_titles": game.alt_titles,
                    "author": game.author,
                    "engine": game.engine,
                    "version": "—",
                    "language": "—",
                    "is_translation": False,
                    "release_year": game.release_year,
                    "file_size": None,
                    "file_size_human": "—",
                    "status": game.status.value,
                    "download_link": None,
                }
            )
    return rows


def _spreadsheet_game_rows(
    games: list[Fangame], q: str = "", missing_only: bool = False
) -> list[dict]:
    result = []
    query = q.strip().casefold()
    for game in games:
        versions = [_row_for_version(game, version) for version in game.versions]
        if missing_only:
            versions = [row for row in versions if row["status"] == "MISSING"]
            if not versions and game.versions:
                continue
            if not game.versions and game.status != FangameStatus.MISSING:
                continue

        game_fields = (
            game.title,
            game.alt_titles or "",
            game.author or "",
            game.engine or "",
        )
        game_matches = not query or any(
            query in field.casefold() for field in game_fields
        )
        if query and not game_matches:
            versions = [
                row
                for row in versions
                if query in row["version"].casefold()
                or query in row["language"].casefold()
                or query in (row["engine"] or "").casefold()
            ]
            if not versions:
                continue

        result.append(
            {
                "game_id": game.id,
                "title": game.title,
                "alt_titles": game.alt_titles,
                "author": game.author,
                "engine": game.engine,
                "release_year": game.release_year,
                "status": game.status.value,
                "versions": versions,
            }
        )
    return result


@router.get("/play", response_class=HTMLResponse)
def play_online_page(
    request: Request,
    q: str = "",
    page: int = 1,
    db: Session = Depends(get_db_session),
):
    from app.main import templates

    # Public catalog pages are read-only: do not run the sync that mutates DB
    # state on every GET. Build rows from the existing OnlinePlayBuild rows.
    builds = (
        db.execute(select(OnlinePlayBuild).order_by(OnlinePlayBuild.folder_name))
        .scalars()
        .all()
    )
    games_by_id = {
        game.id: game
        for game in db.execute(select(Fangame)).scalars().all()
    }
    rows = []
    for build in builds:
        game = games_by_id.get(build.fangame_id)
        version = db.get(FangameVersion, build.version_id) if build.version_id else None
        if not (settings.online_play_root_dir / "games" / build.folder_name).is_dir():
            continue
        rows.append(
            {
                "folder_name": build.folder_name,
                "title": game.title if game else build.folder_name,
                "author": game.author if game and game.author else "—",
                "version_label": (
                    f"v{build.version_label or '—'} "
                    f"({build.language or 'Language unspecified'})"
                    if build.version_id
                    else "Prepared build (version not linked)"
                ),
                "play_url": f"/play/{quote(build.folder_name, safe='')}",
                "game_url": f"/games/{game.id}" if game else None,
                "download_url": (
                    f"/download/{version.file_path}"
                    if version and version.file_path
                    else version.download_url
                    if version
                    else None
                ),
            }
        )
    if q.strip():
        search = q.strip().casefold()
        rows = [
            row
            for row in rows
            if any(
                search in str(row[field] or "").casefold()
                for field in ("title", "author", "version_label")
            )
        ]
    page_rows, pager = paginate(rows, page, per_page=DEFAULT_PAGE_SIZE)
    return templates.TemplateResponse(
        "archive/play.html",
        {
            "request": request,
            "title": "Play Online",
            "games": page_rows,
            "q": q,
            "pager": pager,
            "page_url_prefix": pagination_prefix("/play", q=q),
        },
    )


_INLINE_SCRIPT_RE = re.compile(
    r"<script\b([^>]*)>(.*?)</script>", re.IGNORECASE | re.DOTALL
)


def _load_player_shell(game_name: str, db: Session) -> str:
    """Validate the online-play build and return the vendored player shell.

    The shell's ``game: undefined`` bootstrap placeholder is replaced with the
    requested game name. Raises 404/503 ``HTTPException`` on any problem.
    """
    # Do not sync/mutate the DB on a public play page; only verify the existing
    # build row and on-disk folder.
    if sanitize_online_game_name(game_name) != game_name:
        raise HTTPException(status_code=404, detail="Online game not found")
    build = db.execute(
        select(OnlinePlayBuild).where(OnlinePlayBuild.folder_name == game_name)
    ).scalar_one_or_none()
    game_dir = settings.online_play_root_dir / "games" / game_name
    if not build or not game_dir.is_dir() or game_dir.is_symlink():
        raise HTTPException(status_code=404, detail="Online game not found")

    player_index = settings.online_play_root_dir / "index.html"
    if not player_index.is_file():
        raise HTTPException(
            status_code=503, detail="The EasyRPG Web Player is not available."
        )
    try:
        player_html = player_index.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise HTTPException(
            status_code=503, detail="The EasyRPG Web Player could not be loaded."
        ) from exc

    if player_html.count("game: undefined") != 1 or player_html.count("<head>") != 1:
        raise HTTPException(
            status_code=503,
            detail="The EasyRPG Web Player configuration is not supported.",
        )
    return player_html.replace(
        "game: undefined", f"game: {json.dumps(game_name)}", 1
    )


def _externalize_inline_scripts(html: str, game_name: str) -> tuple[str, list[str]]:
    """Replace inline ``<script>`` blocks with same-origin external references.

    The site CSP forbids inline scripts (``script-src`` without
    ``'unsafe-inline'``, plus whatever nonce policy the CDN edge injects), so
    the player shell's bootstrap code is served from ``/play/<game>/inline-N.js``
    instead. Returns the rewritten HTML and the extracted script bodies in
    document order. Script tags that already carry a ``src`` are left untouched.
    The vendored shell under ``data/play`` is never modified on disk.
    """
    scripts: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        attrs, body = match.group(1), match.group(2)
        if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE):
            return match.group(0)
        index = len(scripts)
        scripts.append(body)
        return f'<script src="/play/{game_name}/inline-{index}.js"></script>'

    return _INLINE_SCRIPT_RE.sub(_replace, html), scripts


@router.get("/play/{game_name}", response_class=HTMLResponse)
def play_online_game(
    game_name: str,
    db: Session = Depends(get_db_session),
):
    player_html = _load_player_shell(game_name, db)
    player_html = player_html.replace(
        "<head>", '<head>\n  <base href="/easyrpg/">', 1
    )
    player_html, _ = _externalize_inline_scripts(player_html, game_name)
    # The vendored EasyRPG emscripten build needs 'wasm-unsafe-eval' (for
    # WebAssembly.instantiate*) and 'unsafe-eval' (its embind glue registers
    # C++ class methods via the Function() constructor). This route-owned CSP
    # (the site middleware skips responses that already carry one) adds both
    # tokens on top of the regular site policy — the relaxation is confined to
    # the play page, never the rest of the site.
    return HTMLResponse(
        content=player_html,
        headers={"Content-Security-Policy": site_csp(wasm=True, unsafe_eval=True)},
    )


@router.get("/play/{game_name}/inline-{script_index}.js")
def play_game_inline_script(
    game_name: str,
    script_index: int,
    db: Session = Depends(get_db_session),
):
    """Serve one of the player shell's inline bootstrap scripts.

    Same validation as the play page: the script is derived from the vendored
    shell on every request, so ``data/play`` stays untouched on disk.
    """
    player_html = _load_player_shell(game_name, db)
    _, scripts = _externalize_inline_scripts(player_html, game_name)
    if script_index >= len(scripts):
        raise HTTPException(status_code=404, detail="Inline script not found")
    return Response(content=scripts[script_index], media_type="text/javascript")


@router.get("/", response_class=HTMLResponse)
def index(request: Request, db: Session = Depends(get_db_session)):
    from app.main import templates

    metrics = get_archive_metrics(db)
    info = get_master_torrent_info()
    recent = prepare_changelog_entries(
        db.execute(select(ChangelogEntry).order_by(ChangelogEntry.created_at.desc()).limit(10))
        .unique()
        .scalars()
        .all()
    )
    recent_groups = group_changelog_entries(recent)
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "title": settings.app_name,
            "metrics": metrics,
            "torrent": info,
            "recent_change_groups": recent_groups,
        },
    )


@router.get("/about", response_class=HTMLResponse)
def about_page(request: Request):
    from app.main import templates

    return templates.TemplateResponse(
        "archive/about.html",
        {
            "request": request,
            "title": "About",
        },
    )


@router.get("/spreadsheet", response_class=HTMLResponse)
def spreadsheet_page(
    request: Request,
    db: Session = Depends(get_db_session),
    missing_only: bool = False,
    q: str = "",
    page: int = 1,
):
    from app.main import templates

    games = db.execute(select(Fangame).order_by(Fangame.title)).unique().scalars().all()
    rows = _spreadsheet_game_rows(games, q=q, missing_only=missing_only)
    page_rows, pager = paginate(rows, page, per_page=DEFAULT_PAGE_SIZE)
    # Pagination links keep the active search/filter state but must drop any
    # stale page parameter coming back in via the query string.
    prefix = pagination_prefix(
        "/spreadsheet",
        q=q,
        missing_only="1" if missing_only else "",
    )
    # When requested via HTMX, return only the partial table fragment so it can be
    # swapped into #spreadsheet-table without duplicating the whole page.
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            "archive/_spreadsheet_table.html",
            {
                "request": request,
                "rows": page_rows,
                "missing_only": missing_only,
                "q": q,
                "pager": pager,
                "page_url_prefix": prefix,
            },
        )
    return templates.TemplateResponse(
        "archive/spreadsheet.html",
        {
            "request": request,
            "title": "Archive Spreadsheet",
            "rows": page_rows,
            "missing_only": missing_only,
            "q": q,
            "pager": pager,
            "page_url_prefix": prefix,
        },
    )


@router.get("/spreadsheet.csv")
def spreadsheet_csv(
    db: Session = Depends(get_db_session),
    missing_only: bool = False,
    q: str = "",
):
    games = db.execute(select(Fangame).order_by(Fangame.title)).unique().scalars().all()
    rows = _spreadsheet_rows(games)
    if q:
        q_lower = q.lower()
        rows = [
            r
            for r in rows
            if q_lower in (r["title"] or "").lower()
            or q_lower in (r["alt_titles"] or "").lower()
            or q_lower in (r["author"] or "").lower()
            or q_lower in (r["engine"] or "").lower()
            or q_lower in (r["version"] or "").lower()
            or q_lower in (r["language"] or "").lower()
        ]
    if missing_only:
        rows = [r for r in rows if r["status"] == "MISSING"]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Title",
            "Alternative Titles",
            "Author",
            "Engine",
            "Version",
            "Language",
            "Translation",
            "Release Year",
            "File Size (bytes)",
            "File Size",
            "Status",
            "Download Link",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                _spreadsheet_cell(r["title"]),
                _spreadsheet_cell(r["alt_titles"]),
                _spreadsheet_cell(r["author"]),
                _spreadsheet_cell(r["engine"]),
                _spreadsheet_cell(r["version"]),
                _spreadsheet_cell(r["language"]),
                "Yes" if r["is_translation"] else "No",
                _spreadsheet_cell(r["release_year"]),
                _spreadsheet_cell(r["file_size"]),
                _spreadsheet_cell(r["file_size_human"]),
                _spreadsheet_cell(r["status"]),
                _spreadsheet_cell(r["download_link"]),
            ]
        )
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=yume_archive_spreadsheet.csv"},
    )


@router.get("/changelog", response_class=HTMLResponse)
def changelog_page(
    request: Request,
    page: int = 1,
    db: Session = Depends(get_db_session),
):
    from app.main import templates

    entries = prepare_changelog_entries(
        db.execute(select(ChangelogEntry).order_by(ChangelogEntry.created_at.desc()))
        .unique()
        .scalars()
        .all()
    )
    entry_groups = group_changelog_entries(entries)
    # Group entries by day and paginate whole day groups so a single day is
    # never split across pages.
    page_groups, pager = paginate(entry_groups, page, per_page=DEFAULT_PAGE_SIZE)
    return templates.TemplateResponse(
        "archive/changelog.html",
        {
            "request": request,
            "title": "Changelog",
            "entry_groups": page_groups,
            "pager": pager,
            "page_url_prefix": pagination_prefix("/changelog"),
        },
    )


@router.get("/changelog.rss")
def changelog_rss(db: Session = Depends(get_db_session)):
    entries = prepare_changelog_entries(
        db.execute(select(ChangelogEntry).order_by(ChangelogEntry.created_at.desc()).limit(100))
        .unique()
        .scalars()
        .all()
    )
    base = settings.public_base_url.rstrip("/")
    items = ""
    for e in entries:
        title = xmlutils.escape(
            f"{e.display_action}: {e.title}" + (f" v{e.version_str}" if e.version_str else "")
        )
        link = xmlutils.escape(f"{base}/games/{e.fangame_id}" if e.fangame_id else base)
        summary = xmlutils.escape(e.display_summary or "")
        pub = xmlutils.escape(
            e.created_at.strftime("%a, %d %b %Y %H:%M:%S GMT") if e.created_at else ""
        )
        guid = xmlutils.escape(f"{base}/changelog/{e.id}")
        items += f"""
        <item>
            <title>{title}</title>
            <link>{link}</link>
            <description>{summary}</description>
            <pubDate>{pub}</pubDate>
            <guid>{guid}</guid>
        </item>
        """
    rss = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel>
    <title>{xmlutils.escape(settings.app_name)} Changelog</title>
    <link>{xmlutils.escape(f"{base}/changelog")}</link>
    <description>Latest changes in the archive</description>
    {items}
</channel>
</rss>"""
    return Response(content=rss, media_type="application/rss+xml")


@router.get("/contributors", response_class=HTMLResponse)
def contributors_page(
    request: Request, page: int = 1, db: Session = Depends(get_db_session)
):
    from app.main import templates

    approved = (
        db.execute(
            select(Submission).where(Submission.status == SubmissionStatus.APPROVED).order_by(Submission.created_at.desc())
        )
        .unique()
        .scalars()
        .all()
    )
    def _humanize_kind(kind: str) -> str:
        return kind.replace("_", " ").title()

    contributor_rows = []
    for sub in approved:
        name = "Anonymous" if sub.anonymous else (sub.contributor_name or "Anonymous")
        contributor_rows.append(
            {
                "name": name,
                "kind": sub.kind.value,
                "kind_label": _humanize_kind(sub.kind.value),
                "title": sub.title,
                "date": sub.created_at,
            }
        )
    page_rows, pager = paginate(contributor_rows, page, per_page=DEFAULT_PAGE_SIZE)
    return templates.TemplateResponse(
        "archive/contributors.html",
        {
            "request": request,
            "title": "Contributors",
            "contributors": page_rows,
            "pager": pager,
            "page_url_prefix": pagination_prefix("/contributors"),
        },
    )


@router.get("/browse", response_class=HTMLResponse)
def browse(
    request: Request,
    path: str = "",
    page: int = 1,
    db: Session = Depends(get_db_session),
):
    from app.main import templates

    if not settings.enable_directory_browser:
        raise HTTPException(status_code=404, detail="Directory browser disabled")
    try:
        dirs, files, current = list_archive_directory(path or None)
    except (ValueError, FileNotFoundError, NotADirectoryError):
        raise HTTPException(status_code=404, detail="Directory not found")
    parent = None
    root = _safe_realpath(settings.archive_root_dir)
    current_resolved = _safe_realpath(current)
    if current_resolved != root:
        parent_resolved = current_resolved.parent
        try:
            parent_rel = parent_resolved.relative_to(root).as_posix()
        except ValueError:
            parent_rel = ""
        parent = parent_rel
    # Paginate directories first, then files, so folder links always come
    # before file links across page boundaries.
    ordered_entries = [("dir", entry) for entry in dirs] + [
        ("file", entry) for entry in files
    ]
    page_entries, pager = paginate(ordered_entries, page, per_page=DEFAULT_PAGE_SIZE)
    page_dirs = [entry for kind, entry in page_entries if kind == "dir"]
    page_files = [entry for kind, entry in page_entries if kind == "file"]
    return templates.TemplateResponse(
        "archive/directory_browser.html",
        {
            "request": request,
            "title": "Browse Archive" + (f" / {path}" if path else ""),
            "path": path,
            "parent": parent,
            "dirs": page_dirs,
            "files": page_files,
            "pager": pager,
            "page_url_prefix": pagination_prefix("/browse", path=path),
        },
    )


@router.get("/download/{filepath:path}")
def download_file(request: Request, filepath: str):
    if not settings.enable_directory_browser:
        raise HTTPException(status_code=404, detail="Downloads disabled")
    try:
        target = get_archive_file(filepath)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")

    range_header = request.headers.get("range")
    file_size = target.stat().st_size
    media_type = "application/octet-stream"

    if range_header:
        parsed = _parse_single_byte_range(range_header, file_size)
        if parsed is not None:
            start, end = parsed
            length = end - start + 1

            def _range_iter():
                with open(target, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk_size = min(1024 * 1024, remaining)
                        data = f.read(chunk_size)
                        if not data:
                            break
                        yield data
                        remaining -= len(data)

            return StreamingResponse(
                _range_iter(),
                status_code=206,
                media_type=media_type,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(length),
                    "Accept-Ranges": "bytes",
                    "Content-Disposition": f'attachment; filename="{target.name}"',
                },
            )

    return FileResponse(
        target,
        media_type=media_type,
        filename=target.name,
        headers={"Accept-Ranges": "bytes"},
    )


def _parse_single_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single-byte 'bytes=start-end' Range header.

    Returns an inclusive (start, end) tuple or None when the header is
    unsupported/malformed (multiple ranges, non-bytes unit, unsatisfiable).
    """
    try:
        unit, _, spec = range_header.strip().partition("=")
        if unit.lower() != "bytes" or "," in spec:
            return None
        start_str, sep, end_str = spec.partition("-")
        if not sep:
            return None
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else file_size - 1
        # Suffix ranges ("bytes=-500") mean the last N bytes.
        if not start_str and end_str:
            start = max(0, file_size - int(end_str))
            end = file_size - 1
        end = min(end, file_size - 1)
        if file_size <= 0 or start < 0 or start >= file_size or start > end:
            return None
        return start, end
    except (ValueError, TypeError):
        return None


@router.get("/file-info")
def file_info(
    request: Request,
    path: str,
    db: Session = Depends(get_db_session),
):
    import html
    from fastapi.responses import HTMLResponse

    target = sanitize_archive_path(path)
    if not target or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    # Avoid hashing arbitrarily large files on every request. Use stored
    # checksums when the path matches a known version row, otherwise cap the
    # size we are willing to hash on-the-fly.
    md5, sha256 = _version_checksums_for_path(db, target) or _checksums_with_size_cap(target)
    size = _format_bytes(target.stat().st_size)
    display_path = html.escape(target.relative_to(settings.archive_root_dir).as_posix())
    display_size = html.escape(size)
    display_md5 = html.escape(md5 or "—")
    display_sha256 = html.escape(sha256 or "—")
    html = f"""
    <div class="file-info-body">
      <p><strong>Path:</strong> {display_path}</p>
      <p><strong>Size:</strong> {display_size}</p>
      <p><strong>MD5:</strong> {display_md5}</p>
      <p><strong>SHA256:</strong> {display_sha256}</p>
    </div>
    """
    return HTMLResponse(content=html)


@router.get("/torrents/yume_nikki_fangames_archive.torrent")
def master_torrent_download():
    """Serve the pre-generated master torrent file.

    Regeneration is intentionally not performed inside the request because
    hashing the entire archive can be very expensive. Use the admin
    "Regenerate torrent" action or the application lifespan to create it.
    """
    path = master_torrent_path()
    if not path.exists():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Master torrent is not ready yet. Please try again later.",
        )
    return FileResponse(path, media_type="application/x-bittorrent", filename=path.name)


@router.get("/submit", response_class=HTMLResponse)
def submit_page(
    request: Request,
    db: Session = Depends(get_db_session),
):
    from app.main import templates

    return templates.TemplateResponse(
        "archive/submit.html",
        {
            "request": request,
            "title": "Submit a Fangame",
            "error": None,
            "success": None,
            "engines": db.execute(
                select(GameEngine.name).order_by(GameEngine.name)
            ).scalars().all(),
        },
    )


@router.post("/submit")
async def submit(
    request: Request,
    db: Session = Depends(get_db_session),
    kind: str = Form(...),
    title: str = Form(...),
    engine: str | None = Form(None, max_length=120),
    version: str | None = Form(None),
    language: str | None = Form(None),
    is_translation: bool = Form(False),
    author: str | None = Form(None),
    description: str | None = Form(None),
    source_url: str | None = Form(None),
    external_url: str | None = Form(None),
    contributor_name: str | None = Form(None),
    contributor_contact: str | None = Form(None),
    anonymous: bool = Form(False),
    file: UploadFile | None = File(None),
    chunked_upload_id: str | None = Form(None),
    chunked_upload_token: str | None = Form(None),
):
    from app.main import templates

    from app.auth import client_ip, rate_limit_hit
    from app.services.storage import sanitize_name

    ip = client_ip(request)
    if not rate_limit_hit(
        f"submission:{ip}",
        settings.submission_rate_limit,
        settings.submission_rate_window_seconds,
    ):
        return templates.TemplateResponse(
            request,
            "archive/submit.html",
            {
                "title": "Submit a Fangame",
                "error": "Too many submissions. Please try again later.",
                "success": None,
                "engines": db.execute(
                    select(GameEngine.name).order_by(GameEngine.name)
                ).scalars().all(),
            },
        )

    # Validate kind and URLs before touching any uploaded file so a bad request
    # cannot leave orphan files on disk.
    try:
        SubmissionCreate.model_validate(
            {
                "kind": kind,
                "title": title,
                "engine": engine,
                "version": version,
                "language": language,
                "author": author,
                "description": description,
                "source_url": source_url,
                "external_url": external_url,
                "contributor_name": contributor_name,
                "contributor_contact": contributor_contact,
                "anonymous": anonymous,
            }
        )
    except ValidationError as exc:
        return templates.TemplateResponse(
            request,
            "archive/submit.html",
            {
                "title": "Submit a Fangame",
                "error": _format_validation_errors(exc),
                "success": None,
                "engines": db.execute(
                    select(GameEngine.name).order_by(GameEngine.name)
                ).scalars().all(),
            },
        )

    chunked_upload = get_completed_upload(chunked_upload_id, chunked_upload_token)
    if chunked_upload and file and file.filename:
        raise HTTPException(
            status_code=400, detail="Provide either a file or a chunked upload, not both"
        )

    settings.uploads_tmp_dir.mkdir(parents=True, exist_ok=True)
    saved_path: str | None = None
    try:
        if chunked_upload:
            safe_name = sanitize_name(chunked_upload.filename)
            # Random prefix avoids same-second filename collisions between submissions.
            dest = settings.uploads_tmp_dir / f"{secrets.token_hex(8)}_{safe_name}"
            shutil.move(str(chunked_upload.path), str(dest))
            saved_path = str(dest)
        elif file and file.filename:
            size = 0
            safe_name = sanitize_name(file.filename)
            dest = settings.uploads_tmp_dir / f"{secrets.token_hex(8)}_{safe_name}"
            async with aiofiles.open(dest, "wb") as out:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > settings.max_upload_size_bytes:
                        dest.unlink(missing_ok=True)
                        raise HTTPException(status_code=413, detail="Upload too large")
                    await out.write(chunk)
            saved_path = str(dest)

        current_user = get_current_user(request, db)
        sub = Submission(
            kind=kind,
            title=title,
            engine=(engine or "").strip() or None,
            version=version,
            language=language,
            author=author,
            description=description,
            source_url=source_url,
            file_path=saved_path,
            external_url=external_url,
            contributor_name=contributor_name,
            contributor_contact=contributor_contact,
            anonymous=anonymous,
            ip_address=ip,
            user_id=current_user.id if current_user else None,
            status=SubmissionStatus.PENDING,
        )
        db.add(sub)
        db.commit()
        if chunked_upload:
            discard_upload(chunked_upload.upload_id)
    except Exception:
        # Do not leave orphaned temp files if any step fails.
        if saved_path:
            Path(saved_path).unlink(missing_ok=True)
        raise

    # Notify admin(s) if SMTP configured
    admin_emails = [u.email for u in db.execute(select(User)).unique().scalars().all() if u.is_superadmin]
    if admin_emails and settings.smtp_host:
        subject = "New Yume Nikki Fangames Archive submission awaiting review"
        body = (
            f"A new submission has been received:\n\n"
            f"Title: {title}\nKind: {kind}\n"
            f"Review at: {settings.public_base_url.rstrip('/')}/admin/submissions/{sub.id}/review"
        )
        for addr in admin_emails:
            send_email(addr, subject, body)

    return templates.TemplateResponse(
        "archive/submit.html",
        {
            "request": request,
            "title": "Submit a Fangame",
            "error": None,
            "success": "Thank you! Your submission has been received and is awaiting review.",
            "engines": db.execute(
                select(GameEngine.name).order_by(GameEngine.name)
            ).scalars().all(),
        },
    )


def _format_validation_errors(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(loc) for loc in err.get('loc', []))}: {err.get('msg', 'invalid')}"
        for err in exc.errors()
    )


@router.get("/games/{game_id}", response_class=HTMLResponse)
def game_detail(
    request: Request,
    game_id: int,
    db: Session = Depends(get_db_session),
):
    from app.main import templates

    game = db.get(Fangame, game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return templates.TemplateResponse(
        "archive/game_detail.html",
        {
            "request": request,
            "title": game.title,
            "game": game,
        },
    )


# metrics helpers
from app.models import ArchiveMetric


def get_archive_metrics(db: Session) -> dict:
    """Return the most recently cached metrics without recomputing them.

    Heavy recalculation is performed only after admin write operations via
    refresh_archive_metrics(). This keeps the public home page fast and avoids
    committing to the DB on every GET.
    """
    metric = db.get(ArchiveMetric, 1)
    if not metric:
        # If no row exists yet (e.g., before first admin write), return zeros
        # rather than walking the whole archive inside the request.
        return {
            "total_size_bytes": 0,
            "total_size_gb": 0.0,
            "total_games": 0,
            "total_versions": 0,
            "last_updated_at": None,
            "master_torrent_url": None,
            "master_magnet_uri": None,
        }
    info = get_master_torrent_info()
    return {
        "total_size_bytes": metric.total_size_bytes,
        "total_size_gb": round(metric.total_size_bytes / (1024 ** 3), 3),
        "total_games": metric.total_games,
        "total_versions": metric.total_versions,
        "last_updated_at": metric.last_updated_at,
        "master_torrent_url": info["download_url"],
        "master_magnet_uri": info["magnet_uri"],
    }
