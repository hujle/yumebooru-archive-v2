from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.auth import generate_csrf_token, get_current_user, hash_password
from app.config import settings
from app.models import (
    Base,
    SessionLocal,
    User,
    engine,
    get_db,
)
from app.routers import admin, auth, public, uploads
from app.services.online_play_service import sync_existing_online_builds
from app.services.torrent import regenerate_master_torrent
from app.dependencies import get_db_session


BASE_DIR = Path(__file__).parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# Patch TemplateResponse to accept the old (name, context) signature without deprecation warnings.
_orig_template_response = templates.TemplateResponse


def _template_response_wrapper(
    name,
    context,
    status_code: int = 200,
    headers=None,
    media_type=None,
    background=None,
):
    if isinstance(context, dict):
        context.setdefault("config", settings)
    return _orig_template_response(
        name,
        context,
        status_code=status_code,
        headers=headers,
        media_type=media_type,
        background=background,
    )


templates.TemplateResponse = _template_response_wrapper


def _ensure_game_engine_columns() -> None:
    inspector = inspect(engine)
    for table_name in ("fangames", "fangame_versions", "submissions"):
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "engine" not in columns:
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


def seed_admin():
    from sqlalchemy.orm import Session as _Session

    session = _Session(engine)
    try:
        existing = session.execute(select(User).where(User.username == settings.admin_username)).scalar_one_or_none()
        if not existing:
            admin = User(
                username=settings.admin_username,
                email=settings.admin_email,
                password_hash=hash_password(settings.admin_password),
                is_active=True,
                permissions=0xFFFFFFFF,  # all permissions
            )
            session.add(admin)
            session.commit()
            print(f"[SEED] Created admin user: {settings.admin_username}")
        else:
            # Keep admin credentials in sync with .env on every startup.
            existing.email = settings.admin_email
            existing.password_hash = hash_password(settings.admin_password)
            existing.is_active = True
            existing.permissions = 0xFFFFFFFF
            session.commit()
            print(f"[SEED] Updated admin user: {settings.admin_username}")
    finally:
        session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    _ensure_game_engine_columns()
    seed_admin()
    with SessionLocal() as db:
        try:
            sync_existing_online_builds(db)
        except (OSError, ValueError) as exc:
            print(f"[ONLINE PLAY] Startup sync failed: {exc}")
    # Initial torrent generation if archive exists
    try:
        regenerate_master_torrent()
    except Exception as exc:
        print(f"[TORRENT] Initial generation skipped: {exc}")
    yield


app = FastAPI(
    title=settings.app_name,
    debug=settings.debug,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount(
    "/easyrpg",
    StaticFiles(directory=str(settings.online_play_root_dir), check_dir=False),
    name="easyrpg",
)


@app.middleware("http")
async def csrf_cookie_middleware(request: Request, call_next):
    # Resolve current user for template context
    db = next(get_db_session())
    try:
        request.state.user = get_current_user(request, db)
    finally:
        db.close()

    response = await call_next(request)
    if request.url.path != "/static" and not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Cloudflare-CDN-Cache-Control"] = "no-store"
    if not request.cookies.get("csrf_token"):
        response.set_cookie(
            "csrf_token",
            generate_csrf_token(),
            max_age=86400 * 30,
            httponly=False,
            samesite="lax",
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


from datetime import datetime, timezone


def _jinja_format_bytes(n):
    if n is None:
        return "—"
    for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PiB"


templates.env.globals["config"] = settings
templates.env.globals["now"] = lambda: datetime.now(timezone.utc)
templates.env.filters["format_bytes"] = _jinja_format_bytes


app.include_router(auth.public_auth_router)
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(public.router)
app.include_router(uploads.router)
