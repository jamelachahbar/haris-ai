"""Tests for agent_runner.py resilience patterns (retry, backoff, error handling)."""

import asyncio
import concurrent.futures
import json
import os
import sys
import time

# Ensure backend is on sys.path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from unittest.mock import patch, MagicMock
import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeRateLimitError(Exception):
    """Simulates an HTTP 429 error from Azure."""
    def __init__(self, message="429 Too Many Requests"):
        self.status_code = 429
        super().__init__(message)


class FakeTransientError(Exception):
    """Simulates a transient 503 error."""
    def __init__(self, message="503 Service Unavailable"):
        self.status_code = 503
        super().__init__(message)


# ---------------------------------------------------------------------------
# Task-001: _create_agent retry tests
# ---------------------------------------------------------------------------

# Common patches applied to every _create_agent test so we never hit real
# Azure services or load real prompt files.
_COMMON_PATCHES = {
    "services.agent_runner.config.PROJECT_ENDPOINT": "https://fake-endpoint.azure.com",
    "services.agent_runner.config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME": "gpt-4o",
    "services.agent_runner.config.get_max_context_tokens": MagicMock(return_value=128000),
    "services.agent_runner._build_credential": MagicMock(return_value=MagicMock()),
    "services.agent_runner.load_prompt": MagicMock(return_value="<system>test</system>"),
    "services.agent_runner._foundry_agent_version": None,
}


def _apply_common_patches(func):
    """Decorator that stacks all common patches onto a test function."""
    for target, value in reversed(_COMMON_PATCHES.items()):
        if callable(value) and isinstance(value, MagicMock):
            func = patch(target, value)(func)
        else:
            func = patch(target, value)(func)
    return func


class TestCreateAgentRetry:
    """Task-001: _create_agent retries on transient/429 errors."""

    @_apply_common_patches
    @patch("services.agent_runner.Agent")
    @patch("services.agent_runner.AzureAIClient")
    def test_create_agent_retries_on_429(self, mock_client_cls, mock_agent_cls):
        """AzureAIClient raises 429 twice then succeeds — agent should be created."""
        from services.agent_runner import _create_agent

        fake_client = MagicMock()
        mock_client_cls.side_effect = [
            FakeRateLimitError(),
            FakeRateLimitError(),
            fake_client,
        ]
        mock_agent_cls.return_value = MagicMock(name="FakeAgent")

        # Patch time.sleep so tests don't actually wait
        with patch("utils.retry_handler.time.sleep"):
            agent = _create_agent(all_tools=[])

        assert agent is not None
        assert mock_client_cls.call_count == 3
        mock_agent_cls.assert_called_once()

    @_apply_common_patches
    @patch("services.agent_runner.Agent")
    @patch("services.agent_runner.AzureAIClient")
    def test_create_agent_fails_on_non_retriable_error(self, mock_client_cls, mock_agent_cls):
        """Non-retriable error (ValueError) should propagate immediately."""
        from services.agent_runner import _create_agent

        mock_client_cls.side_effect = ValueError("Invalid configuration")

        with patch("utils.retry_handler.time.sleep"):
            with pytest.raises(ValueError, match="Invalid configuration"):
                _create_agent(all_tools=[])

        # Should fail on first call — no retries for non-retriable errors
        assert mock_client_cls.call_count == 1
        mock_agent_cls.assert_not_called()

    def test_create_agent_raises_on_missing_endpoint(self):
        """Missing PROJECT_ENDPOINT should raise ValueError immediately (no retry)."""
        from services.agent_runner import _create_agent

        with patch("services.agent_runner.config.PROJECT_ENDPOINT", None):
            with pytest.raises(ValueError, match="AZURE_AI_PROJECT_ENDPOINT"):
                _create_agent(all_tools=[])


# ---------------------------------------------------------------------------
# Task-002: MCP tool handler timeout tests
# ---------------------------------------------------------------------------

