"""Shared helpers for the admin user-management routes.

These rules implement "no privilege escalation" semantics:
  * nobody can grant permissions they do not hold themselves (unless superadmin);
  * you cannot edit/delete an account that holds permissions you lack;
  * nobody can edit their own permissions/active flag (but may change their own password? no - not via this form);
  * the seeded admin account can only be modified by itself and can never lose permissions or be deactivated.
"""
from __future__ import annotations

from app.models import ALL_PERMISSIONS, User


class PermissionDenied(Exception):
    pass


def is_super_admin(user: User) -> bool:
    return (user.permissions & ALL_PERMISSIONS) == ALL_PERMISSIONS


def can_grant(actor: User, requested_mask: int) -> bool:
    if is_super_admin(actor):
        return True
    return (requested_mask & ~actor.permissions) == 0


def can_manage(actor: User, target: User) -> bool:
    """True if actor may edit/delete target."""
    if is_super_admin(actor):
        return True
    # Cannot touch accounts that hold any permission the actor lacks.
    return (target.permissions & ~actor.permissions) == 0


def check_can_edit(actor: User, target: User, new_permissions: int, new_is_active: bool) -> None:
    if actor.id == target.id:
        if new_permissions != target.permissions:
            raise PermissionDenied("You cannot change your own permissions.")
        if new_is_active != target.is_active:
            raise PermissionDenied("You cannot deactivate your own account.")
    if not can_manage(actor, target):
        raise PermissionDenied("You cannot modify a user who holds permissions you do not have.")
    if target.is_seed_admin and actor.id != target.id:
        raise PermissionDenied("The seeded administrator account cannot be modified by other users.")
    if target.is_seed_admin:
        # Seed admin must retain full permissions and stay active.
        if (new_permissions & ALL_PERMISSIONS) != ALL_PERMISSIONS:
            raise PermissionDenied("The seeded administrator account must keep all permissions.")
        if not new_is_active:
            raise PermissionDenied("The seeded administrator account cannot be deactivated.")
    if not can_grant(actor, new_permissions):
        raise PermissionDenied("You cannot grant permissions you do not hold yourself.")


def check_can_delete(actor: User, target: User) -> None:
    if actor.id == target.id:
        raise PermissionDenied("You cannot delete your own account.")
    if target.is_seed_admin:
        raise PermissionDenied("The seeded administrator account cannot be deleted.")
    if not can_manage(actor, target):
        raise PermissionDenied("You cannot delete a user who holds permissions you do not have.")


def check_can_create(actor: User, new_permissions: int) -> None:
    if not can_grant(actor, new_permissions):
        raise PermissionDenied("You cannot grant permissions you do not hold yourself.")
