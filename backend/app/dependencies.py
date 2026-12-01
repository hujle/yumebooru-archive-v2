from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_user
from app.models import User, get_db
from app.permissions import require as require_permission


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
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return user


def get_optional_user(request: Request, db: Session = Depends(get_db_session)) -> User | None:
    return get_current_user(request, db)


def csrf_guard(request: Request) -> None:
    from app.auth import validate_csrf

    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    validate_csrf(request)
