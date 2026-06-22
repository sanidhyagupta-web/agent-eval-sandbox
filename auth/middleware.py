"""
auth/middleware.py

WSGI / ASGI-agnostic authentication middleware and token-bucket rate limiter.

The middleware operates on a thin *request abstraction* — any object that
exposes a ``headers`` dict-like attribute and a ``remote_addr`` string
attribute works.  This keeps the module decoupled from Flask, FastAPI, etc.
"""

from __future__ import annotations

import functools
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set

from auth.jwt_handler import ApiKeyHandler, JwtHandler
from auth.models import (
    AuthContext,
    AuthMethod,
    AuthenticationError,
    RateLimitExceededError,
    RateLimitStatus,
    TokenRevokedError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def _unix_now() -> float:
    return time.monotonic()


# ---------------------------------------------------------------------------
# RateLimiter  (token-bucket algorithm)
# ---------------------------------------------------------------------------


class RateLimiter:
    """Per-identifier, per-endpoint token-bucket rate limiter.

    Token-bucket algorithm:
    - Each identifier starts with a full bucket of *limit* tokens.
    - Tokens refill continuously at a rate of ``limit / window_seconds``
      tokens per second.
    - Each accepted request consumes one token.
    - When the bucket is empty, the request is denied.

    Parameters
    ----------
    store:
        Dict-like mapping ``(identifier, endpoint) -> bucket state``.
        Defaults to an in-memory dict.
    config:
        Dict with optional keys:

        ``"default_limit"``   – int, requests per window (default 100).
        ``"window_seconds"``  – int, window length in seconds (default 60).
        ``"endpoint_limits"`` – dict mapping endpoint path → limit override.
        ``"penalty_duration"``– int, penalty box duration in seconds (default 300).
    """

    def __init__(
        self,
        store: Optional[Dict] = None,
        config: Optional[Dict] = None,
    ) -> None:
        self._store: Dict = store if store is not None else {}
        self._config: Dict = config or {}
        self._default_limit: int = self._config.get("default_limit", 100)
        self._window: int = self._config.get("window_seconds", 60)
        self._endpoint_limits: Dict[str, int] = self._config.get("endpoint_limits", {})
        self._penalty_duration: int = self._config.get("penalty_duration", 300)
        # penalty box: identifier -> expiry (monotonic)
        self._penalty_box: Dict[str, float] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check_limit(self, identifier: str, endpoint: str) -> RateLimitStatus:
        """Check whether *identifier* may make a request to *endpoint*.

        Uses the token-bucket algorithm.  Does NOT consume a token — call
        :meth:`record_request` to do that.

        Parameters
        ----------
        identifier:
            Unique identifier for the caller (e.g. user_id or IP address).
        endpoint:
            The endpoint / route being accessed.

        Returns
        -------
        RateLimitStatus
        """
        if self.is_blocked(identifier):
            penalty_expiry = self._penalty_box.get(identifier, 0.0)
            retry_after = max(0, int(penalty_expiry - _unix_now()))
            return RateLimitStatus(
                allowed=False,
                limit=0,
                remaining=0,
                reset_at=_utcnow(),
                retry_after_seconds=retry_after,
            )

        limit = self._get_limit(endpoint)
        bucket = self._get_or_create_bucket(identifier, endpoint, limit)
        self._refill_bucket(bucket, limit)

        tokens = int(bucket["tokens"])
        remaining = max(0, tokens)

        reset_at_mono = bucket["last_refill"] + self._window
        now_mono = _unix_now()
        secs_until_reset = max(0.0, reset_at_mono - now_mono)
        reset_at = datetime.fromtimestamp(
            time.time() + secs_until_reset, tz=timezone.utc
        )

        if tokens < 1:
            return RateLimitStatus(
                allowed=False,
                limit=limit,
                remaining=0,
                reset_at=reset_at,
                retry_after_seconds=int(secs_until_reset) + 1,
            )

        return RateLimitStatus(
            allowed=True,
            limit=limit,
            remaining=remaining,
            reset_at=reset_at,
            retry_after_seconds=None,
        )

    def record_request(self, identifier: str, endpoint: str) -> None:
        """Consume one token from the bucket for *identifier* / *endpoint*.

        Parameters
        ----------
        identifier:
            Caller identifier.
        endpoint:
            Endpoint being accessed.
        """
        limit = self._get_limit(endpoint)
        bucket = self._get_or_create_bucket(identifier, endpoint, limit)
        self._refill_bucket(bucket, limit)
        bucket["tokens"] = max(0.0, bucket["tokens"] - 1)

    def reset_limit(self, identifier: str) -> None:
        """Reset all rate-limit state for *identifier*.

        Clears buckets for every endpoint and removes any penalty.

        Parameters
        ----------
        identifier:
            Caller identifier to reset.
        """
        keys_to_delete = [k for k in self._store if k[0] == identifier]
        for key in keys_to_delete:
            del self._store[key]
        self._penalty_box.pop(identifier, None)

    def get_current_usage(self, identifier: str, endpoint: str) -> int:
        """Return how many tokens have been consumed in the current window.

        Parameters
        ----------
        identifier:
            Caller identifier.
        endpoint:
            Endpoint to query.

        Returns
        -------
        int
            Number of requests consumed.
        """
        limit = self._get_limit(endpoint)
        bucket = self._store.get((identifier, endpoint))
        if bucket is None:
            return 0
        self._refill_bucket(bucket, limit)
        consumed = limit - int(bucket["tokens"])
        return max(0, consumed)

    def is_blocked(self, identifier: str) -> bool:
        """Return ``True`` if *identifier* is in the penalty box.

        Automatically clears expired penalties.

        Parameters
        ----------
        identifier:
            Caller identifier.

        Returns
        -------
        bool
        """
        expiry = self._penalty_box.get(identifier)
        if expiry is None:
            return False
        if _unix_now() >= expiry:
            del self._penalty_box[identifier]
            return False
        return True

    def add_to_penalty_box(self, identifier: str, duration_seconds: int) -> None:
        """Block *identifier* for *duration_seconds*.

        Parameters
        ----------
        identifier:
            Caller identifier to block.
        duration_seconds:
            How long to block, in seconds.
        """
        self._penalty_box[identifier] = _unix_now() + duration_seconds

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _get_limit(self, endpoint: str) -> int:
        return self._endpoint_limits.get(endpoint, self._default_limit)

    def _bucket_key(self, identifier: str, endpoint: str) -> tuple:
        return (identifier, endpoint)

    def _get_or_create_bucket(
        self, identifier: str, endpoint: str, limit: int
    ) -> Dict:
        key = self._bucket_key(identifier, endpoint)
        if key not in self._store:
            self._store[key] = {
                "tokens": float(limit),
                "last_refill": _unix_now(),
            }
        return self._store[key]

    def _refill_bucket(self, bucket: Dict, limit: int) -> None:
        """Add tokens proportional to elapsed time since last refill."""
        now = _unix_now()
        elapsed = now - bucket["last_refill"]
        refill_rate = limit / self._window  # tokens per second
        bucket["tokens"] = min(float(limit), bucket["tokens"] + elapsed * refill_rate)
        bucket["last_refill"] = now


# ---------------------------------------------------------------------------
# AuthMiddleware
# ---------------------------------------------------------------------------


class AuthMiddleware:
    """Authentication middleware that supports JWT Bearer tokens and API keys.

    It is framework-agnostic.  Wrap it in a thin adapter for Flask, FastAPI,
    Django, etc.

    Parameters
    ----------
    jwt_handler:
        Configured :class:`~auth.jwt_handler.JwtHandler` instance.
    api_key_handler:
        Configured :class:`~auth.jwt_handler.ApiKeyHandler` instance.
    rate_limiter:
        A :class:`RateLimiter` instance (or any object with a compatible
        interface).
    config:
        Optional dict with middleware settings:

        ``"require_auth"``  – bool, default ``True``.
        ``"rate_limit"``    – bool, enable rate limiting, default ``True``.
        ``"default_ttl"``   – int, fallback token TTL in seconds (default 900).
    """

    def __init__(
        self,
        jwt_handler: JwtHandler,
        api_key_handler: ApiKeyHandler,
        rate_limiter: RateLimiter,
        config: Optional[Dict] = None,
    ) -> None:
        self._jwt = jwt_handler
        self._api_keys = api_key_handler
        self._rate_limiter = rate_limiter
        self._config: Dict = config or {}
        self._require_auth: bool = self._config.get("require_auth", True)
        self._rate_limit_enabled: bool = self._config.get("rate_limit", True)

    # ------------------------------------------------------------------
    # Core authenticate method
    # ------------------------------------------------------------------

    def authenticate(self, request: Any) -> AuthContext:
        """Authenticate *request* and return an :class:`~auth.models.AuthContext`.

        Authentication order:
        1. ``Authorization: Bearer <jwt>`` header.
        2. ``X-API-Key: <raw_key>`` header.

        If ``config["require_auth"]`` is ``True`` (the default) and neither
        header is present, :class:`~auth.models.AuthenticationError` is raised.

        Parameters
        ----------
        request:
            Any object with a ``headers`` mapping and a ``remote_addr`` string.

        Returns
        -------
        AuthContext

        Raises
        ------
        AuthenticationError
            No valid credential found.
        RateLimitExceededError
            Request denied by the rate limiter.
        """
        headers: Dict = getattr(request, "headers", {}) or {}
        ip_address: str = getattr(request, "remote_addr", "unknown") or "unknown"
        endpoint: str = getattr(request, "path", "/") or "/"

        # ---- Rate limiting (before authentication to protect even auth endpoints) ----
        if self._rate_limit_enabled:
            status = self._rate_limiter.check_limit(ip_address, endpoint)
            if not status.allowed:
                raise RateLimitExceededError(rate_limit_status=status)

        # ---- JWT Bearer ----
        auth_header = headers.get("Authorization") or headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[len("Bearer "):]
            claims = self._jwt.validate_token(token)

            if self._rate_limit_enabled:
                self._rate_limiter.record_request(ip_address, endpoint)

            from datetime import datetime as _dt
            expires_at = _dt.fromtimestamp(claims.exp, tz=timezone.utc)
            return AuthContext(
                user_id=claims.sub,
                auth_method=AuthMethod.JWT,
                roles=claims.roles,
                token_id=claims.jti,
                expires_at=expires_at,
                ip_address=ip_address,
            )

        # ---- API Key ----
        api_key_header = headers.get("X-API-Key") or headers.get("x-api-key", "")
        if api_key_header:
            api_key = self._api_keys.validate_key(api_key_header)

            if self._rate_limit_enabled:
                self._rate_limiter.record_request(ip_address, endpoint)

            expires_at = api_key.expires_at or _utcnow().replace(
                year=9999, month=12, day=31
            )
            return AuthContext(
                user_id=api_key.owner_id,
                auth_method=AuthMethod.API_KEY,
                roles=[],  # API keys do not carry roles by default
                token_id=api_key.key_id,
                expires_at=expires_at,
                ip_address=ip_address,
            )

        # ---- No credential ----
        if self._require_auth:
            raise AuthenticationError(
                "No authentication credential found.  "
                "Provide an Authorization: Bearer <token> or X-API-Key: <key> header."
            )

        # If auth is not required, return an anonymous context
        from datetime import timedelta
        return AuthContext(
            user_id="anonymous",
            auth_method=AuthMethod.JWT,
            roles=[],
            token_id="",
            expires_at=_utcnow() + timedelta(seconds=self._config.get("default_ttl", 900)),
            ip_address=ip_address,
        )

    # ------------------------------------------------------------------
    # Role-based access control decorator
    # ------------------------------------------------------------------

    def require_roles(self, roles: List[str]) -> Callable:
        """Decorator factory that enforces role-based access control.

        Usage::

            @middleware.require_roles(["admin"])
            def admin_endpoint(request):
                ...

        The decorated function receives the original arguments plus the
        :class:`~auth.models.AuthContext` is available via the ``auth_context``
        kwarg if the decorated function accepts it.

        Parameters
        ----------
        roles:
            List of role strings.  The authenticated user must have ALL of
            the listed roles to proceed.

        Returns
        -------
        Callable
            A decorator.

        Raises
        ------
        AuthenticationError
            If the authenticated user lacks any of the required roles.
        """
        def decorator(func: Callable) -> Callable:
            @functools.wraps(func)
            def wrapper(request: Any, *args: Any, **kwargs: Any) -> Any:
                ctx = self.authenticate(request)
                missing = [r for r in roles if r not in ctx.roles]
                if missing:
                    raise AuthenticationError(
                        f"Insufficient permissions.  "
                        f"Required roles: {roles}.  "
                        f"User roles: {ctx.roles}.",
                        status_code=403,
                    )
                # Optionally inject the context
                import inspect
                sig = inspect.signature(func)
                if "auth_context" in sig.parameters:
                    kwargs["auth_context"] = ctx
                return func(request, *args, **kwargs)
            return wrapper
        return decorator

    # ------------------------------------------------------------------
    # Auth-method detection
    # ------------------------------------------------------------------

    def get_auth_method(self, request: Any) -> Optional[AuthMethod]:
        """Detect which authentication method the request is attempting to use.

        Does NOT perform full validation — useful for logging and metrics.

        Parameters
        ----------
        request:
            Any object with a ``headers`` mapping.

        Returns
        -------
        Optional[AuthMethod]
            The detected method, or ``None`` if no recognisable auth header
            is present.
        """
        headers: Dict = getattr(request, "headers", {}) or {}
        auth_header = headers.get("Authorization") or headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            return AuthMethod.JWT
        if headers.get("X-API-Key") or headers.get("x-api-key", ""):
            return AuthMethod.API_KEY
        if headers.get("Cookie") or headers.get("cookie", ""):
            # Heuristic: session cookie present
            return AuthMethod.SESSION
        return None
