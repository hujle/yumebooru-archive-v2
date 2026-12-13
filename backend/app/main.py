from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import unquote_plus
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.auth import (
    csrf_field_value,
    csrf_tokens_match,
    get_current_user,
    hash_password,
    new_csrf_cookie_value,
)
from app.config import collect_insecure_settings, settings
from app.models import (
    Base,
    SessionLocal,
    User,
    engine,
    get_db,
)
from app.routers import admin, auth, public, uploads
from app.services.online_play_service import sync_existing_online_builds
from app.services.torrent import (
    master_torrent_path,
    regenerate_master_torrent,
)
from app.dependencies import csrf_guard, get_db_session

def _csrf_cookie_is_valid(cookie: str) -> bool:
    token = cookie.split(".", 1)[0] if cookie else ""
    return csrf_tokens_match(token, cookie)

BASE_DIR = Path(__file__).parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Patch TemplateResponse to accept the legacy (name, context) signature and to
# inject the unsigned CSRF token used by form templates.
_orig_template_response = templates.TemplateResponse


def _template_response_wrapper(*args, **kwargs):
    """Support both TemplateResponse(name, context, ...) and TemplateResponse(request, name, context, ...).

    Always injects the unsigned CSRF token and the minimal public config into the context.
    """
    args = list(args)
    context = None
    if args and isinstance(args[0], str):
        # Legacy form: (name, context, ...)
        name = args[0]
        if len(args) >= 2 and isinstance(args[1], dict):
            context = dict(args[1])
            args[1] = context
            request = context.get("request")
        else:
            request = kwargs.get("request")
    else:
        # New form: (request, name[, context], ...)
        request = args[0] if args else kwargs.get("request")
        if len(args) >= 3 and isinstance(args[2], dict):
            context = dict(args[2])
            args[2] = context
        elif isinstance(kwargs.get("context"), dict):
            context = dict(kwargs["context"])
            kwargs["context"] = context
    if context is not None:
        context.setdefault(
            "config", {"max_upload_size_bytes": settings.max_upload_size_bytes}
        )
        if request is not None:
            context["csrf_token"] = csrf_field_value(request)
    return _orig_template_response(*args, **kwargs)


templates.TemplateResponse = _template_response_wrapper


_ENGINE_COLUMN_CHECKS = ("fangames", "fangame_versions", "submissions")


def _ensure_schema_upgrades() -> None:
    inspector = inspect(engine)
    table_names = set(inspector.get_table_names())
    for table_name in _ENGINE_COLUMN_CHECKS:
        if table_name not in table_names:
            continue
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "engine" in columns:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE {table_name} ADD COLUMN engine VARCHAR(120)")
            )
            if table_name == "fangame_versions":
                connection.execute(
                    text(
                        "UPDATE fangame_versions "
                        "SET engine = (SELECT fangames.engine FROM fangames "
                        "WHERE fangames.id = fangame_versions.fangame_id) "
                        "WHERE engine IS NULL"
                    )
                )
    if "fangame_versions" in table_names:
        version_columns = {
            column["name"] for column in inspect(engine).get_columns("fangame_versions")
        }
        if "use_for_online_play" not in version_columns:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "ALTER TABLE fangame_versions "
                        "ADD COLUMN use_for_online_play BOOLEAN NOT NULL DEFAULT FALSE"
                    )
                )
        if "display_order" not in version_columns:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "ALTER TABLE fangame_versions "
                        "ADD COLUMN display_order INTEGER NOT NULL DEFAULT 0"
                    )
                )
                connection.execute(
                    text("UPDATE fangame_versions SET display_order = id")
                )
    if "users" in table_names:
        user_columns = {
            column["name"] for column in inspect(engine).get_columns("users")
        }
        if "reset_token_hash" not in user_columns:
            with engine.begin() as connection:
                connection.execute(
                    text("ALTER TABLE users ADD COLUMN reset_token_hash VARCHAR(64)")
                )
                # Pre-existing plaintext tokens are invalidated by this upgrade.
                connection.execute(
                    text("UPDATE users SET reset_token_expires_at = NULL")
                )
        if "is_seed_admin" not in user_columns:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "ALTER TABLE users ADD COLUMN is_seed_admin "
                        "BOOLEAN NOT NULL DEFAULT FALSE"
                    )
                )


