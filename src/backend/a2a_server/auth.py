"""Entra ID credential service for cross-tenant A2A authentication.

Implements the ``CredentialService`` interface from the A2A SDK so that
outbound A2A calls can carry a Bearer token obtained via:

* **Client credentials flow** — for cross-tenant service-to-service auth.
* **Managed Identity** — for same-tenant Azure workloads (Container Apps,
  App Service, VMs, etc.) without secrets.

Registry format (``A2A_AGENT_REGISTRY`` env var)
------------------------------------------------
Each agent entry can be a plain URL string (no auth) or an object::

    {
      "azurescout": {
        "url": "https://azurescout.example.com/a2a",
        "auth": {
          "tenant_id": "remote-tenant-guid",
          "client_id": "your-app-registration-client-id",
          "client_secret_env": "AZURESCOUT_CLIENT_SECRET",
          "scope": "api://azurescout-app-id/.default"
        }
      },
      "internal-bot": {
        "url": "https://internal-bot.example.com/a2a",
        "auth": {
          "use_managed_identity": true,
          "scope": "api://internal-bot-app-id/.default"
        }
      },
      "open-agent": "https://open-agent.example.com/a2a"
    }
"""

from __future__ import annotations

import logging
import os
from typing import Any

from a2a.client import ClientCallContext
from a2a.client.auth import CredentialService
from azure.identity import ClientSecretCredential, ManagedIdentityCredential

logger = logging.getLogger(__name__)


class EntraIdCredentialService(CredentialService):
    """Provides Entra ID tokens for A2A calls requiring authentication.

    The service caches ``TokenCredential`` instances per scope to avoid
    re-creating them on every request.  Token caching / refresh is handled
    internally by ``azure-identity``.
    """

    def __init__(self, auth_config: dict[str, Any]) -> None:
        self._auth_config = auth_config
        self._credential: ClientSecretCredential | ManagedIdentityCredential | None = None

    async def get_credentials(
        self,
        security_scheme_name: str,
        context: ClientCallContext | None,
    ) -> str | None:
        """Return an access token string for the configured scope."""
        scope = self._auth_config.get("scope")
        if not scope:
            logger.warning("No 'scope' in auth config — skipping token acquisition")
            return None

        credential = self._get_or_create_credential()
        if credential is None:
            return None

        try:
            token = credential.get_token(scope)
            return token.token
        except Exception:
            logger.exception("Failed to acquire Entra ID token for scope %s", scope)
            return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create_credential(
        self,
    ) -> ClientSecretCredential | ManagedIdentityCredential | None:
        if self._credential is not None:
            return self._credential

        if self._auth_config.get("use_managed_identity"):
            client_id = self._auth_config.get("managed_identity_client_id")
            self._credential = ManagedIdentityCredential(
                client_id=client_id  # None → system-assigned
            )
            logger.info(
                "Using Managed Identity for A2A auth (client_id=%s)",
                client_id or "system-assigned",
            )
            return self._credential

        tenant_id = self._auth_config.get("tenant_id")
        client_id = self._auth_config.get("client_id")
        secret_env = self._auth_config.get("client_secret_env", "")
        client_secret = os.environ.get(secret_env, "") if secret_env else ""

        if not all([tenant_id, client_id, client_secret]):
            logger.error(
                "Incomplete client-credentials config (tenant_id=%s, client_id=%s, "
                "client_secret_env=%s has value=%s). Cannot acquire token.",
                tenant_id,
                client_id,
                secret_env,
                bool(client_secret),
            )
            return None

        self._credential = ClientSecretCredential(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
        )
        logger.info(
            "Using client-credentials flow for A2A auth (tenant=%s, client=%s)",
            tenant_id,
            client_id,
        )
        return self._credential
