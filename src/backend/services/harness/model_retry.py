"""Bounded recovery of rejected local-result inference requests on rc3."""

import asyncio
import inspect
import logging
import random
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from agent_framework import FunctionTool
from agent_framework.azure import AzureAIClient
from azure.core.exceptions import HttpResponseError
from openai import APIStatusError

from core import config
from core.mcp_catalog import LEARN, foundry_require_approval
from utils.retry_handler import retry_after_seconds

from . import native_mcp

logger = logging.getLogger(__name__)
_VERSION_RETRIES = 4
_MAX_RETRIES = 2
_BUDGET_SECONDS = 30.0
def _safe_tools(tools: list) -> bool:
    learn = {
        "type": "mcp",
        "server_label": "microsoft_learn",
        "server_url": LEARN.url,
        "allowed_tools": list(LEARN.read_tools),
        "require_approval": foundry_require_approval(LEARN.url, LEARN.read_tools, config.HARIS_REVIEWED_READS),
    }
    return all(
        isinstance(tool, FunctionTool) or inspect.isroutine(tool)
        or native_mcp.tool_contract(tool) == learn
        for tool in tools
    )


def _local_results(options: dict, completed: set[str]) -> bool:
    items = options.get("input")
    return (
        options.get("stream") is True
        and not options.get("background")
        and not options.get("tools")
        and set(options.get("extra_body") or {}) == {"agent_reference"}
        and isinstance(items, list) and bool(items)
        and all(isinstance(item, dict) and item.get("type") == "function_call_output"
            and item.get("call_id") in completed and "output" in item for item in items)
    )


def _throttled(error: APIStatusError) -> bool:
    response = error.response
    if (error.status_code != 429 or response.status_code != 429
            or response.headers.get("x-should-retry", "").lower() == "false"):
        return False
    detail = f"{error.code} {error.type} {error.body} {error.message}".casefold()
    return not any(word in detail for word in ("quota", "billing", "credit", "budget", "spend"))


def retry_version_conflicts(client: Any) -> None:
    """Retry agent version creation when another request creates one at the same moment.

    Foundry answers 409 or 412 ("modified concurrently") before it creates anything or runs the model, so
    repeating the call is safe.
    """
    if not isinstance(client, AzureAIClient):
        return
    create = client._get_agent_reference_or_create

    async def create_with_retry(*args: Any, **kwargs: Any) -> Any:
        for attempt in range(_VERSION_RETRIES):
            try:
                return await create(*args, **kwargs)
            except HttpResponseError as error:
                if error.status_code not in (409, 412):
                    raise
                logger.info("Foundry agent version conflict; retry %d of %d", attempt + 1, _VERSION_RETRIES)
            # Random spread, so requests that collided once do not collide again.
            await asyncio.sleep(2 ** attempt * random.uniform(0.25, 0.75))
        return await create(*args, **kwargs)

    client._get_agent_reference_or_create = create_with_retry


class PostToolRetry:
    """One retry budget per streamed turn, never around tool invocation or stream iteration."""

    def __init__(self, completed: set[str], on_wait: Callable[[], None]) -> None:
        self.completed = completed
        self.on_wait = on_wait
        self.retries = 0
        self.deadline: float | None = None
        self.enabled = False

    def bind(self, client: Any, tools: list, *, allow: bool = True) -> None:
        if not isinstance(client, AzureAIClient):
            return
        self.enabled = (allow and _safe_tools(tools) and not client._is_application_endpoint
                and not client.use_latest_version)
        prepare = client._prepare_request

        async def prepare_request(messages, options, **kwargs):
            sdk, request, validated = await prepare(messages, options, **kwargs)
            owned = sdk.with_options(max_retries=0)
            if self.enabled:
                self.enabled = _safe_tools(options.get("tools") or [])
            if self.enabled:
                owned.responses.create = partial(self._create, owned.responses.create)
            return owned, request, validated

        client._prepare_request = prepare_request

    async def _create(self, create: Callable[..., Awaitable[Any]], **options: Any) -> Any:
        if not _local_results(options, self.completed):
            return await create(**options)

        loop = asyncio.get_running_loop()
        retry_deadline = None
        while True:
            try:
                async with asyncio.timeout_at(retry_deadline):
                    return await create(**options)
            except APIStatusError as error:
                if self.retries >= _MAX_RETRIES or not _throttled(error):
                    raise
                if self.deadline is None:
                    self.deadline = loop.time() + _BUDGET_SECONDS
                delay = retry_after_seconds(error)
                if delay is None:
                    delay = 2 ** self.retries
                if loop.time() + delay >= self.deadline:
                    raise
                if not self.retries:
                    self.on_wait()
                self.retries += 1
                await asyncio.sleep(delay)
                if loop.time() >= self.deadline:
                    raise
                retry_deadline = self.deadline
