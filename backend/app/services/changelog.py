from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from sqlalchemy.orm import Session

from app.models import ChangelogAction, ChangelogEntry, Fangame, FangameVersion, User

_CHANGE_LABELS = {
    "title": "title",
    "engine": "engine",
    "alt_titles": "alternate titles",
    "author": "author",
    "description": "description",
    "release_year": "release year",
    "status": "archive status",
    "version": "version",
    "language": "language",
    "is_translation": "translation details",
    "download_url": "download link",
    "file": "archive",
}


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


def _format_change_labels(labels: list[str]) -> str:
    labels = list(dict.fromkeys(labels))
    if not labels:
        return ""
    if labels == ["archive"]:
        return "Archive updated."
    if len(labels) == 1:
        joined = labels[0]
    elif len(labels) == 2:
        joined = f"{labels[0]} and {labels[1]}"
    else:
        joined = f"{', '.join(labels[:-1])}, and {labels[-1]}"
    return f"{joined.capitalize()} updated."


def _change_labels_from_text(text: str) -> list[str]:
    labels = []
    for key, label in _CHANGE_LABELS.items():
        if any(
            marker in text
            for marker in (f"{key}:", f"'{key}':", f'"{key}":')
        ):
            labels.append(label)
    return labels


def _archive_summary(text: str) -> str:
    text = text.strip()
    if not text:
        return ""

    lowered = text.casefold()
    if lowered.startswith(("added game ", "added version ", "removed game ", "removed version ")):
        return ""

    if "changes:" in lowered:
        return _format_change_labels(_change_labels_from_text(text.split(":", 1)[1]))
    if lowered.startswith("approved metadata submission") and ":" in text:
        return _format_change_labels(_change_labels_from_text(text.split(":", 1)[1]))
    if text.endswith(" updated.") and len(text) <= 160:
        return text
    return ""


def _online_summary(text: str) -> tuple[str, str] | None:
    lowered = text.casefold()
    if "from play online" in lowered or lowered.startswith("removed from online play"):
        return "Play Online", "Removed from online play."
    if "updated play online build" in lowered or lowered.startswith(
        "online-play version updated"
    ):
        return "Play Online", "Online-play version updated."
    if (
        "made available to play online" in lowered
        or lowered.startswith("made available for online play")
        or "to play online" in lowered and lowered.startswith("added ")
        or lowered.startswith("discovered prepared game")
    ):
        return "Play Online", "Made available for online play."
    return None


def prepare_changelog_entries(
    entries: Iterable[ChangelogEntry],
) -> list[ChangelogEntry]:
    prepared = list(entries)
    combined_markers = (
        ("also made available for online play.", "Also made available for online play."),
        ("also updated online-play build.", "Also updated the online-play build."),
        ("also removed from online play.", "Also removed from online play."),
        ("now available to play online.", "Also made available for online play."),
    )
    for entry in prepared:
        raw_summary = (entry.summary or "").strip()
        lowered = raw_summary.casefold()
        combined = None
        for marker, display_text in combined_markers:
            marker_index = lowered.rfind(marker)
            if marker_index >= 0:
                prefix = raw_summary[:marker_index].strip()
                archive_summary = _archive_summary(prefix)
                combined = (
                    " ".join(part for part in (archive_summary, display_text) if part),
                    entry.action.value.title(),
                    entry.action.value.lower(),
                )
                break

        if combined:
            summary, action, action_class = combined
        else:
            online = _online_summary(raw_summary)
            if online:
                action, summary = online
                action_class = "play-online"
            else:
                action = entry.action.value.title()
                action_class = entry.action.value.lower()
                summary = _archive_summary(raw_summary)

        entry.display_action = action
        entry.display_action_class = action_class
        entry.display_summary = summary
    return prepared


def group_changelog_entries(
    entries: Iterable[ChangelogEntry],
) -> list[dict[str, object]]:
    grouped: dict[date, list[ChangelogEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.created_at.date(), []).append(entry)
    return [
        {"date": change_date, "entries": day_entries}
        for change_date, day_entries in grouped.items()
    ]


def build_summary(
    action: ChangelogAction,
    fangame: Fangame,
    version: FangameVersion | None,
    changes: dict | None = None,
) -> str:
    if not changes or action == ChangelogAction.ADDED:
        return ""
    labels = [_CHANGE_LABELS[key] for key in changes if key in _CHANGE_LABELS]
    return _format_change_labels(labels)