def seed_admin():
    session = SessionLocal()
    try:
        seeded = (
            session.execute(select(User).where(User.is_seed_admin.is_(True)))
            .scalars()
            .first()
        )
        if seeded:
            # Seed admin is created once; afterwards its credentials live only in the DB.
            return
        existing = session.execute(
            select(User).where(User.username == settings.admin_username)
        ).scalar_one_or_none()
        if existing:
            # Adopt the pre-existing admin account as the seed admin without touching it.
            existing.is_seed_admin = True
            session.commit()
            print(f"[SEED] Adopted existing user as seed admin: {settings.admin_username}")
            return
        admin = User(
            username=settings.admin_username,
            email=settings.admin_email,
            password_hash=hash_password(settings.admin_password),
            is_active=True,
            permissions=0xFFFFFFFF,
            is_seed_admin=True,
        )
        session.add(admin)
        session.commit()
        print(f"[SEED] Created admin user: {settings.admin_username}")
    finally:
        session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _enforce_secret_hygiene()
    Base.metadata.create_all(bind=engine)
    _ensure_schema_upgrades()
    seed_admin()
    with SessionLocal() as db:
        try:
            sync_existing_online_builds(db)
        except (OSError, ValueError) as exc:
            print(f"[ONLINE PLAY] Startup sync failed: {exc}")
    _schedule_master_torrent_generation()
    yield


def _schedule_master_torrent_generation() -> None:
    """Ensure a master torrent exists without blocking startup.

    Hashing a large archive takes a very long time (hours at hundreds of GB),
    so it is never done inline in the lifespan. If the .torrent file is
    missing it is generated by a background thread; existing torrents are
    only refreshed when explicitly enabled via REGENERATE_TORRENT_ON_STARTUP
    or through the admin UI.
    """
    torrent_path = master_torrent_path()
    if torrent_path.exists() and not settings.regenerate_torrent_on_startup:
        # Server can start immediately; admins refresh via the admin UI.
        return

    def _worker() -> None:
        label = "startup" if not torrent_path.exists() else "startup (forced)"
        print(f"[TORRENT] Generating master torrent in background ({label}); this may take a while.")
        try:
            _, magnet = regenerate_master_torrent()
            print(f"[TORRENT] Master torrent ready. Magnet: {magnet}")
        except Exception as exc:
            print(f"[TORRENT] Background generation failed: {exc}")

    thread = threading.Thread(
        target=_worker, name="master-torrent-gen", daemon=True
    )
    thread.start()


def _enforce_secret_hygiene() -> None:
    """Fail fast when SECRET_KEY / ADMIN_PASSWORD hold placeholder or weak values.

    With DEBUG=true this only warns (so local test runs are unaffected); in a
    normal deployment it raises and the server refuses to start.
    """
    problems = collect_insecure_settings()
    if not problems:
        return
    message = "Insecure settings detected:\n" + "\n".join(f"  - {p}" for p in problems)
    if settings.debug:
        print(
            f"[SECURITY] {message}\n"
            "[SECURITY] DEBUG=true: continuing anyway. Fix these values before deploying."
        )
        return
    raise RuntimeError(
        f"{message}\n"
        "Refusing to start. Set strong, unique values for SECRET_KEY and "
        "ADMIN_PASSWORD in your .env (or environment) and restart. "
        "DEBUG=true only downgrades this to a warning for local development."
    )


app = FastAPI(
    title=settings.app_name,
    debug=settings.debug,
    lifespan=lifespan,
)

