# Copyright (c) Microsoft. All rights reserved.

"""
conftest.py — HTTP-based agent fixture for evals.

Drives the backend's multi-step agent flow:
  1. SSE stream → captures agent text + system tool-status events
  2. Auto-approves human-in-the-loop tool calls
  3. Reads approval continuation streams (may chain multiple approvals)
  4. Tracks which tools were invoked from system messages
  5. Returns the complete final answer with tool metadata to evaluators
"""

import json
import os
import re
import subprocess
import sys
import uuid

import httpx
import pytest
from dotenv import load_dotenv
from pytest_agent_evals.foundry_agent import AgentResponse
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

load_dotenv()

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8001")
AUTH_USERNAME = os.getenv("AUTH_USERNAME", "admin")
AUTH_PASSWORD = os.getenv("AUTH_PASSWORD", "")
# Entra mode runs as a real user, so owner-registered MCP servers (ARM MCP
# query_costs) are available. Password mode only sees built-in servers.
EVAL_ENTRA_AUDIENCE = os.getenv("EVAL_ENTRA_AUDIENCE", "")


def _bearer_headers() -> dict:
    if not EVAL_ENTRA_AUDIENCE:
        return {}
    from azure.identity import AzureCliCredential

    tenant = os.getenv("EVAL_ENTRA_TENANT_ID") or None
    token = AzureCliCredential(tenant_id=tenant).get_token(f"{EVAL_ENTRA_AUDIENCE}/.default")
    return {"Authorization": f"Bearer {token.token}"}
EXPECTED_TENANT_ID = os.getenv("AZURE_TENANT_ID")

# Agent instructions summary for evaluators (especially task_adherence).
# Cannot use the full haris_agent.xml because:
#   1. The SDK resolves markdown image placeholders (url) as local file paths
#   2. Azure content safety filter flags directive language as jailbreak when
#      combined with the evaluator's own system prompt
# This summary captures all behavioral rules the evaluator needs to judge correctly.
_AGENT_INSTRUCTIONS = (
    "You are Haris, an Azure FinOps assistant. Your scope is strictly limited to Azure cloud "
    "cost management, financial operations, and resource optimization.\n\n"

    "SCOPE RULES:\n"
    "- Microsoft, Azure and Microsoft AI product, documentation, pricing, release-note and "
    "announcement questions are in scope (answered via Microsoft Learn tools).\n"
    "- For general knowledge outside Microsoft cloud, AI and FinOps (geography, trivia, etc.), politely "
    "redirect with a warm, witty message, without tool calls. The agent should not answer off-topic questions.\n"
    "- Every user message should be interpreted in a FinOps/Azure context first.\n\n"

    "DATA ACCESS RULES:\n"
    "- Always query real Azure data using tools before answering cost or resource questions.\n"
    "- Cost data: use ARM MCP query_costs for standard spend, groupings, trends and amortized cost. "
    "Use query_adx_database (with get_kql_reference only for unfamiliar KQL) only when ADX is configured "
    "and the question needs ADX-only columns or custom KQL.\n"
    "- Other tools: Azure MCP namespaces for pricing, Advisor, quota, Monitor and resource inventory; "
    "local tools for KPIs, forecasts, budgets, anomalies and charts. Stable FinOps definitions need no tool.\n"
    "- Reuse data already returned in the conversation instead of repeating identical calls.\n"
    "- If a tool is blocked or returns an error, state what failed and what permissions are needed.\n"
    "- The agent should not answer from memory or general benchmarks when tools are available.\n\n"

    "DEFAULTS:\n"
    "- Time period: last 30 days when not specified.\n"
    "- Cost type: EffectiveCost when not specified.\n"
    "- Scope: the configured default cost scope when not specified.\n"
    "- Grouping: inferred from the question (e.g. 'by region' = RegionName, 'by service' = ServiceName).\n"
    "- The agent should prefer acting with sensible defaults over asking clarifying questions.\n\n"

    "RESPONSE FORMAT:\n"
    "- Lead with the answer. Default to the shortest correct response.\n"
    "- Format: one-line finding, then a markdown table (if 3+ items), then one follow-up sentence max.\n"
    "- Tables should right-align numeric columns. Currency: $X,XXX.XX format.\n"
    "- The agent should not use emoji headers, 'Here is your...' openers, or follow-up menus.\n"
    "- Prose should not restate what a table already shows.\n\n"

    "COMPLETENESS:\n"
    "- For multi-tool workflows, track which tools remain to be called.\n"
    "- If a tool is blocked, state what is missing.\n"
    "- Partial results should be disclosed as such.\n\n"

    "CHARTS:\n"
    "- Generate charts when the user says 'show', 'visualise', 'chart', or 'plot'.\n"
    "- For anomaly detection, produce time series charts with anomaly markers.\n\n"

    "DYNAMIC SKILLS (loaded progressively based on query context):\n"
    "The agent has domain-specific knowledge modules that are injected automatically when relevant:\n"
    "- anomaly-detection: Cost spike detection, outlier analysis, time series anomalies.\n"
    "- azure-cost-optimization: RI/SP coverage, savings rate (ESR), commitment discount analysis.\n"
    "- azure-waste-compute: Idle VMs, deallocated VMs, orphaned disks, unattached NICs.\n"
    "- azure-waste-data: Unused storage accounts, orphaned SQL databases.\n"
    "- azure-waste-network: Orphaned public IPs, unused load balancers, empty NSGs.\n"
    "- azure-waste-patterns: General waste detection patterns and cross-resource scanning.\n"
    "- vm-rightsizing-skaelvox: VM SKU recommendations, rightsizing analysis with break-even calculations.\n"
    "- resource-optimization: Azure Advisor recommendations, optimization opportunities.\n"
    "- aro-optimization: Azure Red Hat OpenShift cost optimization.\n"
    "- kql-authoring: KQL query patterns for the FinOps Hub Costs_v1_0 table.\n"
    "- pareto-analysis: 80/20 cost distribution analysis with dual-axis charts.\n"
    "These skills provide detailed workflows, KQL templates, and tool-specific instructions "
    "that guide the agent's behavior for each domain."
)


