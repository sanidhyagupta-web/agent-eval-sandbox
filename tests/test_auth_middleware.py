"""
tests/test_auth_middleware.py

Unit tests for the JWT / API-key authentication middleware and rate limiter.

Only *success* paths are tested here.  Failure / rejection paths (expired
tokens, revoked tokens, malformed tokens, missing headers, penalty box, etc.)
are intentionally omitted from this file.

Run with:
    pytest tests/test_auth_middleware.py -v
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from auth.jwt_handler import ApiKeyHandler, JwtHandler
from auth.middleware import AuthMiddleware, RateLimiter
from auth.models import (
    ApiKey,
    AuthContext,
    AuthMethod,
    JwtClaims,
    RateLimitStatus,
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

SECRET = "super-secret-test-key-do-not-use-in-production"
USER_ID = "user-test-001"
ROLES = ["user", "reader"]
SCOPE = "read write"


def make_jwt_handler(**kwargs) -> JwtHandler:
    """Create a JwtHandler with a short TTL suitable for tests."""
    defaults = dict(
        secret_key=SECRET,
        algorithm="HS256",
        access_token_ttl=900,
        refresh_token_ttl=86400,
    )
    defaults.update(kwargs)
    return JwtHandler(**defaults)


def make_api_key_handler() -> ApiKeyHandler:
    return ApiKeyHandler()


def make_rate_limiter(limit: int = 100, window: int = 60) -> RateLimiter:
    return RateLimiter(config={"default_limit": limit, "window_seconds": window})


def make_middleware(
    jwt_handler: Optional[JwtHandler] = None,
    api_key_handler: Optional[ApiKeyHandler] = None,
    rate_limiter: Optional[RateLimiter] = None,
) -> AuthMiddleware:
    jh = jwt_handler or make_jwt_handler()
    ak = api_key_handler or make_api_key_handler()
    rl = rate_limiter or make_rate_limiter()
    return AuthMiddleware(jh, ak, rl, config={"require_auth": True, "rate_limit": False})


def make_request(
    bearer: Optional[str] = None,
    api_key: Optional[str] = None,
    ip: str = "127.0.0.1",
    path: str = "/api/test",
) -> MagicMock:
    """Build a minimal mock request object."""
    headers: Dict[str, str] = {}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if api_key:
        headers["X-API-Key"] = api_key
    req = MagicMock()
    req.headers = headers
    req.remote_addr = ip
    req.path = path
    return req


# ---------------------------------------------------------------------------
# 1. Valid JWT authenticates successfully
# ---------------------------------------------------------------------------


class TestValidJwtAuthenticates:
    """test_valid_jwt_authenticates: a valid token produces a correct AuthContext."""

    def test_valid_jwt_authenticates(self):
        jh = make_jwt_handler()
        token = jh.create_access_token(USER_ID, ROLES, SCOPE)
        middleware = make_middleware(jwt_handler=jh)

        request = make_request(bearer=token)
        ctx: AuthContext = middleware.authenticate(request)

        assert ctx is not None
        assert isinstance(ctx, AuthContext)
        assert ctx.user_id == USER_ID
        assert ctx.auth_method == AuthMethod.JWT
        assert set(ctx.roles) == set(ROLES)
        assert ctx.token_id  # non-empty jti
        assert isinstance(ctx.expires_at, datetime)
        assert ctx.ip_address == "127.0.0.1"

    def test_auth_context_roles_match_token_roles(self):
        """Roles embedded in the token are faithfully returned in AuthContext."""
        jh = make_jwt_handler()
        roles = ["admin", "editor", "viewer"]
        token = jh.create_access_token(USER_ID, roles, SCOPE)
        middleware = make_middleware(jwt_handler=jh)

        ctx = middleware.authenticate(make_request(bearer=token))

        assert sorted(ctx.roles) == sorted(roles)

    def test_auth_context_expires_at_is_future(self):
        """The expiry in the AuthContext should be in the future."""
        jh = make_jwt_handler(access_token_ttl=900)
        token = jh.create_access_token(USER_ID, ROLES, SCOPE)
        middleware = make_middleware(jwt_handler=jh)

        ctx = middleware.authenticate(make_request(bearer=token))

        assert ctx.expires_at > datetime.now(tz=timezone.utc)


# ---------------------------------------------------------------------------
# 2. Valid API key authenticates successfully
# ---------------------------------------------------------------------------


class TestValidApiKeyAuthenticates:
    """test_valid_api_key_authenticates: valid key returns ApiKey with correct scopes."""

    def test_valid_api_key_authenticates(self):
        ak = make_api_key_handler()
        raw_key, key_record = ak.generate_key("owner-001", ["read", "write"])
        middleware = make_middleware(api_key_handler=ak)

        request = make_request(api_key=raw_key)
        ctx: AuthContext = middleware.authenticate(request)

        assert ctx is not None
        assert ctx.user_id == "owner-001"
        assert ctx.auth_method == AuthMethod.API_KEY
        assert ctx.token_id == key_record.key_id

    def test_validated_api_key_has_correct_scopes(self):
        """The ApiKey record returned by validate_key has the correct scopes."""
        ak = make_api_key_handler()
        raw_key, _ = ak.generate_key("owner-002", ["read", "admin"])

        validated: ApiKey = ak.validate_key(raw_key)

        assert "read" in validated.scopes
        assert "admin" in validated.scopes

    def test_api_key_last_used_updated_after_validation(self):
        """``last_used`` is populated after a successful validation."""
        ak = make_api_key_handler()
        raw_key, record = ak.generate_key("owner-003", ["read"])
        assert record.last_used is None

        ak.validate_key(raw_key)

        assert record.last_used is not None
        assert isinstance(record.last_used, datetime)


# ---------------------------------------------------------------------------
# 3. Rate limiter allows normal traffic
# ---------------------------------------------------------------------------


class TestRateLimitAllowsNormalTraffic:
    """test_rate_limit_allows_normal_traffic: 5 requests under a limit of 100 are all allowed."""

    def test_five_requests_all_allowed(self):
        rl = make_rate_limiter(limit=100, window=60)

        for i in range(5):
            status: RateLimitStatus = rl.check_limit("user-001", "/api/resource")
            rl.record_request("user-001", "/api/resource")
            assert status.allowed is True, f"Request {i + 1} was unexpectedly denied"

    def test_status_fields_are_populated(self):
        """RateLimitStatus carries sensible values."""
        rl = make_rate_limiter(limit=100, window=60)
        status = rl.check_limit("user-002", "/api/resource")

        assert status.limit == 100
        assert status.remaining <= 100
        assert status.remaining >= 0
        assert isinstance(status.reset_at, datetime)
        assert status.retry_after_seconds is None  # allowed request has no retry


# ---------------------------------------------------------------------------
# 4. Access token create and validate — claims match
# ---------------------------------------------------------------------------


class TestAccessTokenCreateAndValidate:
    """test_access_token_create_and_validate: decoded claims match the inputs."""

    def test_claims_round_trip(self):
        jh = make_jwt_handler()
        token = jh.create_access_token(USER_ID, ROLES, SCOPE)
        claims: JwtClaims = jh.validate_token(token)

        assert claims.sub == USER_ID
        assert sorted(claims.roles) == sorted(ROLES)
        assert claims.scope == SCOPE
        assert claims.jti  # non-empty

    def test_claims_exp_in_future(self):
        jh = make_jwt_handler(access_token_ttl=900)
        token = jh.create_access_token(USER_ID, ROLES, SCOPE)
        claims = jh.validate_token(token)

        assert claims.exp > int(time.time())

    def test_claims_iat_is_recent(self):
        before = int(time.time())
        jh = make_jwt_handler()
        token = jh.create_access_token(USER_ID, ROLES, SCOPE)
        after = int(time.time())
        claims = jh.validate_token(token)

        assert before <= claims.iat <= after

    def test_extra_claims_preserved(self):
        jh = make_jwt_handler()
        token = jh.create_access_token(
            USER_ID, ROLES, SCOPE, extra_claims={"tenant": "acme"}
        )
        raw = jh._decode_without_verification(token)
        assert raw.get("tenant") == "acme"


# ---------------------------------------------------------------------------
# 5. Refresh token works — returns new access token
# ---------------------------------------------------------------------------


class TestRefreshTokenWorks:
    """test_refresh_token_works: refresh token → new access token is returned."""

    def test_refresh_returns_new_access_token(self):
        jh = make_jwt_handler()
        refresh_token = jh.create_refresh_token(USER_ID)
        new_access, new_refresh = jh.refresh_access_token(refresh_token)

        assert new_access
        assert new_refresh
        assert new_access != refresh_token

    def test_new_access_token_is_valid(self):
        jh = make_jwt_handler()
        refresh_token = jh.create_refresh_token(USER_ID)
        new_access, _ = jh.refresh_access_token(refresh_token)

        # The refreshed access token should decode without error
        raw = jh._decode_without_verification(new_access)
        assert raw.get("sub") == USER_ID

    def test_old_refresh_token_is_revoked_after_rotation(self):
        """After refresh, the original refresh token's jti must be revoked."""
        jh = make_jwt_handler()
        refresh_token = jh.create_refresh_token(USER_ID)
        old_raw = jh._decode_without_verification(refresh_token)
        old_jti = old_raw.get("jti")

        jh.refresh_access_token(refresh_token)

        assert jh.is_revoked(old_jti)

    def test_new_refresh_token_is_different(self):
        jh = make_jwt_handler()
        refresh_token = jh.create_refresh_token(USER_ID)
        _, new_refresh = jh.refresh_access_token(refresh_token)

        assert new_refresh != refresh_token


