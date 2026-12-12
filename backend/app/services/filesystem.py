from __future__ import annotations

import hashlib
import threading
import time
import os
from pathlib import Path

from app.config import settings


def _safe_realpath(path: Path) -> Path:
    try:
        return Path(path).expanduser().absolute().resolve(strict=False)
    except (OSError, ValueError):
        return Path(os.path.realpath(path))


def sanitize_archive_path(relative: str | None) -> Path | None:
    root = _safe_realpath(settings.archive_root_dir)
    if not relative:
        return root
    relative = relative.strip().lstrip("/")
    if not relative:
        return root
    target = _safe_realpath(root / relative)
    # Path traversal guard: target must be within root.
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def is_path_within_archive(path: Path) -> bool:
    root = _safe_realpath(settings.archive_root_dir)
    target = _safe_realpath(path)
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def list_archive_directory(relative: str | None = None) -> tuple[list[dict], list[dict], Path]:
    target = sanitize_archive_path(relative)
    if target is None:
        raise ValueError("Invalid path")
    if not target.exists():
        raise FileNotFoundError("Path does not exist")
    if not target.is_dir():
        raise NotADirectoryError("Not a directory")

    dirs: list[dict] = []
    files: list[dict] = []
    for entry in sorted(target.iterdir()):
        rel = entry.relative_to(settings.archive_root_dir).as_posix()
        stat = entry.stat()
        item = {
            "name": entry.name,
            "path": rel,
            "size": stat.st_size if entry.is_file() else None,
            "mtime": stat.st_mtime,
            "is_dir": entry.is_dir(),
        }
        if entry.is_dir():
            dirs.append(item)
        else:
            files.append(item)
    return dirs, files, target


def compute_checksums(file_path: Path) -> tuple[str | None, str | None]:
    if not file_path.is_file():
        return None, None
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                md5.update(chunk)
                sha256.update(chunk)
        return md5.hexdigest(), sha256.hexdigest()
    except OSError:
        return None, None


def _walk_archive_total_size() -> tuple[int, int, int, float]:
    total_bytes = 0
    total_files = 0
    total_dirs = 0
    root = settings.archive_root_dir
    if not root.exists():
        return 0, 0, 0, 0.0
    for dirpath, dirnames, filenames in os.walk(root):
        total_dirs += len(dirnames)
        for fname in filenames:
            fpath = Path(dirpath) / fname
            try:
                total_bytes += fpath.stat().st_size
                total_files += 1
            except (OSError, FileNotFoundError):
                continue
    return total_bytes, total_files, total_dirs, total_bytes / (1024**3)


# Walking a multi-hundred-gigabyte archive takes minutes, so read-only views
# (landing page, torrent status) reuse the last walk result for a short TTL
# instead of re-walking on every request. Admin-triggered refreshes bypass
# the cache via invalidate_archive_size_cache() + force=True.
_size_cache: tuple[float, tuple[int, int, int, float]] | None = None
_size_cache_lock = threading.Lock()


def calculate_archive_total_size(
    force: bool = False, cache_max_age_seconds: float | None = None
) -> tuple[int, int, int, float]:
    """Return (total_bytes, total_files, total_dirs, total_gb) for the archive.

    Results are cached in-process for cache_max_age_seconds (defaults to
    settings.archive_size_cache_seconds) unless force=True.
    """
    global _size_cache
    if cache_max_age_seconds is None:
        cache_max_age_seconds = settings.archive_size_cache_seconds
    now = time.monotonic()
    if not force and _size_cache is not None:
        cached_at, cached_value = _size_cache
        if now - cached_at < cache_max_age_seconds:
            return cached_value
    with _size_cache_lock:
        # Re-check under the lock: another thread may have refreshed meanwhile.
        if not force and _size_cache is not None:
            cached_at, cached_value = _size_cache
            if now - cached_at < cache_max_age_seconds:
                return cached_value
        value = _walk_archive_total_size()
        _size_cache = (time.monotonic(), value)
        return value


def invalidate_archive_size_cache() -> None:
    """Drop any cached archive-size walk result (e.g. after content changes)."""
    global _size_cache
    _size_cache = None


def get_archive_file(relative: str) -> Path:
    target = sanitize_archive_path(relative)
    if target is None or not target.exists() or not target.is_file():
        raise FileNotFoundError("File not found")
    return target
