from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.auth import destroy_user_sessions
from app.pagination import DEFAULT_PAGE_SIZE, paginate, pagination_prefix
from app.dependencies import (
    PermissionChecker,
    csrf_guard,
    get_current_user_dep,
    get_db_session,
)
from app.models import (
    ALL_PERMISSIONS,
    PERM_ACCESS_ARCHIVE_DATA,
    ChangelogAction,
    ChangelogEntry,
    Fangame,
    FangameStatus,
    FangameVersion,
    OnlinePlayBuild,
    Submission,
    SubmissionKind,
    SubmissionStatus,
    User,
    VersionStatus,
    now_utc,
)
from app.permissions import (
    PERM_ADD_ENTRIES,
    PERM_DELETE_ENTRIES,
    PERM_EDIT_ENTRIES,
    PERM_MANAGE_USERS,
    PERM_REGENERATE_TORRENT,
    PERM_REVIEW_CONTRIBUTIONS,
    PERM_UPLOAD_FILES,
    names_to_permissions,
    permissions_to_names,
)
from app.schemas import (
    FangameCreate,
    FangameUpdate,
    FangameVersionCreate,
    FangameVersionUpdate,
    SubmissionReview,
    UserCreate,
    UserUpdate,
)
from app.services.changelog import build_summary, log_change
from app.services.chunked_uploads import (
    ChunkedUpload,
    discard_upload,
    get_completed_upload,
)
from app.services.filesystem import _safe_realpath, compute_checksums, is_path_within_archive
from app.services.game_engines import add_game_engine, list_game_engines
from app.services.data_browser import (
    DataBrowserError,
    create_data_folder,
    delete_data_path,
    list_data_directory,
    relative_data_path,
    save_data_file,
)
from app.services.metrics import refresh_archive_metrics
from app.services.user_management import (
    PermissionDenied,
    check_can_create,
    check_can_delete,
    check_can_edit,
    is_super_admin,
)
from app.services.online_play_service import (
    OnlinePlayError,
    deploy_online_game,
    remove_online_game,
    sanitize_online_game_name,
)
from app.services.storage import (
    build_canonical_directory,
    move_to_canonical,
    refresh_file_metadata,
    remove_version_files,
    sanitize_name,
    save_upload,
    save_upload_path,
    title_collision_exists,
)
from app.services.torrent import regenerate_master_torrent


class UploadTooLargeError(Exception):
    pass


def _http_url_or_none(value: str | None) -> str | None:
    """Allow only http(s) URLs; return None for empty values."""
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    lowered = stripped.casefold()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="URL must use http:// or https://",
        )
    return stripped


async def _activate_online_play(
    db: Session,
    game: Fangame,
    version: FangameVersion,
    staff: User,
    archive_change: ChangelogEntry | None = None,
) -> None:
    if not version.file_path:
        raise OnlinePlayError("Upload an archive before selecting online play.")
    archive_path = _safe_realpath(settings.archive_root_dir / version.file_path)
    if not is_path_within_archive(archive_path) or not archive_path.is_file():
        raise OnlinePlayError("The version archive could not be found in storage.")

    folder_name = sanitize_online_game_name(game.title)
    collision = db.execute(
        select(OnlinePlayBuild).where(OnlinePlayBuild.folder_name == folder_name)
    ).scalar_one_or_none()
    if collision and collision.fangame_id not in (None, game.id):
        raise OnlinePlayError(
            "Another game already uses the same sanitized online-play folder name."
        )

    previous_builds = db.execute(
        select(OnlinePlayBuild).where(OnlinePlayBuild.fangame_id == game.id)
    ).scalars().all()
    previous_entry = collision is not None or any(previous_builds)
    await asyncio.to_thread(
        deploy_online_game,
        archive_path,
        game.title,
        settings.online_play_root_dir,
    )

    build = collision or (previous_builds[0] if previous_builds else None)
    for previous_build in previous_builds:
        if previous_build is not build:
            await asyncio.to_thread(remove_online_game, previous_build.folder_name)
            db.delete(previous_build)
    if build is collision and previous_builds:
        db.flush()
    for other_version in db.execute(
        select(FangameVersion).where(
            FangameVersion.fangame_id == game.id,
            FangameVersion.id != version.id,
            FangameVersion.use_for_online_play.is_(True),
        )
    ).scalars():
        other_version.use_for_online_play = False

    if build is None:
        build = OnlinePlayBuild(folder_name=folder_name)
    build.folder_name = folder_name
    build.fangame_id = game.id
    build.version_id = version.id
    build.version_label = version.version
    build.language = version.language
    version.use_for_online_play = True
    db.add(build)
    if archive_change:
        online_summary = (
            "Also updated online-play build."
            if previous_entry
            else "Also made available for online play."
        )
        archive_change.summary = " ".join(
            part for part in (archive_change.summary.strip(), online_summary) if part
        )
    db.commit()
    if archive_change is None:
        log_change(
            db,
            action=ChangelogAction.UPDATED if previous_entry else ChangelogAction.ADDED,
            fangame=game,
            version=version,
            summary=(
                "Online-play version updated."
                if previous_entry
                else "Made available for online play."
            ),
            staff=staff,
        )


async def _deactivate_online_play(
    db: Session,
    game: Fangame,
    version: FangameVersion,
    staff: User,
) -> None:
    build = db.execute(
        select(OnlinePlayBuild).where(OnlinePlayBuild.version_id == version.id)
    ).scalar_one_or_none()
    if build:
        await asyncio.to_thread(remove_online_game, build.folder_name)
        db.delete(build)
    version.use_for_online_play = False
    db.commit()
    log_change(
        db,
        action=ChangelogAction.REMOVED,
        fangame=game,
        version=version,
        summary="Removed from online play.",
        staff=staff,
    )


