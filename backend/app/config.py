from __future__ import annotations

import secrets
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Data root is derived from the .env path entries, resolved relative to the
    # project root (the repo root). Default paths are project-root-relative
    # (data/...) so uvicorn can be started from backend/ or the repo root.
    _project_root: Path = Path(__file__).parent.parent.parent.resolve()

    model_config = SettingsConfigDict(
        env_file=str(Path(__file__).parent.parent.parent / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Yume Nikki Fangames Archive"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    debug: bool = False
    secret_key: str = Field(default_factory=lambda: secrets.token_hex(32))

    database_url: str = ""

    # Public path fields are exposed as Path so .env values are honored.
    # Relative values are resolved against the project root for stable paths
    # regardless of whether uvicorn is started from /backend or from the repo root.
    archive_root_dir: Path = Path("data/archive")
    online_play_root_dir: Path = Path("data/play")
    torrents_dir: Path = Path("data/torrents")
    uploads_tmp_dir: Path = Path("data/uploads_tmp")

    def model_post_init(self, __context) -> None:
        # Resolve relative path settings against the project root once after loading.
        self.archive_root_dir = self._resolve_path(self.archive_root_dir)
        self.online_play_root_dir = self._resolve_path(self.online_play_root_dir)
        self.torrents_dir = self._resolve_path(self.torrents_dir)
        self.uploads_tmp_dir = self._resolve_path(self.uploads_tmp_dir)

    def _resolve_path(self, value: Path) -> Path:
        if value.is_absolute():
            return value.resolve()
        # Always resolve relative to project root, never cwd.
        return (self._project_root / value).resolve()

    # File/torrent config
    max_upload_size_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GiB
    torrent_announce_url: str = ""
    torrent_announce_list: list[str] = Field(default_factory=list)
    torrent_trackers: list[str] = Field(default_factory=list)
    torrent_piece_size: int = 0  # 0 = auto
    torrent_web_seeds: list[str] = Field(default_factory=list)
    public_base_url: str = "http://localhost:8000"
    enable_directory_browser: bool = True

    # Admin seed
    admin_username: str = "admin"
    admin_password: str = Field(default_factory=lambda: secrets.token_urlsafe(16))
    admin_email: str = "admin@example.com"

    # SMTP / email
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "noreply@example.com"
    smtp_tls: bool = True
    smtp_console_fallback: bool = True

    # Auth
    session_cookie_name: str = "yume_archive_session"
    session_max_age_days: int = 7
    password_reset_token_ttl_hours: int = 24

    @property
    def resolved_database_url(self) -> str:
        url = self.database_url
        if not url:
            # Default to project-root/data SQLite file
            db_path = (self._project_root / "data" / "db.sqlite").resolve()
            return f"sqlite:///{db_path}"
        # sqlite:///absolute -> keep absolute; sqlite:///relative -> resolve against project root.
        if url.startswith("sqlite:///"):
            raw_path = url[len("sqlite:///"):]
            rel = Path(raw_path)
            if rel.is_absolute():
                return f"sqlite:///{rel.resolve()}"
            db_path = (self._project_root / rel).resolve()
            return f"sqlite:///{db_path}"
        return url


settings = Settings()
