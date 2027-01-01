"""Streaming event buffering and wire encoding."""

import json
import logging
import math
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from core import config
from models.sse_contract import (
    ApprovalRequest,
    Done,
    ErrorEvent,
    Provenance,
    SystemMessage,
    TextDelta,
    ThinkingStep,
    ToolActivity,
    ToolCallStart,
    ToolResult,
    encode_sse,
)
from services.provenance import get_provenance
from utils.retry_handler import parse_retry_after, user_error_message
from utils.secret_text import contains_secret, secret_values

logger = logging.getLogger(__name__)

_PROVENANCE_WIRE_FIELDS = set(Provenance.model_fields)

class StreamTiming:
    """Monotonic request-to-token and request-to-visible-output measurements."""

    def __init__(self) -> None:
        self.started_at = time.perf_counter()
        self.ttft_ms: float | None = None
        self.first_output_ms: float | None = None

    def mark_token(self) -> None:
        if self.ttft_ms is None:
            self.ttft_ms = (time.perf_counter() - self.started_at) * 1000

    def observe_sse(self, event: str) -> None:
        if self.first_output_ms is not None or not event.startswith("data: "):
            return
        try:
            payload = json.loads(event[6:])
        except (ValueError, TypeError):
            return
        event_type = payload.get("event_type")
        if event_type in {"chart", "anomaly_summary", "ui_block"} or (
            event_type == "text_delta" and payload.get("content", "").strip()
        ):
            self.first_output_ms = (time.perf_counter() - self.started_at) * 1000

    def log(self, stream_kind: str) -> None:
        logger.info(
            "Stream timing: kind=%s ttft_ms=%s first_output_ms=%s total_ms=%.2f",
            stream_kind,
            round(self.ttft_ms, 2) if self.ttft_ms is not None else None,
            round(self.first_output_ms, 2) if self.first_output_ms is not None else None,
            (time.perf_counter() - self.started_at) * 1000,
        )

class RunStatus:
    """Small compatibility enum used by the streaming handler tests."""

    REQUIRES_ACTION = "requires_action"
    COMPLETED = "completed"

class TokenBatcher:
    """Accumulates streaming tokens and flushes when batch size / timeout is reached."""

    def __init__(self, batch_size: int | None = None, batch_timeout: float | None = None):
        self.batch_size = batch_size if batch_size is not None else getattr(config, "STREAMING_BATCH_SIZE", 64)
        self.batch_timeout = batch_timeout if batch_timeout is not None else getattr(config, "STREAMING_BATCH_TIMEOUT", 0.25)
        self._lock = threading.RLock()
        self.reset()

    @property
    def is_empty(self) -> bool:
        return not self._buffer

    @property
    def buffer_size(self) -> int:
        return len(self._buffer)

    def reset(self):
        with self._lock:
            self._buffer = ""
            self._last_flush = time.time()

    def add_token(self, token: str):
        with self._lock:
            self._buffer += token

    def _is_in_code_block(self) -> bool:
        fence_count = self._buffer.count("```")
        return fence_count % 2 == 1

    def _should_flush(self) -> bool:
        if not self._buffer:
            return False

        now = time.time()
        size_ready = len(self._buffer) >= self.batch_size
        time_ready = (now - self._last_flush) >= self.batch_timeout

        # Avoid flushing mid-code-block on sentence-ending punctuation.
        in_code_block = self._is_in_code_block()
        if in_code_block and not self._buffer.rstrip().endswith("```"):
            return size_ready or time_ready

        sentence_boundary = self._buffer.endswith((". ", "! ", "? ", "\n", ": ", "; "))
        return size_ready or time_ready or sentence_boundary

    def get_if_ready(self):
        with self._lock:
            if self._should_flush():
                return self.flush()
            return None

    def flush(self):
        with self._lock:
            if not self._buffer:
                return None
            content = self._buffer
            self._buffer = ""
            self._last_flush = time.time()
            return content

