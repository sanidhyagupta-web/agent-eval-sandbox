"""
auth/jwt_handler.py

JWT lifecycle management (create, validate, refresh, revoke) and API-key
generation / validation.

Dependencies
------------
PyJWT >= 2.0   (``pip install PyJWT``)
All other imports are from the standard library.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple

try:
    import jwt as pyjwt
except ImportError:  # pragma: no cover
    pyjwt = None  # type: ignore[assignment]

from auth.models import (
    ApiKey,
    AuthenticationError,
    JwtClaims,
    MalformedTokenError,
    TokenExpiredError,
    TokenRevokedError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    """Return the current UTC time as a timezone-aware datetime."""
    return datetime.now(tz=timezone.utc)


def _unix_now() -> int:
    """Return current time as a Unix timestamp (integer seconds)."""
    return int(time.time())


# ---------------------------------------------------------------------------
# JwtHandler
# ---------------------------------------------------------------------------


class JwtHandler:
    """Issues, validates, rotates, and revokes JWT access / refresh tokens.

    Parameters
    ----------
    secret_key:
        HMAC signing secret.  Keep this out of source control.
    algorithm:
        JWT signing algorithm, defaults to ``"HS256"``.
    access_token_ttl:
        Lifetime of access tokens in **seconds** (default 900 = 15 min).
    refresh_token_ttl:
        Lifetime of refresh tokens in **seconds** (default 86400 = 24 h).
    """

    # Claim that marks a token as a refresh token
    _REFRESH_TYPE = "refresh"
    _ACCESS_TYPE = "access"

    def __init__(
        self,
        secret_key: str,
        algorithm: str = "HS256",
        access_token_ttl: int = 900,
        refresh_token_ttl: int = 86400,
    ) -> None:
        if not secret_key:
            raise ValueError("secret_key must not be empty")
        self._secret_key = secret_key
        self._algorithm = algorithm
        self._access_token_ttl = access_token_ttl
        self._refresh_token_ttl = refresh_token_ttl
        # In-memory revocation set.  In production, replace with Redis/DB.
        self._revoked_jtis: Set[str] = set()

    # ------------------------------------------------------------------
    # Token creation
    # ------------------------------------------------------------------

    def create_access_token(
        self,
        user_id: str,
        roles: List[str],
        scope: str,
        extra_claims: Optional[Dict] = None,
    ) -> str:
        """Issue a signed access token for *user_id*.

        Parameters
        ----------
        user_id:
            Subject identifier embedded in the ``sub`` claim.
        roles:
            List of role strings to embed in a custom ``roles`` claim.
        scope:
            OAuth-style scope string (space-separated).
        extra_claims:
            Optional dictionary of additional claims to merge into the
            token payload.

        Returns
        -------
        str
            Signed JWT string.
        """
        now = _unix_now()
        jti = str(uuid.uuid4())
        payload: Dict = {
            "sub": user_id,
            "iat": now,
            "exp": now + self._access_token_ttl,
            "nbf": now,
            "jti": jti,
            "roles": roles,
            "scope": scope,
            "type": self._ACCESS_TYPE,
        }
        if extra_claims:
            payload.update(extra_claims)
        return self._encode(payload)

    def create_refresh_token(self, user_id: str) -> str:
        """Issue a signed refresh token for *user_id*.

        Refresh tokens carry minimal claims — they do *not* include roles
        or scopes, and they use a distinct ``"type": "refresh"`` claim so
        they cannot be mistaken for access tokens.

        Parameters
        ----------
        user_id:
            Subject identifier.

        Returns
        -------
        str
            Signed JWT string.
        """
        now = _unix_now()
        jti = str(uuid.uuid4())
        payload: Dict = {
            "sub": user_id,
            "iat": now,
            "exp": now + self._refresh_token_ttl,
            "nbf": now,
            "jti": jti,
            "type": self._REFRESH_TYPE,
        }
        return self._encode(payload)

    # ------------------------------------------------------------------
    # Token validation
    # ------------------------------------------------------------------

    def validate_token(self, token: str) -> JwtClaims:
        """Decode and validate an access token.

        Checks:
        1. Signature verification via PyJWT.
        2. Expiration (``exp`` claim).
        3. Not-before (``nbf`` claim) if present.
        4. Revocation list (``jti`` look-up).

        Parameters
        ----------
        token:
            Raw JWT string from the ``Authorization: Bearer …`` header.

        Returns
        -------
        JwtClaims
            Decoded, validated claims.

        Raises
        ------
        MalformedTokenError
            Token cannot be decoded (bad structure or invalid signature).
        TokenExpiredError
            ``exp`` claim is in the past.
        TokenRevokedError
            ``jti`` is in the revocation list.
        AuthenticationError
            Any other validation failure.
        """
        raw = self._decode(token)

        # ------ expiration ------
        exp = raw.get("exp", 0)
        if _unix_now() > exp:
            expired_at = datetime.fromtimestamp(exp, tz=timezone.utc)
            raise TokenExpiredError(expired_at=expired_at)

        # ------ not-before ------
        nbf = raw.get("nbf")
        if nbf is not None and _unix_now() < nbf:
            raise AuthenticationError("Token is not yet valid (nbf claim)")

        # ------ token type ------
        if raw.get("type") != self._ACCESS_TYPE:
            raise AuthenticationError("Token type must be 'access'")

        # ------ revocation ------
        jti = raw.get("jti", "")
        if self.is_revoked(jti):
            raise TokenRevokedError(token_id=jti)

        return JwtClaims(
            sub=raw["sub"],
            iat=raw.get("iat", 0),
            exp=exp,
            nbf=nbf,
            jti=jti,
            roles=raw.get("roles", []),
            scope=raw.get("scope", ""),
        )

    # ------------------------------------------------------------------
    # Token rotation
    # ------------------------------------------------------------------

    def refresh_access_token(self, refresh_token: str) -> Tuple[str, str]:
        """Exchange a refresh token for a new (access-token, refresh-token) pair.

        The incoming refresh token is validated and then immediately revoked
        (rotation) so it cannot be reused.

        Parameters
        ----------
        refresh_token:
            A valid, non-expired, non-revoked refresh token.

        Returns
        -------
        Tuple[str, str]
            ``(new_access_token, new_refresh_token)``.

        Raises
        ------
        MalformedTokenError
            Refresh token cannot be decoded.
        TokenExpiredError
            Refresh token has expired.
        TokenRevokedError
            Refresh token has already been used or revoked.
        AuthenticationError
            Token type is not ``"refresh"``.
        """
        raw = self._decode(refresh_token)

        if raw.get("type") != self._REFRESH_TYPE:
            raise AuthenticationError("Provided token is not a refresh token")

        exp = raw.get("exp", 0)
        if _unix_now() > exp:
            raise TokenExpiredError(expired_at=datetime.fromtimestamp(exp, tz=timezone.utc))

        jti = raw.get("jti", "")
        if self.is_revoked(jti):
            raise TokenRevokedError(token_id=jti)

        # Rotate: revoke old refresh token immediately
        self.revoke_token(jti)

        user_id: str = raw["sub"]
        # Retrieve stored roles if embedded, otherwise default to empty list
        roles: List[str] = raw.get("roles", [])
        scope: str = raw.get("scope", "")

        new_access = self.create_access_token(user_id, roles, scope)
        new_refresh = self.create_refresh_token(user_id)
        return new_access, new_refresh

    # ------------------------------------------------------------------
    # Revocation
    # ------------------------------------------------------------------

    def revoke_token(self, jti: str) -> None:
        """Add *jti* to the in-memory revocation set.

        Parameters
        ----------
        jti:
            The unique JWT ID to revoke.
        """
        self._revoked_jtis.add(jti)

    def is_revoked(self, jti: str) -> bool:
        """Check whether *jti* is in the revocation set.

        Parameters
        ----------
        jti:
            JWT ID to check.

        Returns
        -------
        bool
        """
        return jti in self._revoked_jtis

    # ------------------------------------------------------------------
    # Inspection helpers
    # ------------------------------------------------------------------

    def _decode_without_verification(self, token: str) -> dict:
        """Decode a JWT payload without verifying the signature.

        Useful for inspecting malformed or expired tokens for logging.

        Parameters
        ----------
        token:
            Raw JWT string.

        Returns
        -------
        dict
            Unverified payload, or an empty dict if even base64 decoding
            fails.
        """
        try:
            if pyjwt is not None:
                return pyjwt.decode(
                    token,
                    options={"verify_signature": False},
                    algorithms=[self._algorithm],
                )
            # Fallback: manual base64 decode of the payload segment
            parts = token.split(".")
            if len(parts) != 3:
                return {}
            import base64, json as _json
            padding = 4 - len(parts[1]) % 4
            payload_bytes = base64.urlsafe_b64decode(parts[1] + "=" * padding)
            return _json.loads(payload_bytes)
        except Exception:
            return {}

    def extract_claims(self, token: str) -> Optional[JwtClaims]:
        """Like :meth:`validate_token` but returns ``None`` on any failure.

        Parameters
        ----------
        token:
            Raw JWT string.

        Returns
        -------
        Optional[JwtClaims]
            Validated claims, or ``None`` if validation fails for any reason.
        """
        try:
            return self.validate_token(token)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _encode(self, payload: Dict) -> str:
        if pyjwt is not None:
            return pyjwt.encode(payload, self._secret_key, algorithm=self._algorithm)
        raise RuntimeError("PyJWT is required.  Install it with: pip install PyJWT")

    def _decode(self, token: str) -> dict:
        """Decode and verify a JWT, raising appropriate auth exceptions."""
        if pyjwt is None:
            raise RuntimeError("PyJWT is required.")
        try:
            return pyjwt.decode(
                token,
                self._secret_key,
                algorithms=[self._algorithm],
                options={"verify_exp": False},  # We check exp manually
            )
        except pyjwt.exceptions.DecodeError as exc:
            raise MalformedTokenError(str(exc)) from exc
        except pyjwt.exceptions.InvalidTokenError as exc:
            raise AuthenticationError(str(exc)) from exc


# ---------------------------------------------------------------------------
# ApiKeyHandler
# ---------------------------------------------------------------------------


class ApiKeyHandler:
    """Generates, validates, rotates, and revokes API keys.

    Keys are stored as BLAKE2b hashes so the raw secret is never persisted.

    Parameters
    ----------
    store:
        A dict-like object mapping ``key_id -> ApiKey``.  Defaults to an
        in-memory dict if ``None`` is passed.
    """

    _KEY_PREFIX = "sk_"
    _RAW_KEY_BYTES = 32  # 256-bit raw key

    def __init__(self, store: Optional[Dict[str, ApiKey]] = None) -> None:
        self._store: Dict[str, ApiKey] = store if store is not None else {}

    # ------------------------------------------------------------------
    # Key generation
    # ------------------------------------------------------------------

    def generate_key(
        self,
        owner_id: str,
        scopes: List[str],
        expires_days: Optional[int] = None,
    ) -> Tuple[str, ApiKey]:
        """Create a new API key.

        The *raw* key is returned exactly once and is NOT stored.  Only the
        BLAKE2b hash is persisted in the store.

        Parameters
        ----------
        owner_id:
            Identifier of the user or service that owns the key.
        scopes:
            List of permission scopes granted to this key.
        expires_days:
            Optional number of days until the key expires.  ``None`` means
            the key never expires.

        Returns
        -------
        Tuple[str, ApiKey]
            ``(raw_key, ApiKey)`` where ``raw_key`` is the plaintext secret
            that must be shown to the user exactly once.
        """
        raw_secret = self._KEY_PREFIX + secrets.token_urlsafe(self._RAW_KEY_BYTES)
        key_hash = self._hash_key(raw_secret)
        key_id = str(uuid.uuid4())
        now = _utcnow()
        expires_at: Optional[datetime] = None
        if expires_days is not None:
            from datetime import timedelta
            expires_at = now + timedelta(days=expires_days)

        record = ApiKey(
            key_id=key_id,
            key_hash=key_hash,
            owner_id=owner_id,
            scopes=list(scopes),
            created_at=now,
            expires_at=expires_at,
            revoked=False,
            last_used=None,
        )
        self._store[key_id] = record
        return raw_secret, record

    # ------------------------------------------------------------------
    # Key validation
    # ------------------------------------------------------------------

    def validate_key(self, raw_key: str) -> ApiKey:
        """Validate a raw API key presented by a client.

        Hashes the input and performs a constant-time comparison against
        stored hashes.

        Parameters
        ----------
        raw_key:
            The plaintext key from the ``X-API-Key`` request header.

        Returns
        -------
        ApiKey
            The matching key record.

        Raises
        ------
        AuthenticationError
            Key not found in the store.
        TokenRevokedError
            Key has been revoked.
        TokenExpiredError
            Key has passed its expiration date.
        """
        key_hash = self._hash_key(raw_key)

        # Linear scan with constant-time comparison to mitigate timing attacks
        matched: Optional[ApiKey] = None
        for record in self._store.values():
            if hmac.compare_digest(record.key_hash, key_hash):
                matched = record
                break

        if matched is None:
            raise AuthenticationError("Invalid API key")

        if matched.revoked:
            raise TokenRevokedError(token_id=matched.key_id)

        if matched.expires_at is not None and _utcnow() > matched.expires_at:
            raise TokenExpiredError(expired_at=matched.expires_at)

        # Update last_used timestamp in-place
        matched.last_used = _utcnow()
        return matched

    # ------------------------------------------------------------------
    # Key management
    # ------------------------------------------------------------------

    def revoke_key(self, key_id: str) -> bool:
        """Mark a key as revoked.

        Parameters
        ----------
        key_id:
            The UUID of the key record to revoke.

        Returns
        -------
        bool
            ``True`` if the key was found and revoked, ``False`` otherwise.
        """
        record = self._store.get(key_id)
        if record is None:
            return False
        record.revoked = True
        return True

    def rotate_key(self, key_id: str) -> Tuple[str, ApiKey]:
        """Revoke an existing key and issue a new one with the same settings.

        Parameters
        ----------
        key_id:
            The UUID of the key record to rotate.

        Returns
        -------
        Tuple[str, ApiKey]
            ``(new_raw_key, new_ApiKey_record)``.

        Raises
        ------
        AuthenticationError
            Key not found.
        """
        old_record = self._store.get(key_id)
        if old_record is None:
            raise AuthenticationError(f"API key '{key_id}' not found")

        # Revoke the old key
        old_record.revoked = True

        # Calculate remaining TTL if key had an expiry
        expires_days: Optional[int] = None
        if old_record.expires_at is not None:
            delta = old_record.expires_at - _utcnow()
            expires_days = max(1, delta.days)

        return self.generate_key(old_record.owner_id, old_record.scopes, expires_days)

    # ------------------------------------------------------------------
    # Scope checking
    # ------------------------------------------------------------------

    @staticmethod
    def has_scope(api_key: ApiKey, required_scope: str) -> bool:
        """Check whether *api_key* grants *required_scope*.

        A wildcard scope ``"*"`` grants access to everything.

        Parameters
        ----------
        api_key:
            The key record to inspect.
        required_scope:
            The scope string that the endpoint requires.

        Returns
        -------
        bool
        """
        if "*" in api_key.scopes:
            return True
        return required_scope in api_key.scopes

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _hash_key(raw_key: str) -> str:
        """Return the BLAKE2b hex digest of *raw_key*."""
        return hashlib.blake2b(raw_key.encode(), digest_size=32).hexdigest()