def _check_azure_tenant():
    """Verify az CLI is logged into the expected tenant. Auto-login if not."""
    if not EXPECTED_TENANT_ID:
        return

    try:
        result = subprocess.run(
            "az account show --query tenantId -o tsv",
            capture_output=True, text=True, timeout=15, shell=True,
        )
        current_tenant = result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        current_tenant = None

    if current_tenant == EXPECTED_TENANT_ID:
        return  # Already logged into the right tenant

    # Wrong tenant or not logged in — run az login interactively
    if current_tenant:
        print(f"\n⚠️  Azure tenant mismatch: current={current_tenant}, expected={EXPECTED_TENANT_ID}")
    else:
        print(f"\n⚠️  Not logged into Azure CLI")
    print(f"🔐 Logging into tenant {EXPECTED_TENANT_ID}...\n")

    login_result = subprocess.run(
        f"az login --tenant {EXPECTED_TENANT_ID}",
        shell=True, timeout=120,
    )
    if login_result.returncode != 0:
        pytest.exit(
            f"\n❌ az login failed (exit code {login_result.returncode}).\n"
            f"   Run manually: az login --tenant {EXPECTED_TENANT_ID}\n",
            returncode=1,
        )

    # Verify it worked
    verify = subprocess.run(
        "az account show --query tenantId -o tsv",
        capture_output=True, text=True, timeout=15, shell=True,
    )
    if verify.stdout.strip() != EXPECTED_TENANT_ID:
        pytest.exit(
            f"\n❌ Login succeeded but tenant still doesn't match.\n"
            f"   Got: {verify.stdout.strip()}, expected: {EXPECTED_TENANT_ID}\n",
            returncode=1,
        )
    print(f"✅ Logged into tenant {EXPECTED_TENANT_ID}\n")


