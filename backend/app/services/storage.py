from __future__ import annotations

import re
import secrets
import shutil
from pathlib import Path
from typing import BinaryIO

from fastapi import UploadFile
from sqlalchemy import select

from app.config import settings
from app.services.filesystem import _safe_realpath, compute_checksums, is_path_within_archive


# Characters that are unsafe or annoying in filenames across OSes.
_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|]')


def sanitize_name(name: str | None) -> str:
    """Convert an arbitrary string into a safe filesystem directory/file name."""
    if not name:
        return "_"
    name = str(name).strip()
    # Normalize path traversal sequences and separators.
    name = name.replace("..", "_")
    name = name.replace("/", "_").replace("\\", "_")
    # Remove illegal characters.
    name = _ILLEGAL_CHARS.sub("", name)
    # Collapse whitespace runs to a single underscore for readability.
    name = re.sub(r"\s+", "_", name)
    # Trim trailing dots/spaces (problematic on Windows) and underscores.
    name = name.rstrip(". _")
    if not name:
        return "_"
    return name


def build_canonical_directory(game_name: str, version: str, language: str | None, is_translation: bool = False) -> Path:
    """
    Return the canonical archive directory for a game version.

    Original:   <archive_root>/<game>/Original/<version>[/<language>]/
    Translation: <archive_root>/<game>/Translations/<version>/<language>/
    """
    safe_game = sanitize_name(game_name)
    safe_version = sanitize_name(version)
    if is_translation:
        safe_language = sanitize_name(language)
        return settings.archive_root_dir / safe_game / "Translations" / safe_version / safe_language
    directory = settings.archive_root_dir / safe_game / "Original" / safe_version
    if language and language.strip():
        directory /= sanitize_name(language)
    return directory


def title_collision_exists(db, game_id: int, title: str) -> bool:
    """True if another game already uses the same sanitized directory name."""
    from app.models import Fangame

    new_slug = sanitize_name(title).casefold()
    return any(
        other.id != game_id and sanitize_name(other.title).casefold() == new_slug
        for other in db.execute(select(Fangame)).scalars().all()
    )


def _version_directory(version: "FangameVersion") -> Path | None:
    """Return the resolved canonical directory for an existing version row, if known."""
    if not version.file_path:
        return None
    # file_path may be a relative file path; derive its directory.
    rel_path = Path(version.file_path)
    # Guard against pathological file paths with no directory component.
    if len(rel_path.parts) < 2:
        return None
    rel_dir = rel_path.parent
    target = _safe_realpath(settings.archive_root_dir / rel_dir)
    if not is_path_within_archive(target):
        return None
    return target


def _pick_filename(filename: str | None, version: "FangameVersion") -> str:
    """Choose a stable filename for an uploaded file inside a canonical version dir."""
    original = (filename or "upload.bin").strip()
    # Sanitize but keep the extension if present.
    safe = sanitize_name(Path(original).stem)
    suffix = Path(original).suffix.lower() or ".bin"
    return f"{safe}{suffix}"


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _clear_directory_contents(directory: Path) -> None:
    """Remove only the files inside a directory, leaving subdirectories alone.

    This prevents a language-less version upload from wiping the language
    edition subdirectories that share the same parent version folder.
    """
    for item in directory.iterdir():
        if item.is_file():
            item.unlink()


def save_upload(
    upload: UploadFile,
    game: "Fangame",
    version: "FangameVersion",
    replace_existing: bool = True,
) -> Path:
    return _save_upload_stream(
        upload.file, upload.filename, game, version, replace_existing
    )


def save_upload_path(
    source_path: Path,
    filename: str,
    game: "Fangame",
    version: "FangameVersion",
    replace_existing: bool = True,
) -> Path:
    with source_path.open("rb") as source:
        return _save_upload_stream(source, filename, game, version, replace_existing)


def _save_upload_stream(
    source: BinaryIO,
    filename: str | None,
    game: "Fangame",
    version: "FangameVersion",
    replace_existing: bool,
) -> Path:
    """
    Stream a file into the canonical archive directory for the version.
    Computes and sets file_size, md5, sha256 on the version row.

    The file is written to a temporary name and atomically renamed into place
    so a failed upload cannot leave the archive without a valid file.
    """
    import hashlib
    import os

    directory = build_canonical_directory(game.title, version.version, version.language, version.is_translation)
    _ensure_dir(directory)
    if replace_existing:
        _clear_directory_contents(directory)

    safe_filename = _pick_filename(filename, version)
    dest = directory / safe_filename
    temp_dest = directory / f".{safe_filename}.tmp.{secrets.token_hex(8)}"

    size = 0
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()

    try:
        with temp_dest.open("wb") as out:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > settings.max_upload_size_bytes:
                    raise ValueError(f"Upload exceeds max size of {settings.max_upload_size_bytes} bytes")
                md5.update(chunk)
                sha256.update(chunk)
                out.write(chunk)
        os.replace(temp_dest, dest)
    except Exception:
        temp_dest.unlink(missing_ok=True)
        raise

    version.file_size = size
    version.md5 = md5.hexdigest()
    version.sha256 = sha256.hexdigest()
    version.file_path = dest.relative_to(settings.archive_root_dir).as_posix()
    version.status = __import__("app.models", fromlist=["VersionStatus"]).VersionStatus.ARCHIVED
    return dest


