from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import ChangelogAction, ChangelogEntry, Fangame, FangameVersion, User


def log_change(
    db: Session,
    action: ChangelogAction,
    fangame: Fangame,
    version: FangameVersion | None,
    summary: str,
    staff: User | None = None,
) -> ChangelogEntry:
    entry = ChangelogEntry(
        action=action,
        fangame_id=fangame.id,
        version_id=version.id if version else None,
        title=fangame.title,
        version_str=version.version if version else None,
        summary=summary,
        staff_id=staff.id if staff else None,
        staff_username=staff.username if staff else None,
    )
    db.add(entry)
    db.commit()
    return entry


def _humanize_action(action: ChangelogAction) -> str:
    return action.value.title()


def build_summary(action: ChangelogAction, fangame: Fangame, version: FangameVersion | None, changes: dict | None = None) -> str:
    if version:
        base = f"{_humanize_action(action)} version {version.version} ({version.language}) of {fangame.title}"
    else:
        base = f"{_humanize_action(action)} game {fangame.title}"
    if changes:
        details = ", ".join(f"{k}: {v}" for k, v in changes.items())
        return f"{base}. Changes: {details}"
    return base