def _check_backend_running():
    """Verify the backend is reachable and has valid Azure credentials."""
    # Step 1: Check if backend is running at all
    try:
        r = httpx.get(f"{BACKEND_URL}/health", timeout=5)
        if r.status_code != 200:
            raise httpx.ConnectError("unhealthy")
    except (httpx.ConnectError, httpx.TimeoutException):
        port = BACKEND_URL.rsplit(":", 1)[-1] if ":" in BACKEND_URL else "8001"
        msg = (
            f"\n{'='*70}\n"
            f"  BACKEND NOT RUNNING\n"
            f"{'='*70}\n"
            f"  Cannot reach {BACKEND_URL}\n\n"
            f"  Start the backend in a separate terminal:\n\n"
            f"    From the repository root:\n"
            f"    cd src\\backend\n"
            f"    .venv\\Scripts\\Activate.ps1\n"
            f"    $env:AZURE_TENANT_ID = \"{EXPECTED_TENANT_ID}\"\n"
            f"    Remove-Item env:PROJECT_ENDPOINT -EA 0\n"
            f"    Remove-Item env:AZURE_AI_PROJECT_ENDPOINT -EA 0\n"
            f"    uvicorn main:app --host 0.0.0.0 --port {port}\n\n"
            f"  NOTE: Run 'az login --tenant {EXPECTED_TENANT_ID}' BEFORE\n"
            f"  starting the backend so it picks up the right credentials.\n"
            f"{'='*70}\n"
        )
        pytest.exit(msg, returncode=1)

    # Step 2: Verify Azure credentials work by sending a quick test query
    # Login to the backend first
    try:
        client = httpx.Client(
            base_url=BACKEND_URL, timeout=30,
            headers={"X-Requested-With": "pytest-agent-evals"},
        )
        if EVAL_ENTRA_AUDIENCE:
            client.headers.update(_bearer_headers())
        else:
            client.post("/api/auth/login", json={
                "username": AUTH_USERNAME, "password": AUTH_PASSWORD,
            })
        r = client.get("/api/ask-json", params={"prompt": "test"})
        data = r.json()
        content = ""
        resp = data.get("response", {})
        if isinstance(resp, dict):
            content = resp.get("content", "")

        if "Tenant provided in token does not match" in content or "ChainedTokenCredential failed" in content:
            msg = (
                f"\n{'='*70}\n"
                f"  BACKEND HAS STALE AZURE CREDENTIALS\n"
                f"{'='*70}\n"
                f"  The backend is running but its Azure credentials are\n"
                f"  from the wrong tenant or expired.\n\n"
                f"  Fix: restart the backend AFTER logging in:\n\n"
                f"    1. Stop the backend (Ctrl+C)\n"
                f"    2. az login --tenant {EXPECTED_TENANT_ID}\n"
                f"    3. Start it again:\n"
                f"       $env:AZURE_TENANT_ID = \"{EXPECTED_TENANT_ID}\"\n"
                f"       Remove-Item env:PROJECT_ENDPOINT -EA 0\n"
                f"       uvicorn main:app --host 0.0.0.0 --port {BACKEND_URL.rsplit(':',1)[-1]}\n\n"
                f"{'='*70}\n"
            )
            pytest.exit(msg, returncode=1)
        client.close()
    except Exception:
        pass  # Non-critical — let the actual tests surface specific errors


def pytest_sessionstart(session):
    """Pre-flight checks before any tests run."""
    # Only run checks on the controller (not xdist workers)
    if hasattr(session.config, "workerinput"):
        return
    _check_azure_tenant()
    _check_backend_running()

# Pattern to extract tool name from system messages like "Running query_adx_database..."
_TOOL_RE = re.compile(r"Running (\w+)\.\.\.")


def _judge_is_reasoning_model() -> bool:
    override = os.getenv("EVAL_JUDGE_REASONING_MODEL", "").strip().lower()
    if override:
        return override in ("1", "true", "yes")
    deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME", "").lower()
    return deployment.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))


def _install_reasoning_judge_registry() -> None:
    """Reasoning judges reject max_tokens; the plugin cannot pass is_reasoning_model."""
    import pytest_agent_evals.plugin as plugin

    original = plugin._get_evaluator_registry

    def registry():
        evaluators = dict(original())
        for name in ("relevance", "coherence", "fluency", "groundedness"):
            base = evaluators.get(name)
            if base is None:
                continue

            def __init__(self, model_config, *, credential=None, threshold=3, _base=base):
                _base.__init__(
                    self, model_config, credential=credential,
                    threshold=threshold, is_reasoning_model=True,
                )

            evaluators[name] = type(base.__name__, (base,), {"__init__": __init__})
        return evaluators

    plugin._get_evaluator_registry = registry


