"""Capability-based authorization policies (RBAC + ABAC + COI).

Note: Authorization predicate helpers live in `app.policies.authorization` so
importing `app.policies.permissions` from `app.auth.context` stays cycle-free.
"""

from app.policies.permissions import ROLE_PERMISSIONS, Permission, permissions_for_role

__all__ = [
    "Permission",
    "ROLE_PERMISSIONS",
    "permissions_for_role",
]