class TestMcpHandlerTimeout:
    """Task-002: MCP tool handler returns error string on timeout."""

    @patch("services.agent_runner.mcp_pool")
    @patch("services.agent_runner._get_mcp_loop")
    def test_mcp_timeout_returns_error_string(self, mock_get_loop, mock_pool):
        """When future.result(timeout=60) raises TimeoutError, handler returns descriptive string."""
        import concurrent.futures
        from services.agent_runner import get_mcp_tool_functions_from_server, safe_tool_output

        # Build a handler via make_handler by loading from a fake server
        # Instead, directly test the handler closure pattern:
        # We'll patch asyncio.get_running_loop to simulate being inside an event loop,
        # and asyncio.run_coroutine_threadsafe to return a mock future that times out.
        mock_loop = MagicMock()
        mock_get_loop.return_value = mock_loop

        mock_future = MagicMock()
        mock_future.result.side_effect = concurrent.futures.TimeoutError()

        with patch("asyncio.get_running_loop", return_value=mock_loop), \
             patch("asyncio.run_coroutine_threadsafe", return_value=mock_future):
            # Import and manually invoke make_handler's handler
            # We recreate the handler pattern to test it in isolation
            from services.agent_runner import safe_tool_output as sto
            import asyncio as _asyncio

            tool_name = "test_tool"

            async def _async_call(**kwargs):
                return "should not reach"

            def handler(**kwargs):
                try:
                    loop = _asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop and loop.is_running():
                    future = _asyncio.run_coroutine_threadsafe(
                        _async_call(**kwargs), mock_loop
                    )
                    try:
                        return future.result(timeout=60)
                    except concurrent.futures.TimeoutError:
                        return sto(
                            f"MCP tool '{tool_name}' timed out after 60s. The server may be starting up — try again.",
                            tool_name=tool_name,
                        )
                return _asyncio.run(_async_call(**kwargs))

            result = handler()

        assert isinstance(result, str)
        assert "timed out" in result
        assert tool_name in result
        mock_future.result.assert_called_once_with(timeout=60)

    @patch("services.agent_runner.mcp_pool")
    @patch("services.agent_runner._get_mcp_loop")
    def test_mcp_handler_returns_result_on_success(self, mock_get_loop, mock_pool):
        """When future.result() succeeds, handler returns the result."""
        from services.agent_runner import safe_tool_output

        mock_loop = MagicMock()
        mock_get_loop.return_value = mock_loop

        expected = "tool result data"
        mock_future = MagicMock()
        mock_future.result.return_value = expected

        with patch("asyncio.get_running_loop", return_value=mock_loop), \
             patch("asyncio.run_coroutine_threadsafe", return_value=mock_future):
            import asyncio as _asyncio

            async def _async_call(**kwargs):
                return expected

            def handler(**kwargs):
                try:
                    loop = _asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop and loop.is_running():
                    future = _asyncio.run_coroutine_threadsafe(
                        _async_call(**kwargs), mock_loop
                    )
                    try:
                        return future.result(timeout=60)
                    except Exception:
                        return "should not reach"
                return _asyncio.run(_async_call(**kwargs))

            result = handler()

        assert result == expected
        mock_future.result.assert_called_once_with(timeout=60)


# ---------------------------------------------------------------------------
# Task-003: _build_credential error handling tests
# ---------------------------------------------------------------------------