def _online_play_error_redirect(
    game_id: int, version_id: int, error: Exception, requested: bool
) -> RedirectResponse:
    url = (
        f"/admin/games/{game_id}/versions/{version_id}/edit"
        f"?online_play_error={quote(str(error), safe='')}"
        f"&online_play_requested={'1' if requested else '0'}"
    )
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _online_play_create_error_redirect(
    game_id: int, error: Exception
) -> RedirectResponse:
    return RedirectResponse(
        url=(
            f"/admin/games/{game_id}/versions"
            f"?online_play_error={quote(str(error), safe='')}"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _submission_online_play_error_redirect(
    submission_id: int, error: Exception
) -> RedirectResponse:
    return RedirectResponse(
        url=(
            f"/admin/submissions/{submission_id}/review"
            f"?online_play_error={quote(str(error), safe='')}"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


router = APIRouter(prefix="/admin", tags=["admin"])


def _parse_fangame_status(value: str) -> FangameStatus:
    try:
        return FangameStatus(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid game status: {value}",
        ) from exc


def _parse_version_status(value: str) -> VersionStatus:
    try:
        return VersionStatus(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid version status: {value}",
        ) from exc


def _parse_submission_kind(value: str) -> SubmissionKind:
    try:
        return SubmissionKind(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid submission kind: {value}",
        ) from exc


def _get_user_or_404(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def _get_game_or_404(db: Session, game_id: int) -> Fangame:
    game = db.get(Fangame, game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return game


def _get_version_or_404(db: Session, version_id: int) -> FangameVersion:
    version = db.get(FangameVersion, version_id)
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")
    return version


def _get_version_for_game_or_404(
    db: Session, game_id: int, version_id: int
) -> FangameVersion:
    version = _get_version_or_404(db, version_id)
    if version.fangame_id != game_id:
        raise HTTPException(status_code=404, detail="Version not found for this game")
    return version


def _next_version_order(db: Session, game_id: int) -> int:
    current_order = db.execute(
        select(func.max(FangameVersion.display_order)).where(
            FangameVersion.fangame_id == game_id
        )
    ).scalar_one()
    return 0 if current_order is None else current_order + 1


def _get_submission_or_404(db: Session, submission_id: int) -> Submission:
    sub = db.get(Submission, submission_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found")
    return sub


def _find_games_by_title(db: Session, title: str) -> list[Fangame]:
    normalized_title = title.strip().casefold()
    if not normalized_title:
        return []
    games = db.execute(select(Fangame)).unique().scalars().all()
    return [
        game
        for game in games
        if game.title.strip().casefold() == normalized_title
        or any(
            alt_title.casefold() == normalized_title
            for alt_title in game.alt_titles_list
        )
    ]


def _resolve_game_search(db: Session, search: str) -> Fangame:
    title, marker, id_suffix = search.rpartition(" (#")
    if marker and id_suffix.endswith(")") and id_suffix[:-1].isdigit():
        game = _get_game_or_404(db, int(id_suffix[:-1]))
        if game.title.strip().casefold() != title.strip().casefold():
            raise HTTPException(status_code=400, detail="Invalid target game")
        return game

    matches = _find_games_by_title(db, search)
    if len(matches) > 1:
        raise HTTPException(
            status_code=400,
            detail="Multiple games match this title. Select a specific target game.",
        )
    if not matches:
        raise HTTPException(status_code=400, detail="Target game not found")
    return matches[0]


def _archive_directory_is_shared(
    db: Session,
    version: FangameVersion,
    *,
    excluding_version_ids: set[int],
) -> bool:
    if not version.file_path:
        return False
    version_directory = Path(version.file_path).parent
    other_paths = db.execute(
        select(FangameVersion.file_path).where(
            FangameVersion.id.not_in(excluding_version_ids),
            FangameVersion.file_path.is_not(None),
        )
    ).scalars()
    return any(
        file_path is not None and Path(file_path).parent == version_directory
        for file_path in other_paths
    )


def _resolve_chunked_upload(
    file: UploadFile | None,
    upload_id: str | None,
    token: str | None,
) -> ChunkedUpload | None:
    chunked_upload = get_completed_upload(upload_id, token)
    if chunked_upload and file and file.filename:
        raise HTTPException(
            status_code=400, detail="Provide either a file or a chunked upload, not both"
        )
    return chunked_upload


def _apply_upload_to_version(
    db: Session,
    game: Fangame,
    v: FangameVersion,
    file: UploadFile | None,
    changes: dict[str, str],
    chunked_upload: ChunkedUpload | None = None,
    actor: User | None = None,
) -> None:
    if file and file.filename and chunked_upload:
        raise HTTPException(
            status_code=400, detail="Provide either a file or a chunked upload, not both"
        )
    if not (file and file.filename) and not chunked_upload:
        return
    if actor is not None and not actor.has_permission(PERM_UPLOAD_FILES):
        raise HTTPException(
            status_code=403, detail="Missing permission to upload files"
        )
    # Replacing an existing archived file is effectively a deletion, so require
    # that permission too when a file already exists.
    if v.file_path and actor is not None and not actor.has_permission(PERM_DELETE_ENTRIES):
        raise HTTPException(
            status_code=403,
            detail="Missing permission to replace an existing archive file",
        )
    try:
        if chunked_upload:
            save_upload_path(
                chunked_upload.path,
                chunked_upload.filename,
                game,
                v,
                replace_existing=True,
            )
        elif file and file.filename:
            save_upload(file, game, v, replace_existing=True)
    except (ValueError, UploadTooLargeError) as exc:
        db.rollback()
        raise HTTPException(status_code=413, detail=str(exc))
    changes["file"] = v.file_path or "uploaded"
    changes["md5"] = v.md5 or "n/a"
    changes["sha256"] = v.sha256 or "n/a"


def _recalc_game_status(game: Fangame) -> None:
    statuses = {v.status for v in game.versions}
    if not statuses:
        game.status = FangameStatus.MISSING
    elif statuses == {VersionStatus.ARCHIVED}:
        game.status = FangameStatus.ARCHIVED
    elif statuses == {VersionStatus.MISSING}:
        game.status = FangameStatus.MISSING
    else:
        game.status = FangameStatus.MIXED


def _migrate_game_files(db: Session, game: Fangame, old_title: str) -> list[str]:
    migrated_versions = []
    versions = (
        db.execute(
            select(FangameVersion).where(FangameVersion.fangame_id == game.id)
        )
        .unique()
        .scalars()
        .all()
    )
    for version in versions:
        if version.file_path:
            moved = move_to_canonical(
                version,
                old_title,
                version.version,
                version.language,
                version.is_translation,
                new_game_name=game.title,
            )
            if moved:
                migrated_versions.append(version.version)
    return migrated_versions


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Session = Depends(get_db_session),
    user: User = Depends(get_current_user_dep),
):
    from app.main import templates

    if not (
        user.has_permission(PERM_ADD_ENTRIES)
        or user.has_permission(PERM_ACCESS_ARCHIVE_DATA)
    ):
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    total_users = db.execute(select(User)).unique().scalars().all().__len__()
    total_games = db.execute(select(Fangame)).unique().scalars().all().__len__()
    total_subs = db.execute(
        select(Submission).where(Submission.status == SubmissionStatus.PENDING)
    ).unique().scalars().all().__len__()
    return templates.TemplateResponse(
        "admin/dashboard.html",
        {
            "request": request,
            "user": user,
            "title": "Admin Dashboard",
            "total_users": total_users,
            "total_games": total_games,
            "pending_submissions": total_subs,
            "show_dashboard_metrics": user.has_permission(PERM_ADD_ENTRIES),
        },
    )


def _data_browser_redirect(
    path: str, message: str, *, error: bool = False
) -> RedirectResponse:
    if error:
        try:
            current, _ = list_data_directory(path)
            path = relative_data_path(current)
        except (DataBrowserError, OSError):
            path = ""
    query = f"path={quote(path, safe='/')}&{'error' if error else 'message'}={quote(message, safe='')}"
    return RedirectResponse(
        url=f"/admin/data?{query}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/data", response_class=HTMLResponse)
def data_browser(
    request: Request,
    path: str = "",
    message: str | None = None,
    error: str | None = None,
    user: User = Depends(PermissionChecker(PERM_ACCESS_ARCHIVE_DATA)),
):
    from app.main import templates

    try:
        current, entries = list_data_directory(path)
    except DataBrowserError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotADirectoryError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    relative = relative_data_path(current)
    breadcrumbs = [{"name": "data", "path": ""}]
    current_path = ""
    for part in relative.split("/") if relative else []:
        current_path = f"{current_path}/{part}".strip("/")
        breadcrumbs.append({"name": part, "path": current_path})

    return templates.TemplateResponse(
        "admin/data_browser.html",
        {
            "request": request,
            "user": user,
            "title": "Data File Browser",
            "current_path": relative,
            "breadcrumbs": breadcrumbs,
            "entries": entries,
            "message": message,
            "error": error,
        },
    )


@router.post("/data/folders")
def data_browser_create_folder(
    path: str = Form(""),
    name: str = Form(...),
    _csrf: None = Depends(csrf_guard),
    user: User = Depends(PermissionChecker(PERM_ACCESS_ARCHIVE_DATA)),
):
    try:
        create_data_folder(path, name)
    except (DataBrowserError, FileExistsError, FileNotFoundError, NotADirectoryError) as exc:
        return _data_browser_redirect(path, str(exc), error=True)
    except OSError as exc:
        return _data_browser_redirect(
            path, f"Could not create folder: {exc.strerror or 'filesystem error'}", error=True
        )
    return _data_browser_redirect(path, f"Created folder '{name.strip()}'.")


@router.post("/data/files")
async def data_browser_upload_file(
    path: str = Form(""),
    file: UploadFile = File(...),
    _csrf: None = Depends(csrf_guard),
    user: User = Depends(PermissionChecker(PERM_ACCESS_ARCHIVE_DATA)),
):
    try:
        await asyncio.to_thread(
            save_data_file,
            file.file,
            path,
            file.filename or "",
            settings.max_upload_size_bytes,
        )
    except (DataBrowserError, FileExistsError, FileNotFoundError, NotADirectoryError) as exc:
        return _data_browser_redirect(path, str(exc), error=True)
    except OSError as exc:
        return _data_browser_redirect(
            path, f"Could not upload file: {exc.strerror or 'filesystem error'}", error=True
        )
    finally:
        await file.close()
    return _data_browser_redirect(path, f"Uploaded '{file.filename or 'file'}'.")


@router.post("/data/delete")
def data_browser_delete(
    path: str = Form(""),
    current_path: str = Form(""),
    _csrf: None = Depends(csrf_guard),
    user: User = Depends(PermissionChecker(PERM_ACCESS_ARCHIVE_DATA)),
):
    try:
        delete_data_path(path)
    except (DataBrowserError, FileNotFoundError, NotADirectoryError) as exc:
        return _data_browser_redirect(current_path, str(exc), error=True)
    except OSError as exc:
        return _data_browser_redirect(
            current_path, f"Could not remove item: {exc.strerror or 'filesystem error'}", error=True
        )
    return _data_browser_redirect(current_path, "Removed the selected item.")


# -------------------------------
# User management
# -------------------------------
@router.get("/users", response_class=HTMLResponse)
def users_list(
    request: Request,
    page: int = 1,
    q: str = "",
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_MANAGE_USERS)),
):
    from app.main import templates

    users = db.execute(select(User).order_by(User.username)).unique().scalars().all()
    query = q.strip().casefold()
    if query:
        users = [
            candidate
            for candidate in users
            if query in candidate.username.casefold()
            or query in (candidate.email or "").casefold()
        ]
    page_users, pager = paginate(users, page, per_page=DEFAULT_PAGE_SIZE)
    return templates.TemplateResponse(
        "admin/users.html",
        {
            "request": request,
            "user": user,
            "title": "Manage Users",
            "users": page_users,
            "pager": pager,
            "q": q,
            "page_url_prefix": pagination_prefix("/admin/users", q=q),
            "permission_names": list(permissions_to_names(ALL_PERMISSIONS)),
        },
    )


@router.get("/users/new", response_class=HTMLResponse)
def user_new_form(
    request: Request,
    user: User = Depends(PermissionChecker(PERM_MANAGE_USERS)),
):
    from app.main import templates

    return templates.TemplateResponse(
        "admin/user_form.html",
        {
            "request": request,
            "user": user,
            "title": "New User",
            "edit_user": None,
            "permission_names": list(permissions_to_names(ALL_PERMISSIONS)),
        },
    )


@router.post("/users")
def user_create(
    request: Request,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_MANAGE_USERS)),
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    is_active: bool = Form(False),
    permissions: list[str] = Form(default_factory=list),
):
    from app.auth import hash_password

    username = username.strip()
    email = email.strip()
    if not username or not email:
        raise HTTPException(status_code=400, detail="Username and email are required")
    if len(username) > 120 or len(email) > 255:
        raise HTTPException(status_code=400, detail="Username or email is too long")
    if db.execute(select(User).where(User.username == username)).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Username taken")
    if db.execute(select(User).where(User.email == email)).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already in use")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if len(password.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=400, detail="Password must be at most 72 bytes (UTF-8)"
        )
    requested_permissions = names_to_permissions(permissions)
    try:
        check_can_create(user, requested_permissions)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    new_user = User(
        username=username,
        email=email,
        password_hash=hash_password(password),
        is_active=is_active,
        permissions=requested_permissions,
    )
    db.add(new_user)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/users/{user_id}/edit", response_class=HTMLResponse)
def user_edit_form(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_MANAGE_USERS)),
):
    from app.main import templates

    edit_user = _get_user_or_404(db, user_id)
    return templates.TemplateResponse(
        "admin/user_form.html",
        {
            "request": request,
            "user": user,
            "title": "Edit User",
            "edit_user": edit_user,
            "permission_names": list(permissions_to_names(ALL_PERMISSIONS)),
        },
    )


