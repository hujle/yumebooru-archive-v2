from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO

# The data browser gives admins full read/write access to the application's
# data directory (archive, torrent assets, online-play builds, staging
# uploads). The single exception is the application's SQLite database, which
# must never be reachable through the browser, even for admins.
DATA_ROOT = Path(__file__).resolve().parents[3] / "data"
_PROTECTED_DB_FILENAME = "db.sqlite"
_PROTECTED_DB_MESSAGE = "The application database file cannot be accessed."


class DataBrowserError(ValueError):
    pass


def _data_root() -> Path:
    if DATA_ROOT.is_symlink():
        raise DataBrowserError("The configured data directory cannot be a symbolic link.")
    root = DATA_ROOT.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _is_protected_db_path(target: Path, root: Path) -> bool:
    """True when target is the application database directly inside the root.

    Only the real database file at the top of the data directory is protected;
    unrelated files elsewhere in the tree may use the same name.
    """
    try:
        relative = target.relative_to(root)
    except ValueError:
        return False
    return len(relative.parts) == 1 and relative.name == _PROTECTED_DB_FILENAME


def _validate_component(name: str) -> str:
    name = name.strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or any(ord(char) < 32 for char in name)
        or len(os.fsencode(name)) > 255
    ):
        raise DataBrowserError("Enter a valid single file or folder name.")
    return name


def resolve_data_path(relative_path: str | None = "") -> Path:
    root = _data_root()
    if not root.is_dir():
        raise FileNotFoundError("The data directory is unavailable.")

    relative = (relative_path or "").strip()
    if not relative:
        return root
    if "\\" in relative or "\x00" in relative:
        raise DataBrowserError("Invalid data path.")

    path = PurePosixPath(relative)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise DataBrowserError("Invalid data path.")

    target = root
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise DataBrowserError("Symbolic links cannot be accessed.")

    resolved = target.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise DataBrowserError("The requested path is outside the data directory.")
    if _is_protected_db_path(resolved, root):
        raise DataBrowserError(_PROTECTED_DB_MESSAGE)
    return resolved


def list_data_directory(relative_path: str | None = "") -> tuple[Path, list[dict]]:
    target = resolve_data_path(relative_path)
    if not target.exists():
        raise FileNotFoundError("The requested folder does not exist.")
    if not target.is_dir():
        raise NotADirectoryError("The requested path is not a folder.")

    root = _data_root()
    entries = []
    for entry in sorted(
        target.iterdir(),
        key=lambda item: (
            not (item.is_dir() and not item.is_symlink()),
            item.name.casefold(),
        ),
    ):
        if entry.is_symlink():
            continue
        if target == root and entry.name == _PROTECTED_DB_FILENAME:
            continue
        stat = entry.stat()
        entries.append(
            {
                "name": entry.name,
                "path": entry.relative_to(_data_root()).as_posix(),
                "is_dir": entry.is_dir(),
                "size": stat.st_size if entry.is_file() else None,
                "modified": stat.st_mtime,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc),
            }
        )
    return target, entries


def create_data_folder(relative_path: str, name: str) -> Path:
    parent = resolve_data_path(relative_path)
    if not parent.is_dir():
        raise NotADirectoryError("The selected folder does not exist.")
    folder_name = _validate_component(name)
    destination = resolve_data_path(
        (parent.relative_to(_data_root()) / folder_name).as_posix()
    )
    destination.mkdir()
    return destination


def save_data_file(
    source: BinaryIO,
    relative_path: str,
    filename: str,
    max_size: int,
) -> Path:
    parent = resolve_data_path(relative_path)
    if not parent.is_dir():
        raise NotADirectoryError("The selected folder does not exist.")
    safe_name = _validate_component(filename)
    destination = resolve_data_path(
        (parent.relative_to(_data_root()) / safe_name).as_posix()
    )
    if destination.exists():
        raise FileExistsError("A file or folder with that name already exists.")

    fd, temporary_name = tempfile.mkstemp(prefix=".admin-upload-", dir=parent)
    temporary_path = Path(temporary_name)
    size = 0
    try:
        with os.fdopen(fd, "wb") as target:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > max_size:
                    raise DataBrowserError(
                        f"File exceeds the {max_size // (1024 * 1024)} MiB upload limit."
                    )
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        os.link(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    return destination


def delete_data_path(relative_path: str) -> None:
    target = resolve_data_path(relative_path)
    if target == _data_root():
        raise DataBrowserError("The data directory itself cannot be removed.")
    if not target.exists():
        raise FileNotFoundError("The requested file or folder does not exist.")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def relative_data_path(path: Path) -> str:
    return path.relative_to(_data_root()).as_posix()
