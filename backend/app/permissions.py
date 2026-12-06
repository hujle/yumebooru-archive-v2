from __future__ import annotations

from app.models import (
    ALL_PERMISSIONS,
    PERM_ACCESS_ARCHIVE_DATA,
    PERM_ADD_ENTRIES,
    PERM_DELETE_ENTRIES,
    PERM_EDIT_ENTRIES,
    PERM_MANAGE_USERS,
    PERM_REGENERATE_TORRENT,
    PERM_REVIEW_CONTRIBUTIONS,
    PERM_UPLOAD_FILES,
    PERMISSION_NAMES,
    User,
)


class Permission:
    ADD_ENTRIES = PERM_ADD_ENTRIES
    EDIT_ENTRIES = PERM_EDIT_ENTRIES
    DELETE_ENTRIES = PERM_DELETE_ENTRIES
    REVIEW_CONTRIBUTIONS = PERM_REVIEW_CONTRIBUTIONS
    UPLOAD_FILES = PERM_UPLOAD_FILES
    REGENERATE_TORRENT = PERM_REGENERATE_TORRENT
    MANAGE_USERS = PERM_MANAGE_USERS
    ACCESS_ARCHIVE_DATA = PERM_ACCESS_ARCHIVE_DATA


def permission_from_name(name: str) -> int:
    for flag, pname in PERMISSION_NAMES.items():
        if pname == name:
            return flag
    return 0


def permissions_to_names(mask: int) -> list[str]:
    return [name for flag, name in PERMISSION_NAMES.items() if mask & flag]


def names_to_permissions(names: list[str]) -> int:
    mask = 0
    for name in names:
        mask |= permission_from_name(name)
    return mask


def require(user: User, flag: int) -> None:
    if not user.has_permission(flag):
        perm_name = PERMISSION_NAMES.get(flag, "unknown")
        raise PermissionError(f"Missing permission: {perm_name}")
