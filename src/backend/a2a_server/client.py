"""A2A client tool — lets Haris call external A2A agents.

Exposes ``call_a2a_agent`` as a function-tool that the Foundry agent can
invoke when it needs to delegate work to another A2A-compatible agent.

Supports three authentication modes per agent:

* **None** — registry value is a plain URL string.
* **Client credentials** — cross-tenant Entra ID (``tenant_id`` +
  ``client_id`` + ``client_secret_env``).
* **Managed Identity** — same-tenant Azure workloads
  (``use_managed_identity: true``).

See ``a2a_server/auth.py`` for the registry format documentation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any
from uuid import uuid4

import httpx
from a2a.client import A2ACardResolver, AgentCardResolutionError, ClientConfig, ClientFactory
from a2a.client.auth import AuthInterceptor
from a2a.types import AgentCard, AgentInterface, Message, Part, Role, SendMessageRequest
from a2a.utils.constants import PROTOCOL_VERSION_0_3, TERMINAL_TASK_STATES, TransportProtocol

from a2a_server.auth import EntraIdCredentialService

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Registry helpers
# ------------------------------------------------------------------

def _get_a2a_agent_registry() -> dict[str, Any]:
    """Return the parsed A2A agent registry.

    Each entry can be:
    * A plain URL string (no auth).
    * An object with ``url`` and optional ``auth`` keys.

    Reads from the ``A2A_AGENT_REGISTRY`` env var.
    """
    raw = os.getenv("A2A_AGENT_REGISTRY", "{}")
    try:
        registry = json.loads(raw)
        if not isinstance(registry, dict):
            return {}
        return registry
    except (json.JSONDecodeError, ValueError):
        logger.warning("A2A_AGENT_REGISTRY is not valid JSON — ignoring")
        return {}


def _resolve_agent(
    name_or_url: str,
    registry: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a name-or-URL into (url, auth_config | None).

    Returns ``(None, None)`` if the name cannot be resolved.
    """
    entry = registry.get(name_or_url)

    # Direct URL passed (not a registry name)
    if entry is None:
        if name_or_url.startswith(("http://", "https://")):
            return name_or_url, None
        return None, None

    # Plain URL string in registry
    if isinstance(entry, str):
        return entry, None

    # Object entry: {"url": "...", "auth": {...}}
    if isinstance(entry, dict):
        url = entry.get("url")
        if not url:
            logger.warning("Registry entry '%s' has no 'url'", name_or_url)
            return None, None
        return url, entry.get("auth")

    return None, None


# ------------------------------------------------------------------
# Core call logic
# ------------------------------------------------------------------

async def _get_agent_card(http: httpx.AsyncClient, agent_url: str) -> AgentCard:
    endpoint = httpx.URL(agent_url)
    # Try Haris-style endpoint-relative discovery, then standard host-root discovery.
    discovery_url = endpoint.copy_with(username=None, password=None, query=None, fragment=None)
    base = str(discovery_url)
    root = str(discovery_url.copy_with(path="/"))
    for card_base in dict.fromkeys((base.rstrip("/"), root.rstrip("/"))):
        try:
            card = await A2ACardResolver(http, card_base).get_agent_card(
                http_kwargs={"timeout": 5.0},
            )
        except AgentCardResolutionError:
            continue

        # A configured endpoint is authoritative. Never forward its credentials
        # to a different endpoint advertised by a remote card.
        interfaces = [
            interface for interface in card.supported_interfaces
            if interface.protocol_binding == TransportProtocol.JSONRPC
            and httpx.URL(interface.url) == endpoint
        ]
        if interfaces:
            del card.supported_interfaces[:]
            card.supported_interfaces.extend(interfaces)
            return card

    # Direct URLs without discovery used v0.3 JSON-RPC before this SDK upgrade.
    return AgentCard(supported_interfaces=[
        AgentInterface(
            url=agent_url,
            protocol_binding=TransportProtocol.JSONRPC,
            protocol_version=PROTOCOL_VERSION_0_3,
        )
    ])


async def _call_agent(
    agent_url: str,
    message: str,
    auth_config: dict[str, Any] | None = None,
) -> str:
    """Call a remote A2A agent and return its text response."""
    interceptors = [AuthInterceptor(EntraIdCredentialService(auth_config))] if auth_config else []
    request = SendMessageRequest(message=Message(
        message_id=str(uuid4()),
        role=Role.ROLE_USER,
        parts=[Part(text=message)],
    ))

    timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=5.0)
    async with httpx.AsyncClient(timeout=timeout) as http:
        card = await _get_agent_card(http, agent_url)
        factory = ClientFactory(ClientConfig(httpx_client=http, streaming=False))
        parts: list[str] = []
        async with factory.create(card, interceptors=interceptors) as client:
            async for response in client.send_message(request):
                if response.HasField("message"):
                    parts.extend(part.text for part in response.message.parts if part.text)
                elif response.HasField("task") and response.task.status.state in TERMINAL_TASK_STATES:
                    task = response.task
                    if task.artifacts:
                        parts.extend(
                            part.text for artifact in task.artifacts
                            for part in artifact.parts if part.text
                        )
                    elif task.history:
                        parts.extend(part.text for part in task.history[-1].parts if part.text)
        return "\n".join(parts) if parts else "(no response)"


# ------------------------------------------------------------------
# Public tool function (exposed to the Foundry agent)
# ------------------------------------------------------------------

def call_a2a_agent(agent_name_or_url: str, message: str) -> str:
    """Call another A2A agent and return its response.

    Args:
        agent_name_or_url: Either a registered agent name (from A2A_AGENT_REGISTRY)
            or a direct URL to the agent's A2A endpoint.
        message: The text message to send to the remote agent.

    Returns:
        The text response from the remote agent.
    """
    registry = _get_a2a_agent_registry()
    agent_url, auth_config = _resolve_agent(agent_name_or_url, registry)

    if agent_url is None:
        available = [k for k in registry]
        return (
            f"Unknown agent '{agent_name_or_url}'. "
            f"Available agents: {', '.join(available) or '(none registered)'}. "
            "You can also pass a direct URL."
        )

    logger.info("A2A client calling configured endpoint (auth=%s)", bool(auth_config))

    try:
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(
                _call_agent(agent_url, message, auth_config)
            )
        finally:
            loop.close()
        return result
    except Exception as exc:
        logger.warning("A2A client call failed (%s)", type(exc).__name__)
        return "A2A call failed: the remote agent could not be reached or returned an error."