@router.post("/users/{user_id}")
def user_update(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_MANAGE_USERS)),
    username: str = Form(...),
    email: str = Form(...),
    password: str | None = Form(None),
    is_active: bool = Form(False),
    permissions: list[str] = Form(default_factory=list),
):
    from app.auth import hash_password

    edit_user = _get_user_or_404(db, user_id)
    username = username.strip()
    email = email.strip()
    if not username or not email:
        raise HTTPException(status_code=400, detail="Username and email are required")
    if len(username) > 120 or len(email) > 255:
        raise HTTPException(status_code=400, detail="Username or email is too long")
    if db.execute(
        select(User).where(User.username == username, User.id != edit_user.id)
    ).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Username taken")
    if db.execute(
        select(User).where(User.email == email, User.id != edit_user.id)
    ).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email already in use")
    if password and len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if password and len(password.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=400, detail="Password must be at most 72 bytes (UTF-8)"
        )
    requested_permissions = names_to_permissions(permissions)
    try:
        check_can_edit(user, edit_user, requested_permissions, is_active)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    password_changed = bool(password)
    edit_user.username = username
    edit_user.email = email
    edit_user.is_active = is_active
    edit_user.permissions = requested_permissions
    if password_changed:
        edit_user.password_hash = hash_password(password)
    db.commit()
    if password_changed or not is_active:
        destroy_user_sessions(edit_user.id)
    return RedirectResponse(url="/admin/users", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/users/{user_id}/delete")
def user_delete(
    user_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_MANAGE_USERS)),
):
    target = _get_user_or_404(db, user_id)
    try:
        check_can_delete(user, target)
    except PermissionDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    destroy_user_sessions(target.id)
    db.delete(target)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=status.HTTP_303_SEE_OTHER)


