"""
Role-based permission system for the order management API.

Every role maps to a list of permission strings.  Wildcard ``orders:*``
grants all order permissions (admin only).
"""
from __future__ import annotations

from typing import List

from orders.models import InsufficientPermissionException


# ---------------------------------------------------------------------------
# Role → Permission mapping
# ---------------------------------------------------------------------------

ROLE_PERMISSIONS: dict[str, List[str]] = {
    "customer": [
        "orders:read_own",
        "orders:cancel_own",
    ],
    "support_agent": [
        "orders:read",
        "orders:update_status",
        "orders:add_note",
    ],
    "warehouse_staff": [
        "orders:read",
        "orders:update_fulfillment",
        "orders:mark_shipped",
    ],
    "manager": [
        "orders:read",
        "orders:write",
        "orders:cancel",
        "orders:refund",
        "orders:bulk_cancel",
    ],
    "admin": [
        "orders:*",
    ],
}


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def get_role_permissions(role: str) -> List[str]:
    """Return the list of permissions granted to *role*.

    Returns an empty list for unknown roles rather than raising, so callers
    can decide what to do with an unrecognised role.
    """
    return list(ROLE_PERMISSIONS.get(role, []))


def check_permission(user_id: str, user_role: str, required_permission: str) -> bool:
    """Return *True* if *user_role* grants *required_permission*.

    Supports wildcard ``orders:*`` for the admin role.  The check is
    case-sensitive and expects permission strings like ``"orders:read"``.

    Args:
        user_id:             Identifier of the requesting user (used only for
                             logging context; not evaluated here).
        user_role:           Role assigned to the user.
        required_permission: The permission string that must be present.

    Returns:
        ``True`` when the role has the permission, ``False`` otherwise.
    """
    perms = get_role_permissions(user_role)

    # Wildcard check — admin role carries "orders:*"
    namespace = required_permission.split(":")[0] if ":" in required_permission else ""
    if f"{namespace}:*" in perms:
        return True

    return required_permission in perms


def require_permission(user_id: str, role: str, permission: str) -> None:
    """Assert that *user_id* (with *role*) holds *permission*.

    Raises:
        InsufficientPermissionException: if the permission is not granted.
    """
    if not check_permission(user_id, role, permission):
        raise InsufficientPermissionException(user_id, permission)


# ---------------------------------------------------------------------------
# Convenience: enumerate all known permissions across all roles
# ---------------------------------------------------------------------------

def all_permissions() -> List[str]:
    """Return a deduplicated, sorted list of every defined permission."""
    seen: set[str] = set()
    for perms in ROLE_PERMISSIONS.values():
        seen.update(perms)
    return sorted(seen)