# ---------------------------------------------------------------------------
# 6. API key scope check — has_scope returns True for matching scope
# ---------------------------------------------------------------------------


class TestApiKeyScopeCheck:
    """test_api_key_scope_check: key with scope 'read' → has_scope('read') = True."""

    def test_has_scope_returns_true_for_matching_scope(self):
        ak = make_api_key_handler()
        _, key_record = ak.generate_key("owner-010", ["read"])

        assert ApiKeyHandler.has_scope(key_record, "read") is True

    def test_has_scope_multiple_scopes(self):
        ak = make_api_key_handler()
        _, key_record = ak.generate_key("owner-011", ["read", "write", "delete"])

        assert ApiKeyHandler.has_scope(key_record, "read") is True
        assert ApiKeyHandler.has_scope(key_record, "write") is True
        assert ApiKeyHandler.has_scope(key_record, "delete") is True

    def test_wildcard_scope_grants_everything(self):
        ak = make_api_key_handler()
        _, key_record = ak.generate_key("owner-012", ["*"])

        assert ApiKeyHandler.has_scope(key_record, "read") is True
        assert ApiKeyHandler.has_scope(key_record, "any_scope") is True


# ---------------------------------------------------------------------------
# 7. require_roles decorator allows requests when user has required role
# ---------------------------------------------------------------------------


