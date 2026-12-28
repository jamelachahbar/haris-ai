"""Tests for A2A client with authentication support.

Covers:
1. Registry resolution (plain URL, object with auth, object without auth)
2. EntraIdCredentialService — client credentials & managed identity paths
3. End-to-end _call_agent with mocked auth
4. Live smoke test against deployed Haris (unauthenticated path)
"""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from a2a_server.auth import EntraIdCredentialService
from a2a_server.client import _resolve_agent, _get_a2a_agent_registry, call_a2a_agent


# =====================================================================
# 1. Registry resolution
# =====================================================================

class TestResolveAgent:
    def test_unknown_name_returns_none(self):
        url, auth = _resolve_agent("nonexistent", {})
        assert url is None
        assert auth is None

    def test_direct_url_returns_url_no_auth(self):
        url, auth = _resolve_agent("https://agent.example.com/a2a", {})
        assert url == "https://agent.example.com/a2a"
        assert auth is None

    def test_plain_string_entry(self):
        registry = {"scout": "https://scout.io/a2a"}
        url, auth = _resolve_agent("scout", registry)
        assert url == "https://scout.io/a2a"
        assert auth is None

    def test_object_entry_with_auth(self):
        registry = {
            "azurescout": {
                "url": "https://azurescout.contoso.com/a2a",
                "auth": {
                    "tenant_id": "tenant-abc",
                    "client_id": "client-123",
                    "client_secret_env": "SCOUT_SECRET",
                    "scope": "api://scout/.default",
                },
            }
        }
        url, auth = _resolve_agent("azurescout", registry)
        assert url == "https://azurescout.contoso.com/a2a"
        assert auth["tenant_id"] == "tenant-abc"
        assert auth["scope"] == "api://scout/.default"

    def test_object_entry_without_auth(self):
        registry = {"bot": {"url": "https://bot.io/a2a"}}
        url, auth = _resolve_agent("bot", registry)
        assert url == "https://bot.io/a2a"
        assert auth is None

    def test_object_entry_missing_url(self):
        registry = {"bad": {"auth": {"tenant_id": "t"}}}
        url, auth = _resolve_agent("bad", registry)
        assert url is None

    def test_non_url_non_registry_returns_none(self):
        url, auth = _resolve_agent("not-a-url", {"other": "https://x.com"})
        assert url is None


# =====================================================================
# 2. Registry env var parsing
# =====================================================================

class TestGetRegistry:
    def test_empty_env(self):
        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": "{}"}, clear=False):
            assert _get_a2a_agent_registry() == {}

    def test_invalid_json(self):
        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": "not-json"}, clear=False):
            assert _get_a2a_agent_registry() == {}

    def test_non_dict_json(self):
        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": '["a","b"]'}, clear=False):
            assert _get_a2a_agent_registry() == {}

    def test_valid_registry(self):
        val = '{"scout": "https://scout.io/a2a"}'
        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": val}, clear=False):
            reg = _get_a2a_agent_registry()
            assert reg == {"scout": "https://scout.io/a2a"}


# =====================================================================
# 3. EntraIdCredentialService
# =====================================================================

