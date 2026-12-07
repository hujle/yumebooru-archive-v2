from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import EmailStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import (
    clear_reset_token,
    clear_session_cookie,
    create_password_reset_token_for_user,
    create_session,
    get_current_user,
    get_user_by_reset_token,
    hash_password,
    set_session_cookie,
    verify_password,
)
from app.config import settings
from app.dependencies import csrf_guard, get_db_session
from app.models import User
from app.services.email import send_password_reset_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

# -----------------------------------------------------------------------------
# Public-facing auth routes mounted at /login, /forgot-password, /reset-password
# so users don't have to remember the /auth prefix.
# -----------------------------------------------------------------------------
public_auth_router = APIRouter(tags=["auth"])


@public_auth_router.get("/login", response_class=HTMLResponse)
def public_login_page(request: Request):
    return _login_template(request)


@public_auth_router.post("/login")
def public_login(
    request: Request,
    _csrf: None = Depends(csrf_guard),
    db: Session = Depends(get_db_session),
    username: str = Form(...),
    password: str = Form(...),
    next_url: str = Form("/"),
):
    stmt = select(User).where(User.username == username)
    user = db.execute(stmt).scalar_one_or_none()
    if not user or not user.is_active or not verify_password(password, user.password_hash):
        return _login_template(request, "Invalid username or password")
    token = create_session(user.id)
    destination = (
        "/admin/dashboard"
        if user.has_permission_name("can_add_entries")
        else _safe_next_url(next_url)
    )
    response = RedirectResponse(url=destination, status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response, token)
    response.set_cookie("csrf_token", request.cookies.get("csrf_token", ""), httponly=False, samesite="lax")
    return response


@public_auth_router.get("/logout")
def public_logout(request: Request):
    token = request.cookies.get(settings.session_cookie_name)
    if token:
        from app.auth import destroy_session

        destroy_session(token)
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    clear_session_cookie(response)
    return response


@public_auth_router.get("/forgot-password", response_class=HTMLResponse)
def public_forgot_password_page(request: Request):
    return _forgot_password_template(request)


@public_auth_router.post("/forgot-password")
def public_forgot_password(
    request: Request,
    db: Session = Depends(get_db_session),
    email: EmailStr = Form(...),
):
    return _handle_forgot_password(request, db, email)


@public_auth_router.get("/reset-password", response_class=HTMLResponse)
def public_reset_password_page(request: Request, token: str, db: Session = Depends(get_db_session)):
    return _handle_reset_password_page(request, db, token)


@public_auth_router.post("/reset-password")
def public_reset_password(
    request: Request,
    db: Session = Depends(get_db_session),
    token: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
):
    return _handle_reset_password(request, db, token, password, password_confirm)


def _login_template(request: Request, error: str | None = None) -> str:
    from app.main import templates

    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "error": error,
            "title": "Log in",
            "csrf_token": request.cookies.get("csrf_token", ""),
        },
    )


def _forgot_password_template(
    request: Request,
    error: str | None = None,
    info: str | None = None,
) -> str:
    from app.main import templates

    return templates.TemplateResponse(
        "forgot_password.html",
        {
            "request": request,
            "title": "Forgot Password",
            "error": error,
            "info": info,
            "csrf_token": request.cookies.get("csrf_token", ""),
        },
    )


def _safe_next_url(next_url: str) -> str:
    parsed = urlsplit(next_url)
    if (
        not next_url.startswith("/")
        or next_url.startswith("//")
        or "\\" in next_url
        or parsed.scheme
        or parsed.netloc
        or any(ord(char) < 0x20 for char in next_url)
    ):
        return "/"
    return next_url


def _handle_forgot_password(request: Request, db: Session, email: EmailStr) -> str:
    stmt = select(User).where(User.email == str(email))
    user = db.execute(stmt).scalar_one_or_none()
    if user:
        token = create_password_reset_token_for_user(user)
        db.commit()
        reset_url = f"{settings.public_base_url.rstrip('/')}/reset-password?token={token}"
        email_sent, _ = send_password_reset_email(user.email, user.username, reset_url)
        if not email_sent:
            clear_reset_token(user)
            db.commit()
            logger.warning("Password reset email delivery failed")
    return _forgot_password_template(
        request,
        info="If the email exists, a reset link has been sent.",
    )


def _handle_reset_password_page(request: Request, db: Session, token: str) -> str:
    from app.main import templates

    user = get_user_by_reset_token(db, token)
    if not user:
        return templates.TemplateResponse(
            "forgot_password.html",
            {
                "request": request,
                "title": "Reset Password",
                "error": "Invalid or expired reset token",
                "info": None,
                "csrf_token": request.cookies.get("csrf_token", ""),
            },
        )
    return templates.TemplateResponse(
        "reset_password.html",
        {
            "request": request,
            "title": "Reset Password",
            "token": token,
            "error": None,
            "csrf_token": request.cookies.get("csrf_token", ""),
        },
    )


def _handle_reset_password(
    request: Request,
    db: Session,
    token: str,
    password: str,
    password_confirm: str,
) -> str:
    from app.main import templates

    user = get_user_by_reset_token(db, token)
    if not user:
        return templates.TemplateResponse(
            "forgot_password.html",
            {
                "request": request,
                "title": "Reset Password",
                "error": "Invalid or expired reset token",
                "info": None,
                "csrf_token": request.cookies.get("csrf_token", ""),
            },
        )
    if password != password_confirm:
        return templates.TemplateResponse(
            "reset_password.html",
            {
                "request": request,
                "title": "Reset Password",
                "token": token,
                "error": "Passwords do not match",
                "csrf_token": request.cookies.get("csrf_token", ""),
            },
        )
    user.password_hash = hash_password(password)
    clear_reset_token(user)
    db.commit()
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    return response


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return RedirectResponse(url="/login", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@router.post("/login")
def login_post_legacy(request: Request):
    return RedirectResponse(url="/login", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/forgot-password", response_class=HTMLResponse)
def forgot_password_page(request: Request):
    return RedirectResponse(url="/forgot-password", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@router.post("/forgot-password")
def forgot_password_post_legacy(request: Request):
    return RedirectResponse(url="/forgot-password", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/reset-password", response_class=HTMLResponse)
def reset_password_page(request: Request):
    return RedirectResponse(url="/reset-password", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@router.post("/reset-password")
def reset_password_post_legacy(request: Request):
    return RedirectResponse(url="/reset-password", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/logout")
def logout(request: Request):
    return RedirectResponse(url="/logout", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/me")
def me(request: Request, db: Session = Depends(get_db_session)):
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return {
        "authenticated": True,
        "user": {
            "id": user.id,
            "username": user.username,
            "permissions": user.permission_list(),
        },
    }
