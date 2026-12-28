# Haris HTTP Evaluations

This contributor suite uses pytest and `pytest-agent-evals` against a Haris
backend over HTTP. It is not production certification or an offline unit suite.

**Safety:** The runner automatically approves tool requests, including chained
approvals. Use only an explicitly authorized non-production backend with live
resource writes disabled and synthetic or approved non-production data. Do not
point it at production. Backend requests and judge evaluations can incur model
and Azure costs; autoapproval is not a substitute for human authorization.

## Prerequisites And Setup

- An already configured, reachable non-production backend and credentials
  accepted by its login endpoint. See
  [local development](../../../docs/development/local-development.md) for backend
  startup; set the target explicitly rather than assuming its port.
- An authorized Azure OpenAI judge endpoint/deployment and credentials available
  to the evaluation SDK. Backend and judge configuration are separate.
- Python and `uv`. The [eval pyproject](pyproject.toml) permits Python 3.11+;
  the [backend pyproject](../pyproject.toml) requires Python 3.12.

Use a separate evaluation environment. From `src/backend/evals/`, when setup is
authorized:

```powershell
uv venv --python 3.12 .venv
.\.venv\Scripts\Activate.ps1
uv pip install -e .
```

Install from the eval pyproject, which includes `httpx`, pytest, xdist, dotenv,
and `pytest-agent-evals`. No Toolkit extension is required for the HTTP runner.
Keep configuration in process environment variables or an ignored local `.env`;
never commit credentials or transcripts. Existing process variables take
precedence over dotenv values.

## Effective Configuration

| Key | Used by |
| --- | --- |
| `BACKEND_URL` | HTTP fixture target; defaults to `http://localhost:8001`. Set explicitly for the intended backend. |
| `AUTH_USERNAME`, `AUTH_PASSWORD` | HTTP login credentials. Set explicitly; do not rely on fixture development defaults. |
| `EVAL_ENTRA_AUDIENCE`, `EVAL_ENTRA_TENANT_ID` | Optional. Use an Azure CLI bearer token for the API audience (for example `api://<api-client-id>`) instead of password login. Required for cost cases that depend on owner-registered MCP servers such as ARM MCP `query_costs`; password login only sees built-in servers. |
| `AZURE_TENANT_ID` | Optional expected tenant for the session-start credential check. |
| `AZURE_OPENAI_ENDPOINT` | Judge endpoint read by the test module. |
| `AZURE_OPENAI_DEPLOYMENT_NAME` | Judge deployment read by the test module. |
| `FOUNDRY_PROJECT_ENDPOINT` | Still read by the test's `FoundryAgentConfig` decorator; it does not select the HTTP backend. |

[conftest.py](conftest.py) overrides the plugin's `_agent_runner` with
`BackendAgentRunner`: it logs in at `/api/auth/login`, reads `/api/ask-stream`,
and posts approvals to `/api/approval-response`. The Foundry decorator in
[test_haris_agent.py](test_haris_agent.py) does not mean the agent request is
sent directly to Foundry.

Session-start hooks check backend health and send a credential-test query.
When `AZURE_TENANT_ID` is set, they also inspect CLI tenant state and may initiate
interactive login on mismatch. Treat even pytest collection as potentially
networked; do not invoke it for documentation-only verification. These hooks
are diagnostics, not proof that live writes are disabled or authorization is safe.

## Running And Maintaining Tests

After explicitly authorizing the target and confirming live writes are disabled,
run from `src/backend/evals/`:

```powershell
.\.venv\Scripts\pytest.exe test_haris_agent.py -n 0 -q
```

This runs sequentially, overriding the `-n 4` default in
[pytest.ini](pytest.ini). Use the direct executable on this Windows setup;
do not use `python -m pytest`.

[data.jsonl](data.jsonl) supplies query cases and optional ground truth. Cases may
also set `expected_tools_any`, `forbidden_tools`, `max_tool_calls` and `max_approvals`;
the `tool_efficiency` evaluator scores them from the stream's tool-activity and
approval events (tool names compare by their last segment, so
`mcp_azure_resource_manager.query_costs` matches `query_costs`).
Preserve maintained datasets, [golden fixtures](golden/), and
[evaluator sources](evaluators/). Review changes for FinOps relevance, safety,
and expected blocked/partial-source behavior; never substitute customer data
for synthetic fixtures.

## Results And Docs Verification

Generated `test-results/` output is ignored local data. It may contain prompts,
tool outputs, resource identifiers, and model responses. Review retention and
sharing requirements before exporting anything; do not commit raw results or
dashboards containing transcripts. A passing score does not establish compliance
or production approval.

For documentation-only changes, validate local links, environment-key references,
dependency declarations, and command paths against source, then run
`git diff --check` on the edited docs. Do not install dependencies, run evals,
contact services, or deploy for documentation verification.
