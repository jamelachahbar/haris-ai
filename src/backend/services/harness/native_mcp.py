"""Native-first Foundry MCP configuration and tool contracts."""

import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping
from importlib.metadata import version
from inspect import isawaitable
from urllib.parse import urlsplit

from agent_framework import ChatResponse, Content, Message, MiddlewareTermination, ResponseStream
from agent_framework.azure import AzureAIClient

from core.mcp_catalog import LEARN, foundry_require_approval
from services.mcp_native_policy import (
    NativeConnectionError, connection_policy, validate_custom, validate_static_headers,
)
from services.runtime_scope import fingerprint

logger = logging.getLogger(__name__)
_SHORT_LABEL_PREFIX = "native_"
_MAX_SERVER_LABEL = 20
_MAX_FUNCTION_NAME = 64
# The reported replay name used 95 characters for a 71-character label and
# an 11-character tool name. Budget for the remaining provider decoration.
_HOSTED_NAME_OVERHEAD = 13
_REPLAY_NAME_FIELD = re.compile(r"messages\[\d+\]\.tool_calls\[\d+\]\.function\.name")


class NativeApprovalBoundary:
    """rc3 service-boundary adapter; terminate through public function middleware."""

    def _parse_chunk_from_openai(self, event, options, function_call_ids):
        item = getattr(event, "item", None)
        parser_event = event
        if (event.type == "response.output_item.added"
                and getattr(item, "type", None) == "mcp_call" and item.output is not None):
            parser_event = event.model_copy(update={"item": item.model_copy(update={"output": None})})
        update = super()._parse_chunk_from_openai(parser_event, options, function_call_ids)
        if parser_event is not event:
            update.raw_representation = event
            for content in update.contents:
                content.raw_representation = item
        if (event.type == "response.output_item.done"
                and getattr(item, "type", None) == "mcp_call"):
            update.contents.append(Content.from_mcp_server_tool_result(
                call_id=item.id, output=None, raw_representation=item,
            ))
        return update

    def __init__(self, **kwargs):
        if any(version(package) != "1.0.0rc3" for package in (
            "agent-framework-core", "agent-framework-azure-ai",
        )):
            raise RuntimeError("Native MCP approval adapter requires SDK compatibility review.")
        self._hosted_pause = False
        self.pending_tool_results = []
        super().__init__(**kwargs)
        self.function_middleware.insert(0, self._pause_after_function)

    async def _pause_after_function(self, context, call_next):
        try:
            await call_next()
        except Exception as error:
            if not self._hosted_pause:
                raise
            logger.warning(
                "Local function failed while native MCP approval is pending (%s).",
                type(error).__name__,
            )
            context.result = {"isError": True, "error": "Function failed."}
        if self._hosted_pause:
            raise MiddlewareTermination(result=context.result)

    def _observe_approvals(self, contents):
        if any(
            content.type == "function_approval_request"
            and getattr(content.function_call, "additional_properties", {}).get("server_label")
            for content in contents
        ):
            self._hosted_pause = True

    async def _inner_get_response(self, **kwargs):
        if self._hosted_pause:
            terminal = ChatResponse(
                messages=[], conversation_id=(kwargs.get("options") or {}).get("conversation_id"),
            )
            if not kwargs.get("stream"):
                return terminal

            async def empty_updates():
                for update in ():
                    yield update

            return ResponseStream(empty_updates(), finalizer=lambda _: terminal)

        response = super()._inner_get_response(**kwargs)
        if isawaitable(response):
            response = await response
        if not kwargs.get("stream"):
            for message in response.messages:
                self._observe_approvals(message.contents)
            return response

        async def updates():
            async for update in response:
                self._observe_approvals(update.contents or [])
                yield update

        return ResponseStream(updates(), finalizer=lambda _: response.get_final_response())

    def get_response(self, messages, *, stream=False, **kwargs):
        self._hosted_pause = False
        self.pending_tool_results = []
        response = super().get_response(messages, stream=stream, **kwargs)

        def remember(contents):
            results = [content for content in contents if content.type == "function_result"]
            if self._hosted_pause and results:
                self.pending_tool_results.append(Message("tool", results))

        if not stream:
            async def finish():
                result = await response
                for message in result.messages:
                    remember(message.contents)
                return result
            return finish()

        async def updates():
            async for update in response:
                remember(update.contents or [])
                yield update

        return ResponseStream(updates(), finalizer=lambda _: response.get_final_response())


class NativeApprovalAzureAIClient(NativeApprovalBoundary, AzureAIClient):
    pass