def move_to_canonical(
    version: "FangameVersion",
    old_game_name: str,
    old_version: str,
    old_language: str | None,
    old_is_translation: bool = False,
    new_game_name: str | None = None,
) -> Path | None:
    """
    Migrate an existing version's archive directory when game/version/language changed.
    Returns the new file Path, or None if there was nothing to move.
    """
    old_dir = _version_directory(version) or build_canonical_directory(
        old_game_name, old_version, old_language, old_is_translation
    )
    new_dir = build_canonical_directory(
        new_game_name if new_game_name is not None else version.fangame.title,
        version.version,
        version.language,
        version.is_translation,
    )
    if old_dir == new_dir:
        return None
    if not old_dir.exists():
        return None

    _ensure_dir(new_dir)
    # If new_dir already exists and is non-empty, we have a naming collision.
    if new_dir.exists() and any(new_dir.iterdir()):
        raise FileExistsError(f"Cannot migrate: destination directory already exists: {new_dir}")

    # Snapshot the source entries before moving, excluding the destination
    # directory itself. When new_dir is nested under old_dir (e.g. adding a
    # language to a language-less version: .../0.10 -> .../0.10/English), a
    # plain iterdir() would include the just-created destination folder and
    # shutil.move() would fail with "Cannot move a directory into itself".
    new_dir_resolved = _safe_realpath(new_dir)
    entries = [
        item for item in old_dir.iterdir() if _safe_realpath(item) != new_dir_resolved
    ]

    # Move contents (files) from old to new directory.
    for item in entries:
        target = new_dir / item.name
        if target.exists():
            raise FileExistsError(f"Cannot migrate: target file already exists: {target}")
        shutil.move(str(item), str(target))

    # Clean up now-empty old directory tree up to the game root.
    _prune_empty_parents(old_dir)

    # Update the stored relative path from the first remaining file.
    files = [f for f in new_dir.iterdir() if f.is_file()]
    if files:
        version.file_path = files[0].relative_to(settings.archive_root_dir).as_posix()
        version.file_size = files[0].stat().st_size
        version.md5, version.sha256 = compute_checksums(files[0])
        return files[0]
    return None


def _prune_empty_parents(directory: Path) -> None:
    """Remove empty parent directories after a migration, stopping at archive root."""
    root = _safe_realpath(settings.archive_root_dir)
    current = directory
    while current != root:
        try:
            if current.exists() and not any(current.iterdir()):
                current.rmdir()
        except OSError:
            break
        parent = current.parent
        try:
            if not parent.is_relative_to(root):
                break
        except AttributeError:
            # Python <3.9 fallback
            try:
                parent.relative_to(root)
            except ValueError:
                break
        current = parent


def refresh_file_metadata(version: "FangameVersion") -> None:
    """Recalculate size/checksums for a version's stored file, if present."""
    if not version.file_path:
        return
    path = _safe_realpath(settings.archive_root_dir / version.file_path)
    if not is_path_within_archive(path) or not path.is_file():
        version.file_size = None
        version.md5 = None
        version.sha256 = None
        return
    version.file_size = path.stat().st_size
    version.md5, version.sha256 = compute_checksums(path)


def remove_version_files(version: "FangameVersion") -> None:
    """Delete a version's canonical directory and prune empty parents."""
    directory = _version_directory(version)
    archive_root = _safe_realpath(settings.archive_root_dir)
    if directory and directory.exists():
        # Guard against deleting the archive root if file_path has no directory.
        if directory.resolve() == archive_root:
            raise ValueError("Refusing to remove the archive root directory")
        if not is_path_within_archive(directory):
            raise ValueError("Version directory is outside the archive")
        shutil.rmtree(directory)
        _prune_empty_parents(directory)
    version.file_path = None
    version.file_size = None
    version.md5 = None
    version.sha256 = None
    version.status = __import__("app.models", fromlist=["VersionStatus"]).VersionStatus.MISSING


def archive_file_url(version: "FangameVersion") -> str | None:
    """Return a download URL for a version's archived file, if any."""
    if version.file_path:
        return f"/download/{version.file_path}"
    return None