_cors_origins = [
    origin.strip()
    for origin in settings.cors_allowed_origins.split(",")
    if origin.strip()
]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=[
            "content-type",
            "x-csrf-token",
            "x-upload-token",
            "hx-request",
            "hx-target",
            "hx-current-url",
        ],
    )


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class OnlinePlayStaticFiles(StaticFiles):
    """Static file server for user-supplied EasyRPG game data.

    Files under /games/ come from untrusted uploads, so only an allow-list of
    asset types is served inline; everything else is forced to download as an
    opaque attachment with nosniff to prevent stored XSS on this origin.
    """

    _INLINE_TYPES = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".webp": "image/webp",
        ".ico": "image/x-icon",
        ".mid": "audio/midi",
        ".midi": "audio/midi",
        ".ogg": "audio/ogg",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".flac": "audio/flac",
        ".opus": "audio/opus",
        ".json": "application/json",
        ".ldb": "application/octet-stream",
        ".lmt": "application/octet-stream",
        ".lmu": "application/octet-stream",
        ".rxdata": "application/octet-stream",
        ".rvdata": "application/octet-stream",
        ".rvdata2": "application/octet-stream",
        ".txt": "text/plain; charset=utf-8",
        ".ini": "text/plain; charset=utf-8",
        ".css": "text/css",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
        ".ttf": "font/ttf",
        ".otf": "font/otf",
    }

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        parts = Path(path).parts
        under_games = len(parts) > 1 and parts[0] == "games"
        suffix = Path(path).suffix.lower()
        if under_games:
            media = self._INLINE_TYPES.get(suffix)
            if media is None:
                response.headers["content-type"] = "application/octet-stream"
                response.headers["content-disposition"] = "attachment"
            else:
                response.headers["content-type"] = media
            response.headers["x-content-type-options"] = "nosniff"
            response.headers["content-security-policy"] = "default-src 'none'; sandbox"
        else:
            # First-party EasyRPG player shell (index.html/js/wasm).
            response.headers.setdefault("x-content-type-options", "nosniff")
        return response


def _is_static_path(path: str) -> bool:
    if path == "/static" or path.startswith("/static/"):
        return True
    if path == "/easyrpg" or path.startswith("/easyrpg/"):
        return True
    return False


@app.middleware("http")
async def site_middleware(request: Request, call_next):
    """Resolve the current user, apply security headers and refresh the CSRF cookie."""
    if _is_static_path(request.url.path):
        request.state.user = None
    else:
        db = next(get_db_session())
        try:
            request.state.user = get_current_user(request, db)
        finally:
            db.close()

    response = await call_next(request)
    if not _is_static_path(request.url.path):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Cloudflare-CDN-Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if "Content-Security-Policy" not in response.headers:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                # static.cloudflareinsights.com: the Cloudflare Web Analytics/RUM
                # beacon injected by the edge; without it the console shows a CSP
                # violation and the beacon fails to load.
                "script-src 'self' https://static.cloudflareinsights.com; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "media-src 'self'; "
                "font-src 'self'; "
                "connect-src 'self' https://cloudflareinsights.com https://static.cloudflareinsights.com; "
                "frame-ancestors 'none'; "
                "base-uri 'self'; "
                "form-action 'self'"
            )
        cookie = request.cookies.get("csrf_token")
        if not cookie or not _csrf_cookie_is_valid(cookie):
            response.set_cookie(
                "csrf_token",
                new_csrf_cookie_value(),
                max_age=86400 * 30,
                httponly=False,
                samesite="lax",
                secure=not settings.debug,
                path="/",
            )
    return response



@app.exception_handler(403)
def forbidden_handler(request, exc):
    return HTMLResponse("Forbidden", status_code=403)


@app.exception_handler(401)
def unauthorized_handler(request, exc):
    accept = request.headers.get("accept", "")
    if "application/json" in accept or request.url.path.startswith("/api/") or request.url.path == "/auth/me":
        return JSONResponse({"detail": "Not authenticated"}, status_code=status.HTTP_401_UNAUTHORIZED)
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)


def _jinja_format_bytes(n):
    if n is None:
        return "—"
    for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PiB"


templates.env.globals["now"] = lambda: datetime.now(timezone.utc)
templates.env.filters["format_bytes"] = _jinja_format_bytes
# Decodes query-string values (used by the pagination jump-to-page form, which
# re-emits active filter params as plain hidden inputs).
templates.env.filters["urldecode"] = unquote_plus


app.mount(
    "/easyrpg",
    OnlinePlayStaticFiles(directory=str(settings.online_play_root_dir), check_dir=False),
    name="easyrpg",
)

_csrf_dependencies = [Depends(csrf_guard)]
app.include_router(auth.public_auth_router, dependencies=_csrf_dependencies)
app.include_router(admin.router, dependencies=_csrf_dependencies)
app.include_router(public.router, dependencies=_csrf_dependencies)
app.include_router(uploads.router, dependencies=_csrf_dependencies)
