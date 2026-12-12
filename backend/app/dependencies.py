from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_user, csrf_tokens_match
from app.models import User, get_db


def get_db_session():
    db = next(get_db())
    try:
        yield db
    finally:
        db.close()


def get_current_user_dep(request: Request, db: Session = Depends(get_db_session)) -> User:
    return require_user(request, db)


class PermissionChecker:
    def __init__(self, flag: int):
        self.flag = flag

    def __call__(self, user: User = Depends(get_current_user_dep)) -> User:
        if not user.has_permission(self.flag):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions"
            )
        return user


def get_optional_user(request: Request, db: Session = Depends(get_db_session)) -> User | None:
    return get_current_user(request, db)


async def csrf_guard(request: Request) -> None:
    """Double-submit CSRF check for unsafe HTTP methods.

    Accepts the token from the X-CSRF-Token header, or from the ``csrf_token``
    form field for form-encoded and multipart submissions. Form parsing is
    cached by Starlette, so the route handler sees the same parsed form.
    """
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return
    token = request.headers.get("x-csrf-token", "")
    if not token:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")
        ):
            try:
                form = await request.form()
                token = str(form.get("csrf_token") or "")
            except Exception:
                token = ""
    if not csrf_tokens_match(token, request.cookies.get("csrf_token")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token",
        )