# -------------------------------
# Fangame / version CRUD
# -------------------------------
@router.get("/games", response_class=HTMLResponse)
def games_list(
    request: Request,
    page: int = 1,
    q: str = "",
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_ADD_ENTRIES)),
):
    from app.main import templates

    games = db.execute(select(Fangame).order_by(Fangame.title)).unique().scalars().all()
    query = q.strip().casefold()
    if query:
        games = [
            game
            for game in games
            if query in game.title.casefold()
            or query in (game.alt_titles or "").casefold()
            or query in (game.author or "").casefold()
            or query in (game.engine or "").casefold()
        ]
    page_games, pager = paginate(games, page, per_page=DEFAULT_PAGE_SIZE)
    return templates.TemplateResponse(
        "archive/games.html",
        {
            "request": request,
            "user": user,
            "title": "Manage Games",
            "games": page_games,
            "pager": pager,
            "q": q,
            "page_url_prefix": pagination_prefix("/admin/games", q=q),
        },
    )


@router.get("/games/new", response_class=HTMLResponse)
def game_new_form(
    request: Request,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_ADD_ENTRIES)),
):
    from app.main import templates

    return templates.TemplateResponse(
        "archive/game_form.html",
        {
            "request": request,
            "user": user,
            "title": "New Game",
            "game": None,
            "engines": list_game_engines(db),
            "online_play_error": request.query_params.get("online_play_error"),
            "online_play_requested": request.query_params.get("online_play_requested") == "1",
        },
    )


@router.post("/games")
def game_create(
    request: Request,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_ADD_ENTRIES)),
    title: str = Form(...),
    engine: str | None = Form(None, max_length=120),
    alt_titles: str | None = Form(None),
    author: str | None = Form(None),
    description: str | None = Form(None),
    release_year: str | None = Form(None),
    status_value: str = Form("MISSING"),
):
    release_year_int = int(release_year) if release_year and release_year.isdigit() else None
    engine_name = add_game_engine(db, engine)
    game = Fangame(
        title=title,
        engine=engine_name,
        alt_titles=alt_titles,
        author=author,
        description=description,
        release_year=release_year_int,
        status=_parse_fangame_status(status_value),
    )
    db.add(game)
    db.commit()
    log_change(
        db,
        action=ChangelogAction.ADDED,
        fangame=game,
        version=None,
        summary=build_summary(ChangelogAction.ADDED, game, None),
        staff=user,
    )
    return RedirectResponse(url=f"/admin/games/{game.id}/versions", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/games/{game_id}/edit", response_class=HTMLResponse)
def game_edit_form(
    request: Request,
    game_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_EDIT_ENTRIES)),
):
    from app.main import templates

    game = _get_game_or_404(db, game_id)
    return templates.TemplateResponse(
        "archive/game_form.html",
        {
            "request": request,
            "user": user,
            "title": "Edit Game",
            "game": game,
            "engines": list_game_engines(db),
        },
    )