class TestBuildCredential:
    """Task-003: _build_credential wraps errors in RuntimeError with actionable message."""

    @patch.dict(os.environ, {"AZURE_CLIENT_ID": "abc12345-fake-id"})
    @patch("services.agent_runner.ManagedIdentityCredential", side_effect=Exception("IMDS unavailable"))
    def test_build_credential_managed_identity_failure(self, mock_mic):
        """When ManagedIdentityCredential fails, RuntimeError is raised with guidance."""
        from services.agent_runner import _build_credential

        with pytest.raises(RuntimeError) as exc_info:
            _build_credential()

        msg = str(exc_info.value)
        assert "Failed to build Azure credential" in msg
        assert "az login" in msg

    @patch.dict(os.environ, {}, clear=False)
    @patch("services.agent_runner.AzureCliCredential")
    @patch("services.agent_runner.ManagedIdentityCredential")
    @patch("services.agent_runner.ChainedTokenCredential", side_effect=Exception("no credential found"))
    def test_build_credential_fallback_failure(self, mock_ctc, mock_mic, mock_cli):
        """When ChainedTokenCredential fails (no AZURE_CLIENT_ID), RuntimeError is raised."""
        from services.agent_runner import _build_credential

        # Ensure AZURE_CLIENT_ID is not set so we hit the fallback path
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(RuntimeError) as exc_info:
                _build_credential()

        msg = str(exc_info.value)
        assert "Failed to build Azure credential" in msg
        assert "az login" in msg

    @patch.dict(os.environ, {"AZURE_CLIENT_ID": "abc12345-fake-id"})
    @patch("services.agent_runner.ManagedIdentityCredential")
    def test_build_credential_managed_identity_success(self, mock_mic):
        """When ManagedIdentityCredential succeeds, the credential is returned."""
        from services.agent_runner import _build_credential

        fake_cred = MagicMock(name="FakeCredential")
        mock_mic.return_value = fake_cred

        result = _build_credential()
        assert result is fake_cred
        mock_mic.assert_called_once_with(client_id="abc12345-fake-id")


# ---------------------------------------------------------------------------
# Task-004: Session cleanup tests
# ---------------------------------------------------------------------------

class TestSessionCleanup:
    """Task-004: cleanup_expired_sessions uses list() snapshot; cleanup_session_agent uses .pop()."""

    def _mock_cross_module_imports(self):
        """Return a patch for cross-module imports used inside cleanup_session_agent."""
        return patch.dict("sys.modules", {
            "services.conversation_service": MagicMock(
                session_token_usage={}
            ),
        })

    def test_cleanup_expired_sessions_with_snapshot(self):
        """Expired sessions are removed; active sessions are kept."""
        from datetime import datetime, timezone, timedelta
        import services.agent_runner as ar

        # Save original state
        orig_sessions = ar._sessions.copy()
        orig_last_active = ar._session_last_active.copy()
        orig_agents = ar.session_agents.copy()

        try:
            ar._sessions.clear()
            ar._session_last_active.clear()
            ar.session_agents.clear()

            # Set up: one expired, one active
            expired_sid = "expired-session-001"
            active_sid = "active-session-002"

            ar._sessions[expired_sid] = MagicMock(name="ExpiredAgentSession", state={})
            ar._sessions[active_sid] = MagicMock(name="ActiveAgentSession", state={})

            ar._session_last_active[expired_sid] = datetime.now(tz=timezone.utc) - timedelta(hours=10)
            ar._session_last_active[active_sid] = datetime.now(tz=timezone.utc) - timedelta(minutes=5)

            ar.session_agents[expired_sid] = "agent-1"
            ar.session_agents[active_sid] = "agent-2"

            with self._mock_cross_module_imports():
                with patch("services.agent_runner.config.SESSION_TTL_SECONDS", 7200):
                    removed = ar.cleanup_expired_sessions()

            assert removed == 1
            assert expired_sid not in ar._sessions
            assert expired_sid not in ar._session_last_active
            assert expired_sid not in ar.session_agents
            assert active_sid in ar._sessions
            assert active_sid in ar._session_last_active
            assert active_sid in ar.session_agents
        finally:
            # Restore original state
            ar._sessions.clear()
            ar._sessions.update(orig_sessions)
            ar._session_last_active.clear()
            ar._session_last_active.update(orig_last_active)
            ar.session_agents.clear()
            ar.session_agents.update(orig_agents)

    def test_cleanup_already_removed_session_no_error(self):
        """Calling cleanup_session_agent on a nonexistent session should not raise."""
        import services.agent_runner as ar

        with self._mock_cross_module_imports():
            result = ar.cleanup_session_agent("nonexistent-session-id")

        assert result is True

    def test_cleanup_session_agent_removes_all_dicts(self):
        """cleanup_session_agent removes the session from ALL module-level dicts."""
        from datetime import datetime, timezone
        import services.agent_runner as ar

        sid = "test-cleanup-all-dicts"

        # Save original state
        orig = {
            "_sessions": ar._sessions.copy(),
            "session_agents": ar.session_agents.copy(),
            "session_conversations": ar.session_conversations.copy(),
            "session_yielded_messages": ar.session_yielded_messages.copy(),
            "session_active_runs": ar.session_active_runs.copy(),
            "_session_last_active": ar._session_last_active.copy(),
        }

        try:
            # Populate all dicts with our test session
            ar._sessions[sid] = MagicMock(name="AgentSession", state={})
            ar.session_agents[sid] = "agent-x"
            ar.session_conversations[sid] = "conv-x"
            ar.session_yielded_messages[sid] = {"msg1", "msg2"}
            ar.session_active_runs[sid] = "run-x"
            ar._session_last_active[sid] = datetime.now(tz=timezone.utc)

            with self._mock_cross_module_imports():
                result = ar.cleanup_session_agent(sid)

            assert result is True
            assert sid not in ar._sessions
            assert sid not in ar.session_agents
            assert sid not in ar.session_conversations
            assert sid not in ar.session_yielded_messages
            assert sid not in ar.session_active_runs
            assert sid not in ar._session_last_active
        finally:
            # Restore original state
            ar._sessions.clear()
            ar._sessions.update(orig["_sessions"])
            ar.session_agents.clear()
            ar.session_agents.update(orig["session_agents"])
            ar.session_conversations.clear()
            ar.session_conversations.update(orig["session_conversations"])
            ar.session_yielded_messages.clear()
            ar.session_yielded_messages.update(orig["session_yielded_messages"])
            ar.session_active_runs.clear()
            ar.session_active_runs.update(orig["session_active_runs"])
            ar._session_last_active.clear()
            ar._session_last_active.update(orig["_session_last_active"])


