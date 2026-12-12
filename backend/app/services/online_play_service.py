from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    ChangelogAction,
    ChangelogEntry,
    Fangame,
    FangameVersion,
    OnlinePlayBuild,
)
from app.services.storage import sanitize_name


class OnlinePlayError(ValueError):
    """A clear, user-facing error while preparing an EasyRPG web build."""


def sanitize_online_game_name(game_name: str) -> str:
    safe_name = sanitize_name(game_name).casefold()
    safe_name = re.sub(r"[^a-z0-9._-]+", "_", safe_name).strip("._-")
    if not safe_name or safe_name in {".", ".."}:
        raise OnlinePlayError("The game title cannot be used as an online game folder.")
    return safe_name


def _game_root_candidates(extracted_root: Path) -> list[Path]:
    candidates: list[Path] = []
    for current, dirs, files in os.walk(extracted_root, followlinks=False):
        current_path = Path(current)
        file_names = {name.casefold() for name in files}
        if {"rpg_rt.ldb", "rpg_rt.lmt"}.issubset(file_names):
            candidates.append(current_path)
        dirs[:] = [
            name for name in dirs if not (current_path / name).is_symlink()
        ]
    return candidates


def _find_game_root(extracted_root: Path) -> Path:
    candidates = _game_root_candidates(extracted_root)
    if not candidates:
        raise OnlinePlayError(
            "The uploaded archive is not a supported RPG Maker 2000/2003 game: "
            "no folder contains both RPG_RT.ldb and RPG_RT.lmt."
        )
    if len(candidates) > 1:
        paths = ", ".join(
            path.relative_to(extracted_root).as_posix() or "."
            for path in candidates[:5]
        )
        suffix = " (and more)" if len(candidates) > 5 else ""
        raise OnlinePlayError(
            "The uploaded archive contains multiple RPG Maker game roots "
            f"({paths}{suffix}); provide an archive with exactly one game."
        )
    game_root = candidates[0]
    for current, dirs, files in os.walk(game_root, followlinks=False):
        for name in dirs + files:
            entry = Path(current) / name
            if entry.is_symlink():
                raise OnlinePlayError(
                    "The game archive contains symbolic links and cannot be deployed safely."
                )
            if not entry.is_dir() and not entry.is_file():
                raise OnlinePlayError(
                    "The game archive contains an unsupported filesystem entry."
                )
    return game_root


def _capitalize_directory_names(game_root: Path) -> None:
    for current, dirs, _files in os.walk(game_root, topdown=True):
        parent = Path(current)
        renamed_dirs: list[str] = []
        for name in dirs:
            capitalized = name[:1].upper() + name[1:]
            source = parent / name
            destination = parent / capitalized
            if capitalized != name:
                if destination.exists():
                    raise OnlinePlayError(
                        "The game contains folder names that collide after "
                        f"capitalization: '{name}' and '{capitalized}'."
                    )
                source.rename(destination)
            renamed_dirs.append(capitalized)
        dirs[:] = renamed_dirs


def _copytree_with_limits(
    src: Path, dst: Path, *, max_bytes: int, max_files: int
) -> None:
    """Copy a directory tree while enforcing total file count and byte caps."""
    total_files = 0
    total_bytes = 0
    for current, dirs, files in os.walk(src, followlinks=False):
        rel_root = Path(current).relative_to(src)
        for dir_name in dirs:
            (dst / rel_root / dir_name).mkdir(parents=True, exist_ok=True)
        for file_name in files:
            total_files += 1
            if total_files > max_files:
                raise OnlinePlayError(
                    f"Archive contains more than {max_files:,} files."
                )
            src_file = Path(current) / file_name
            file_size = src_file.stat().st_size
            total_bytes += file_size
            if total_bytes > max_bytes:
                raise OnlinePlayError(
                    f"Extracted contents exceed {max_bytes / (1024 ** 3):.1f} GiB."
                )
            dst_file = dst / rel_root / file_name
            shutil.copy2(src_file, dst_file)