if _judge_is_reasoning_model():
    _install_reasoning_judge_registry()


def _merge_tool_calls(collected: list, new_calls: list) -> None:
    """Approved calls reappear in the continuation stream under the same call id."""
    by_id = {call["tool_call_id"]: call for call in collected if call.get("tool_call_id")}
    for call in new_calls:
        existing = by_id.get(call.get("tool_call_id") or "")
        if existing is None:
            collected.append(call)
            if call.get("tool_call_id"):
                by_id[call["tool_call_id"]] = call
            continue
        existing["awaiting_approval"] = existing.get("awaiting_approval") or call.get("awaiting_approval", False)
        if not existing.get("arguments") and call.get("arguments"):
            existing["arguments"] = call["arguments"]


def _output_items(tool_calls: list, text: str) -> list:
    """Build Responses API output items from the SSE-observed tool calls and final text."""
    items = []
    for index, call in enumerate(tool_calls):
        arguments = call.get("arguments") or "{}"
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments)
        try:
            json.loads(arguments)
        except ValueError:
            arguments = json.dumps({"raw": arguments})
        items.append(ResponseFunctionToolCall(
            type="function_call",
            call_id=call.get("tool_call_id") or f"call_{index}",
            name=call.get("name") or "unknown_tool",
            arguments=arguments,
        ))
    items.append(ResponseOutputMessage(
        id="msg_final",
        type="message",
        role="assistant",
        status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    ))
    return items


