from __future__ import annotations

import smtplib
from email.message import EmailMessage
from pathlib import Path

from app.config import settings


def _render_password_reset_email(username: str, reset_url: str) -> str:
    template_path = Path(__file__).parent.parent / "templates" / "emails" / "password_reset.txt"
    if template_path.exists():
        template = template_path.read_text(encoding="utf-8")
    else:
        template = (
            "Hi {username},\n\n"
            "A password reset was requested for your Yume Nikki Fangames Archive account.\n\n"
            "Reset link (valid 24 hours): {reset_url}\n\n"
            "If you did not request this, please ignore this email.\n"
        )
    return template.format(username=username, reset_url=reset_url)


def send_email(to: str, subject: str, body: str) -> tuple[bool, str]:
    if not (settings.smtp_host and settings.smtp_user):
        if settings.smtp_console_fallback:
            return False, f"[SMTP not configured - console fallback]\nTo: {to}\nSubject: {subject}\n\n{body}"
        return False, "SMTP not configured and console fallback disabled"

    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = settings.smtp_from
        msg["To"] = to
        msg.set_content(body)

        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
            if settings.smtp_tls:
                server.starttls()
            server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(msg)
        return True, ""
    except Exception as exc:
        if settings.smtp_console_fallback:
            return False, (
                f"[SMTP failed - console fallback] Error: {exc}\n"
                f"To: {to}\nSubject: {subject}\n\n{body}"
            )
        return False, str(exc)


def send_password_reset_email(email: str, username: str, reset_url: str) -> tuple[bool, str]:
    subject = "Password reset - Yume Nikki Fangames Archive"
    body = _render_password_reset_email(username, reset_url)
    return send_email(email, subject, body)