def deploy_online_game(
    archive_path: Path | str,
    game_name: str,
    root_dir: Path | str | None = None,
) -> str:
    """Extract, validate, prepare, and atomically replace one web-play build."""
    player_root = Path(root_dir or settings.online_play_root_dir).resolve()
    archive = Path(archive_path).resolve()
    if not archive.is_file():
        raise OnlinePlayError("No uploaded game archive is available for online play.")

    soundfont = player_root / "extra" / "easyrpg.soundfont"
    gencache = player_root / "extra" / "gencache"
    if not soundfont.is_file():
        raise OnlinePlayError(
            f"EasyRPG soundfont is missing from {soundfont.parent}."
        )
    if not gencache.is_file():
        raise OnlinePlayError(f"EasyRPG cache generator is missing: {gencache}.")
    if not os.access(gencache, os.X_OK):
        raise OnlinePlayError(f"EasyRPG cache generator is not executable: {gencache}.")

    folder_name = sanitize_online_game_name(game_name)
    games_dir = player_root / "games"
    games_dir.mkdir(parents=True, exist_ok=True)
    if games_dir.is_symlink():
        raise OnlinePlayError("The configured games directory cannot be a symbolic link.")
    games_dir = games_dir.resolve()
    if not games_dir.is_relative_to(player_root):
        raise OnlinePlayError("The configured games directory is outside the player root.")
    target_dir = games_dir / folder_name
    if target_dir.is_symlink():
        raise OnlinePlayError("The existing online game target is a symbolic link.")

    working_dir = Path(tempfile.mkdtemp(prefix="yume-online-play-"))
    staging_dir: Path | None = None
    backup_dir: Path | None = None
    try:
        staging_dir = Path(
            tempfile.mkdtemp(prefix=f".{folder_name}.staging-", dir=games_dir)
        )
        extraction_dir = working_dir / "extracted"
        extraction_dir.mkdir()
        try:
            subprocess.run(
                ["unar", "-o", str(extraction_dir), "-f", str(archive)],
                check=True,
                capture_output=True,
                text=True,
                timeout=settings.extraction_timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise OnlinePlayError(
                "The unar archive extractor is not installed on the server."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise OnlinePlayError(
                "Archive extraction took too long and was aborted."
            ) from exc
        except subprocess.CalledProcessError as exc:
            output = (exc.stderr or exc.stdout or "").strip()
            detail = f" Details: {output[:700]}" if output else ""
            raise OnlinePlayError(
                f"Could not extract the uploaded archive.{detail}"
            ) from exc

        game_root = _find_game_root(extraction_dir)
        _copytree_with_limits(
            game_root, staging_dir,
            max_bytes=settings.max_extracted_bytes,
            max_files=settings.max_extracted_files,
        )
        _capitalize_directory_names(staging_dir)
        shutil.copy2(soundfont, staging_dir / "easyrpg.soundfont")
        try:
            subprocess.run(
                [str(gencache)],
                cwd=staging_dir,
                check=True,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as exc:
            raise OnlinePlayError(
                "The EasyRPG cache generator could not be executed."
            ) from exc
        except subprocess.CalledProcessError as exc:
            output = (exc.stderr or exc.stdout or "").strip()
            detail = f" Details: {output[:700]}" if output else ""
            raise OnlinePlayError(
                f"EasyRPG could not generate index.json.{detail}"
            ) from exc
        if not (staging_dir / "index.json").is_file():
            raise OnlinePlayError(
                "EasyRPG cache generation completed without creating index.json."
            )

        if target_dir.exists():
            if not target_dir.is_dir():
                raise OnlinePlayError(
                    "The existing online game target is not a directory."
                )
            backup_dir = games_dir / f".{folder_name}.backup-{uuid4().hex}"
            target_dir.rename(backup_dir)
        try:
            assert staging_dir is not None
            staging_dir.rename(target_dir)
        except OSError as exc:
            if backup_dir and backup_dir.exists():
                backup_dir.rename(target_dir)
                backup_dir = None
            raise OnlinePlayError(
                f"Could not install the new online build: {exc}"
            ) from exc
        if backup_dir:
            shutil.rmtree(backup_dir)
            backup_dir = None
        return folder_name
    finally:
        if staging_dir and staging_dir.exists():
            shutil.rmtree(staging_dir)
        if backup_dir and backup_dir.exists():
            if not target_dir.exists():
                backup_dir.rename(target_dir)
            else:
                shutil.rmtree(backup_dir)
        shutil.rmtree(working_dir)


def remove_online_game(folder_name: str, root_dir: Path | str | None = None) -> None:
    player_root = Path(root_dir or settings.online_play_root_dir).resolve()
    safe_name = sanitize_online_game_name(folder_name)
    if safe_name != folder_name:
        raise OnlinePlayError("Invalid online game folder.")
    games_dir_path = player_root / "games"
    if games_dir_path.is_symlink():
        raise OnlinePlayError("The configured games directory cannot be a symbolic link.")
    games_dir = games_dir_path.resolve()
    if not games_dir.is_relative_to(player_root):
        raise OnlinePlayError("The configured games directory is outside the player root.")
    target_dir = games_dir / safe_name
    if target_dir.is_symlink():
        raise OnlinePlayError("The online game folder is a symbolic link.")
    if target_dir.exists():
        if not target_dir.is_dir() or not target_dir.resolve().is_relative_to(games_dir):
            raise OnlinePlayError("The online game folder is outside the games directory.")
        shutil.rmtree(target_dir)


def _has_game_database(folder: Path) -> bool:
    names = {path.name.casefold() for path in folder.iterdir() if path.is_file()}
    return {"rpg_rt.ldb", "rpg_rt.lmt"}.issubset(names)


def sync_existing_online_builds(db: Session) -> None:
    games_dir = settings.online_play_root_dir / "games"
    if games_dir.is_symlink():
        raise OnlinePlayError("The configured games directory cannot be a symbolic link.")
    prepared = {}
    if games_dir.is_dir():
        prepared = {
            folder.name: folder
            for folder in games_dir.iterdir()
            if folder.is_dir() and not folder.is_symlink() and _has_game_database(folder)
        }
    builds = db.execute(select(OnlinePlayBuild)).scalars().all()
    existing = {build.folder_name: build for build in builds}

    for folder_name, build in existing.items():
        if folder_name not in prepared:
            if build.version_id is not None:
                version = db.get(FangameVersion, build.version_id)
                if version:
                    version.use_for_online_play = False
            db.delete(build)

    games = db.execute(select(Fangame)).scalars().all()
    games_by_id = {game.id: game for game in games}
    for folder_name in prepared:
        build = existing.get(folder_name)
        if build is not None and build.fangame_id is None:
            matching_games = [
                game
                for game in games
                if sanitize_online_game_name(game.title) == folder_name
            ]
            if len(matching_games) == 1:
                build.fangame_id = matching_games[0].id
        matching_game = (
            games_by_id.get(build.fangame_id) if build and build.fangame_id else None
        )
        if build is None:
            matching_games = [
                game
                for game in games
                if sanitize_online_game_name(game.title) == folder_name
            ]
            matching_game = matching_games[0] if len(matching_games) == 1 else None
            active_versions = (
                [
                    version
                    for version in matching_game.versions
                    if version.use_for_online_play
                ]
                if matching_game
                else []
            )
            build = OnlinePlayBuild(
                folder_name=folder_name,
                fangame_id=matching_game.id if matching_game else None,
                version_id=active_versions[0].id if len(active_versions) == 1 else None,
                version_label=(
                    active_versions[0].version if len(active_versions) == 1 else None
                ),
                language=(
                    active_versions[0].language if len(active_versions) == 1 else None
                ),
            )
            db.add(build)
            db.add(
                ChangelogEntry(
                    action=ChangelogAction.ADDED,
                    fangame_id=matching_game.id if matching_game else None,
                    version_id=(
                        active_versions[0].id if len(active_versions) == 1 else None
                    ),
                    title=matching_game.title if matching_game else folder_name,
                    version_str=(
                        active_versions[0].version
                        if len(active_versions) == 1
                        else None
                    ),
                    summary=(
                        f"Discovered prepared game '{matching_game.title if matching_game else folder_name}' "
                        "in the EasyRPG Play Online directory."
                    ),
                )
            )
        elif build.version_id is not None:
            version = db.get(FangameVersion, build.version_id)
            if version:
                version.use_for_online_play = True
        elif matching_game:
            active_versions = [
                version
                for version in matching_game.versions
                if version.use_for_online_play
            ]
            if len(active_versions) == 1:
                build.version_id = active_versions[0].id
                build.version_label = active_versions[0].version
                build.language = active_versions[0].language
    db.commit()
