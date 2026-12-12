from __future__ import annotations

import os
from pathlib import Path

import torf

from app.config import settings
from app.services.filesystem import calculate_archive_total_size


def _ensure_torrents_dir() -> Path:
    settings.torrents_dir.mkdir(parents=True, exist_ok=True)
    return settings.torrents_dir


def master_torrent_path() -> Path:
    return _ensure_torrents_dir() / "yume_nikki_fangames_archive.torrent"


def regenerate_master_torrent() -> tuple[Path, str]:
    root = settings.archive_root_dir
    _ensure_torrents_dir()
    out_path = master_torrent_path()

    # torf needs path to exist
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)

    t = torf.Torrent(
        path=str(root),
        name="Yume_Nikki_Fangames_Archive",
        comment="Yume Nikki Fangames Archive - master torrent",
        created_by="Yume Nikki Fangames Archive / torf",
        private=False,
    )
    # Primary announce URL
    if settings.torrent_announce_url:
        t.announce = settings.torrent_announce_url
    # Backup / multi-tracker announce list (torf accepts list of lists or list of URLs)
    if settings.torrent_announce_list:
        t.announce_list = [list(settings.torrent_announce_list)]
    # UDP/HTTP trackers as a plain list are also accepted by many clients; include as webseeds fallback if no URL scheme
    if settings.torrent_trackers:
        trackers = [url for url in settings.torrent_trackers if url.startswith(("http://", "https://", "udp://"))]
        if trackers:
            if t.announce_list:
                t.announce_list[0].extend(trackers)
            else:
                t.announce_list = [trackers]
    # Web seeds (HTTP seeding). The archive server itself acts as a web seed by default.
    if settings.torrent_web_seeds:
        t.webseeds = list(settings.torrent_web_seeds)
    else:
        # Serve as our own web seed so peers can download directly from this server too.
        base = settings.public_base_url.rstrip("/")
        t.webseeds = [f"{base}/archive"]

    # Hashing a very large archive can take hours; run with the configured
    # thread count (0 = one thread per CPU core) and never block request or
    # startup handling on it (see app.main lifespan).
    threads = settings.torrent_hash_threads or None
    t.generate(threads=threads, callback=lambda t, path, pieces, piece: None)
    # Write atomically: hash to a temp file first, then swap into place, so an
    # interrupted/garbled run cannot destroy an existing valid .torrent.
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    t.write(tmp_path, overwrite=True)
    os.replace(tmp_path, out_path)
    magnet = str(t.magnet())
    return out_path, magnet


def get_master_magnet() -> str | None:
    path = master_torrent_path()
    if not path.exists():
        return None
    try:
        t = torf.Torrent.read(path)
        return str(t.magnet())
    except Exception:
        return None


def get_master_torrent_info() -> dict:
    path = master_torrent_path()
    exists = path.exists()
    size = path.stat().st_size if exists else 0
    total_bytes, total_files, _, total_gb = calculate_archive_total_size()
    magnet = get_master_magnet()
    url = f"{settings.public_base_url.rstrip('/')}/torrents/yume_nikki_fangames_archive.torrent" if exists else None
    return {
        "path": path,
        "exists": exists,
        "size": size,
        "total_size_bytes": total_bytes,
        "total_size_gb": round(total_gb, 3),
        "total_files": total_files,
        "magnet_uri": magnet,
        "download_url": url,
    }
