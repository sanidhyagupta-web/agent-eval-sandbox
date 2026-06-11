"""
Data models for the user registration system.
Defines User, RegistrationRequest, VerificationToken, and custom exceptions.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


# ---------------------------------------------------------------------------
# Domain models
# ---------------------------------------------------------------------------

@dataclass
class User:
    """Represents a registered user in the system."""

    id: str
    username: str
    email: str
    password_hash: str
    phone: Optional[str] = None
    date_of_birth: Optional[str] = None
    is_active: bool = False
    is_email_verified: bool = False
    created_at: datetime = field(default_factory=datetime.utcnow)
    updated_at: datetime = field(default_factory=datetime.utcnow)
    last_login: Optional[datetime] = None
    profile_picture_url: Optional[str] = None
    display_name: Optional[str] = None

    def to_dict(self) -> dict:
        """Serialise user to a dictionary, excluding password_hash."""
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "phone": self.phone,
            "date_of_birth": self.date_of_birth,
            "is_active": self.is_active,
            "is_email_verified": self.is_email_verified,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "last_login": self.last_login.isoformat() if self.last_login else None,
            "profile_picture_url": self.profile_picture_url,
            "display_name": self.display_name,
        }

    @classmethod
    def create_new(
        cls,
        username: str,
        email: str,
        password_hash: str,
        phone: Optional[str] = None,
        date_of_birth: Optional[str] = None,
        display_name: Optional[str] = None,
    ) -> "User":
        """Factory method to create a new user with a generated ID."""
        return cls(
            id=str(uuid.uuid4()),
            username=username,
            email=email,
            password_hash=password_hash,
            phone=phone,
            date_of_birth=date_of_birth,
            display_name=display_name,
        )


@dataclass
class RegistrationRequest:
    """Incoming registration payload."""

    username: str
    email: str
    password: str
    confirm_password: str
    phone: Optional[str] = None
    date_of_birth: Optional[str] = None
    display_name: Optional[str] = None
    agree_to_terms: bool = False

    def to_dict(self) -> dict:
        return {
            "username": self.username,
            "email": self.email,
            "phone": self.phone,
            "date_of_birth": self.date_of_birth,
            "display_name": self.display_name,
            "agree_to_terms": self.agree_to_terms,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RegistrationRequest":
        """Build a RegistrationRequest from a raw dictionary."""
        return cls(
            username=data.get("username", ""),
            email=data.get("email", ""),
            password=data.get("password", ""),
            confirm_password=data.get("confirm_password", ""),
            phone=data.get("phone"),
            date_of_birth=data.get("date_of_birth"),
            display_name=data.get("display_name"),
            agree_to_terms=bool(data.get("agree_to_terms", False)),
        )


@dataclass
class VerificationToken:
    """Email verification token record."""

    token: str
    user_id: str
    email: str
    created_at: datetime = field(default_factory=datetime.utcnow)
    expires_at: Optional[datetime] = None
    used: bool = False
    used_at: Optional[datetime] = None

    def to_dict(self) -> dict:
        return {
            "token": self.token,
            "user_id": self.user_id,
            "email": self.email,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "used": self.used,
            "used_at": self.used_at.isoformat() if self.used_at else None,
        }


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class RegistrationError(Exception):
    """Base class for registration-related errors."""

    def __init__(self, message: str, errors: Optional[dict] = None):
        super().__init__(message)
        self.errors = errors or {}


class DuplicateEmailError(RegistrationError):
    """Raised when a user attempts to register with an already-used email."""

    def __init__(self, email: str):
        super().__init__(
            f"An account with the email '{email}' already exists.",
            errors={"email": [f"Email '{email}' is already registered."]},
        )
        self.email = email


class DuplicateUsernameError(RegistrationError):
    """Raised when a user attempts to register with an already-used username."""

    def __init__(self, username: str):
        super().__init__(
            f"The username '{username}' is already taken.",
            errors={"username": [f"Username '{username}' is already in use."]},
        )
        self.username = username


class ValidationError(RegistrationError):
    """Raised when registration data fails validation."""

    def __init__(self, field_errors: dict):
        message = "Registration data is invalid: " + "; ".join(
            f"{k}: {', '.join(v)}" for k, v in field_errors.items()
        )
        super().__init__(message, errors=field_errors)


class VerificationTokenError(RegistrationError):
    """Raised when a verification token is invalid or expired."""

    def __init__(self, reason: str = "Token is invalid or has expired."):
        super().__init__(reason)


class EmailServiceError(RegistrationError):
    """Raised when the email service fails to send a message."""

    def __init__(self, email: str, reason: str = "Unknown error"):
        super().__init__(
            f"Failed to send email to '{email}': {reason}",
        )
        self.email = email
