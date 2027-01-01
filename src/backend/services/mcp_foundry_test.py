"""Bounded Foundry-side MCP discovery without tool execution or agent mutation."""

import asyncio
import os
import time
from collections.abc import Mapping

from services.mcp_native_policy import (
    NativeConnectionError,
    validate_connection_target,
    validate_custom,
)


def _value(item, name, default=None):
    return item.get(name, default) if isinstance(item, Mapping) else getattr(item, name, default)


def _result(status: str, *, tools=None, error=None) -> dict:
    names = tools or []
    return {
        "ok": status == "discovered", "connected": status == "discovered",
        "execution_mode": "foundry", "test_kind": "foundry_discovery", "status": status,
        "tool_count": len(names), "tools": names,
        **({"error": error} if error else {}),
    }


def _probe(server: dict, provisional: bool = False) -> dict:
    from core import config
    from services.harness.native_mcp import check_tool_names, make_tool

    deadline = time.monotonic() + min(max(server.get("timeout_seconds") or 25, 1), 25)
    def validate():
        if provisional:
            from services.mcp_admin import ConnectionSetup

            ConnectionSetup.model_validate({key: server[key] for key in ConnectionSetup.model_fields})
        else:
            validate_custom(server)

    validate()
    if os.getenv("HARIS_MCP_EXECUTION", "foundry").strip().lower() == "local":
        return _result("configuration_validated", error="Native execution is disabled; execution not verified.")
    model = config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME
    if not config.PROJECT_ENDPOINT or not model:
        return _result("configuration_validated", error="Configure the Foundry project and model; execution not verified.")
    project = validate_connection_target(server["project_connection_id"], server["url"])
    if time.monotonic() >= deadline:
        return _result("timeout", error="Foundry discovery timed out; execution not verified.")
    validate()
    # Real chat connections may use the longest label; fail here rather than in chat.
    check_tool_names(server["allowed_tools"])
    tool = make_tool("connection_test", {
        **server, **({"execution_mode": "admin_probe"} if provisional else {}),
        "native_mcp": {"connection_id": server["project_connection_id"],
                                 "allowed_tools": server["allowed_tools"]},
    })
    with project.get_openai_client(timeout=10, max_retries=0) as client:
        response = client.responses.create(
            model=model, tools=[{**tool.as_dict(), "require_approval": "always"}], tool_choice="none",
            input="Inspect the available tool names only. Do not call tools or request approval.",
            max_output_tokens=64, max_tool_calls=1, parallel_tool_calls=False,
            store=False, timeout=min(10, max(0.1, deadline - time.monotonic())),
        )
    validate()
    output = _value(response, "output", [])
    if not isinstance(output, list) or len(output) > 100:
        return _result("failed", error="Foundry discovery returned an unsupported output.")
    if any(_value(item, "type") == "mcp_approval_request" for item in output):
        return _result("approval_required", error="Discovery requested approval; no approval submitted. Execution not verified.")
    if any(_value(item, "type") == "mcp_call" for item in output):
        return _result("failed", error="Unexpected tool-call output; execution not verified.")
    listings = [item for item in output if _value(item, "type") == "mcp_list_tools"
                and _value(item, "server_label") == "connection_test"]
    if not listings:
        return _result("configuration_validated", error="No successful MCP tool listing returned; execution not verified.")
    if len(listings) != 1 or _value(listings[0], "error"):
        return _result("failed", error="Foundry could not list MCP tools. Review connection authorization.")
    tools = _value(listings[0], "tools", [])
    if not isinstance(tools, list) or not tools or len(tools) > 50:
        return _result("tool_mismatch", error="Listed tools do not match configured allowed_tools.")
    names = [_value(tool, "name") for tool in tools]
    if (
        any(not isinstance(name, str) or not name or len(name) > 128 for name in names)
        or len(set(names)) != len(names)
        or (not provisional and set(names) != set(server["allowed_tools"]))
    ):
        return _result("tool_mismatch", error="Listed tools do not match configured allowed_tools.")
    if provisional:
        names = [name for name in names if name in server["allowed_tools"]]
        if not names:
            return _result("tool_mismatch", error="No reviewed read-only tools were listed.")
    return _result("discovered", tools=sorted(names))


async def test_foundry_connection(server: dict) -> dict:
    validate_custom(server)
    try:
        timeout = min(max(server.get("timeout_seconds") or 25, 1), 25)
        return await asyncio.wait_for(asyncio.to_thread(_probe, dict(server)), timeout=timeout)
    except NativeConnectionError as exc:
        return _result(exc.status, error=str(exc))
    except (AttributeError, TypeError, ImportError):
        return _result("configuration_validated", error="Installed SDK cannot verify discovery safely; execution not verified.")
    except TimeoutError:
        return _result("timeout", error="Foundry discovery timed out; execution not verified.")
    except Exception as exc:
        if getattr(exc, "status_code", None) in (401, 403):
            return _result("authorization_required", error="Ask an administrator to authorize the approved Foundry connection, then retry.")
        return _result("failed", error="Foundry discovery failed. Review project, connection and model configuration; execution not verified.")