class TestRequireRolesDecoratorAllows:
    """test_require_roles_decorator_allows: user with role 'admin' passes decorated endpoint."""

    def test_admin_user_passes_admin_endpoint(self):
        jh = make_jwt_handler()
        token = jh.create_access_token(USER_ID, ["admin", "user"], SCOPE)
        middleware = make_middleware(jwt_handler=jh)

        @middleware.require_roles(["admin"])
        def protected_endpoint(request):
            return "OK"

        request = make_request(bearer=token)
        result = protected_endpoint(request)

        assert result == "OK"

    def test_user_with_multiple_roles_passes_single_role_check(self):
        jh = make_jwt_handler()
        token = jh.create_access_token(USER_ID, ["admin", "editor", "viewer"], SCOPE)
        middleware = make_middleware(jwt_handler=jh)

        @middleware.require_roles(["editor"])
        def editor_endpoint(request):
            return "editor-content"

        result = editor_endpoint(make_request(bearer=token))
        assert result == "editor-content"

    def test_decorator_injects_auth_context_when_accepted(self):
        """If the decorated function declares an ``auth_context`` param, it is injected."""
        jh = make_jwt_handler()
        token = jh.create_access_token(USER_ID, ["admin"], SCOPE)
        middleware = make_middleware(jwt_handler=jh)

        received_ctx = {}

        @middleware.require_roles(["admin"])
        def endpoint_with_context(request, auth_context=None):
            received_ctx["ctx"] = auth_context
            return "ok"

        endpoint_with_context(make_request(bearer=token))

        assert "ctx" in received_ctx
        assert received_ctx["ctx"] is not None
        assert received_ctx["ctx"].user_id == USER_ID