class SSEAgentEventHandler:
    """Small compatibility wrapper used by streaming tests and fallback paths."""

    def __init__(self):
        self.events = []
        self.first_token_time = None
        self.is_complete = False
        self.requires_action = False
        self.current_run = None
        self.error = None
        self._buffer = ""
        self._lock = threading.RLock()

    def on_message_delta(self, delta: Any) -> None:
        text = getattr(delta, "text", None)
        if text is None and hasattr(delta, "delta"):
            text = getattr(delta.delta, "content", None)
        if isinstance(text, list):
            parts = []
            for item in text:
                if hasattr(item, "text") and getattr(item.text, "value", None):
                    parts.append(item.text.value)
                elif hasattr(item, "text") and item.text:
                    parts.append(str(item.text))
            text = "".join(parts)
        if text is None:
            text = ""

        with self._lock:
            if text:
                self._buffer += text
                self.events.append({"type": "delta", "text": text, "timestamp": time.time()})
                if self.first_token_time is None:
                    self.first_token_time = time.time()

    def on_thread_run(self, run: Any) -> None:
        from . import runner

        with self._lock:
            self.current_run = run
            status = getattr(run, "status", None)
            requires_action = status == getattr(runner.RunStatus, "REQUIRES_ACTION", "requires_action")
            self.requires_action = requires_action
            if self.requires_action:
                self.events.append({"type": "requires_action", "run_id": getattr(run, "id", None)})

    def on_done(self) -> None:
        with self._lock:
            if self._buffer:
                self.events.append({"type": "flush", "text": self._buffer})
            self.is_complete = True
            self.events.append({"type": "done"})

    def on_error(self, error: str) -> None:
        with self._lock:
            self.error = error
            self.events.append({"type": "error", "error": error})

    def get_buffered_content(self) -> str:
        with self._lock:
            content = self._buffer
            self._buffer = ""
            return content

    def get_all_text(self) -> str:
        with self._lock:
            return self._buffer

    def reset(self) -> None:
        with self._lock:
            self.events = []
            self.first_token_time = None
            self.is_complete = False
            self.requires_action = False
            self.current_run = None
            self.error = None
            self._buffer = ""

def format_streaming_sse(
    content: str,
    role: str = "agent",
    agent: str = "Haris",
    streaming: bool = True,
) -> str:
    event_class = {
        "system": SystemMessage,
        "thinking": ThinkingStep,
        "approval_request": ApprovalRequest,
    }.get(role, TextDelta)
    return encode_sse(event_class(role=role, agent=agent, content=content, streaming=streaming))


def format_tool_start(name: str, *, activity: ToolActivity | None = None) -> str:
    return encode_sse(ToolCallStart(content=f"Running {name}...", activity=activity))


_ACTIVITY_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,159}$")
_ACTIVITY_INPUTS = frozenset({
    "query", "search", "search_query", "limit", "top", "count", "scope", "timeframe",
    "granularity", "start_date", "end_date", "resource_type", "group_by", "metric",
})
_PRIVATE_ACTIVITY_VALUE = re.compile(
    r"https?:[\\/]{2,}|eyJ[A-Za-z0-9_-]+\.|[A-Za-z0-9_+/=-]{48,}", re.IGNORECASE,
)


