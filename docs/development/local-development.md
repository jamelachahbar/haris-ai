# Local Development and Demo Mode

From the repository root, start the local demo harness with PowerShell 7:

```powershell
pwsh ./scripts/dev.ps1
```

Open the UI at http://127.0.0.1:5173. The backend runs at http://127.0.0.1:8080.

## Live Agent

Use this option if you already have a Foundry project and model deployment.
It does not provision resources or create Entra applications. Ask the project
owner for the required Foundry access; cost, inventory, and ADX data each need
their own read permissions. Live model requests are billable.

1. If `src/backend/.env` does not exist, start the demo once or create it from
  [the environment example](../../src/backend/.env.local.example).
2. Edit that file with your project endpoint, actual model deployment names,
  and these settings:

```dotenv
ENVIRONMENT=development
AZURE_AI_PROJECT_ENDPOINT=https://<account>.services.ai.azure.com/api/projects/<project>
AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME=<model-deployment-name>
AZURE_OPENAI_MODEL_NAME=<helper-model-deployment-name>
HARIS_DEMO_MODE=false
HARIS_DEMO_CHAT=false
AUTH_DISABLED=false
AUTH_MODE=password
AUTH_USERNAME=haris
AUTH_PASSWORD=<choose-a-strong-local-password>
```

3. Sign into Azure with an account that has project access, then launch:

```powershell
az login
pwsh ./scripts/dev.ps1 -Live
```

Open http://127.0.0.1:5173 and use the application username/password you set.
Keep `.env` private. Leave optional MCP and experimental features disabled until
you need them; Foundry access does not grant access to every Azure subscription.
If startup reports demo or auth-bypass flags, correct `.env` before retrying.

## Manual start without the launcher

The launcher is the supported path. If you cannot use PowerShell 7, these
commands reproduce default demo mode in two terminals. Keep both processes bound
to `127.0.0.1`.

```bash
# Terminal 1
cd src/backend
uv sync
uv run python -m demo.generate
HARIS_DEMO_MODE=true HARIS_DEMO_CHAT=true AUTH_DISABLED=true \
  uv run uvicorn main:app --reload --host 127.0.0.1 --port 8080

# Terminal 2
cd frontend
npm ci
VITE_AUTH_DISABLED=true VITE_BACKEND_URL=http://127.0.0.1:8080 \
  npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

If either default port is occupied, choose free alternate ports, for example:

```powershell
pwsh .\scripts\dev.ps1 -BackendPort 18081 -UiPort 15174
```

Then open http://127.0.0.1:15174. The backend runs at http://127.0.0.1:18081.

## What default demo mode does

Default mode is local and deterministic at runtime:

- `HARIS_DEMO_MODE=true`: tools read the local FOCUS demo dataset.
- `HARIS_DEMO_CHAT=true`: chat uses `services/harness/demo_chat.py`, not an LLM.
- `AUTH_DISABLED=true`: local browser testing skips sign-in.
- Backend and UI bind to `127.0.0.1` by default.
- Demo state is file-backed under `.dev-state\` in this worktree.

`core/config.py` forces `HARIS_DEMO_MODE=true` when `HARIS_DEMO_CHAT=true`, even if a caller set `HARIS_DEMO_MODE=false`. This prevents demo chat from calling tool code in live-data mode. It does not claim production authentication if your `.env` contains local overrides.

Startup prerequisites can still need network once: `uv` packages, npm packages, and initial demo-data generation dependencies. Runtime demo chat does not use Azure OpenAI, Azure AI Foundry, live ADX, or Cost Management credentials.

`-Live` clears process-scoped demo/auth-bypass flags before launch. If the backend reports `AUTH_DISABLED=true` or `HARIS_DEMO_CHAT=true` from `.env`, the launcher refuses live startup instead of silently inheriting a demo bypass.

Supported flags:

```powershell
pwsh .\scripts\dev.ps1 -BackendPort 8080
pwsh .\scripts\dev.ps1 -UiPort 5173
pwsh .\scripts\dev.ps1 -SkipUi
pwsh .\scripts\dev.ps1 -SkipBackend
pwsh .\scripts\dev.ps1 -Live
```

The launcher does not enable Action Center, Weekly Insights, or Savings Ledger.
These features are experimental and development-only. Use their local preview
workflows only with synthetic/non-production data; never enable them or use them
with production workloads/data. Their API modes and weekly generation switch
default off, so the preview workflows below are unavailable unless explicitly
enabled in the local process before launch:

| Workflow | Required local settings |
| --- | --- |
| Action proposal lifecycle | `ACTION_CENTER_MODE=public` |
| Ledger summary | `SAVINGS_LEDGER_MODE=public` |
| Digest and inbox | `WEEKLY_INSIGHTS_MODE=public`, `WEEKLY_INSIGHTS_GENERATION_ENABLED=true` |

These are local preview settings, not deployment defaults or production approval.
The default launcher uses auth bypass and loopback binding; do not expose it on a
non-loopback interface.
See [experimental features](../release/experimental-features.md) for configuration and
requirements.

## Offline chat categories

The deterministic demo adapter supports exactly six categories:

| Category | Example prompt |
|---|---|
| Cost drivers | `What are my top 5 cost drivers last month?` |
| Cost anomalies | `Any unusual cost spikes recently?` |
| Spend forecast | `Forecast month-end spend.` |
| AI/token cost | `Show AI token cost for the last 30 days.` |
| PTU break-even | `What is the PTU break-even?` |
| Commitments/reservations | `Show commitment and reservation savings.` |

Unsupported prompts return an explicit demo-mode limitation message instead of a guessed answer.

## Streaming latency

Agent-framework streams log `Stream timing` at INFO level when a chat or approval
continuation finishes. Durations use a monotonic clock and milliseconds:

- `ttft_ms`: request start to the first model text update, before token batching.
- `first_output_ms`: request start to the first text, chart, anomaly summary, or
  MCP UI envelope yielded by the server. This is not browser paint time.
- `total_ms`: elapsed stream duration. `kind` distinguishes `chat` from `approval`.

Approval timing starts at the continuation request, excluding time spent waiting
for a human decision. Missing observations remain `None`, not zero. Status,
tool-result, error, and completion events do not count as first output. Compare
equivalent prompts, scopes, approval paths, and warm/cold sessions; report blocked
sources separately. Offline tests verify measurement semantics, not live Foundry
latency or a performance improvement.

## Quick HTTP checks

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod http://127.0.0.1:8080/api/config
Invoke-WebRequest http://127.0.0.1:5173/ -UseBasicParsing
Invoke-RestMethod http://127.0.0.1:5173/api/config
```

For optional feature configuration, see [experimental features](../release/experimental-features.md).
For tests and contribution checks, see [Contributing](../../CONTRIBUTING.md).