# ---------------------------------------------------------------------------
# 8. API key generation — raw key is returned (only once)
# ---------------------------------------------------------------------------


class TestApiKeyGeneration:
    """test_api_key_generation: generate_key returns a raw key (shown once)."""

    def test_generate_key_returns_raw_key_and_record(self):
        ak = make_api_key_handler()
        raw_key, record = ak.generate_key("owner-020", ["read"])

        assert raw_key  # non-empty string
        assert isinstance(raw_key, str)
        assert record is not None
        assert isinstance(record, ApiKey)

    def test_raw_key_not_stored_in_record(self):
        """The record must NOT contain the plaintext secret."""
        ak = make_api_key_handler()
        raw_key, record = ak.generate_key("owner-021", ["read"])

        assert raw_key not in (record.key_hash, record.key_id, record.owner_id)
        assert record.key_hash != raw_key  # hash is different from raw key

    def test_raw_key_has_expected_prefix(self):
        ak = make_api_key_handler()
        raw_key, _ = ak.generate_key("owner-022", ["read"])

        assert raw_key.startswith("sk_")

    def test_generated_keys_are_unique(self):
        ak = make_api_key_handler()
        keys = set()
        for _ in range(10):
            raw_key, _ = ak.generate_key("owner-023", ["read"])
            keys.add(raw_key)

        assert len(keys) == 10  # all unique

    def test_key_record_has_correct_owner_and_scopes(self):
        ak = make_api_key_handler()
        _, record = ak.generate_key("owner-024", ["read", "write"])

        assert record.owner_id == "owner-024"
        assert "read" in record.scopes
        assert "write" in record.scopes
        assert record.revoked is False

    def test_raw_key_can_be_validated_immediately(self):
        """The raw key returned at generation time should validate successfully."""
        ak = make_api_key_handler()
        raw_key, original_record = ak.generate_key("owner-025", ["read"])

        validated = ak.validate_key(raw_key)

        assert validated.key_id == original_record.key_id
        assert validated.owner_id == "owner-025"


# ---------------------------------------------------------------------------
# 9. Rate limiter returns correct remaining count
# ---------------------------------------------------------------------------


class TestRateLimiterReturnsRemaining:
    """test_rate_limiter_returns_remaining: after 3 requests out of 10, remaining = 7."""

    def test_remaining_decreases_with_each_request(self):
        rl = RateLimiter(config={"default_limit": 10, "window_seconds": 60})
        identifier = "user-rate-test-001"
        endpoint = "/api/v1/items"

        for i in range(3):
            status_before = rl.check_limit(identifier, endpoint)
            rl.record_request(identifier, endpoint)

        status_after: RateLimitStatus = rl.check_limit(identifier, endpoint)

        assert status_after.allowed is True
        assert status_after.remaining == 7
        assert status_after.limit == 10

    def test_remaining_starts_at_limit(self):
        rl = RateLimiter(config={"default_limit": 10, "window_seconds": 60})
        status = rl.check_limit("fresh-user", "/api/v1/items")

        assert status.remaining == 10
        assert status.limit == 10
        assert status.allowed is True

    def test_usage_counter_matches_requests_made(self):
        rl = RateLimiter(config={"default_limit": 10, "window_seconds": 60})
        identifier = "user-usage-test"
        endpoint = "/api/resource"

        for _ in range(3):
            rl.record_request(identifier, endpoint)

        usage = rl.get_current_usage(identifier, endpoint)
        assert usage == 3

    def test_reset_clears_usage(self):
        rl = RateLimiter(config={"default_limit": 10, "window_seconds": 60})
        identifier = "user-reset-test"
        endpoint = "/api/resource"

        for _ in range(5):
            rl.record_request(identifier, endpoint)

        rl.reset_limit(identifier)
        usage = rl.get_current_usage(identifier, endpoint)
        assert usage == 0