def observe_local_approvals(client, requests, on_start, on_result):
    """Observe rc3 input preprocessing on a fresh, request-owned client."""
    calls = {
        request.function_call.call_id: request.function_call for request in requests
        if getattr(request, "function_call", None) is not None
        and not request.function_call.additional_properties.get("server_label")
    }
    completed = set()
    if not calls or not hasattr(client, "function_middleware"):
        return completed
    if any(version(package) != "1.0.0rc3" for package in (
        "agent-framework-core", "agent-framework-azure-ai",
    )):
        raise RuntimeError("Local approval activity adapter requires SDK compatibility review.")
    claimed = set()

    def finish(content):
        call = calls.get(content.call_id)
        if call is not None and content.call_id not in completed:
            completed.add(content.call_id)
            on_result(call, content)

    async def observe_function(context, call_next):
        arguments = context.arguments
        if hasattr(arguments, "model_dump"):
            arguments = arguments.model_dump()
        call = None
        for candidate in calls.values():
            expected = candidate.arguments
            if isinstance(expected, str):
                try:
                    expected = json.loads(expected)
                except ValueError:
                    continue
            if (candidate.call_id not in claimed and candidate.name == context.function.name
                    and isinstance(expected, dict) and isinstance(arguments, Mapping)
                    and all(arguments.get(key) == value for key, value in expected.items())):
                call = candidate
                claimed.add(call.call_id)
                break
        if call is None:
            await call_next()
            return
        on_start(call)
        try:
            await call_next()
        except MiddlewareTermination:
            if context.result is not None:
                finish(Content.from_function_result(call.call_id, result=context.result))
            raise
        except Exception:
            context.result = {"isError": True, "error": "Function failed."}
        finish(Content.from_function_result(call.call_id, result=context.result))

    service_response = client._inner_get_response

    async def observe_response(**kwargs):
        for message in kwargs.get("messages", []):
            for index, content in enumerate(message.contents):
                if (content.type == "function_approval_response"
                        and content.function_call.call_id in calls):
                    content = Content.from_function_result(
                        content.function_call.call_id,
                        result={"isError": True, "error": "Approved function unavailable."},
                    )
                    message.contents[index] = content
                if content.type == "function_result":
                    finish(content)
        response = service_response(**kwargs)
        return await response if isawaitable(response) else response

    client.function_middleware.insert(0, observe_function)
    client._inner_get_response = observe_response
    return completed


def approval_error(error):
    current = error
    visited = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if "following MCP approval requests do not have an approval" in str(current):
            return (
                "A remote MCP tool is waiting for approval. Approve or reject the pending request. "
                "If no approval is available, start a new session; this conversation cannot safely continue."
            )
        current = current.__cause__ or getattr(current, "inner_exception", None) or current.__context__
    return error


def replay_name_error(error: BaseException) -> str | None:
    visited = set()
    current = error
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        message = str(current)
        if (_REPLAY_NAME_FIELD.search(message) and "string too long" in message
                and "maximum length 64" in message):
            return (
                "The model rejected a tool name in this conversation's history. "
                "Start a new chat and repeat the question. The existing chat was not reset."
            )
        current = current.__cause__ or getattr(current, "inner_exception", None) or current.__context__
    return None


def configured_servers() -> dict:
    execution = os.getenv("HARIS_MCP_EXECUTION", "foundry").strip().lower()
    if execution not in ("foundry", "local"):
        raise ValueError("HARIS_MCP_EXECUTION must be 'foundry' or 'local'")
    if execution == "local":
        return {}
    raw = os.getenv("HARIS_FOUNDRY_MCP_SERVERS", "").strip()
    if not raw:
        from core import config

        learn = (getattr(config, "MCP_SERVERS", None) or {}).get("microsoft_learn")
        if (
            learn
            and learn.get("url") == LEARN.url
            and not learn.get("headers")
            and not learn.get("toolbox")
            and learn.get("auth_mode") in (None, "none")
        ):
            return {"microsoft_learn": {
                "connection_id": None,
                "allowed_tools": list(LEARN.read_tools),
            }}
        return {}
    try:
        servers = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError("HARIS_FOUNDRY_MCP_SERVERS must be a JSON object") from None
    if not isinstance(servers, dict):
        raise ValueError("HARIS_FOUNDRY_MCP_SERVERS must be a JSON object")
    for key, settings in servers.items():
        if (
            not isinstance(key, str)
            or not key
            or not key.isascii()
            or not all(character.isalnum() or character in "_-" for character in key)
            or not isinstance(settings, dict)
            or set(settings) != {"connection_id", "allowed_tools"}
            or not isinstance(settings.get("connection_id"), str)
            or not settings["connection_id"].strip()
            or not isinstance(settings.get("allowed_tools"), list)
            or not settings["allowed_tools"]
            or any(not isinstance(name, str) or not name.strip() for name in settings["allowed_tools"])
        ):
            raise ValueError("Each native MCP server requires a connection_id and nonempty allowed_tools list")
    return servers


