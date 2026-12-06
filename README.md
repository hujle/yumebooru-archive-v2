# Yume Nikki Fangames Archive

A complete, self-hosted web archive for preserving Yume Nikki fangames, translations, and historical builds.

## Tech Stack

- **Backend:** FastAPI + SQLAlchemy + SQLite (swappable to PostgreSQL)
- **Frontend:** Jinja2 + HTMX + Alpine.js, minimal vanilla CSS
- **File/Torrent handling:** `pathlib` for archive scanning, `torf` for `.torrent` + magnet generation
- **Auth:** bcrypt password hashing, session cookies, CSRF tokens
- **Email:** SMTP with console fallback for password reset

## Features

- RBAC with granular per-user permissions + auto-seeded super-admin
- Public landing page with live archive size metrics and master torrent/magnet
- Interactive archive spreadsheet with search, filter, CSV export
- Missing/wanted entries highlighted and filterable
- Automatic changelog + RSS feed
- Safe directory browser with HTTP range-supported downloads and checksums
- Public contribution submission pipeline with anonymous credit handling
- Admin review queue for approving/rejecting submissions
- Chunked uploads for large archive files through CDN request-size limits

## Quick Start

```bash
# 1. Clone / enter the project
cd yumebooru-archive-v2

# 2. Copy environment example and edit values
cp .env.example .env
# Set ADMIN_PASSWORD, ARCHIVE_ROOT_DIR, SMTP_* if using email, etc.

# 3. Run with Docker Compose
docker compose up --build

# 4. Visit http://localhost:8000 and log in with ADMIN_USERNAME / ADMIN_PASSWORD
```

## Local Python Development

```bash
cd backend
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Run tests:

```bash
cd backend
pytest app/tests
```

## Configuration

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./data/db.sqlite` | DB connection |
| `ARCHIVE_ROOT_DIR` | `./data/archive` | Root of archived files |
| `ONLINE_PLAY_ROOT_DIR` | `./data/play` | Prepared EasyRPG Web Player root (requires `extra/easyrpg.soundfont`, `extra/gencache`, and `unar`) |
| `TORRENTS_DIR` | `./data/torrents` | Output for `.torrent` files |
| `UPLOADS_TMP_DIR` | `./data/uploads_tmp` | Temporary upload staging |
| `MAX_UPLOAD_SIZE_BYTES` | `2147483648` | 2 GiB upload cap |
| `TORRENT_ANNOUNCE_URL` | `''` | Tracker announce URL |
| `TORRENT_WEB_SEEDS` | `''` | Comma-separated web seeds |
| `ADMIN_USERNAME` | `admin` | Initial super-admin |
| `ADMIN_PASSWORD` | generated | Must set in production |
| `SMTP_*` | optional | For password reset emails |

## Permissions

Users can be assigned individual flags:

- `can_add_entries`
- `can_edit_entries`
- `can_delete_entries`
- `can_review_contributions`
- `can_upload_files`
- `can_regenerate_torrent`
- `can_manage_users`
- `can_access_archive_data`

The seeded admin account has all permissions.

## Security Notes

- All archive paths are validated with `realpath` prefix checks to prevent directory traversal.
- The admin data browser is restricted to the `data/` directory, rejects symbolic links and path traversal, and does not overwrite existing files.
- State-changing forms require a CSRF token (cookie-based).
- Passwords are hashed with bcrypt.
- Session cookies are `HttpOnly` and `SameSite=Lax` (secure in non-debug mode).
- Dynamic responses use `Cache-Control: no-store` and `Cloudflare-CDN-Cache-Control: no-store` so CDNs and browsers fetch fresh content; static assets remain cacheable.
- Files larger than 8 MiB are uploaded in 8 MiB chunks; incomplete sessions expire after 24 hours and are cleaned up when another upload starts. `MAX_UPLOAD_SIZE_BYTES` limits the assembled file size.

## License

MIT — provided as-is for community game preservation.
