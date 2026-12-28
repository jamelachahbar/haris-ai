"""Wire up the A2A protocol server and mount it onto a FastAPI app."""

import logging

from a2a.compat.v0_3.conversions import to_core_agent_card
from a2a.compat.v0_3.types import AgentCard
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import add_a2a_routes_to_fastapi, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from fastapi import FastAPI

from a2a_server.agent_card import build_agent_card
from a2a_server.executor import HarisAgentExecutor

logger = logging.getLogger(__name__)


def mount_a2a(app: FastAPI) -> None:
    """Add A2A protocol routes to the existing FastAPI application.

    This registers:
    - GET  /a2a/.well-known/agent-card.json — public v0.3 Agent Card
    - POST /a2a                           — JSON-RPC with v0.3 compatibility
    """
    agent_card = build_agent_card()
    executor = HarisAgentExecutor()
    task_store = InMemoryTaskStore()
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=task_store,
        agent_card=to_core_agent_card(agent_card),
    )

    @app.get("/a2a/.well-known/agent-card.json", response_model_exclude_none=True)
    async def get_agent_card() -> AgentCard:
        return agent_card

    add_a2a_routes_to_fastapi(
        app,
        jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/a2a", enable_v0_3_compat=True),
    )

    logger.info(
        "A2A server mounted — Agent Card at /a2a/.well-known/agent-card.json, "
        "JSON-RPC at POST /a2a"
    )
