"""Tests for Entra ID bearer token validation and the auth-mode dispatcher."""

from __future__ import annotations

import contextvars
import time
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from auth import entra_auth
from auth.dependencies import get_current_user, get_optional_user
from auth.models import UserSession
from services.owner_context import current_auth_source, current_owner_id, current_tenant_id, owner_context

TENANT_ID = "11111111-1111-1111-1111-111111111111"
CLIENT_ID = "22222222-2222-2222-2222-222222222222"
AUDIENCE = f"api://{CLIENT_ID}"
ISSUER = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"
USER_OID = "33333333-3333-3333-3333-333333333333"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _StubJWKSClient:
    """Stands in for PyJWKClient so tests never touch the network."""

    def __init__(self, key):
        self._key = key

    def get_signing_key_from_jwt(self, token):  # noqa: ARG002 - signature match
        class _Key:
            key = self._key.public_key()

        return _Key()


@pytest.fixture(autouse=True)
def _entra_config(monkeypatch, signing_key):
    monkeypatch.setattr(entra_auth, "ENTRA_TENANT_ID", TENANT_ID)
    monkeypatch.setattr(entra_auth, "ENTRA_API_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(entra_auth, "ENTRA_API_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(entra_auth, "ENTRA_REQUIRED_ROLE", "Haris.User")
    monkeypatch.setattr(entra_auth, "get_jwks_client", lambda: _StubJWKSClient(signing_key))
    yield
    entra_auth.reset_jwks_client()


def make_token(signing_key, **overrides) -> str:
    now = int(time.time())
    claims = {
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
        "oid": USER_OID,
        "tid": TENANT_ID,
        "preferred_username": "someone@example.com",
        "roles": ["Haris.User"],
    }
    claims.update(overrides)
    return jwt.encode(claims, signing_key, algorithm="RS256")


class TestDecodeToken:
    def test_valid_token_returns_claims(self, signing_key):
        claims = entra_auth.decode_token(make_token(signing_key))
        assert claims["oid"] == USER_OID
        assert claims["tid"] == TENANT_ID

    def test_expired_token_rejected(self, signing_key):
        now = int(time.time())
        token = make_token(signing_key, exp=now - 60, iat=now - 3600, nbf=now - 3600)
        with pytest.raises(entra_auth.EntraAuthError, match="expired"):
            entra_auth.decode_token(token)

    def test_wrong_audience_rejected(self, signing_key):
        token = make_token(signing_key, aud="api://someone-else")
        with pytest.raises(entra_auth.EntraAuthError, match="audience"):
            entra_auth.decode_token(token)

    def test_wrong_issuer_rejected(self, signing_key):
        token = make_token(signing_key, iss="https://login.microsoftonline.com/other/v2.0")
        with pytest.raises(entra_auth.EntraAuthError, match="issuer"):
            entra_auth.decode_token(token)

    def test_bare_client_id_audience_accepted(self, signing_key):
        """Callers may request the token by client id rather than App ID URI."""
        claims = entra_auth.decode_token(make_token(signing_key, aud=CLIENT_ID))
        assert claims["oid"] == USER_OID

    def test_signature_from_another_key_rejected(self, signing_key):
        impostor = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = make_token(impostor)
        with pytest.raises(entra_auth.EntraAuthError):
            entra_auth.decode_token(token)


class TestClaimsToSession:
    @pytest.mark.parametrize("delegated", [False, True])
    def test_only_verified_delegated_bearer_can_manage_mcp(self, signing_key, monkeypatch, delegated):
        from auth.mcp_admin import admin_status
        from core import config

        monkeypatch.setattr(config, "ENTRA_TENANT_ID", TENANT_ID)
        token = make_token(signing_key, **({"scp": "access_as_user"} if delegated else {}))
        user = entra_auth.authenticate_bearer_token(token)
        assert admin_status(user)[0] is delegated
        restored = UserSession.model_validate(user.model_dump())
        assert admin_status(restored)[0] is False

    def test_maps_oid_to_user_id(self, signing_key):
        session = entra_auth.claims_to_session(entra_auth.decode_token(make_token(signing_key)))
        assert session.user_id == USER_OID
        assert session.tenant_id == TENANT_ID
        assert session.username == "someone@example.com"

    def test_missing_role_is_authorization_error(self, signing_key):
        claims = entra_auth.decode_token(make_token(signing_key, roles=["Some.Other.Role"]))
        with pytest.raises(entra_auth.EntraAuthorizationError):
            entra_auth.claims_to_session(claims)

    def test_absent_roles_claim_is_authorization_error(self, signing_key):
        token = make_token(signing_key)
        claims = entra_auth.decode_token(token)
        claims.pop("roles", None)
        with pytest.raises(entra_auth.EntraAuthorizationError):
            entra_auth.claims_to_session(claims)

    def test_role_check_skipped_when_not_configured(self, signing_key, monkeypatch):
        monkeypatch.setattr(entra_auth, "ENTRA_REQUIRED_ROLE", "")
        claims = entra_auth.decode_token(make_token(signing_key, roles=[]))
        assert entra_auth.claims_to_session(claims).user_id == USER_OID

    def test_sub_is_not_used_as_user_id(self, signing_key):
        """oid must win over sub; sub is per-application and would orphan data."""
        claims = entra_auth.decode_token(make_token(signing_key, sub="a-different-value"))
        assert entra_auth.claims_to_session(claims).user_id == USER_OID


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/protected")
    async def protected(user: UserSession = Depends(get_current_user)):
        return {
            "user_id": user.user_id,
            "owner_id": current_owner_id(),
            "tenant_id": current_tenant_id(),
        }

    @app.get("/optional")
    async def optional(user: UserSession | None = Depends(get_optional_user)):
        # Mirrors /api/auth/check, which the UI polls before every message send.
        if not user:
            return {"authenticated": False}
        return {"authenticated": True, "user_id": user.user_id}

    @app.get("/stream")
    async def stream(user: UserSession = Depends(get_current_user)):
        from fastapi.responses import StreamingResponse

        async def generate():
            # The agent turn — and every memory write — runs here, after the
            # response has started. If the ContextVar set in the dependency does
            # not survive into this generator, reads hit the user's partition
            # while writes land in "default" with no error raised anywhere.
            yield current_owner_id()

        return StreamingResponse(generate(), media_type="text/plain")

    return app


@pytest.fixture
def client(monkeypatch):
    import core.config as config

    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", False)
    return TestClient(_app())


class TestDispatcher:
    def test_valid_bearer_token_authenticates(self, client, signing_key):
        response = client.get(
            "/protected",
            headers={"Authorization": f"Bearer {make_token(signing_key)}"},
        )
        assert response.status_code == 200
        assert response.json()["user_id"] == USER_OID

    def test_missing_credential_is_401(self, client):
        assert client.get("/protected").status_code == 401

    def test_malformed_token_is_401(self, client):
        response = client.get("/protected", headers={"Authorization": "Bearer not-a-jwt"})
        assert response.status_code == 401

    def test_missing_role_is_403_not_401(self, client, signing_key):
        """A valid token without the role is an authorization failure, so re-auth won't help."""
        token = make_token(signing_key, roles=[])
        response = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 403


def test_password_login_is_refused_in_entra_only_mode(monkeypatch):
    import core.config as config
    from api.auth_routes import router

    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", False)
    app = FastAPI()
    app.include_router(router)
    response = TestClient(app).post("/api/auth/login", json={"username": "admin", "password": "x"})
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


class TestOptionalUser:
    """Covers /api/auth/check, which the UI polls before every message send."""

    def test_bearer_token_reports_authenticated(self, client, signing_key):
        response = client.get(
            "/optional",
            headers={"Authorization": f"Bearer {make_token(signing_key)}"},
        )
        assert response.json() == {"authenticated": True, "user_id": USER_OID}, (
            "a cookie-only check here reports Entra users as signed out and blocks chat"
        )

    def test_no_credential_reports_unauthenticated(self, client):
        assert client.get("/optional").json() == {"authenticated": False}

    def test_invalid_token_reports_unauthenticated_without_raising(self, client):
        response = client.get("/optional", headers={"Authorization": "Bearer nope"})
        assert response.status_code == 200
        assert response.json() == {"authenticated": False}


class TestOwnerContext:
    @pytest.mark.asyncio
    async def test_auth_source_follows_verified_identity_and_resets_on_failure(self, monkeypatch, signing_key):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from fastapi import Request

        from auth import dependencies
        from core import config
        from services.owner_context import has_current_owner_context

        monkeypatch.setattr(config, "AUTH_DISABLED", False)
        monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
        monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
        password_user = UserSession(user_id=USER_OID, username="local",
                                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
        store = SimpleNamespace(get_session=AsyncMock(return_value=password_user))
        monkeypatch.setattr(dependencies, "get_session_store", lambda: store)
        cookie = (b"cookie", b"session_id=valid-cookie")
        bearer = (b"authorization", f"Bearer {make_token(signing_key)}".encode())
        await get_current_user(Request({"type": "http", "headers": [cookie]}))
        assert current_auth_source() == "password"
        await get_current_user(Request({"type": "http", "headers": [cookie, bearer]}))
        store.get_session.assert_awaited_once()
        with owner_context(USER_OID, TENANT_ID):
            assert current_auth_source() == "entra"
            with owner_context("other-owner", TENANT_ID):
                assert current_auth_source() is None
            with owner_context(USER_OID, "other-tenant"):
                assert current_auth_source() is None
        assert current_auth_source() == "entra"
        assert await get_optional_user(Request({"type": "http", "headers": []})) is None
        assert current_auth_source() is None
        assert not has_current_owner_context()
        monkeypatch.setattr(config, "AUTH_DISABLED", True)
        await get_current_user(Request({"type": "http", "headers": []}))
        assert current_auth_source() == "demo"

    def test_owner_bound_to_token_oid(self, client, signing_key):
        response = client.get(
            "/protected",
            headers={"Authorization": f"Bearer {make_token(signing_key)}"},
        )
        body = response.json()
        assert body["owner_id"] == USER_OID, "Cosmos writes would land in the wrong partition"
        assert body["tenant_id"] == TENANT_ID

    def test_owner_survives_into_streaming_response(self, client, signing_key):
        """Guards the silent-data-loss case: writes during streaming must stay in-partition."""
        response = client.get(
            "/stream",
            headers={"Authorization": f"Bearer {make_token(signing_key)}"},
        )
        assert response.status_code == 200
        assert response.text == USER_OID, (
            "ContextVar did not propagate into the StreamingResponse generator; "
            "memory written during an agent turn would silently go to the default partition"
        )

    def test_distinct_users_get_distinct_owners(self, client, signing_key):
        other_oid = "44444444-4444-4444-4444-444444444444"
        first = client.get(
            "/protected",
            headers={"Authorization": f"Bearer {make_token(signing_key)}"},
        ).json()
        second = client.get(
            "/protected",
            headers={"Authorization": f"Bearer {make_token(signing_key, oid=other_oid)}"},
        ).json()
        assert first["owner_id"] == USER_OID
        assert second["owner_id"] == other_oid


class TestOwnerCrossesThreadBoundary:
    """The agent turn runs in a threading.Thread, which starts with an empty context.

    An async-generator test passes here regardless, because generators inherit the
    caller's context — it was exactly that false confidence that let session
    messages ship to the default partition while the request itself was attributed
    correctly.
    """

    def test_raw_thread_loses_the_owner(self):
        import threading

        from services.owner_context import set_current_owner

        seen: list[str] = []

        def body():
            set_current_owner("owner-abc", "tenant-abc")
            t = threading.Thread(target=lambda: seen.append(current_owner_id()))
            t.start()
            t.join()

        # Run in a copied context so set_current_owner cannot leak into later tests.
        contextvars.copy_context().run(body)

        assert seen == ["default"], (
            "if a bare thread ever inherits context, the copy_context() calls in "
            "agent_runner are redundant and this test should be removed"
        )

    def test_copied_context_carries_the_owner_into_a_thread(self):
        import threading

        from services.owner_context import set_current_owner

        seen: list[str] = []

        def body():
            set_current_owner("owner-abc", "tenant-abc")
            # Mirrors how agent_runner starts its per-request threads.
            ctx = contextvars.copy_context()
            t = threading.Thread(target=lambda: ctx.run(lambda: seen.append(current_owner_id())))
            t.start()
            t.join()

        contextvars.copy_context().run(body)

        assert seen == ["owner-abc"], (
            "agent turns write sessions, messages and memory from this thread; "
            "losing the owner sends them to the default partition with no error"
        )