@router.post("/games/{game_id}")
def game_update(
    request: Request,
    game_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_EDIT_ENTRIES)),
    title: str = Form(...),
    engine: str | None = Form(None, max_length=120),
    alt_titles: str | None = Form(None),
    author: str | None = Form(None),
    description: str | None = Form(None),
    release_year: str | None = Form(None),
    status_value: str = Form("MISSING"),
):
    release_year_int = int(release_year) if release_year and release_year.isdigit() else None
    game = _get_game_or_404(db, game_id)
    engine_name = add_game_engine(db, engine)
    old_title = game.title
    changes = {}
    for field, new_val in [
        ("title", title),
        ("engine", engine_name),
        ("alt_titles", alt_titles),
        ("author", author),
        ("description", description),
        ("release_year", release_year_int),
        ("status", status_value),
    ]:
        old = getattr(game, field)
        if old != new_val:
            changes[field] = f"{old} → {new_val}"
            setattr(game, field, new_val)
    if "status" in changes:
        game.status = _parse_fangame_status(status_value)

    title_changed = old_title != game.title
    if title_changed:
        if title_collision_exists(db, game.id, game.title):
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Another game already uses the same sanitized title.",
            )
        db.flush()
        migrated_versions = _migrate_game_files(db, game, old_title)
        if migrated_versions:
            changes["file_path"] = f"migrated directories for versions: {', '.join(migrated_versions)}"

    db.commit()
    if changes:
        log_change(
            db,
            action=ChangelogAction.UPDATED,
            fangame=game,
            version=None,
            summary=build_summary(
                ChangelogAction.UPDATED, game, None, changes
            ),
            staff=user,
        )
    refresh_archive_metrics(db)
    return RedirectResponse(url="/admin/games", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/games/{game_id}/delete")
def game_delete(
    game_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_DELETE_ENTRIES)),
):
    game = _get_game_or_404(db, game_id)
    versions = db.execute(
        select(FangameVersion).where(FangameVersion.fangame_id == game.id)
    ).unique().scalars().all()
    game_version_ids = {version.id for version in versions}
    for version in versions:
        if not _archive_directory_is_shared(
            db, version, excluding_version_ids=game_version_ids
        ):
            remove_version_files(version)
    online_builds = db.execute(
        select(OnlinePlayBuild).where(OnlinePlayBuild.fangame_id == game.id)
    ).scalars().all()
    for build in online_builds:
        remove_online_game(build.folder_name)
        db.delete(build)
    log_change(
        db,
        action=ChangelogAction.REMOVED,
        fangame=game,
        version=None,
        summary=(
            "Also removed from online play."
            if online_builds
            else build_summary(ChangelogAction.REMOVED, game, None)
        ),
        staff=user,
    )
    db.delete(game)
    db.commit()
    refresh_archive_metrics(db)
    return RedirectResponse(url="/admin/games", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/games/{game_id}/versions", response_class=HTMLResponse)
def versions_list(
    request: Request,
    game_id: int,
    page: int = 1,
    q: str = "",
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_ADD_ENTRIES)),
):
    from app.main import templates

    game = _get_game_or_404(db, game_id)
    versions = sorted(
        game.versions,
        key=lambda version: (version.display_order, version.id),
    )
    query = q.strip().casefold()
    if query:
        versions = [
            version
            for version in versions
            if query in (version.version or "").casefold()
            or query in (version.language or "").casefold()
            or query in (version.engine or game.engine or "").casefold()
            or query in version.status.value.casefold()
        ]
    page_versions, pager = paginate(
        versions, page, per_page=DEFAULT_PAGE_SIZE
    )
    return templates.TemplateResponse(
        "archive/versions.html",
        {
            "request": request,
            "user": user,
            "title": f"Versions: {game.title}",
            "game": game,
            "versions": page_versions,
            "pager": pager,
            "q": q,
            "page_url_prefix": pagination_prefix(
                f"/admin/games/{game_id}/versions", q=q
            ),
            "can_reorder_versions": user.has_permission(PERM_EDIT_ENTRIES),
            "online_play_error": request.query_params.get("online_play_error"),
        },
    )


@router.post("/games/{game_id}/versions/{version_id}/order")
def version_reorder(
    game_id: int,
    version_id: int,
    direction: str = Form(...),
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_EDIT_ENTRIES)),
):
    if direction not in {"up", "down"}:
        raise HTTPException(status_code=400, detail="Invalid version order direction.")
    game = _get_game_or_404(db, game_id)
    versions = sorted(
        game.versions,
        key=lambda version: (version.display_order, version.id),
    )
    current_index = next(
        (index for index, version in enumerate(versions) if version.id == version_id),
        None,
    )
    if current_index is None:
        raise HTTPException(status_code=404, detail="Version not found for this game")

    target_index = current_index + (-1 if direction == "up" else 1)
    if 0 <= target_index < len(versions):
        moved_version = versions.pop(current_index)
        versions.insert(target_index, moved_version)
        for order, version in enumerate(versions):
            version.display_order = order
        db.commit()
    return RedirectResponse(
        url=f"/admin/games/{game_id}/versions",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/games/{game_id}/versions/new", response_class=HTMLResponse)
def version_new_form(
    request: Request,
    game_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_ADD_ENTRIES)),
):
    from app.main import templates

    game = _get_game_or_404(db, game_id)
    return templates.TemplateResponse(
        "archive/version_form.html",
        {
            "request": request,
            "user": user,
            "title": f"New Version: {game.title}",
            "game": game,
            "version": None,
            "engines": list_game_engines(db),
        },
    )