def _activity_inputs(arguments: Any) -> dict:
    if not isinstance(arguments, dict):
        return {}
    projected = {}
    for key in sorted(_ACTIVITY_INPUTS.intersection(arguments)):
        value = arguments[key]
        if isinstance(value, str):
            private = (any(character in value for character in '\\{}[]"')
                       or _PRIVATE_ACTIVITY_VALUE.search(value) or contains_secret(unquote(unquote(value))))
            projected[key] = "[redacted]" if private else value[:240]
        elif value is None or isinstance(value, (bool, int)):
            projected[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            projected[key] = value
    return projected


def _activity_result(result: Any) -> str:
    if isinstance(result, str):
        if len(result) <= 16384:
            try:
                return _activity_result(json.loads(result))
            except (ValueError, RecursionError):
                pass
        return f"Received text ({len(result):,} characters)."
    if isinstance(result, (list, tuple)):
        return f"Received {len(result):,} items."
    if isinstance(result, dict):
        for key in ("rows", "items", "data", "results", "content", "tools"):
            if isinstance(result.get(key), list):
                return f"Received {len(result[key]):,} {key}."
        return f"Received a structured response ({len(result):,} fields)."
    return "Tool returned a response."


_PAYLOAD_LIMIT = 8192
_PAYLOAD_TEXT_BUDGET = 65536
_PAYLOAD_PRIVATE_KEYS = re.compile(
    r"token|secret|password|passwd|passphrase|pwd|credential|authorization|apikey|accesskey|"
    r"accountkey|privatekey|connectionstring|cookie|signature|sas|"
    r"chainofthought|reasoning|thinking|exception|traceback|stacktrace|"
    r"headers|environment|config|error|^sig$", re.I,
)
_PAYLOAD_INTERNAL_TEXT = re.compile(
    r"Traceback \(most recent call last\)|\bchain[_ .-]?of[_ .-]?thought\b", re.I,
)
_PAYLOAD_URL = re.compile(r"https?://[^\s<>\"']+", re.I)


def _payload_private_key(key: str, value: Any = None) -> bool:
    name = re.sub(r"[^a-z0-9]", "", unquote(unquote(key)).lower())
    if "tokens" in name and isinstance(value, (int, float)):
        return False  # a token count
    return bool(_PAYLOAD_PRIVATE_KEYS.search(name))


def _url_parameters(url: Any) -> list[tuple[str, str]]:
    return [pair for part in (url.query, url.fragment)
            for pair in parse_qsl(part, keep_blank_values=True, max_num_fields=128)]


def _activity_secrets(value: Any) -> tuple[set[str], bool]:
    secrets = set()
    nodes = 0
    text_budget = _PAYLOAD_TEXT_BUDGET
    complete = True
    ancestors = set()

    def visit(item: Any, private: bool = False, depth: int = 0) -> None:
        nonlocal nodes, text_budget, complete
        nodes += 1
        if depth > 12 or nodes > 1024:
            complete = False
            return
        if isinstance(item, str):
            if len(item) > text_budget:
                complete = False
                return
            text_budget -= len(item)
            normalized = item.replace('\\"', '"').replace("\\/", "/")
            detection = unquote(unquote(normalized))
            if private and detection:
                secrets.add(detection)
            url_text = normalized if _PAYLOAD_URL.search(normalized) else detection
            for index, match in enumerate(_PAYLOAD_URL.finditer(url_text)):
                if index >= 128 or not complete:
                    complete = False
                    return
                try:
                    url = urlsplit(match.group())
                    query = _url_parameters(url)
                    for credential in (url.username, url.password):
                        if credential:
                            visit(credential, True, depth + 1)
                    for key, credential in query:
                        if _payload_private_key(unquote(unquote(key))):
                            if not credential:
                                complete = False
                                return
                            visit(credential, True, depth + 1)
                except ValueError:
                    complete = False
                    return
            if not complete:
                return
            try:
                decoded = json.loads(item)
            except (ValueError, RecursionError):
                try:
                    decoded = json.loads(detection)
                except (ValueError, RecursionError):
                    decoded = item
            if not isinstance(decoded, str) or decoded != item:
                visit(decoded, private, depth + 1)
                return
            decoder = json.JSONDecoder()
            cursor = 0
            for index, match in enumerate(re.finditer(r"[\[{]", detection)):
                if index >= 128 or not complete:
                    complete = False
                    return
                if match.start() < cursor:
                    continue
                try:
                    nested, consumed = decoder.raw_decode(detection[match.start():])
                except (ValueError, RecursionError):
                    continue
                visit(nested, private, depth + 1)
                cursor = match.start() + consumed
            if _PAYLOAD_INTERNAL_TEXT.search(detection):
                complete = False
                return
            for index, secret in enumerate(secret_values(detection)):
                if secret is None or index >= 128 or not complete:
                    complete = False
                    return
                if not private or secret != detection:
                    visit(secret, True, depth + 1)
        elif isinstance(item, (dict, list, tuple)):
            if id(item) in ancestors:
                complete = False
                return
            ancestors.add(id(item))
            try:
                if isinstance(item, dict):
                    for key, nested in item.items():
                        if not complete:
                            break
                        if not isinstance(key, str) or len(key) > 240:
                            complete = False
                            break
                        visit(key, False, depth + 1)
                        if complete:
                            visit(nested, private or _payload_private_key(key), depth + 1)
                else:
                    for nested in item:
                        if not complete:
                            break
                        visit(nested, private, depth + 1)
            finally:
                ancestors.remove(id(item))
        elif item is None or isinstance(item, (bool, int)):
            if isinstance(item, int) and item.bit_length() > 4096:
                complete = False
        elif not isinstance(item, float) or not math.isfinite(item):
            complete = False

    visit(value)
    return secrets, complete


def _activity_payload(value: Any, secrets: set[str], complete: bool = True) -> tuple[str | None, bool | None]:
    if value is None:
        return None, None
    if not complete:
        return "[omitted: incomplete credential inspection]", True
    nodes = 0
    text_budget = _PAYLOAD_TEXT_BUDGET
    truncated = False
    ancestors = set()

    def visit(item: Any, depth: int = 0) -> Any:
        nonlocal nodes, text_budget, truncated
        nodes += 1
        if depth > 12 or nodes > 1024:
            truncated = True
            return "[omitted: inspection limit]"
        if item is None or isinstance(item, (bool, int)):
            if isinstance(item, int) and item.bit_length() > 4096:
                truncated = True
                return "[omitted: oversized number]"
            return item
        if isinstance(item, float):
            return item if math.isfinite(item) else "[omitted: non-finite number]"
        if isinstance(item, str):
            if len(item) > text_budget:
                truncated = True
                return "[omitted: inspection limit]"
            text_budget -= len(item)
            try:
                decoded = json.loads(item)
            except (ValueError, RecursionError):
                decoded = item
            if not isinstance(decoded, str) or decoded != item:
                return visit(decoded, depth + 1)
            detection = unquote(unquote(item.replace('\\"', '"').replace("\\/", "/")))
            if (_PAYLOAD_INTERNAL_TEXT.search(detection) or contains_secret(detection)
                    or any(secret in detection for secret in secrets)):
                return "[redacted]"
            if "\\" in item and any(character in item for character in '{}[]"'):
                return "[redacted]"
            for match in _PAYLOAD_URL.finditer(detection):
                try:
                    url = urlsplit(match.group())
                    if (url.username or url.password or (url.hostname or "").startswith("private.")
                            or any(_payload_private_key(key) for key, _ in _url_parameters(url))):
                        return "[redacted]"
                except ValueError:
                    return "[redacted]"
            decoder = json.JSONDecoder()
            cursor = 0
            fragments = []
            for index, match in enumerate(re.finditer(r"[\[{]", item)):
                if index >= 128:
                    truncated = True
                    return "[omitted: inspection limit]"
                if match.start() < cursor:
                    continue
                try:
                    nested, consumed = decoder.raw_decode(item[match.start():])
                except (ValueError, RecursionError):
                    continue
                fragments.extend((item[cursor:match.start()], json.dumps(visit(nested, depth + 1))))
                cursor = match.start() + consumed
                if nodes > 1024:
                    truncated = True
                    return "[omitted: inspection limit]"
            return "".join(fragments) + item[cursor:] if fragments else item
        if isinstance(item, (dict, list, tuple)):
            if id(item) in ancestors:
                truncated = True
                return "[omitted: cycle]"
            ancestors.add(id(item))
            try:
                if isinstance(item, dict):
                    output = {}
                    for key, nested in item.items():
                        if nodes >= 1024 or text_budget <= 0:
                            truncated = True
                            break
                        if not isinstance(key, str) or len(key) > 240:
                            truncated = True
                            continue
                        safe_key = visit(key, depth + 1)
                        if not isinstance(safe_key, str):
                            safe_key = "[redacted key]"
                        output[safe_key] = ("[redacted]" if _payload_private_key(key, nested)
                                            else visit(nested, depth + 1))
                    return output
                output = []
                for nested in item:
                    if nodes >= 1024 or text_budget <= 0:
                        truncated = True
                        break
                    output.append(visit(nested, depth + 1))
                return output
            finally:
                ancestors.remove(id(item))
        truncated = True
        return "[omitted: unsupported value]"

    sanitized = visit(value)
    payload = sanitized if isinstance(sanitized, str) else json.dumps(sanitized, indent=2)
    return payload[:_PAYLOAD_LIMIT], truncated or len(payload) > _PAYLOAD_LIMIT


def _native_arguments(arguments):
    if isinstance(arguments, str):
        if len(arguments) > _PAYLOAD_TEXT_BUDGET:
            return None
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            return None
    if not isinstance(arguments, dict):
        return None
    _, complete = _activity_secrets(arguments)
    return arguments if complete else None


def _connected_tools(tools) -> frozenset[str]:
    from services.session_review import tool_aliases

    from .native_mcp import tool_contract

    names: set[str] = set()
    for tool in tools:
        contract = tool_contract(tool)
        if contract is None:
            names.update(tool_aliases(str(getattr(tool, "name", getattr(tool, "__name__", "")))))
            continue
        for name in contract.get("allowed_tools") or ():
            names.update(tool_aliases(f"{contract.get('server_label', '')}___{name}"))
    return frozenset(names)


class ToolActivityTracker:
    def __init__(self, tools, state=None):
        from .native_mcp import tool_contract

        self.state = state if state is not None else {}
        self.native_server_keys = {
            tool_contract(tool)["server_label"]: tool._haris_mcp_server_key
            for tool in tools if getattr(tool, "_haris_mcp_server_key", None)
        }
        self.toolbox_names = {
            getattr(tool, "name", "") for tool in tools
            if getattr(tool, "_haris_toolbox_version", None)
        }
        # A Toolbox finds its tools on demand, so what it offers is not known up front.
        self.connected_tools = None if self.toolbox_names else _connected_tools(tools)

    def _canonical_id(self, call_id, metadata=None, arguments=None):
        for canonical, record in self.state.items():
            if call_id in record.get("native_calls", []):
                return canonical
        metadata = metadata or {}
        server = metadata.get("server_label")
        tool = metadata.get("tool_name")
        if not server or not tool:
            return call_id
        approval_id = metadata.get("approval_request_id")
        if approval_id:
            candidates = [canonical for canonical, record in self.state.items()
                          if record.get("native_approval") == approval_id]
        else:
            candidates = [canonical for canonical, record in self.state.items()
                          if record.get("native_identity") == (server, tool)
                          and record.get("native_approval")
                          and not record.get("native_calls") and not record.get("rejected")]
        if len(candidates) == 1:
            canonical = candidates[0]
            record = self.state[canonical]
            if record.get("native_identity") == (server, tool):
                if not approval_id:
                    actual = _native_arguments(metadata.get("_haris_native_arguments", arguments))
                    expected = record.get("native_arguments")
                    if (actual is None or expected is None
                            or not expected.keys() <= actual.keys()
                            or any(json.dumps(expected[key], sort_keys=True) !=
                                   json.dumps(actual[key], sort_keys=True) for key in expected)):
                        return call_id
                record.setdefault("native_calls", []).append(call_id)
                return canonical
        return call_id

    def _activity(self, call_id, name, arguments, phase, result=None):
        from .toolbox_policy import call_tool_target

        if not isinstance(call_id, str) or not 0 < len(call_id) <= 200:
            return None
        if isinstance(name, str):
            label, separator, tool = name.partition("___")
            if separator and label in self.native_server_keys:
                name = f"{self.native_server_keys[label]}{separator}{tool}"
        name = name if isinstance(name, str) and _ACTIVITY_NAME.fullmatch(name) else "tool"
        record = self.state.setdefault(call_id, {"name": name, "arguments": {}})
        if name != "tool":
            record["name"] = name
        if isinstance(arguments, dict) and arguments:
            record["arguments"] = arguments
        arguments = record["arguments"]
        name = record["name"]
        toolbox = name in self.toolbox_names
        target = None
        inputs = arguments
        if toolbox and name in ("call_tool", "call_tool_with_approval"):
            target = call_tool_target(arguments)
            if target and not _ACTIVITY_NAME.fullmatch(target):
                target = None
            inputs = arguments.get("arguments", {})
            if isinstance(inputs, str) and len(inputs) <= _PAYLOAD_TEXT_BUDGET:
                try:
                    inputs = json.loads(inputs)
                except (ValueError, RecursionError):
                    pass
        if phase == "awaiting_approval":
            record.pop("started", None)
        elif phase == "running":
            record.setdefault("started", time.perf_counter())
        duration = None
        if phase in ("completed", "failed") and "started" in record:
            duration = max(0, int((time.perf_counter() - record["started"]) * 1000))
        if record.get("rejected"):
            phase = "rejected"
        secrets, complete = _activity_secrets(inputs)
        input_payload, input_truncated = _activity_payload(inputs, secrets, complete)
        result_payload, result_truncated = _activity_payload(
            result if phase in ("completed", "failed") else None, secrets, complete,
        )
        projected_inputs = _activity_inputs(inputs) if complete else {}
        for key, value in projected_inputs.items():
            if isinstance(value, str) and any(
                secret in unquote(unquote(value.replace('\\"', '"').replace("\\/", "/")))
                for secret in secrets
            ):
                projected_inputs[key] = "[redacted]"
        return ToolActivity(
            call_id=call_id, tool_name=name, source="Toolbox" if toolbox else "Tool",
            target_tool=target, phase=phase, inputs=projected_inputs, duration_ms=duration,
            result_summary=(_activity_result(result) if phase == "completed" else
                            "Tool did not complete." if phase == "failed" else None),
            input_payload=input_payload, input_payload_truncated=input_truncated,
            result_payload=result_payload, result_payload_truncated=result_truncated,
        )

    def start(self, call_id, name, arguments, phase="running", metadata=None):
        call_id = self._canonical_id(call_id, metadata, arguments)
        if (phase == "running" and self.state.get(call_id, {}).get("last", {}).get("phase")
                in ("completed", "failed", "rejected")):
            return None
        activity = self._activity(call_id, name, arguments, phase)
        if activity is None:
            return None
        record = self.state[call_id]
        if record.get("last") == activity.model_dump():
            return None
        record["last"] = activity.model_dump()
        return format_tool_start(name, activity=activity)

    def approval(self, request):
        call = getattr(request, "function_call", None)
        if call is None:
            return None
        call_id = call.call_id or request.id
        server = getattr(call, "additional_properties", {}).get("server_label")
        if server:
            record = self.state.setdefault(call_id, {"name": call.name, "arguments": {}})
            record["native_approval"] = request.id
            record["native_identity"] = (server, call.name)
            record["native_arguments"] = _native_arguments(getattr(call, "arguments", None))
        arguments = getattr(call, "arguments", {})
        if isinstance(arguments, str) and len(arguments) <= 65536:
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        return self.start(call_id, f"{server}___{call.name}" if server else call.name,
                  arguments, "awaiting_approval")

    def decide(self, requests, approved):
        events = []
        for request in requests:
            call = getattr(request, "function_call", None)
            if call is not None and not approved:
                record = self.state.setdefault(call.call_id or request.id, {
                    "name": call.name, "arguments": {},
                })
                record["rejected"] = True
                if event := self.start(call.call_id or request.id, record["name"], {}, "rejected"):
                    events.append(event)
        return events

    def call_identity(self, content, name, arguments):
        metadata = getattr(content, "additional_properties", None) or {}
        call_id = self._canonical_id(content.call_id, metadata, arguments)
        record = self.state.get(call_id, {})
        if record.get("rejected"):
            return None, name, arguments
        if name == "tool":
            name = record.get("name") or metadata.get("tool_name") or name
        cached = record.get("arguments") or {}
        if "_haris_native_arguments" in metadata:
            terminal = _native_arguments(metadata["_haris_native_arguments"])
            if terminal is not None:
                return call_id, name, {**cached, **(arguments or {}), **terminal}
        return call_id, name, arguments or cached

    def result(self, call_id, name, arguments, result, error, metadata=None):
        call_id = self._canonical_id(call_id, metadata, arguments)
        if (metadata and metadata.get("server_label")
            and self.state.get(call_id, {}).get("last", {}).get("phase")
            in ("completed", "failed", "rejected")):
            return None
        error = error or tool_result_error(name, result)
        preview = result
        if error:
            if not isinstance(error, MCPToolError):
                error = MCPToolError()
            preview = {"category": error.category}
            if error.status_code is not None:
                preview["status_code"] = error.status_code
            if error.retry_seconds is not None and math.isfinite(error.retry_seconds):
                preview["retry_seconds"] = error.retry_seconds
        activity = self._activity(call_id, name, arguments, "failed" if error else "completed", preview)
        if activity is not None:
            record = self.state[call_id]
            record["last"] = activity.model_dump()
        return format_tool_result(name, error, result, activity=activity)


class MCPToolError(RuntimeError):
    """Only allowlisted diagnostics may cross the MCP error boundary."""

    def __init__(self, status: int | None = None, retry: float | None = None):
        self.status_code = status
        self.retry_seconds = retry
        self.category = {429: "throttled", 401: "authentication", 403: "permissions",
                         400: "invalid_input", 404: "scope_not_found"}.get(status or 0, "unknown")
        message = {
            429: "The tool's service is temporarily rate limited. Please wait a moment, then try again.",
            401: "The tool could not authenticate. Reconnect the MCP server and try again.",
            403: "The tool does not have permission. Check access to the requested resource.",
            400: "The tool could not accept the request. Check the inputs and try again.",
            404: "The tool could not find the requested scope. Check the resource and subscription.",
        }.get(status or 0, "The MCP tool could not complete the request. Try again or check the server connection.")
        if status == 429 and retry is not None:
            message = message.replace("wait a moment", f"wait {math.ceil(retry)} seconds")
        super().__init__(message)


def _mcp_error_metadata(result: Any, depth: int = 0) -> tuple[int | None, float | None]:
    """Bounded inspection; never return server text, URLs, IDs, or unknown codes."""
    if depth > 5:
        return None, None
    codes = {"toomanyrequests": 429, "ratelimitexceeded": 429, "throttled": 429,
             "throttling": 429, "unauthorized": 401, "authenticationfailed": 401,
             "forbidden": 403, "authorizationfailed": 403, "accessdenied": 403,
             "badrequest": 400, "invalidargument": 400, "invalidparams": 400,
             "notfound": 404, "resourcenotfound": 404}
    status, retry = None, None
    if isinstance(result, str):
        text = result[:8192]
        try:
            return _mcp_error_metadata(json.loads(text), depth + 1)
        except (ValueError, TypeError, RecursionError):
            # Multiple MCP text blocks may put a human prefix before a JSON error.
            start = text.find("{")
            if start >= 0:
                try:
                    nested, _ = json.JSONDecoder().raw_decode(text[start:])
                    return _mcp_error_metadata(nested, depth + 1)
                except (ValueError, TypeError, RecursionError):
                    pass
            match = re.search(r"\b(?:HTTP(?:\s+status)?|status(?:_code|\s+code)?)"
                              r"\s*[:=]?\s*(400|401|403|404|429)\b", text, re.I)
            if match:
                return int(match.group(1)), None
            for phrase, code in (("too many requests", 429), ("rate limit", 429),
                                 ("authentication failed", 401), ("permission denied", 403),
                                 ("access denied", 403)):
                if phrase in text.lower():
                    return code, None
    elif isinstance(result, dict):
        for key in ("status_code", "statusCode", "httpStatusCode", "status"):
            value = result.get(key)
            if str(value) in {"400", "401", "403", "404", "429"}:
                status = int(str(value))
                break
        error_code = result.get("code")
        if status is None and isinstance(error_code, str):
            status = codes.get(re.sub(r"[ _-]", "", error_code).lower())
        retry = parse_retry_after(result.get("headers"))
        for key in ("error", "content", "text", "message", "details", "innererror", "innerError"):
            nested_status, nested_retry = _mcp_error_metadata(result.get(key), depth + 1)
            status = status if status is not None else nested_status
            retry = retry if retry is not None else nested_retry
    elif isinstance(result, list):
        for item in result[:16]:
            nested_status, nested_retry = _mcp_error_metadata(item, depth + 1)
            status = status if status is not None else nested_status
            retry = retry if retry is not None else nested_retry
    return status, retry


def tool_result_error(name: str, result: Any) -> Exception | None:
    """Recognize explicit tool failures without guessing from arbitrary tool text."""
    if isinstance(result, str):
        if name == "load_skill" and (
            result in ("Error: Skill name must not be empty.", "Error: Skill name cannot be empty.")
            or re.fullmatch(r"Error: Skill '.*' not found\.", result, re.DOTALL)
        ):
            return RuntimeError("Skill could not be loaded.")
        if name in ("propose_new_skill", "propose_skill_update") and not result.startswith("Skill '"):
            return RuntimeError("Skill proposal was not confirmed.")
        prefix = f"MCP tool '{name}' "
        if result.startswith((prefix + "failed", prefix + "timed out")):
            status, retry = _mcp_error_metadata(result)
            return MCPToolError(status, retry)
        try:
            result = json.loads(result)
        except (ValueError, TypeError, RecursionError):
            return None
    if not isinstance(result, dict) or result.get("isError") is False:
        return None
    error_payload = result.get("error")
    if isinstance(error_payload, dict):
        error_values = (error_payload.get("message"), error_payload.get("code"))
    else:
        error_values = (error_payload,)
    implicit_error = any(
        isinstance(value, str) and bool(value.strip()) for value in error_values
    )
    if result.get("isError") is True or implicit_error:
        status, retry = _mcp_error_metadata(result)
        error = MCPToolError(status, retry)
        logger.warning("MCP tool failure category=%s status=%s retry_seconds=%s",
                       error.category, status, retry)
        return error
    return None


def format_tool_result(name: str, error: Exception | None = None, result: Any = None,
                       *, activity: ToolActivity | None = None) -> str:
    if error is None:
        error = tool_result_error(name, result)
    content = f"{name} failed: {error}" if error else f"{name} completed"
    provenance = None
    if error is None:
        prov_block = get_provenance(result)
        if prov_block:
            filtered = {k: v for k, v in prov_block.items() if k in _PROVENANCE_WIRE_FIELDS}
            provenance = Provenance(**filtered)
    return encode_sse(ToolResult(content=content, tool_name=name, provenance=provenance, activity=activity,
                                status="failed" if error else "completed"))


def format_error(content: str | Exception, role: str = "agent") -> str:
    if isinstance(content, Exception):
        content = user_error_message(content)
    return encode_sse(ErrorEvent(role=role, content=content))


def format_done(*, reply_seq: int | None = None, reply_id: str | None = None) -> str:
    return encode_sse(Done(reply_seq=reply_seq, reply_id=reply_id))