def validate_server(server: dict) -> None:
    parsed = urlsplit(server.get("url") or "")
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Native MCP requires an HTTPS server endpoint without embedded credentials or fragments")
    if server.get("toolbox"):
        raise ValueError("Toolbox servers must retain local approval and membership validation")
    validate_static_headers(server)
    if server.get("auth_mode") not in (None, "none", "entra_client_credentials"):
        raise ValueError("Caller-scoped MCP authentication cannot be replaced with a shared Foundry connection")


_TOOL_NAME_TOO_LONG = (
    "A Foundry MCP tool name is too long for the model. "
    "Remove the long-named tool from the connection's allowed tools or use a shorter MCP tool name."
)


def check_tool_names(names) -> None:
    """Reject tool names that would not fit beside the longest server label."""
    if _MAX_FUNCTION_NAME - _HOSTED_NAME_OVERHEAD - max(map(len, names), default=0) < _MAX_SERVER_LABEL:
        raise NativeConnectionError(_TOOL_NAME_TOO_LONG)


def make_tool(key: str, server: dict):
    from core import config

    if server.get("execution_mode") == "foundry":
        validate_custom(server)
    validate_server(server)
    settings = server["native_mcp"]
    names = settings["allowed_tools"]
    label_budget = _MAX_FUNCTION_NAME - _HOSTED_NAME_OVERHEAD - max(map(len, names), default=0)
    label = key
    if len(key) > _MAX_SERVER_LABEL:
        digest = hashlib.sha256(key.encode()).hexdigest()
        label = _SHORT_LABEL_PREFIX + digest[:_MAX_SERVER_LABEL - len(_SHORT_LABEL_PREFIX)]
    if len(label) > label_budget:
        raise NativeConnectionError(_TOOL_NAME_TOO_LONG)
    tool = AzureAIClient.get_mcp_tool(
        name=label,
        url=server["url"],
        project_connection_id=settings["connection_id"],
        allowed_tools=list(names),
    )
    if label != key:
        tool._haris_mcp_server_key = key
    tool["require_approval"] = foundry_require_approval(
        server["url"], settings["allowed_tools"], config.HARIS_REVIEWED_READS
    )
    if server.get("headers"):
        tool["headers"] = dict(server["headers"])
    if server.get("execution_mode") == "foundry":
        tool._haris_native_policy_fingerprint = fingerprint(connection_policy())
    return tool


def tool_contract(tool):
    serialized = tool.as_dict() if hasattr(tool, "as_dict") else tool
    if isinstance(serialized, Mapping) and serialized.get("type") == "mcp":
        return dict(serialized)
    return None


def contracts(tools: list) -> list:
    result = []
    for tool in tools:
        contract = tool_contract(tool)
        if contract is not None:
            policy = getattr(tool, "_haris_native_policy_fingerprint", None)
            result.append({**contract, "_policy_fingerprint": policy} if policy else contract)
    return result


def tool_content(content):
    from .sse import _native_arguments

    raw = getattr(content, "raw_representation", None)
    metadata = {}
    if content.type in ("mcp_server_tool_call", "mcp_server_tool_result"):
        arguments = raw.get("arguments") if isinstance(raw, Mapping) else getattr(raw, "arguments", None)
        if content.type == "mcp_server_tool_call" and arguments is None:
            arguments = getattr(content, "arguments", None)
        metadata["_haris_native_arguments"] = _native_arguments(arguments)
        for key in ("approval_request_id", "server_label", "name", "status"):
            value = raw.get(key) if isinstance(raw, Mapping) else getattr(raw, key, None)
            if isinstance(value, str) and 0 < len(value) <= 200:
                metadata["tool_name" if key == "name" else key] = value
    if content.type == "mcp_server_tool_call":
        server = getattr(content, "server_name", None)
        name = content.tool_name
        if server:
            metadata.setdefault("server_label", server)
        metadata.setdefault("tool_name", name)
        return Content.from_function_call(
            call_id=content.call_id,
            name=f"{server}___{name}" if server else name,
            arguments=getattr(content, "arguments", None),
            additional_properties=metadata,
        )
    if content.type != "mcp_server_tool_result":
        return content
    result = raw.get("output") if isinstance(raw, Mapping) else getattr(raw, "output", None)
    error = raw.get("error") if isinstance(raw, Mapping) else getattr(raw, "error", None)
    if result is None:
        result = getattr(content, "output", None)
    status = metadata.get("status")
    if status in ("calling", "in_progress"):
        return None
    failed = bool(error) or status in ("failed", "incomplete", "cancelled")
    if not failed and status != "completed" and result in (None, []):
        return None
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            pass
    return Content.from_function_result(
        call_id=content.call_id,
        result=({"isError": True, "error": "Remote MCP execution failed"} if failed else
                result if result is not None else getattr(content, "output", None)),
        exception=RuntimeError("Remote MCP execution failed") if failed else None,
        additional_properties=metadata,
    )
