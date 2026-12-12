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
    # Re-hashing a multi-hundred-gigabyte archive takes hours, so the master
    # torrent is NOT regenerated at startup by default. It is generated once
    # (in a background thread) if missing, and refreshed manually from the
    # admin UI afterwards. Set to true only if you want a full re-hash on
    # every boot (e.g. a small archive during testing).
    regenerate_torrent_on_startup: bool = False
    # Hashing threads for master torrent generation. 0 = one per CPU core.
    torrent_hash_threads: int = 0
    # How long walked archive-size results are cached for read-only views
    # (landing page / torrent status) before a fresh filesystem walk.
    archive_size_cache_seconds: int = 300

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

    # Uploads / rate limiting / extraction limits
    max_extracted_bytes: int = 4 * 1024 * 1024 * 1024  # 4 GiB decompressed cap
    max_extracted_files: int = 20_000
    extraction_timeout_seconds: int = 300
    max_concurrent_uploads: int = 20
    uploads_global_quota_bytes: int = 8 * 1024 * 1024 * 1024  # 8 GiB across all pending uploads
    login_rate_limit: int = 10
    login_rate_window_seconds: int = 300
    forgot_password_rate_limit: int = 5
    forgot_password_rate_window_seconds: int = 900
    submission_rate_limit: int = 10
    submission_rate_window_seconds: int = 3600
    # Per-IP limit for starting chunked upload sessions (anonymous endpoint).
    upload_start_rate_limit: int = 20
    upload_start_rate_window_seconds: int = 3600
    # Set to true only when running behind a trusted reverse proxy (nginx, Cloudflare).
    trust_proxy_headers: bool = False
    # Comma-separated origins allowed to make credentialed cross-origin requests.
    # Empty (the default) disables CORS entirely; same-origin forms are unaffected.
    cors_allowed_origins: str = ""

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


# Known placeholder/weak values that must never be used in a real deployment.
_PLACEHOLDER_SECRET_KEYS = frozenset(
    {
        "change-me-in-production-32-char-min",
        "change-me",
        "changeme",
        "change-me-to-a-random-string",
        "secret",
        "your-secret-key",
        "your-secret-key-here",
        "placeholder",
        "insecure",
        "dev",
        "development",
        "test",
    }
)
_WEAK_ADMIN_PASSWORDS = frozenset(
    {
        "change-this-strong-admin-password",
        "admin",
        "password",
        "password123",
        "admin123",
        "letmein",
        "changeme",
        "secret",
        "root",
        "toor",
    }
)
_MIN_SECRET_KEY_LENGTH = 32
_MIN_ADMIN_PASSWORD_LENGTH = 12
# bcrypt silently ignores password bytes past the 72nd; keep seeds within that limit.
_MAX_ADMIN_PASSWORD_BYTES = 72


def collect_insecure_settings() -> list[str]:
    """Return human-readable problems with security-sensitive settings.

    Used at startup so the server refuses to run with placeholder or weak
    SECRET_KEY / ADMIN_PASSWORD values instead of silently accepting them.
    """
    problems: list[str] = []

    secret_key = (settings.secret_key or "").strip()
    if not secret_key:
        problems.append("SECRET_KEY is empty.")
    else:
        if secret_key.lower() in _PLACEHOLDER_SECRET_KEYS:
            problems.append("SECRET_KEY is a known placeholder value.")
        if len(secret_key) < _MIN_SECRET_KEY_LENGTH:
            problems.append(
                f"SECRET_KEY is shorter than {_MIN_SECRET_KEY_LENGTH} characters."
            )

    admin_password = (settings.admin_password or "").strip()
    if not admin_password:
        problems.append("ADMIN_PASSWORD is empty.")
    else:
        if admin_password.lower() in _WEAK_ADMIN_PASSWORDS:
            problems.append("ADMIN_PASSWORD is a known placeholder/weak value.")
        if len(admin_password) < _MIN_ADMIN_PASSWORD_LENGTH:
            problems.append(
                f"ADMIN_PASSWORD is shorter than {_MIN_ADMIN_PASSWORD_LENGTH} characters."
            )
        if len(admin_password.encode("utf-8")) > _MAX_ADMIN_PASSWORD_BYTES:
            problems.append(
                f"ADMIN_PASSWORD is longer than {_MAX_ADMIN_PASSWORD_BYTES} bytes "
                "(bcrypt ignores bytes past the 72nd)."
            )

    return problems