@router.post("/games/{game_id}/versions")
async def version_create(
    request: Request,
    game_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_ADD_ENTRIES)),
    version: str = Form(...),
    engine: str | None = Form(None, max_length=120),
    language: str = Form(""),
    is_translation: bool = Form(False),
    use_for_online_play: bool = Form(False),
    download_url: str | None = Form(None),
    release_year: str | None = Form(None),
    status_value: str = Form("MISSING"),
    file: UploadFile | None = File(None),
    chunked_upload_id: str | None = Form(None),
    chunked_upload_token: str | None = Form(None),
):
    chunked_upload = _resolve_chunked_upload(
        file, chunked_upload_id, chunked_upload_token
    )
    release_year_int = int(release_year) if release_year and release_year.isdigit() else None
    game = _get_game_or_404(db, game_id)
    engine_name = add_game_engine(db, engine)
    download_url = _http_url_or_none(download_url)
    v = FangameVersion(
        fangame_id=game.id,
        engine=engine_name,
        version=version,
        language=language,
        is_translation=is_translation,
        download_url=download_url,
        release_year=release_year_int,
        status=_parse_version_status(status_value),
        display_order=_next_version_order(db, game.id),
    )
    db.add(v)
    if not game.engine and engine_name:
        game.engine = engine_name
    db.flush()

    changes: dict[str, str] = {}
    _apply_upload_to_version(db, game, v, file, changes, chunked_upload, actor=user)
    if not changes.get("file") and download_url:
        v.status = VersionStatus.MISSING if status_value == "MISSING" else VersionStatus.ARCHIVED

    _recalc_game_status(game)
    db.commit()
    if chunked_upload:
        discard_upload(chunked_upload.upload_id)
    archive_change = log_change(
        db,
        action=ChangelogAction.ADDED,
        fangame=game,
        version=v,
        summary=build_summary(ChangelogAction.ADDED, game, v, changes or None),
        staff=user,
    )
    refresh_archive_metrics(db)
    if use_for_online_play:
        try:
            await _activate_online_play(db, game, v, user, archive_change)
        except (OnlinePlayError, OSError) as exc:
            return _online_play_create_error_redirect(game.id, exc)
    return RedirectResponse(
        url=f"/admin/games/{game_id}/versions", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/games/{game_id}/versions/{version_id}/edit", response_class=HTMLResponse)
def version_edit_form(
    request: Request,
    game_id: int,
    version_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_EDIT_ENTRIES)),
):
    from app.main import templates

    game = _get_game_or_404(db, game_id)
    version = _get_version_for_game_or_404(db, game_id, version_id)
    return templates.TemplateResponse(
        "archive/version_form.html",
        {
            "request": request,
            "user": user,
            "title": f"Edit Version: {game.title}",
            "game": game,
            "version": version,
            "engines": list_game_engines(db),
            "online_play_error": request.query_params.get("online_play_error"),
            "online_play_requested": request.query_params.get("online_play_requested") == "1",
        },
    )


@router.post("/games/{game_id}/versions/{version_id}")
async def version_update(
    request: Request,
    game_id: int,
    version_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_EDIT_ENTRIES)),
    version: str = Form(...),
    engine: str | None = Form(None, max_length=120),
    language: str = Form(""),
    is_translation: bool = Form(False),
    use_for_online_play: bool = Form(False),
    download_url: str | None = Form(None),
    release_year: str | None = Form(None),
    status_value: str = Form("MISSING"),
    file: UploadFile | None = File(None),
    chunked_upload_id: str | None = Form(None),
    chunked_upload_token: str | None = Form(None),
):
    chunked_upload = _resolve_chunked_upload(
        file, chunked_upload_id, chunked_upload_token
    )
    release_year_int = int(release_year) if release_year and release_year.isdigit() else None
    game = _get_game_or_404(db, game_id)
    v = _get_version_for_game_or_404(db, game_id, version_id)
    engine_name = add_game_engine(db, engine)
    old_status = v.status
    old_version_str = v.version
    old_language = v.language
    old_is_translation = v.is_translation
    changes: dict[str, str] = {}

    # Simple metadata changes
    fields = [
        ("engine", engine_name),
        ("version", version),
        ("language", language),
        ("is_translation", is_translation),
        ("download_url", _http_url_or_none(download_url)),
        ("release_year", release_year_int),
    ]
    for field, new_val in fields:
        old = getattr(v, field)
        if old != new_val:
            changes[field] = f"{old} → {new_val}"
            setattr(v, field, new_val)

    # Canonical path migration when version or language changed
    if old_version_str != v.version or old_language != v.language or old_is_translation != v.is_translation:
        moved = move_to_canonical(v, game.title, old_version_str, old_language, old_is_translation)
        if moved:
            changes["file_path"] = f"migrated → {v.file_path}"

    # Handle file upload / replacement
    _apply_upload_to_version(db, game, v, file, changes, chunked_upload, actor=user)
    if not changes.get("file"):
        # Refresh existing metadata in case a migration happened or file was missing.
        refresh_file_metadata(v)

    if old_status.value != status_value:
        changes["status"] = f"{old_status.value} → {status_value}"
    v.status = _parse_version_status(status_value)
    db.flush()
    _recalc_game_status(game)
    db.commit()
    if chunked_upload:
        discard_upload(chunked_upload.upload_id)
    archive_change = None
    if changes:
        action = ChangelogAction.UPDATED
        if old_status == VersionStatus.MISSING and v.status == VersionStatus.ARCHIVED:
            action = ChangelogAction.FULFILLED
        archive_change = log_change(
            db,
            action=action,
            fangame=game,
            version=v,
            summary=build_summary(action, game, v, changes),
            staff=user,
        )
    refresh_archive_metrics(db)
    try:
        if use_for_online_play:
            await _activate_online_play(db, game, v, user, archive_change)
        elif v.use_for_online_play:
            await _deactivate_online_play(db, game, v, user)
    except (OnlinePlayError, OSError) as exc:
        return _online_play_error_redirect(game.id, v.id, exc, use_for_online_play)
    return RedirectResponse(
        url=f"/admin/games/{game_id}/versions", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/games/{game_id}/versions/{version_id}/delete")
def version_delete(
    game_id: int,
    version_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_DELETE_ENTRIES)),
):
    game = _get_game_or_404(db, game_id)
    v = _get_version_for_game_or_404(db, game_id, version_id)
    online_build = db.execute(
        select(OnlinePlayBuild).where(OnlinePlayBuild.version_id == v.id)
    ).scalar_one_or_none()
    if online_build:
        remove_online_game(online_build.folder_name)
        db.delete(online_build)
        v.use_for_online_play = False
    if not _archive_directory_is_shared(db, v, excluding_version_ids={v.id}):
        remove_version_files(v)
    log_change(
        db,
        action=ChangelogAction.REMOVED,
        fangame=game,
        version=v,
        summary=(
            "Also removed from online play."
            if online_build
            else build_summary(ChangelogAction.REMOVED, game, v)
        ),
        staff=user,
    )
    db.delete(v)
    db.flush()
    _recalc_game_status(game)
    db.commit()
    refresh_archive_metrics(db)
    return RedirectResponse(
        url=f"/admin/games/{game_id}/versions", status_code=status.HTTP_303_SEE_OTHER
    )


