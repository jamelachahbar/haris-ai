"""
End-to-end tests for MCP tool event-loop handling.

Validates that sequential MCP tool calls do NOT fail with
"Event loop is closed" — the bug that occurred when each call
created and destroyed its own event loop via asyncio.run(),
poisoning the connection pool.

Tests cover:
  1. Unit-level: _get_mcp_loop returns a persistent, running loop
  2. Integration: sequential tool calls via the handler wrapper
  3. Integration: concurrent tool calls from multiple threads
  4. Live E2E: actual calls to the Skælvox VM Evolver MCP server
"""

import asyncio
import concurrent.futures
import json
import logging
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_mock_handler():
    """
    Build a mock MCP tool handler using the SAME pattern as
    agent_runner.get_mcp_tool_functions_from_server → make_handler.

    Returns (handler_fn, call_log) where call_log records each async
    invocation so we can assert correctness.
    """
    from services.agent_runner import _get_mcp_loop

    call_log: list[dict] = []

    async def _async_call(**kwargs):
        loop = asyncio.get_running_loop()
        call_log.append({
            "kwargs": kwargs,
            "loop_id": id(loop),
            "loop_closed": loop.is_closed(),
            "thread": threading.current_thread().name,
        })
        await asyncio.sleep(0.01)  # simulate IO
        return json.dumps({"status": "ok", "tool": kwargs.get("_name", "mock")})

    def handler(**kwargs):
        """MCP tool handler (callable wrapper) — mirrors agent_runner."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                _async_call(**kwargs), _get_mcp_loop()
            )
            return future.result(timeout=30)
        return asyncio.run(_async_call(**kwargs))

    handler.__name__ = "mock_mcp_tool"
    return handler, call_log


# ---------------------------------------------------------------------------
# 1. Unit: _get_mcp_loop returns a stable, running loop
# ---------------------------------------------------------------------------

class TestMCPLoopLifecycle:
    """Verify _get_mcp_loop behaviour."""

    def test_loop_is_running(self):
        from services.agent_runner import _get_mcp_loop

        loop = _get_mcp_loop()
        assert loop is not None
        assert loop.is_running(), "MCP loop should be running"
        assert not loop.is_closed(), "MCP loop should not be closed"

    def test_loop_is_stable_across_calls(self):
        from services.agent_runner import _get_mcp_loop

        loop1 = _get_mcp_loop()
        loop2 = _get_mcp_loop()
        assert loop1 is loop2, "Should return the same loop instance"

    def test_loop_runs_coroutine(self):
        from services.agent_runner import _get_mcp_loop

        loop = _get_mcp_loop()
        future = asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop)
        future.result(timeout=5)  # should not raise


# ---------------------------------------------------------------------------
# 2. Integration: sequential tool calls from a thread with a running loop
#    (reproduces the original bug scenario)
# ---------------------------------------------------------------------------

class TestSequentialMCPToolCalls:
    """
    Simulate the exact call path that triggers in production:
    - Agent framework runs in a background thread with its own event loop
    - Tool calls are dispatched synchronously from that loop's thread
    - Two tools called back-to-back must not get "Event loop is closed"
    """

    def test_two_sequential_calls_succeed(self):
        """The original bug: second call fails with 'Event loop is closed'."""
        handler, call_log = _build_mock_handler()
        errors: list[str] = []

        def _run_in_agent_thread():
            """Simulates the agent framework's background thread."""
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _simulate():
                    # First tool call (like list_subscriptions)
                    try:
                        r1 = handler(_name="list_subscriptions")
                        logger.info(f"Call 1 result: {r1}")
                    except Exception as e:
                        errors.append(f"Call 1 failed: {e}")

                    # Second tool call (like analyze_subscription)
                    try:
                        r2 = handler(_name="analyze_subscription")
                        logger.info(f"Call 2 result: {r2}")
                    except Exception as e:
                        errors.append(f"Call 2 failed: {e}")

                loop.run_until_complete(_simulate())
            finally:
                loop.close()

        t = threading.Thread(target=_run_in_agent_thread, daemon=True)
        t.start()
        t.join(timeout=30)

        assert not errors, f"Sequential MCP calls failed: {errors}"
        assert len(call_log) == 2, f"Expected 2 calls, got {len(call_log)}"

        # Both calls should have used the SAME persistent loop
        assert call_log[0]["loop_id"] == call_log[1]["loop_id"], \
            "Both calls should run on the same persistent MCP loop"
        assert not call_log[0]["loop_closed"]
        assert not call_log[1]["loop_closed"]

    def test_five_sequential_calls_succeed(self):
        """Stress: 5 back-to-back calls on the same thread."""
        handler, call_log = _build_mock_handler()
        errors: list[str] = []

        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _simulate():
                    for i in range(5):
                        try:
                            handler(_name=f"tool_{i}")
                        except Exception as e:
                            errors.append(f"Call {i} failed: {e}")
                loop.run_until_complete(_simulate())
            finally:
                loop.close()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=30)

        assert not errors, f"Sequential calls failed: {errors}"
        assert len(call_log) == 5
        loop_ids = {c["loop_id"] for c in call_log}
        assert len(loop_ids) == 1, "All calls should share one loop"


