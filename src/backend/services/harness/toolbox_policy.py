"""Approval and naming rules for MCP tools reached through a Foundry Toolbox.

The Toolbox reports each tool's ``require_approval`` in
``_meta.tool_configuration`` but never blocks ``tools/call`` itself, so Haris
enforces approval. With tool search enabled, member tools hide behind the
``tool_search`` and ``call_tool`` meta-tools; this module remembers what
``tool_search`` reported so ``call_tool`` can refuse targets that need approval.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from core import config
from core.mcp_catalog import LEARN, Decision, decide

SEARCH_TOOL = "tool_search"
CALL_TOOL = "call_tool"
APPROVED_CALL_TOOL = "call_tool_with_approval"
TOOL_SEARCH_HINT = (
    "Search the Foundry Toolbox for MCP tools by describing the capability you need. "
    "Call this before concluding a tool is "
    "unavailable. Use call_tool for targets marked never; use call_tool_with_approval "
    "for targets that need human approval. "
)


def toolbox_instructions(server_cfg: dict | None) -> str:
    """Agent guidance for Toolbox tool search, per Foundry's tool-search best practices."""
    names = sorted(set((server_cfg or {}).get("toolbox_source_names", {}).values()))
    sources = ", ".join(names) or "additional MCP servers"
    return (
        "\n<toolbox_tool_search>\n"
        f"Some tool sources are not in your tool list. They are reachable only through the Foundry Toolbox: {sources}.\n"
        f"- Call {SEARCH_TOOL} with a short natural-language description of the capability you need "
        "(for example 'search Microsoft Learn documentation') BEFORE you say you cannot help, deflect a question as "
        "out of scope, or answer from memory about Microsoft or Azure facts that change over time: documentation, "
        "how-to steps, pricing, limits, quotas, release notes, product news, announcements, and events such as "
        "Ignite or Build.\n"
        f"- Then call {CALL_TOOL} with name set to the exact tool name {SEARCH_TOOL} returned and arguments that "
        f"follow that tool's input schema. Use {APPROVED_CALL_TOOL} only when {SEARCH_TOOL} reports that the tool "
        "requires approval.\n"
        f"- Tools returned by {SEARCH_TOOL} stay callable for the rest of the turn; do not search again for the same "
        "capability. If nothing relevant comes back, retry once with different wording.\n"
        f"- Never pass {CALL_TOOL} a name that {SEARCH_TOOL} did not return this turn. Never invent tool output.\n"
        "- Ground the answer in the tool results and cite the source URLs.\n"
        "</toolbox_tool_search>"
    )

_INVALID_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_TARGET_KEYS = ("name", "tool_name", "tool")
_SCHEMA_KEYS = ("_meta", "inputSchema", "input_schema")
_TOOLBOX_PATH = re.compile(r"^(?P<base>.*/toolboxes/[^/]+)(?:/versions/(?P<version>[^/]+))?/mcp/?$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~-]*$")