# -------------------------------
# Submission review
# -------------------------------
@router.get("/submissions", response_class=HTMLResponse)
def submissions_list(
    request: Request,
    page: int = 1,
    q: str = "",
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_REVIEW_CONTRIBUTIONS)),
):
    from app.main import templates

    subs = (
        db.execute(
            select(Submission).order_by(Submission.created_at.desc())
        )
        .unique()
        .scalars()
        .all()
    )
    query = q.strip().casefold()
    if query:
        subs = [
            sub
            for sub in subs
            if query in (sub.title or "").casefold()
            or query in (sub.version or "").casefold()
            or query in (sub.language or "").casefold()
            or query in sub.kind.value.replace("_", " ").casefold()
            or query in sub.status.value.casefold()
        ]
    page_subs, pager = paginate(subs, page, per_page=DEFAULT_PAGE_SIZE)
    games = db.execute(select(Fangame).order_by(Fangame.title)).unique().scalars().all()
    return templates.TemplateResponse(
        "admin/submissions.html",
        {
            "request": request,
            "user": user,
            "title": "Submissions",
            "submissions": page_subs,
            "pager": pager,
            "q": q,
            "page_url_prefix": pagination_prefix("/admin/submissions", q=q),
            "games": games,
        },
    )


@router.get("/submissions/{submission_id}/review", response_class=HTMLResponse)
def review_form(
    request: Request,
    submission_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_REVIEW_CONTRIBUTIONS)),
):
    from app.main import templates

    sub = _get_submission_or_404(db, submission_id)
    games = db.execute(select(Fangame).order_by(Fangame.title)).unique().scalars().all()
    # Build a readable example path for the reviewer based on submission metadata.
    canonical_path_hint = (
        "<game>/Translations/<version>/<language>"
        if sub.kind.value == "TRANSLATION"
        else "<game>/Original/<version>"
    )

    return templates.TemplateResponse(
        "admin/review_submission.html",
        {
            "request": request,
            "user": user,
            "title": "Review Submission",
            "submission": sub,
            "games": games,
            "engines": list_game_engines(db),
            "canonical_path_hint": canonical_path_hint,
            "online_play_error": request.query_params.get("online_play_error"),
        },
    )