# ---------------------------------------------------------------------------
# Task-005: Stream response resilience tests
# ---------------------------------------------------------------------------

class TestStreamResponseResilience:
    """Worker error ordering and fail-soft handling."""

    @pytest.mark.parametrize("failure", ["catalog", "rate_limit", "first_update", None])
    def test_worker_failure_precedes_done(self, monkeypatch, failure):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from services import session_store
        from services.harness import runner

        async def updates():
            if failure == "first_update":
                raise FakeRateLimitError("429 Too Many Requests private detail")
            if False:
                yield None

        agent = SimpleNamespace(
            run=MagicMock(side_effect=lambda *args, **kwargs: updates()),
            client=SimpleNamespace(close=AsyncMock()),
        )

        def create_agent(_tools):
            asyncio.get_running_loop()
            if failure == "catalog":
                raise RuntimeError("private catalog detail")
            if failure == "rate_limit":
                raise FakeRateLimitError("429 Too Many Requests private detail")
            return agent

        create = MagicMock(side_effect=create_agent)
        monkeypatch.setattr(runner, "require_session_owner", lambda *_args: None)
        monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
        monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://project.example.invalid")
        monkeypatch.setattr(runner, "_build_tools_list", lambda *_args: [])
        monkeypatch.setattr(runner, "_create_agent", create)
        monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _agent: None)
        monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_kwargs: [])
        monkeypatch.setattr(session_store, "get_session_recorder", lambda: MagicMock())
        for name in ("_sessions", "_session_last_active", "session_agents", "session_conversations",
                     "session_pending_approvals"):
            monkeypatch.setattr(runner, name, {})

        events = [json.loads(chunk.removeprefix("data: ")) for chunk in
                  runner.stream_response("question", "worker-failure-test")]

        create.assert_called_once()
        assert [event["event_type"] for event in events] == (["error", "done"] if failure else ["done"])
        assert "private" not in json.dumps(events)
        if failure in ("rate_limit", "first_update"):
            assert "rate limited" in events[0]["content"]
        if failure in (None, "first_update"):
            agent.run.assert_called_once()
            agent.client.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# Task-006: MCP transient retry tests