async def versioned_toolbox_url(endpoint: str, headers: dict) -> str:
    """Resolve the default version so an approval check and invocation share it."""
    parsed = urlsplit(endpoint)
    match = _TOOLBOX_PATH.fullmatch(parsed.path)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or match is None):
        raise ValueError("Toolbox approval requires an HTTPS Foundry Toolbox MCP endpoint")
    if match.group("version"):
        return endpoint
    metadata_url = urlunsplit((parsed.scheme, parsed.netloc, match.group("base"), parsed.query, ""))
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as client:
        async with client.get(metadata_url, headers=headers, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError(f"Could not resolve the Toolbox default version (HTTP {response.status})")
            try:
                metadata = await response.json()
            except (ValueError, aiohttp.ContentTypeError) as exc:
                raise RuntimeError("Invalid Toolbox version metadata") from exc
    version = metadata.get("default_version") if isinstance(metadata, dict) else None
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise RuntimeError("Toolbox has no valid default version")
    path = f"{match.group('base')}/versions/{version}/mcp"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


async def validate_toolbox_membership(endpoint: str, headers: dict, sources: set[str]) -> None:
    """Fail closed if a published Toolbox exposes unexpected MCP servers."""
    config.validate_toolbox_endpoint(endpoint, config.PROJECT_ENDPOINT)
    parsed = urlsplit(endpoint)
    metadata_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rsplit("/mcp", 1)[0], parsed.query, ""))
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as client:
        async with client.get(metadata_url, headers=headers, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError(f"Could not inspect Toolbox membership (HTTP {response.status})")
            try:
                metadata = await response.json()
            except (ValueError, aiohttp.ContentTypeError) as exc:
                raise RuntimeError("Invalid Toolbox membership metadata") from exc
    tools = metadata.get("tools") if isinstance(metadata, dict) else None
    if not isinstance(tools, list) or not all(isinstance(item, dict) for item in tools):
        raise RuntimeError("Toolbox membership is unavailable")
    if any(item.get("type") not in ("mcp", "toolbox_search") for item in tools):
        raise RuntimeError("Toolbox contains an unsupported tool type")
    mcp = [item for item in tools if item.get("type") == "mcp"]
    labels = [item.get("server_label") for item in mcp]
    expected = {config.TOOLBOX_SOURCE_LABELS[source] for source in sources}
    if len(labels) != len(set(labels)) or set(labels) != expected:
        raise RuntimeError("Toolbox sources do not match MCP_TOOLBOX_SERVERS")
    for item in mcp:
        url = urlsplit(str(item.get("server_url") or ""))
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
            raise RuntimeError("Toolbox MCP source must use a credential-free HTTPS URL")
        if item.get("server_label") == "learn" and item.get("server_url") != LEARN.url:
            raise RuntimeError("Microsoft Learn Toolbox source has an unexpected URL")


def pending_toolbox_versions(requests: list, tools: list) -> dict[str, str]:
    names = {getattr(getattr(req, "function_call", None), "name", None) for req in requests}
    return {
        tool.name: version for tool in tools
        if getattr(tool, "name", None) in names
        and isinstance((version := getattr(tool, "_haris_toolbox_version", None)), str)
    }


def function_name(mcp_name: str) -> str:
    """Model-safe function name; Toolbox tools are named ``server_label.tool``."""
    safe = _INVALID_NAME_CHARS.sub("_", (mcp_name or "").replace(".", "__"))
    return safe[:64] or "tool"


def declared_approval(tool_info: dict) -> str | None:
    meta = tool_info.get("_meta") if isinstance(tool_info, dict) else None
    config = meta.get("tool_configuration") if isinstance(meta, dict) else None
    value = config.get("require_approval") if isinstance(config, dict) else None
    return str(value).strip().lower() if value else None


def requires_approval(tool_info: dict, mode: str | None, toolbox: bool, url: str | None = None) -> bool:
    mode = str(mode or "").strip().lower()
    if not toolbox:
        return decide(url, tool_info.get("name", ""), mode, config.HARIS_REVIEWED_READS) is Decision.ASK
    name = tool_info.get("name", "")
    if name == SEARCH_TOOL or mode == "never":
        return False
    if mode == "toolbox":
        # call_tool is checked per target at call time; unknown settings fail closed.
        return name != CALL_TOOL and declared_approval(tool_info) != "never"
    return True


def _iter_tool_entries(payload: Any, depth: int = 0) -> Iterator[dict]:
    if depth > 8:
        return
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return
    if isinstance(payload, list):
        for item in payload:
            yield from _iter_tool_entries(item, depth + 1)
    elif isinstance(payload, dict):
        if payload.get("isError") is True:
            return
        if isinstance(payload.get("name"), str) and any(key in payload for key in _SCHEMA_KEYS):
            yield payload
            return
        for key in ("tools", "content", "text"):
            value = payload.get(key)
            if isinstance(value, (dict, list, str)):
                yield from _iter_tool_entries(value, depth + 1)


class ToolboxApprovals:
    """Per-Toolbox record of each discovered tool's declared approval setting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_server: dict[str, dict[str, str | None]] = {}

    def record(self, server_url: str, payload: Any) -> int:
        if isinstance(payload, dict) and payload.get("isError") is True:
            return 0
        entries: dict[str, str | None] = {}
        for entry in _iter_tool_entries(payload):
            name = entry["name"]
            approval = declared_approval(entry)
            entries[name] = None if name in entries and entries[name] != approval else approval
        if entries:
            with self._lock:
                self._by_server.setdefault(server_url, {}).update(entries)
        return len(entries)

    def lookup(self, server_url: str, tool_name: str) -> str | None:
        with self._lock:
            known = dict(self._by_server.get(server_url, {}))
        if tool_name in known:
            return known[tool_name]
        # The model may drop the "server_label." prefix; accept only an unambiguous match.
        matches = [value for name, value in known.items() if name.split(".", 1)[-1] == tool_name]
        return matches[0] if len(matches) == 1 else None

    def contains(self, server_url: str, tool_name: str) -> bool:
        with self._lock:
            known = dict(self._by_server.get(server_url, {}))
        if tool_name in known:
            return True
        return sum(name.split(".", 1)[-1] == tool_name for name in known) == 1

    def clear(self) -> None:
        with self._lock:
            self._by_server.clear()


def call_tool_target(arguments: dict) -> str | None:
    for key in _TARGET_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def check_call_tool(
    server_url: str, arguments: dict, mode: str | None, approvals: ToolboxApprovals
) -> str | None:
    """Return a refusal message when call_tool must not run without approval."""
    if str(mode or "").strip().lower() != "toolbox":
        return None
    target = call_tool_target(arguments)
    if not target:
        return "call_tool was blocked: the target tool name is missing. Run tool_search first."
    if approvals.lookup(server_url, target) == "never":
        return None
    return (
        f"Tool '{target}' was not run: it requires human approval, or tool_search has not "
        "reported its approval setting for your catalog. Run tool_search for it first. Tools "
        "that need approval can be run with call_tool_with_approval after the user approves."
    )