@router.post("/submissions/{submission_id}/review")
async def review_submission(
    request: Request,
    submission_id: int,
    db: Session = Depends(get_db_session),
    user: User = Depends(PermissionChecker(PERM_REVIEW_CONTRIBUTIONS)),
    action: str = Form(...),
    admin_notes: str | None = Form(None),
    engine: str | None = Form(None, max_length=120),
    fangame_id: str | None = Form(None),
    fangame_search: str | None = Form(None),
    language: str | None = Form(None),
    is_translation: bool = Form(False),
    use_for_online_play: bool = Form(False),
    version: str | None = Form(None),
    release_year: str | None = Form(None),
):
    sub = _get_submission_or_404(db, submission_id)

    if sub.status != SubmissionStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Submission is already {sub.status.value.lower()} and cannot be reviewed again.",
        )

    if action not in ("APPROVE", "REJECT"):
        raise HTTPException(status_code=400, detail="Invalid action")

    if action == "REJECT":
        sub.admin_notes = admin_notes
        sub.reviewed_by_id = user.id
        sub.reviewed_at = now_utc()
        sub.status = SubmissionStatus.REJECTED
        # Remove the uploaded temp file so rejected submissions do not accumulate.
        if sub.file_path:
            try:
                Path(sub.file_path).unlink(missing_ok=True)
            except OSError:
                pass
            sub.file_path = None
        db.commit()
        return RedirectResponse(url="/admin/submissions", status_code=status.HTTP_303_SEE_OTHER)

    # APPROVE path
    if not user.has_permission(PERM_UPLOAD_FILES):
        raise HTTPException(status_code=403, detail="Missing permission to upload/merge files")

    if fangame_id and not fangame_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid target game")

    target_game: Fangame | None = (
        _get_game_or_404(db, int(fangame_id)) if fangame_id else None
    )
    target_search = (fangame_search or "").strip()
    if target_game is None:
        if target_search:
            target_game = _resolve_game_search(db, target_search)
        else:
            matches = _find_games_by_title(db, sub.title)
            if len(matches) > 1:
                raise HTTPException(
                    status_code=400,
                    detail="Multiple games match this title. Select a specific target game.",
                )
            if matches:
                target_game = matches[0]

    is_version_submission = sub.kind in {
        SubmissionKind.NEW_GAME,
        SubmissionKind.NEW_VERSION,
        SubmissionKind.TRANSLATION,
    }
    if sub.kind == "METADATA" and target_game is None:
        raise HTTPException(
            status_code=400,
            detail="Select an existing target game before approving a metadata correction.",
        )

    release_year_int = int(release_year) if release_year and release_year.isdigit() else None
    engine_value = (engine or sub.engine or "").strip() or None
    version_value = version or sub.version or ""
    language_value = language or sub.language or ""
    is_trans = is_translation or sub.kind == SubmissionKind.TRANSLATION
    existing_missing_version: FangameVersion | None = None
    if target_game is not None:
        all_matching = [
            candidate
            for candidate in db.execute(
                select(FangameVersion).where(
                    FangameVersion.fangame_id == target_game.id,
                )
            ).scalars()
            if candidate.version.strip().casefold() == version_value.strip().casefold()
            and candidate.language.strip().casefold() == language_value.strip().casefold()
            and candidate.is_translation == is_trans
        ]
        non_missing = [c for c in all_matching if c.status != VersionStatus.MISSING]
        if non_missing:
            raise HTTPException(
                status_code=409,
                detail="A non-missing version already matches this submission. Resolve it before approving.",
            )
        matching_missing_versions = [c for c in all_matching if c.status == VersionStatus.MISSING]
        if len(matching_missing_versions) > 1:
            raise HTTPException(
                status_code=409,
                detail="Multiple missing versions match this submission. Resolve the duplicate entries before approving it.",
            )
        if matching_missing_versions:
            existing_missing_version = matching_missing_versions[0]

    sub.admin_notes = admin_notes
    sub.reviewed_by_id = user.id
    sub.reviewed_at = now_utc()

    # Move uploaded temp file into canonical archive path if present.
    final_path: Path | None = None
    archive_change: ChangelogEntry | None = None
    if sub.file_path and is_version_submission:
        source = Path(sub.file_path)
        if source.exists():
            target_title = target_game.title if target_game else sub.title
            target_dir = build_canonical_directory(
                target_title,
                version_value,
                language_value,
                is_trans,
            )
            # Validate containment BEFORE creating directories or deleting
            # anything, so a rejected path cannot mutate the filesystem.
            dest = target_dir / sanitize_name(source.name)
            if not is_path_within_archive(_safe_realpath(dest)):
                raise HTTPException(status_code=400, detail="Computed destination is outside archive")
            target_dir.mkdir(parents=True, exist_ok=True)
            # Remove only files in the target directory. Subdirectories are
            # language editions that must not be destroyed by a language-less
            # version upload.
            for item in target_dir.iterdir():
                if item.is_file():
                    item.unlink()
            shutil.move(str(source), str(dest))
            final_path = dest

    if is_version_submission:
        created_new_game = target_game is None
        if target_game is None:
            game = Fangame(
                title=sub.title,
                engine=engine_value,
                author=sub.author,
                description=sub.description,
                release_year=release_year_int,
                status=FangameStatus.MISSING,
            )
            db.add(game)
            db.flush()
        else:
            game = target_game
            if not game.engine and engine_value:
                game.engine = engine_value

        v = (
            existing_missing_version
            if existing_missing_version is not None
            else FangameVersion(
                fangame_id=game.id,
                display_order=_next_version_order(db, game.id),
            )
        )
        if engine_value is not None or existing_missing_version is None:
            v.engine = engine_value
        v.version = version_value
        v.language = language_value
        v.is_translation = is_trans
        if final_path:
            v.file_path = final_path.relative_to(settings.archive_root_dir).as_posix()
            v.file_size = final_path.stat().st_size
        elif existing_missing_version is None:
            v.file_path = None
            v.file_size = None
        if sub.external_url:
            v.download_url = _http_url_or_none(sub.external_url)
        elif existing_missing_version is None:
            v.download_url = None
        if release_year_int is not None or existing_missing_version is None:
            v.release_year = release_year_int
        v.status = (
            VersionStatus.ARCHIVED
            if final_path or v.download_url
            else VersionStatus.MISSING
        )
        if final_path and final_path.exists():
            v.md5, v.sha256 = compute_checksums(final_path)
        elif existing_missing_version is None:
            v.md5 = None
            v.sha256 = None
        if existing_missing_version is None:
            db.add(v)
        db.flush()
        _recalc_game_status(game)
        if existing_missing_version is None:
            change_action = ChangelogAction.ADDED
            change_verb = "created" if created_new_game else "added"
        elif v.status == VersionStatus.ARCHIVED:
            change_action = ChangelogAction.FULFILLED
            change_verb = "fulfilled"
        else:
            change_action = ChangelogAction.UPDATED
            change_verb = "updated"
        archive_change = log_change(
            db,
            action=change_action,
            fangame=game,
            version=v,
            summary=(
                f"Approved submission #{sub.id}: "
                f"{change_verb} "
                f"'{game.title}' version '{v.version}' ({v.language})"
            ),
            staff=user,
        )
    elif sub.kind == "METADATA":
        assert target_game is not None
        game = target_game
        old_title = game.title
        changes = {}
        if sub.title and sub.title != game.title:
            changes["title"] = sub.title
            game.title = sub.title
        if sub.author and sub.author != game.author:
            changes["author"] = sub.author
            game.author = sub.author
        if sub.description and sub.description != game.description:
            changes["description"] = sub.description
            game.description = sub.description
        if engine_value and engine_value != game.engine:
            changes["engine"] = f"{game.engine} → {engine_value}"
            game.engine = engine_value
        if old_title != game.title:
            db.flush()
            migrated_versions = _migrate_game_files(db, game, old_title)
            if migrated_versions:
                changes["file_path"] = (
                    f"migrated directories for versions: {', '.join(migrated_versions)}"
                )
        db.flush()
        _recalc_game_status(game)
        if changes:
            log_change(
                db,
                action=ChangelogAction.UPDATED,
                fangame=game,
                version=None,
                summary=f"Approved metadata submission #{sub.id}: {changes}",
                staff=user,
            )

    sub.status = SubmissionStatus.APPROVED
    db.commit()
    refresh_archive_metrics(db)
    if is_version_submission and use_for_online_play:
        try:
            await _activate_online_play(db, game, v, user, archive_change)
        except (OnlinePlayError, OSError) as exc:
            return _submission_online_play_error_redirect(sub.id, exc)
    return RedirectResponse(url="/admin/submissions", status_code=status.HTTP_303_SEE_OTHER)


# -------------------------------
# Torrent regen
# -------------------------------
@router.post("/regenerate-torrent", response_class=HTMLResponse)
def regenerate_torrent(
    user: User = Depends(PermissionChecker(PERM_REGENERATE_TORRENT)),
) -> HTMLResponse:
    regenerate_master_torrent()
    return HTMLResponse(
        '<p class="torrent-status-message" role="status">Torrent regenerated.</p>'
    )


@router.get("/regenerate-torrent/status")
def regenerate_torrent_status(
    user: User = Depends(PermissionChecker(PERM_REGENERATE_TORRENT)),
):
    from app.services.torrent import get_master_torrent_info

    return get_master_torrent_info()