class TestEntraIdCredentialService:
    def test_no_scope_returns_none(self):
        svc = EntraIdCredentialService({"tenant_id": "t", "client_id": "c"})
        result = asyncio.run(svc.get_credentials("bearer", None))
        assert result is None

    @patch("a2a_server.auth.ClientSecretCredential")
    def test_client_credentials_flow(self, mock_cred_cls):
        mock_token = MagicMock()
        mock_token.token = "fake-jwt-token-12345"
        mock_cred_cls.return_value.get_token.return_value = mock_token

        svc = EntraIdCredentialService({
            "tenant_id": "tenant-abc",
            "client_id": "client-123",
            "client_secret_env": "TEST_SECRET",
            "scope": "api://remote-app/.default",
        })

        with patch.dict(os.environ, {"TEST_SECRET": "super-secret"}, clear=False):
            token = asyncio.run(svc.get_credentials("oauth2", None))

        assert token == "fake-jwt-token-12345"
        mock_cred_cls.assert_called_once_with(
            tenant_id="tenant-abc",
            client_id="client-123",
            client_secret="super-secret",
        )
        mock_cred_cls.return_value.get_token.assert_called_once_with(
            "api://remote-app/.default"
        )

    @patch("a2a_server.auth.ManagedIdentityCredential")
    def test_managed_identity_flow(self, mock_mi_cls):
        mock_token = MagicMock()
        mock_token.token = "mi-token-xyz"
        mock_mi_cls.return_value.get_token.return_value = mock_token

        svc = EntraIdCredentialService({
            "use_managed_identity": True,
            "scope": "api://internal/.default",
        })

        token = asyncio.run(svc.get_credentials("bearer", None))

        assert token == "mi-token-xyz"
        mock_mi_cls.assert_called_once_with(client_id=None)

    @patch("a2a_server.auth.ManagedIdentityCredential")
    def test_managed_identity_with_client_id(self, mock_mi_cls):
        mock_token = MagicMock()
        mock_token.token = "mi-uai-token"
        mock_mi_cls.return_value.get_token.return_value = mock_token

        svc = EntraIdCredentialService({
            "use_managed_identity": True,
            "managed_identity_client_id": "uai-guid-456",
            "scope": "api://internal/.default",
        })

        asyncio.run(svc.get_credentials("bearer", None))
        mock_mi_cls.assert_called_once_with(client_id="uai-guid-456")

    def test_incomplete_client_credentials_returns_none(self):
        svc = EntraIdCredentialService({
            "tenant_id": "t",
            # missing client_id and secret
            "scope": "api://x/.default",
        })
        token = asyncio.run(svc.get_credentials("bearer", None))
        assert token is None

    @patch("a2a_server.auth.ClientSecretCredential")
    def test_credential_cached_on_second_call(self, mock_cred_cls):
        mock_token = MagicMock()
        mock_token.token = "cached-token"
        mock_cred_cls.return_value.get_token.return_value = mock_token

        svc = EntraIdCredentialService({
            "tenant_id": "t",
            "client_id": "c",
            "client_secret_env": "CACHE_TEST",
            "scope": "api://x/.default",
        })

        with patch.dict(os.environ, {"CACHE_TEST": "secret"}, clear=False):
            asyncio.run(svc.get_credentials("a", None))
            asyncio.run(svc.get_credentials("b", None))

        # Credential object created only once (cached)
        mock_cred_cls.assert_called_once()
        # But get_token called twice
        assert mock_cred_cls.return_value.get_token.call_count == 2


# =====================================================================
# 4. call_a2a_agent integration (mocked network)
# =====================================================================

class TestCallA2AAgent:
    def test_unknown_agent_returns_error(self):
        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": "{}"}, clear=False):
            result = call_a2a_agent("nonexistent", "hello")
            assert "Unknown agent" in result

    @patch("a2a_server.client._call_agent")
    def test_direct_url_no_auth(self, mock_ca):
        async def fake_call(url, msg, auth=None):
            return "Hello from remote!"

        mock_ca.side_effect = fake_call

        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": "{}"}, clear=False):
            result = call_a2a_agent("https://other.com/a2a", "hi")
            assert result == "Hello from remote!"
            mock_ca.assert_called_once_with(
                "https://other.com/a2a", "hi", None
            )

    @patch("a2a_server.client._call_agent")
    def test_registry_agent_with_auth(self, mock_ca):
        async def fake_call(url, msg, auth=None):
            assert auth is not None
            assert auth["tenant_id"] == "t1"
            return "Authenticated response"

        mock_ca.side_effect = fake_call

        registry = '{"scout": {"url": "https://scout.io/a2a", "auth": {"tenant_id": "t1", "scope": "api://x/.default"}}}'
        with patch.dict(os.environ, {"A2A_AGENT_REGISTRY": registry}, clear=False):
            result = call_a2a_agent("scout", "check compliance")
            assert result == "Authenticated response"


# =====================================================================
# 5. Live smoke test — calls deployed Haris (no auth required)
# =====================================================================

HARIS_URL = os.getenv("HARIS_LIVE_A2A_URL", "")


@pytest.mark.live
class TestLiveA2A:
    """Run with HARIS_LIVE_A2A_URL set: pytest test_a2a_auth.py -m live -v"""

    def test_haris_self_call_no_auth(self):
        """Haris calls itself via A2A (unauthenticated) — proves the full
        client pipeline works end-to-end."""
        if not HARIS_URL:
            pytest.skip("Set HARIS_LIVE_A2A_URL to an authorized test endpoint")
        result = call_a2a_agent(HARIS_URL, "What can you do?")
        assert "(no response)" not in result
        assert "failed" not in result.lower()
        # Haris should mention something about FinOps/Azure/cost
        assert any(
            word in result.lower()
            for word in ["finops", "azure", "cost", "haris", "optim"]
        ), f"Unexpected response: {result[:200]}"
        print(f"\n✅ Live response ({len(result)} chars): {result[:300]}...")


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
