from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import EmailStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import (
    client_ip,
    clear_reset_token,
    clear_session_cookie,
    create_password_reset_token_for_user,
    create_session,
    destroy_session,
    destroy_user_sessions,
    dummy_password_hash,
    get_current_user,
    get_user_by_reset_token,
    hash_password,
    rate_limit_hit,
    set_session_cookie,
    verify_password,
)
from app.config import settings
from app.dependencies import csrf_guard, get_db_session
from app.models import User
from app.services.email import send_password_reset_email

logger = logging.getLogger(__name__)

# Mounted at plain paths (/login, /forgot-password, ...) so users don't need the /auth prefix.
public_auth_router = APIRouter(tags=["auth"])


@public_auth_router.get("/login", response_class=HTMLResponse)
def public_login_page(request: Request):
    return _login_template(request)


@public_auth_router.get("/auth/login")
def legacy_auth_login_redirect():
    """Preserve old /auth/login links (e.g. bookmarks)."""
    return RedirectResponse(url="/login", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@public_auth_router.post("/login")
def public_login(
    request: Request,
    _csrf: None = Depends(csrf_guard),
    db: Session = Depends(get_db_session),
    username: str = Form(..., max_length=120),
    password: str = Form(..., max_length=512),
    next_url: str = Form("/", max_length=2048),
):
    ip = client_ip(request)
    if not rate_limit_hit(
        f"login:{ip}", settings.login_rate_limit, settings.login_rate_window_seconds
    ):
        return _login_template(request, "Too many login attempts. Please try again later.")

    stmt = select(User).where(User.username == username)
    user = db.execute(stmt).scalar_one_or_none()
    candidate_hash = user.password_hash if user else dummy_password_hash()
    password_ok = verify_password(password, candidate_hash)
    if not user or not user.is_active or not password_ok:
        return _login_template(request, "Invalid username or password")
    token = create_session(user.id)
    destination = (
        "/admin/dashboard"
        if user.has_permission_name("can_add_entries")
        else _safe_next_url(next_url)
    )
    response = RedirectResponse(url=destination, status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response, token)
    return response


@public_auth_router.post("/logout")
def public_logout(request: Request):
    token = request.cookies.get(settings.session_cookie_name)
    if token:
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
    ip = client_ip(request)
    if not rate_limit_hit(
        f"forgot:{ip}",
        settings.forgot_password_rate_limit,
        settings.forgot_password_rate_window_seconds,
    ):
        # Deliberately indistinguishable from a success response.
        return _forgot_password_template(
            request, info="If the email exists, a reset link has been sent."
        )
    return _handle_forgot_password(request, db, email)


@public_auth_router.get("/reset-password", response_class=HTMLResponse)
def public_reset_password_page(request: Request, token: str, db: Session = Depends(get_db_session)):
    return _handle_reset_password_page(request, db, token)


@public_auth_router.post("/reset-password")
def public_reset_password(
    request: Request,
    db: Session = Depends(get_db_session),
    token: str = Form(..., max_length=255),
    password: str = Form(..., max_length=512),
    password_confirm: str = Form(..., max_length=512),
):
    return _handle_reset_password(request, db, token, password, password_confirm)


def _login_template(request: Request, error: str | None = None) -> str:
    from app.main import templates

    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "error": error,
            "title": "Log in",
        },
    )


def _forgot_password_template(
    request: Request,
    error: str | None = None,
    info: str | None = None,
) -> str:
    from app.main import templates

    return templates.TemplateResponse(
        request,
        "forgot_password.html",
        {
            "title": "Forgot Password",
            "error": error,
            "info": info,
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
            request,
            "forgot_password.html",
            {
                "title": "Reset Password",
                "error": "Invalid or expired reset token",
                "info": None,
            },
        )
    return templates.TemplateResponse(
        request,
        "reset_password.html",
        {
            "title": "Reset Password",
            "token": token,
            "error": None,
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
            request,
            "forgot_password.html",
            {
                "title": "Reset Password",
                "error": "Invalid or expired reset token",
                "info": None,
            },
        )
    if len(password) < 8:
        return templates.TemplateResponse(
            request,
            "reset_password.html",
            {
                "title": "Reset Password",
                "token": token,
                "error": "Password must be at least 8 characters",
            },
        )
    if len(password.encode("utf-8")) > 72:
        return templates.TemplateResponse(
            request,
            "reset_password.html",
            {
                "title": "Reset Password",
                "token": token,
                "error": "Password must be at most 72 bytes",
            },
        )
    if password != password_confirm:
        return templates.TemplateResponse(
            request,
            "reset_password.html",
            {
                "title": "Reset Password",
                "token": token,
                "error": "Passwords do not match",
            },
        )
    user.password_hash = hash_password(password)
    clear_reset_token(user)
    db.commit()
    destroy_user_sessions(user.id)
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    return response

