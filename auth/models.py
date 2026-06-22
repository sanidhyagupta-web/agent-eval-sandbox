"""
auth/models.py

Data models, enums, and custom exceptions for the authentication and
rate-limiting middleware.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class AuthMethod(str, enum.Enum):
    """Supported authentication methods."""

    JWT = "jwt"
    API_KEY = "api_key"
    SESSION = "session"
    OAUTH2 = "oauth2"


class TokenStatus(str, enum.Enum):
    """Possible lifecycle states of a token."""

    VALID = "valid"
    EXPIRED = "expired"
    REVOKED = "revoked"
    MALFORMED = "malformed"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class JwtClaims:
    """Parsed and validated claims extracted from a JWT.

    Attributes:
        sub:    Subject — usually the user_id.
        iat:    Issued-at timestamp (Unix epoch seconds).
        exp:    Expiration timestamp (Unix epoch seconds).
        nbf:    Not-before timestamp (Unix epoch seconds); optional.
        jti:    JWT ID — unique identifier used for revocation tracking.
        roles:  List of role strings assigned to the subject.
        scope:  Space-separated OAuth-style scope string.
    """

    sub: str
    iat: int
    exp: int
    nbf: Optional[int]
    jti: str
    roles: List[str]
    scope: str


@dataclass
class AuthContext:
    """Runtime authentication context attached to an authenticated request.

    Attributes:
        user_id:       Authenticated user identifier.
        auth_method:   Which authentication method was used.
        roles:         Roles granted to the user for this request.
        token_id:      Unique token / key identifier (jti or key_id).
        expires_at:    When the credential expires.
        ip_address:    Source IP address of the request.
    """

    user_id: str
    auth_method: AuthMethod
    roles: List[str]
    token_id: str
    expires_at: datetime
    ip_address: str


@dataclass
class RateLimitStatus:
    """Result returned by the rate limiter for a single request check.

    Attributes:
        allowed:              Whether the request is permitted.
        limit:                Maximum requests allowed in the window.
        remaining:            Requests still available in the current window.
        reset_at:             When the current window resets.
        retry_after_seconds:  How many seconds to wait before retrying;
                              None when the request is allowed.
    """

    allowed: bool
    limit: int
    remaining: int
    reset_at: datetime
    retry_after_seconds: Optional[int] = None


@dataclass
class ApiKey:
    """Persistent record for an API key stored in the key store.

    The *raw* key is only available at generation time and is never stored.
    This record holds the BLAKE2b hash of the raw key so it can be looked
    up during validation.

    Attributes:
        key_id:      UUID that uniquely identifies this key record.
        key_hash:    BLAKE2b hex digest of the raw secret key.
        owner_id:    Identifier of the user / service that owns this key.
        scopes:      List of permission scopes granted to this key.
        created_at:  When the key was created.
        expires_at:  Optional expiry; None means the key never expires.
        revoked:     True if the key has been explicitly revoked.
        last_used:   Timestamp of the most recent successful validation.
    """

    key_id: str
    key_hash: str
    owner_id: str
    scopes: List[str]
    created_at: datetime
    expires_at: Optional[datetime]
    revoked: bool
    last_used: Optional[datetime] = None


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class AuthenticationError(Exception):
    """Base class for all authentication failures.

    Raised when a request cannot be authenticated due to a missing,
    unrecognisable, or otherwise invalid credential.
    """

    def __init__(self, message: str = "Authentication failed", status_code: int = 401):
        super().__init__(message)
        self.message = message
        self.status_code = status_code

    def __repr__(self) -> str:  # pragma: no cover
        return f"{self.__class__.__name__}(message={self.message!r}, status_code={self.status_code})"


class TokenExpiredError(AuthenticationError):
    """Raised when a JWT or session token has passed its expiration time.

    The credential was well-formed and was once valid, but the *exp* claim
    (or equivalent) is in the past.
    """

    def __init__(self, message: str = "Token has expired", expired_at: Optional[datetime] = None):
        super().__init__(message, status_code=401)
        self.expired_at = expired_at

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"TokenExpiredError(message={self.message!r}, "
            f"expired_at={self.expired_at!r})"
        )


class TokenRevokedError(AuthenticationError):
    """Raised when a token or API key is found in the revocation store.

    The credential was valid at issuance but has since been explicitly
    revoked — for example via logout, key rotation, or an admin action.
    """

    def __init__(self, message: str = "Token has been revoked", token_id: Optional[str] = None):
        super().__init__(message, status_code=401)
        self.token_id = token_id

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"TokenRevokedError(message={self.message!r}, "
            f"token_id={self.token_id!r})"
        )


class RateLimitExceededError(AuthenticationError):
    """Raised when the rate limiter denies a request.

    Carries the full :class:`RateLimitStatus` so callers can surface
    ``Retry-After`` and ``X-RateLimit-*`` headers to the client.
    """

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        rate_limit_status: Optional[RateLimitStatus] = None,
    ):
        super().__init__(message, status_code=429)
        self.rate_limit_status = rate_limit_status

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"RateLimitExceededError(message={self.message!r}, "
            f"rate_limit_status={self.rate_limit_status!r})"
        )


class MalformedTokenError(AuthenticationError):
    """Raised when a token cannot be parsed at all.

    This is distinct from :class:`TokenExpiredError` or
    :class:`TokenRevokedError` in that the token is structurally invalid
    — it is not a properly signed JWT, or the header / payload cannot be
    base64-decoded.
    """

    def __init__(self, message: str = "Token is malformed or cannot be parsed"):
        super().__init__(message, status_code=400)

    def __repr__(self) -> str:  # pragma: no cover
        return f"MalformedTokenError(message={self.message!r})"