class BackendAgentRunner:
    """
    Drives the backend's multi-step agent flow for evals.
    Captures tool calls and supports explicitly authorized local test approvals.
    """

    def __init__(self, base_url: str, username: str, password: str):
        self.client = httpx.AsyncClient(
            base_url=base_url,
            timeout=600,
            headers={"X-Requested-With": "pytest-agent-evals"},
        )
        self.username = username
        self.password = password
        self._authenticated = False

    async def _login(self):
        if EVAL_ENTRA_AUDIENCE:
            # Refresh per run; the CLI credential caches until near expiry.
            self.client.headers.update(_bearer_headers())
            return
        if self._authenticated:
            return
        resp = await self.client.post(
            "/api/auth/login",
            json={"username": self.username, "password": self.password},
        )
        resp.raise_for_status()
        self._authenticated = True

    def _parse_sse_lines(self, lines):
        """
        Parse SSE lines and return (agent_chunks, tool_calls, request_ids).
        Separates agent content from system tool-status and approval events.
        """
        agent_chunks = []
        tool_calls = []
        by_call_id = {}
        request_ids = []

        for line in lines:
            if not line.startswith("data: "):
                continue
            data_str = line[6:].strip()
            payload = json.loads(data_str)
            if payload.get("content") == "[DONE]":
                return agent_chunks, tool_calls, request_ids

            role = payload.get("role", "")
            activity = payload.get("activity") if isinstance(payload.get("activity"), dict) else None

            if role != "approval_request" and activity and activity.get("call_id"):
                # Current SSE contract: one activity per tool call, keyed by call_id.
                call_id = activity["call_id"]
                if call_id not in by_call_id:
                    by_call_id[call_id] = {
                        "type": "tool_call",
                        "name": activity.get("target_tool") or activity.get("tool_name") or "",
                        "arguments": "",
                        "tool_call_id": call_id,
                        "awaiting_approval": False,
                    }
                    tool_calls.append(by_call_id[call_id])
                if activity.get("phase") == "awaiting_approval":
                    by_call_id[call_id]["awaiting_approval"] = True
                continue

            if role == "approval_request":
                approval = payload.get("content", payload)
                if isinstance(approval, str):
                    approval = json.loads(approval)
                fn_name = approval.get("function_name", "")
                fn_args = approval.get("arguments", "")
                request_id = approval.get("request_id")
                if not isinstance(request_id, str) or not request_id.strip() or request_id in request_ids:
                    raise ValueError("Invalid approval batch in eval stream")
                request_ids.append(request_id)
                if request_id in by_call_id:
                    by_call_id[request_id].update(arguments=fn_args, awaiting_approval=True)
                elif fn_name:
                    entry = {
                        "type": "tool_call",
                        "name": fn_name,
                        "arguments": fn_args,
                        "tool_call_id": request_id,
                        "awaiting_approval": True,
                    }
                    tool_calls.append(entry)
                    by_call_id[request_id] = entry

            elif role == "system":
                content = payload.get("content", "")
                # Extract tool name from "Running <tool_name>..." messages
                m = _TOOL_RE.search(content)
                if m and not any(tc["name"] == m.group(1) for tc in tool_calls):
                    tool_calls.append({
                        "type": "tool_call",
                        "name": m.group(1),
                        "arguments": "",
                        "tool_call_id": "",
                    })

            elif role in ("agent", "assistant"):
                content = payload.get("content", "")
                if content:
                    agent_chunks.append(content)

        raise RuntimeError("Incomplete eval stream; no approval will be sent")

    async def _read_sse_stream(self, resp):
        """Read SSE lines from an async stream response."""
        lines = [line async for line in resp.aiter_lines()]
        return self._parse_sse_lines(lines)

    async def run(self, query: str) -> AgentResponse:
        await self._login()

        session_id = str(uuid.uuid4())
        all_agent_chunks = []
        all_tool_calls = []

        # Step 1: Initial query stream
        async with self.client.stream(
            "GET", "/api/ask-stream",
            params={"prompt": query, "sessionId": session_id},
        ) as resp:
            resp.raise_for_status()
            chunks, tools, pending = await self._read_sse_stream(resp)
            all_agent_chunks.extend(chunks)
            _merge_tool_calls(all_tool_calls, tools)

        max_approvals = 10
        decided = set()
        for _ in range(max_approvals):
            if not pending:
                break
            if self.client.base_url.host not in {"localhost", "127.0.0.1", "::1"} or os.getenv(
                "HARIS_EVAL_ALLOW_LOCAL_APPROVALS"
            ) != "1":
                raise RuntimeError("Eval approvals require an explicitly authorized local test backend")
            if decided.intersection(pending):
                raise RuntimeError("Approval was already submitted; refusing to retry")
            decided.update(pending)

            approval_resp = await self.client.post(
                "/api/approval-response",
                json={"sessionId": session_id, "approved": True, "request_ids": pending},
            )
            approval_resp.raise_for_status()

            # Parse the approval response body as SSE lines
            body_lines = approval_resp.text.split("\n")
            chunks, tools, pending = self._parse_sse_lines(body_lines)
            all_agent_chunks.extend(chunks)
            _merge_tool_calls(all_tool_calls, tools)

        if pending:
            raise RuntimeError("Eval approval limit reached")

        # Every approval was granted, so record the outcome; a lingering
        # "awaiting_approval" makes judges treat executed calls as never run.
        for call in all_tool_calls:
            if call.pop("awaiting_approval", False):
                call["approval"] = "approved"

        response_content = "".join(all_agent_chunks)

        # Strip markdown image references (e.g. ![alt](/static/charts/foo.png))
        # The evaluator SDK tries to load these as local files and fails.
        # Replace with a text note so the evaluator knows a chart was generated.
        response_content = re.sub(
            r"!\[([^\]]*)\]\([^)]+\)",
            r"[Chart: \1]",
            response_content,
        )

        # Foundry-shaped items let the built-in agent judges (task_adherence,
        # intent_resolution) see which tools ran; the text-only fallback hides them.
        return AgentResponse(
            type="foundry_agent",
            output_text=response_content,
            tool_calls=all_tool_calls,
            tool_definitions=[],
            output_items=_output_items(all_tool_calls, response_content),
            instructions=_AGENT_INSTRUCTIONS,
            raw=None,
        )

    async def close(self):
        await self.client.aclose()


@pytest.fixture
def _agent_runner():
    """Override pytest-agent-evals' _agent_runner to use the backend HTTP API."""
    return BackendAgentRunner(BACKEND_URL, AUTH_USERNAME, AUTH_PASSWORD)
