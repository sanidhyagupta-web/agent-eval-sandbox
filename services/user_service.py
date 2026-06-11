"""
user_service.py
---------------
User management service.  Extends BaseService and demonstrates the canonical
repository pattern for all data-access operations.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from .base_service import BaseService, ServiceException


# ---------------------------------------------------------------------------
# UserService
# ---------------------------------------------------------------------------

class UserService(BaseService):
    """
    Provides CRUD and auxiliary operations on User entities.

    All public methods follow the repository pattern:
      * ``super().__init__`` is called from ``__init__``
      * ``self.logger.info / .error`` for all log output
      * ``self._wrap_error(...)`` for all application errors
      * Every ``except Exception`` block re-raises as ServiceException
    """

    def __init__(self, db_session: Any, config: Dict[str, Any]) -> None:
        super().__init__(db_session, config)
        self._cache: Dict[str, Any] = {}
        self.logger.info("UserService ready")

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def get_user(self, user_id: str) -> Dict[str, Any]:
        """Fetch a single user by primary key."""
        try:
            self.logger.info("Fetching user", user_id=user_id)
            if not user_id or not isinstance(user_id, str):
                raise self._wrap_error(
                    "INVALID_USER_ID",
                    "user_id must be a non-empty string",
                    {"user_id": str(user_id)},
                    http_status=422,
                )
            user = self.db.query("users").filter_by(id=user_id).first()
            if not user:
                raise self._not_found_error("User", user_id)
            self.logger.debug("User found", user_id=user_id)
            return user.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to fetch user", user_id=user_id, error=str(exc)
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while fetching user",
                {"original": str(exc)},
            )

    def get_user_by_email(self, email: str) -> Dict[str, Any]:
        """Fetch a single user by e-mail address (case-insensitive)."""
        try:
            self.logger.info("Fetching user by email", email=email)
            if not email or "@" not in email:
                raise self._wrap_error(
                    "INVALID_EMAIL",
                    f"'{email}' is not a valid email address",
                    {"email": email},
                    http_status=422,
                )
            user = self.db.query("users").filter_by(email=email.lower().strip()).first()
            if not user:
                raise self._not_found_error("User", email)
            return user.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to fetch user by email", email=email, error=str(exc)
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while fetching user by email",
                {"original": str(exc)},
            )

    def list_users(
        self,
        page: int = 1,
        page_size: int = 20,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return a paginated list of users, optionally filtered."""
        try:
            self.logger.info(
                "Listing users",
                page=page,
                page_size=page_size,
                filters=str(filters),
            )
            if page < 1:
                raise self._wrap_error(
                    "INVALID_PAGE", "Page number must be >= 1", {"page": page}, http_status=422
                )
            if page_size < 1 or page_size > 200:
                raise self._wrap_error(
                    "INVALID_PAGE_SIZE",
                    "page_size must be between 1 and 200",
                    {"page_size": page_size},
                    http_status=422,
                )
            offset = (page - 1) * page_size
            query = self.db.query("users")
            if filters:
                for key, value in filters.items():
                    query = query.filter_by(**{key: value})
            total = query.count()
            users = query.offset(offset).limit(page_size).all()
            self.logger.info(
                "Users listed",
                page=page,
                page_size=page_size,
                total=total,
                returned=len(users),
            )
            return {
                "users": [u.to_dict() for u in users],
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": max(1, -(-total // page_size)),
            }
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error("Failed to list users", error=str(exc))
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while listing users",
                {"original": str(exc)},
            )

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def create_user(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Create a new user record after validating the payload."""
        try:
            self.logger.info("Creating user", email=payload.get("email", "<none>"))
            required = {"email", "username", "password"}
            missing = required - set(payload.keys())
            if missing:
                raise self._wrap_error(
                    "MISSING_FIELDS",
                    f"Required fields missing: {', '.join(sorted(missing))}",
                    {"missing_fields": list(missing)},
                    http_status=422,
                )
            email = payload["email"].lower().strip()
            if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
                raise self._wrap_error(
                    "INVALID_EMAIL",
                    f"'{email}' is not a valid email address",
                    {"email": email},
                    http_status=422,
                )
            existing = self.db.query("users").filter_by(email=email).first()
            if existing:
                raise self._wrap_error(
                    "EMAIL_TAKEN",
                    f"The email address '{email}' is already registered",
                    {"email": email},
                    http_status=409,
                )
            user_id = str(uuid.uuid4())
            password_hash = hashlib.sha256(payload["password"].encode()).hexdigest()
            new_user = self.db.create(
                "users",
                {
                    "id": user_id,
                    "email": email,
                    "username": payload["username"],
                    "password_hash": password_hash,
                    "created_at": datetime.utcnow().isoformat(),
                    "is_active": True,
                },
            )
            self.db.commit()
            self.logger.info("User created", user_id=user_id, email=email)
            return new_user.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to create user",
                email=payload.get("email"),
                error=str(exc),
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while creating user",
                {"original": str(exc)},
            )

    def update_user(self, user_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a partial update to an existing user."""
        try:
            self.logger.info("Updating user", user_id=user_id, fields=list(updates.keys()))
            user = self.db.query("users").filter_by(id=user_id).first()
            if not user:
                raise self._not_found_error("User", user_id)
            read_only = {"id", "created_at", "password_hash"}
            illegal = read_only & set(updates.keys())
            if illegal:
                raise self._wrap_error(
                    "READ_ONLY_FIELDS",
                    f"Fields cannot be updated: {', '.join(sorted(illegal))}",
                    {"fields": list(illegal)},
                    http_status=422,
                )
            updates["updated_at"] = datetime.utcnow().isoformat()
            for field_name, value in updates.items():
                setattr(user, field_name, value)
            self.db.commit()
            self.logger.info("User updated", user_id=user_id)
            return user.to_dict()
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to update user", user_id=user_id, error=str(exc)
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while updating user",
                {"original": str(exc)},
            )

    def delete_user(self, user_id: str, hard_delete: bool = False) -> Dict[str, Any]:
        """Soft-delete (default) or hard-delete a user record."""
        try:
            self.logger.info(
                "Deleting user", user_id=user_id, hard_delete=hard_delete
            )
            user = self.db.query("users").filter_by(id=user_id).first()
            if not user:
                raise self._not_found_error("User", user_id)
            if hard_delete:
                self.db.delete(user)
                self.db.commit()
                self.logger.info("User hard-deleted", user_id=user_id)
                return {"deleted": True, "user_id": user_id, "hard_delete": True}
            user.is_active = False
            user.deleted_at = datetime.utcnow().isoformat()
            self.db.commit()
            self.logger.info("User soft-deleted", user_id=user_id)
            return {"deleted": True, "user_id": user_id, "hard_delete": False}
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to delete user", user_id=user_id, error=str(exc)
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while deleting user",
                {"original": str(exc)},
            )

    # ------------------------------------------------------------------
    # Authentication helpers
    # ------------------------------------------------------------------

    def authenticate_user(self, email: str, password: str) -> Dict[str, Any]:
        """Verify credentials and return a session token payload."""
        try:
            self.logger.info("Authenticating user", email=email)
            user = self.db.query("users").filter_by(email=email.lower().strip()).first()
            if not user:
                raise self._wrap_error(
                    "INVALID_CREDENTIALS",
                    "Invalid email or password",
                    {},
                    http_status=401,
                )
            password_hash = hashlib.sha256(password.encode()).hexdigest()
            if user.password_hash != password_hash:
                raise self._wrap_error(
                    "INVALID_CREDENTIALS",
                    "Invalid email or password",
                    {},
                    http_status=401,
                )
            if not user.is_active:
                raise self._wrap_error(
                    "ACCOUNT_DISABLED",
                    "This account has been disabled",
                    {"user_id": str(user.id)},
                    http_status=403,
                )
            token = str(uuid.uuid4())
            expiry = (datetime.utcnow() + timedelta(hours=24)).isoformat()
            self.logger.info("User authenticated", user_id=str(user.id))
            return {
                "user": user.to_dict(),
                "token": token,
                "expires_at": expiry,
            }
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to authenticate user", email=email, error=str(exc)
            )
            raise self._wrap_error(
                "AUTH_ERROR",
                "Authentication failure",
                {"original": str(exc)},
                http_status=500,
            )

    def change_password(
        self, user_id: str, old_password: str, new_password: str
    ) -> Dict[str, Any]:
        """Validate the old password and apply the new one."""
        try:
            self.logger.info("Changing password", user_id=user_id)
            user = self.db.query("users").filter_by(id=user_id).first()
            if not user:
                raise self._not_found_error("User", user_id)
            old_hash = hashlib.sha256(old_password.encode()).hexdigest()
            if user.password_hash != old_hash:
                raise self._wrap_error(
                    "INVALID_CREDENTIALS",
                    "Current password is incorrect",
                    {},
                    http_status=401,
                )
            if len(new_password) < 8:
                raise self._wrap_error(
                    "WEAK_PASSWORD",
                    "New password must be at least 8 characters",
                    {"min_length": 8},
                    http_status=422,
                )
            user.password_hash = hashlib.sha256(new_password.encode()).hexdigest()
            user.updated_at = datetime.utcnow().isoformat()
            self.db.commit()
            self.logger.info("Password changed successfully", user_id=user_id)
            return {"success": True, "user_id": user_id}
        except ServiceException:
            raise
        except Exception as exc:
            self.logger.error(
                "Failed to change password", user_id=user_id, error=str(exc)
            )
            raise self._wrap_error(
                "DB_ERROR",
                "Database error while changing password",
                {"original": str(exc)},
            )

    # ------------------------------------------------------------------
    # Health override
    # ------------------------------------------------------------------

    def health_check(self) -> Dict[str, Any]:
        base = super().health_check()
        try:
            count = self.db.query("users").count()
            base["total_users"] = count
        except Exception as exc:
            self.logger.warning("Health check DB query failed", error=str(exc))
            base["status"] = "degraded"
        return base
