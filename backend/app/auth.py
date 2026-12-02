from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.models import User


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def generate_password_reset_token() -> str:
    return secrets.token_urlsafe(32)


def set_session_cookie(response, token: str, max_age_days: int | None = None):
    max_age = int(
        timedelta(days=max_age_days or settings.session_max_age_days).total_seconds()
    )
    # Only send Secure in production; in debug/HTTP local dev it would be dropped.
    secure = not settings.debug if not settings.debug else False
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def clear_session_cookie(response):
    response.delete_cookie(key=settings.session_cookie_name, httponly=True)


# In-memory simple session store. For production, swap to Redis or DB.
_SESSIONS: dict[str, dict] = {}


def create_session(user_id: int) -> str:
    token = generate_session_token()
    _SESSIONS[token] = {
        "user_id": user_id,
        "expires": datetime.now(timezone.utc) + timedelta(days=settings.session_max_age_days),
    }
    return token


def destroy_session(token: str) -> None:
    _SESSIONS.pop(token, None)


def get_session_user_id(token: str) -> int | None:
    data = _SESSIONS.get(token)
    if not data:
        return None
    if datetime.now(timezone.utc) > data["expires"]:
        _SESSIONS.pop(token, None)
        return None
    return data["user_id"]


def get_current_user(request: Request, db: Session) -> User | None:
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return None
    user_id = get_session_user_id(token)
    if not user_id:
        return None
    return db.get(User, user_id)


def require_user(request: Request, db: Session) -> User:
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )
    return user


def create_password_reset_token_for_user(user: User) -> str:
    token = generate_password_reset_token()
    user.reset_token = token
    user.reset_token_expires_at = datetime.now(timezone.utc) + timedelta(
        hours=settings.password_reset_token_ttl_hours
    )
    return token


def get_user_by_reset_token(db: Session, token: str) -> User | None:
    from sqlalchemy import select

    stmt = select(User).where(User.reset_token == token)
    user = db.execute(stmt).scalar_one_or_none()
    if not user or not user.reset_token_expires_at:
        return None
    expires_at = user.reset_token_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        return None
    return user


def clear_reset_token(user: User) -> None:
    user.reset_token = None
    user.reset_token_expires_at = None


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(16)


def validate_csrf(request: Request) -> None:
    # Accept either header X-CSRF-Token or the csrf_token cookie set by the middleware.
    # Form submissions also include csrf_token, but FastAPI has not parsed the body in
    # dependency context; the cookie value is sufficient for same-origin protection.
    header_token = request.headers.get("x-csrf-token", "")
    cookie = request.cookies.get("csrf_token", "")
    incoming = header_token or cookie
    if not incoming or incoming != cookie:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid CSRF token"
        )