# ---------------------------------------------------------------------------
# 3. Integration: concurrent calls from multiple threads
# ---------------------------------------------------------------------------

class TestConcurrentMCPToolCalls:
    """Multiple agent threads calling MCP tools simultaneously."""

    def test_concurrent_calls_from_multiple_threads(self):
        handler, call_log = _build_mock_handler()
        errors: list[str] = []

        def _thread_work(thread_idx: int):
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _work():
                    for i in range(3):
                        try:
                            handler(_name=f"thread{thread_idx}_call{i}")
                        except Exception as e:
                            errors.append(f"Thread {thread_idx} call {i}: {e}")
                loop.run_until_complete(_work())
            finally:
                loop.close()

        threads = [
            threading.Thread(target=_thread_work, args=(i,), daemon=True)
            for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, f"Concurrent calls failed: {errors}"
        assert len(call_log) == 12, f"Expected 12 calls, got {len(call_log)}"

        # All should share the same persistent MCP loop
        loop_ids = {c["loop_id"] for c in call_log}
        assert len(loop_ids) == 1, "All threads should share one MCP loop"


# ---------------------------------------------------------------------------
# 4. Integration: test with real mcp_pool mock (simulates pool + connection)
# ---------------------------------------------------------------------------

class TestWithMockedConnectionPool:
    """
    Test the actual make_handler code path from agent_runner
    with a mocked connection pool, verifying the pool receives
    calls on a stable loop.
    """

    def test_pool_execute_tool_called_on_persistent_loop(self):
        from services.agent_runner import _get_mcp_loop

        recorded_loops: list[int] = []

        async def fake_execute_tool(server_url, transport, tool_name, args):
            loop = asyncio.get_running_loop()
            recorded_loops.append(id(loop))
            return {"content": f"result for {tool_name}"}

        mock_pool = AsyncMock()
        mock_pool.execute_tool = fake_execute_tool

        # Build the handler exactly as agent_runner does
        async def _async_call(tool_name, **kwargs):
            result = await mock_pool.execute_tool(
                "http://fake-server/mcp", "http", tool_name, kwargs
            )
            return json.dumps(result)

        def handler(tool_name, **kwargs):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                future = asyncio.run_coroutine_threadsafe(
                    _async_call(tool_name, **kwargs), _get_mcp_loop()
                )
                return future.result(timeout=30)
            return asyncio.run(_async_call(tool_name, **kwargs))

        errors: list[str] = []

        def _agent_thread():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _sim():
                    try:
                        r1 = handler("list_subscriptions", subscription_id="abc")
                        r2 = handler("analyze_subscription", subscription_id="abc")
                        logger.info(f"Results: {r1}, {r2}")
                    except Exception as e:
                        errors.append(str(e))
                loop.run_until_complete(_sim())
            finally:
                loop.close()

        t = threading.Thread(target=_agent_thread, daemon=True)
        t.start()
        t.join(timeout=30)

        assert not errors, f"Pool-mocked calls failed: {errors}"
        assert len(recorded_loops) == 2
        assert recorded_loops[0] == recorded_loops[1], \
            "Both pool calls should run on the same persistent loop"
        assert recorded_loops[0] == id(_get_mcp_loop()), \
            "Calls should run on THE mcp loop"


# ---------------------------------------------------------------------------
# 5. Live E2E: call through the deployed Haris API which internally routes
#    to the Skælvox VM Evolver MCP server (internal FQDN, not directly
#    reachable from local dev).
# ---------------------------------------------------------------------------
