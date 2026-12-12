from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.models import User

BCRYPT_ROUNDS = 12
# bcrypt silently ignores everything past the 72nd byte of the password.
_BCRYPT_MAX_PASSWORD_BYTES = 72

# In-memory sliding-window rate limiter (per process).
_RATE_BUCKETS: dict[tuple[str, str], deque] = defaultdict(deque)


def rate_limit_hit(key: str, limit: int, window_seconds: int) -> bool:
    """Record an attempt; True if allowed, False if the caller exceeded the limit."""
    now = time.monotonic()
    bucket = _RATE_BUCKETS[("rate", key)]
    while bucket and bucket[0] <= now - window_seconds:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def client_ip(request: Request) -> str:
    """Best-effort client IP. Only trusts forwarding headers when configured."""
    if settings.trust_proxy_headers:
        cf = request.headers.get("cf-connecting-ip")
        if cf:
            return cf.strip()
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    return request.client.host if request.client else "unknown"


def hash_password(password: str) -> str:
    # bcrypt only uses the first 72 bytes; reject longer passwords so the
    # stored hash cannot be confused with a truncated variant of another one.
    if len(password.encode("utf-8")) > _BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(
            f"Password must be at most {_BCRYPT_MAX_PASSWORD_BYTES} bytes"
        )
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


_dummy_hash: str | None = None


def dummy_password_hash() -> str:
    """Constant-work hash used to equalize timing for unknown usernames."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(32))
    return _dummy_hash


def hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def set_session_cookie(response, token: str, max_age_days: int | None = None):
    max_age = int(
        timedelta(days=max_age_days or settings.session_max_age_days).total_seconds()
    )
    secure = not settings.debug
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response):
    response.delete_cookie(key=settings.session_cookie_name, httponly=True, path="/")


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def generate_password_reset_token() -> str:
    return secrets.token_urlsafe(32)


# In-memory session store. Sessions are lost on restart; use Redis/DB for multi-worker deployments.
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


def destroy_user_sessions(user_id: int) -> None:
    for token, data in list(_SESSIONS.items()):
        if data.get("user_id") == user_id:
            del _SESSIONS[token]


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
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        # Account deleted or deactivated: drop any lingering sessions.
        destroy_user_sessions(user_id)
        return None
    return user


def require_user(request: Request, db: Session) -> User:
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )
    return user


def create_password_reset_token_for_user(user: User) -> str:
    token = generate_password_reset_token()
    user.reset_token_hash = hash_reset_token(token)
    user.reset_token_expires_at = datetime.now(timezone.utc) + timedelta(
        hours=settings.password_reset_token_ttl_hours
    )
    return token


def get_user_by_reset_token(db: Session, token: str) -> User | None:
    from sqlalchemy import select

    if not token:
        return None
    stmt = select(User).where(User.reset_token_hash == hash_reset_token(token))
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
    user.reset_token_hash = None
    user.reset_token_expires_at = None


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _csrf_signature(token: str) -> str:
    digest = hmac.new(
        settings.secret_key.encode("utf-8"), token.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def new_csrf_cookie_value() -> str:
    """Signed double-submit cookie: '<token>.<signature>'. Not HttpOnly so JS can send the token."""
    token = generate_csrf_token()
    return f"{token}.{_csrf_signature(token)}"


def csrf_field_value(request: Request) -> str:
    """Value pages should echo into hidden csrf_token inputs (unsigned half)."""
    cookie = request.cookies.get("csrf_token", "")
    token, _, _ = cookie.partition(".")
    return token


def csrf_tokens_match(incoming: str | None, cookie: str | None) -> bool:
    if not incoming or not cookie:
        return False
    token, sep, signature = cookie.partition(".")
    if not sep or not token or not signature:
        # Legacy unsigned cookie: reject. A fresh one is issued on the next response.
        return False
    expected = _csrf_signature(token)
    if not hmac.compare_digest(expected, signature):
        return False
    return hmac.compare_digest(incoming, token)


def validate_csrf(request: Request, submitted_token: str | None = None) -> None:
    cookie = request.cookies.get("csrf_token", "")
    incoming = submitted_token or request.headers.get("x-csrf-token") or ""
    if not csrf_tokens_match(incoming, cookie):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or missing CSRF token"
        )
