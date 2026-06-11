"""
Registration service — orchestrates validation, persistence, and email delivery
for new user sign-ups.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import string
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from .models import (
    DuplicateEmailError,
    DuplicateUsernameError,
    EmailServiceError,
    RegistrationRequest,
    User,
    ValidationError,
    VerificationToken,
)
from .validators import (
    DateOfBirthValidator,
    EmailValidator,
    PasswordValidator,
    PhoneValidator,
    UsernameValidator,
)

logger = logging.getLogger(__name__)

_TOKEN_ALPHABET = string.ascii_letters + string.digits
_TOKEN_LENGTH = 64
_VERIFICATION_TTL_HOURS = 24

# ---------------------------------------------------------------------------
# Bcrypt shim — use the real library when available, otherwise fall back to a
# deterministic PBKDF2-based substitute so tests work without the native ext.
# ---------------------------------------------------------------------------
try:
    import bcrypt as _bcrypt

    def _hash_password(plain: str) -> str:
        return _bcrypt.hashpw(plain.encode(), _bcrypt.gensalt()).decode()

    def _check_password(plain: str, hashed: str) -> bool:
        return _bcrypt.checkpw(plain.encode(), hashed.encode())

except ImportError:  # pragma: no cover
    logger.warning(
        "bcrypt is not installed; using PBKDF2 fallback. "
        "Do NOT use this in production."
    )

    def _hash_password(plain: str) -> str:  # type: ignore[misc]
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt.encode(), 260_000)
        return f"pbkdf2${salt}${digest.hex()}"

    def _check_password(plain: str, hashed: str) -> bool:  # type: ignore[misc]
        try:
            _, salt, digest_hex = hashed.split("$")
        except ValueError:
            return False
        digest = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt.encode(), 260_000)
        return digest.hex() == digest_hex


class RegistrationService:
    """
    High-level service responsible for user registration.

    Parameters
    ----------
    db_session:
        An object that exposes the persistence interface:
          - get_user_by_email(email) -> Optional[User]
          - get_user_by_username(username) -> Optional[User]
          - get_verification_token(token) -> Optional[VerificationToken]
          - create_user(user) -> User
          - create_verification_token(token) -> VerificationToken
          - mark_token_used(token) -> None
          - update_user(user) -> User
    email_service:
        An object exposing:
          - send_verification_email(email, token) -> None
    config:
        A dict or object with optional keys:
          - verification_ttl_hours (int, default 24)
          - max_resend_attempts (int, default 3)
          - base_url (str)
    """

    def __init__(self, db_session: Any, email_service: Any, config: Any = None):
        self._db = db_session
        self._email_svc = email_service
        self._config = config or {}

        ttl = (
            self._config.get("verification_ttl_hours", _VERIFICATION_TTL_HOURS)
            if isinstance(self._config, dict)
            else getattr(self._config, "verification_ttl_hours", _VERIFICATION_TTL_HOURS)
        )
        self._token_ttl = timedelta(hours=int(ttl))

        self._email_validator = EmailValidator()
        self._phone_validator = PhoneValidator()
        self._username_validator = UsernameValidator()
        self._password_validator = PasswordValidator()
        self._dob_validator = DateOfBirthValidator()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def register_user(self, data: dict) -> Tuple[bool, dict]:
        """
        Attempt to register a new user.

        Returns
        -------
        (True, user_dict)   on success
        (False, error_dict) on failure, where error_dict maps field names
                             to lists of error strings.
        """
        req = RegistrationRequest.from_dict(data)

        # Validate all fields
        is_valid, field_errors = self.validate_registration_data(data)
        if not is_valid:
            return False, field_errors

        # Confirm passwords match
        if req.password != req.confirm_password:
            return False, {"confirm_password": ["Passwords do not match."]}

        # Terms of service
        if not req.agree_to_terms:
            return False, {"agree_to_terms": ["You must agree to the terms of service."]}

        # Uniqueness checks
        if not self.check_email_available(req.email):
            return False, {"email": [f"Email '{req.email}' is already registered."]}

        if not self.check_username_available(req.username):
            return False, {"username": [f"Username '{req.username}' is already taken."]}

        # Hash password
        password_hash = _hash_password(req.password)

        # Normalise values
        normalised_email = self._email_validator.normalize(req.email)
        normalised_phone: Optional[str] = None
        if req.phone:
            normalised_phone = self._phone_validator.normalize(req.phone)

        # Persist user
        try:
            user = User.create_new(
                username=req.username,
                email=normalised_email,
                password_hash=password_hash,
                phone=normalised_phone,
                date_of_birth=req.date_of_birth,
                display_name=req.display_name or req.username,
            )
            user = self._db.create_user(user)
        except Exception as exc:
            logger.exception("Failed to persist new user: %s", exc)
            return False, {"__all__": ["Registration failed due to a server error. Please try again."]}

        # Send verification email
        token = self.generate_verification_token(user.id)
        try:
            self._email_svc.send_verification_email(normalised_email, token)
        except Exception as exc:
            logger.warning("Verification email could not be sent to %s: %s", normalised_email, exc)
            # Do not fail registration if email dispatch fails; just warn.

        logger.info("New user registered: %s (id=%s)", user.username, user.id)
        return True, user.to_dict()

    def verify_email(self, token: str) -> bool:
        """
        Mark the email associated with *token* as verified.

        Returns True if verification succeeded, False otherwise.
        """
        record: Optional[VerificationToken] = self._db.get_verification_token(token)
        if record is None:
            logger.warning("verify_email: token not found.")
            return False
        if record.used:
            logger.warning("verify_email: token already used.")
            return False
        if record.expires_at and datetime.utcnow() > record.expires_at:
            logger.warning("verify_email: token expired.")
            return False

        try:
            self._db.mark_token_used(token)
            user: Optional[User] = self._db.get_user_by_email(record.email)
            if user:
                user.is_email_verified = True
                user.is_active = True
                user.updated_at = datetime.utcnow()
                self._db.update_user(user)
        except Exception as exc:
            logger.exception("verify_email: persistence error: %s", exc)
            return False

        logger.info("Email verified for user_id=%s", record.user_id)
        return True

    def resend_verification(self, email: str) -> bool:
        """
        Generate a fresh verification token and re-send the verification email.

        Returns True if the email was dispatched, False otherwise.
        """
        normalised = self._email_validator.normalize(email)
        user: Optional[User] = self._db.get_user_by_email(normalised)
        if user is None:
            # Do not reveal whether the address exists
            logger.warning("resend_verification: no user found for %s", normalised)
            return False
        if user.is_email_verified:
            logger.info("resend_verification: email already verified for %s", normalised)
            return False

        token = self.generate_verification_token(user.id)
        try:
            self._email_svc.send_verification_email(normalised, token)
        except Exception as exc:
            logger.exception("resend_verification: email dispatch failed: %s", exc)
            return False

        return True

    def check_username_available(self, username: str) -> bool:
        """Return True if no existing user holds this username."""
        existing = self._db.get_user_by_username(username)
        return existing is None

    def check_email_available(self, email: str) -> bool:
        """Return True if no existing user holds this email."""
        normalised = self._email_validator.normalize(email)
        existing = self._db.get_user_by_email(normalised)
        return existing is None

    def generate_verification_token(self, user_id: str) -> str:
        """
        Create a secure random token, persist a VerificationToken record,
        and return the raw token string.
        """
        raw_token = "".join(secrets.choice(_TOKEN_ALPHABET) for _ in range(_TOKEN_LENGTH))
        expires_at = datetime.utcnow() + self._token_ttl

        record = VerificationToken(
            token=raw_token,
            user_id=user_id,
            email=self._resolve_email_for_user(user_id),
            expires_at=expires_at,
        )
        self._db.create_verification_token(record)
        return raw_token

    def validate_registration_data(self, data: dict) -> Tuple[bool, dict]:
        """
        Run all field validators against *data*.

        Returns
        -------
        (True, {})              if all validations pass.
        (False, {field: [...]}) with per-field error lists if any fail.
        """
        errors: Dict[str, list] = {}

        username = data.get("username", "")
        email = data.get("email", "")
        password = data.get("password", "")
        phone = data.get("phone")
        dob = data.get("date_of_birth")

        # Username
        uv = self._username_validator.validate(username)
        if not uv.valid:
            errors["username"] = uv.errors

        # Email
        ev = self._email_validator.validate(email)
        if not ev.valid:
            errors["email"] = ev.errors

        # Password (with username context for containment check)
        pv = self._password_validator.validate(password, username=username)
        if not pv.valid:
            errors["password"] = pv.errors

        # Phone (optional)
        if phone:
            phv = self._phone_validator.validate(phone)
            if not phv.valid:
                errors["phone"] = phv.errors

        # Date of birth (optional)
        if dob:
            dv = self._dob_validator.validate(dob)
            if not dv.valid:
                errors["date_of_birth"] = dv.errors

        return (len(errors) == 0, errors)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _resolve_email_for_user(self, user_id: str) -> str:
        """
        Attempt to look up the user's email by ID.
        Falls back to an empty string if the record is not found.
        """
        # The db_session interface exposed here uses email-keyed lookups;
        # if the implementation provides get_user_by_id we prefer that.
        get_by_id = getattr(self._db, "get_user_by_id", None)
        if callable(get_by_id):
            user: Optional[User] = get_by_id(user_id)
            if user:
                return user.email
        return ""