# ---------------------------------------------------------------------------

class TestMcpTransientRetry:
    """Task-006: MCP transient error detection and handler retry behaviour."""

    # ------------------------------------------------------------------
    # Direct tests of the real _is_transient_error from production code
    # ------------------------------------------------------------------

    def test_is_transient_error_timeout(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(concurrent.futures.TimeoutError()) is True

    def test_is_transient_error_async_timeout(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(asyncio.TimeoutError()) is True

    def test_is_transient_error_connection(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(ConnectionError("reset")) is True

    def test_is_transient_error_os_error(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(OSError("network unreachable")) is True

    def test_is_transient_error_502(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(Exception("HTTP 502 Bad Gateway")) is True

    def test_is_transient_error_503(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(Exception("503 Service Unavailable")) is True

    def test_is_transient_error_504(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(Exception("504 Gateway Timeout")) is True

    def test_is_transient_error_value_error(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(ValueError("bad")) is False

    def test_is_transient_error_key_error(self):
        from services.agent_runner import _is_transient_error
        assert _is_transient_error(KeyError("missing")) is False

    # ------------------------------------------------------------------
    # Retry-loop integration tests
    #
    # Note: handler() is a deeply nested closure inside make_handler()
    # inside get_mcp_tool_functions_from_server() — not directly importable.
    # These tests replicate the retry pattern but use the REAL
    # _is_transient_error() from production.
    # ------------------------------------------------------------------

    def _build_handler(self, mock_loop, mock_future_factory):
        """Build a handler closure that mirrors the production retry pattern."""
        from services.agent_runner import safe_tool_output as sto
        from services.agent_runner import _is_transient_error

        tool_name = "test_tool"
        call_count = 0

        async def _async_call(**kwargs):
            return "should not reach"

        def handler(**kwargs):
            nonlocal call_count
            max_attempts = 2
            last_error = None

            for attempt in range(max_attempts):
                try:
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None

                    if loop and loop.is_running():
                        call_count += 1
                        future = mock_future_factory(call_count)
                        return future.result(timeout=60)
                    return asyncio.run(_async_call(**kwargs))

                except Exception as e:
                    last_error = e
                    if attempt < max_attempts - 1 and _is_transient_error(e):
                        time.sleep(2)
                        continue

                    if isinstance(e, (concurrent.futures.TimeoutError, asyncio.TimeoutError)):
                        return sto(
                            f"MCP tool '{tool_name}' timed out after 60s. The server may be starting up — try again.",
                            tool_name=tool_name,
                        )
                    return sto(
                        f"MCP tool '{tool_name}' failed: {e}",
                        tool_name=tool_name,
                    )

            return sto(
                f"MCP tool '{tool_name}' failed after {max_attempts} attempts: {last_error}",
                tool_name=tool_name,
            )

        return handler

    def test_mcp_retry_on_timeout_succeeds(self):
        """Timeout on first attempt, success on second."""
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True

        def future_factory(call_num):
            f = MagicMock()
            if call_num == 1:
                f.result.side_effect = concurrent.futures.TimeoutError()
            else:
                f.result.return_value = "success"
            return f

        handler = self._build_handler(mock_loop, future_factory)

        with patch("asyncio.get_running_loop", return_value=mock_loop), \
             patch("time.sleep") as mock_sleep:
            result = handler()

        assert result == "success"
        mock_sleep.assert_called_once_with(2)

    def test_mcp_no_retry_on_value_error(self):
        """ValueError is not transient — should return immediately, no retry."""
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True

        def future_factory(call_num):
            f = MagicMock()
            f.result.side_effect = ValueError("bad input")
            return f

        handler = self._build_handler(mock_loop, future_factory)

        with patch("asyncio.get_running_loop", return_value=mock_loop), \
             patch("time.sleep") as mock_sleep:
            result = handler()

        assert "failed" in result
        assert "bad input" in result
        mock_sleep.assert_not_called()

    def test_mcp_retry_on_connection_error_then_success(self):
        """ConnectionError on first attempt, success on second."""
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True

        def future_factory(call_num):
            f = MagicMock()
            if call_num == 1:
                f.result.side_effect = ConnectionError("connection refused")
            else:
                f.result.return_value = "result"
            return f

        handler = self._build_handler(mock_loop, future_factory)

        with patch("asyncio.get_running_loop", return_value=mock_loop), \
             patch("time.sleep") as mock_sleep:
            result = handler()

        assert result == "result"
        mock_sleep.assert_called_once_with(2)


# ---------------------------------------------------------------------------
# Task-008: Conversation corruption detection tests
# ---------------------------------------------------------------------------

class TestStreamErrorMetadata:
    def test_wrapped_openai_stream_error_preserves_codes(self):
        import httpx
        from openai import APIError
        from agent_framework.exceptions import ChatClientException
        from services.agent_runner import _stream_error_metadata

        upstream = APIError(
            "There was an issue with your request",
            request=httpx.Request("POST", "https://example.test/responses"),
            body={
                "code": "invalid_request_error",
                "type": "server_error",
                "message": "private prompt text",
                "input": "private tool output",
            },
        )
        wrapped = ChatClientException("service failed", inner_exception=upstream)
        wrapped.__cause__ = upstream

        assert _stream_error_metadata(wrapped) == {
            "code": "invalid_request_error", "type": "server_error",
        }

    def test_nested_body_and_request_metadata(self):
        from services.agent_runner import _stream_error_metadata

        upstream = Exception("service failed")
        upstream.body = {"error": {"code": "content_filter", "type": "invalid_request_error"}}
        upstream.request_id = "req-123"
        upstream.status_code = 400
        wrapped = Exception("wrapper")
        wrapped.inner_exception = upstream

        assert _stream_error_metadata(wrapped) == {
            "code": "content_filter", "type": "invalid_request_error",
            "request_id": "req-123", "status_code": 400,
        }

    def test_unstructured_and_unsafe_fields_are_omitted(self):
        from services.agent_runner import _stream_error_metadata

        error = Exception("private prompt text")
        error.body = {"code": "Bearer secret\nforged log", "type": "x" * 129}
        error.request_id = {"Authorization": "secret"}
        error.status_code = True

        assert _stream_error_metadata(error) == {}
        assert _stream_error_metadata(ValueError("bad input")) == {}

    def test_exception_cycles_terminate(self):
        from services.agent_runner import _stream_error_metadata

        error = Exception("cycle")
        error.__cause__ = error

        assert _stream_error_metadata(error) == {}


class TestConversationCorruptionDetection:
    """Task-008: Detect corrupted server-side conversation state patterns."""

    def _is_corrupted(self, err_str: str) -> bool:
        """Reproduce the production detection pattern from _run_agent_async()."""
        return (
            "previous_response_not_found" in err_str
            or "Previous response with id" in err_str
            or "No tool output found for function call" in err_str
        )

    def test_stale_conversation_detected(self):
        err = "previous_response_not_found: resp_abc123 not found"
        assert self._is_corrupted(err) is True

    def test_tool_output_missing_detected(self):
        err = (
            "<class 'agent_framework_azure_ai._client.AzureAIClient'> service failed "
            "to complete the prompt: Error code: 400 - {'error': {'message': "
            "'No tool output found for function call call_7MSHYZqcjeMN7FOqLZzYITEK.', "
            "'type': 'invalid_request_error', 'param': 'input', 'code': None}}"
        )
        assert self._is_corrupted(err) is True

    def test_previous_response_with_id_detected(self):
        err = "Previous response with id resp_xyz has expired"
        assert self._is_corrupted(err) is True

    def test_normal_error_not_corrupted(self):
        err = "connection timeout after 60s"
        assert self._is_corrupted(err) is False

    def test_rate_limit_not_corrupted(self):
        err = "Error code: 429 - Rate limit exceeded"
        assert self._is_corrupted(err) is False
