# Local Development and Demo Mode

## Demo

You need PowerShell 7, Python 3.12, Node.js 22 and `uv`. From the repository root:

```powershell
pwsh ./scripts/dev.ps1
```

Open http://127.0.0.1:5173. The backend runs at http://127.0.0.1:8080. The first start downloads packages; after that, the
demo uses no Azure service and no AI model.

The demo works with made-up data and prepared answers. It knows six topics:

| Topic | Example |
|---|---|
| Cost drivers | `What are my top 5 cost drivers last month?` |
| Anomalies | `Any unusual cost spikes recently?` |
| Forecast | `Forecast month-end spend.` |
| AI cost | `Show AI token cost for the last 30 days.` |
| PTU break-even | `What is the PTU break-even?` |
| Commitments | `Show commitment and reservation savings.` |

> [!WARNING]
> Demo mode has no sign-in. Keep it on `127.0.0.1`, and never open it to your network.

## Live Agent

Use this if you already have a Foundry project with a model. It creates no Azure resources or Entra apps. Model calls cost
money, and cost, inventory and ADX data each need their own read access.

1. Create `src/backend/.env` from the [example](../../src/backend/.env.local.example), or start the demo once.
2. Set these values:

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

3. Sign in with an account that can use the project, and start Haris:

   ```powershell
   az login
   pwsh ./scripts/dev.ps1 -Live
   ```

4. Open http://127.0.0.1:5173 and sign in with the username and password from step 2.

Keep `.env` private. If the start stops because of demo or sign-in settings, correct them in `.env`.

## Options

```powershell
pwsh ./scripts/dev.ps1 -BackendPort 18081 -UiPort 15174   # other ports
pwsh ./scripts/dev.ps1 -SkipUi                            # backend only
pwsh ./scripts/dev.ps1 -SkipBackend                       # UI only
```

Demo data is stored in `.dev-state`. `HARIS_DEMO_CHAT=true` always turns on `HARIS_DEMO_MODE` too, so the demo can't call
live tools.

## Start it by hand

If you can't use PowerShell 7, start the demo in two terminals:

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

## Experimental features

They are off. To try one with test data, set these before you start:

| Feature | Settings |
| --- | --- |
| Action proposals | `ACTION_CENTER_MODE=public` |
| Savings Ledger | `SAVINGS_LEDGER_MODE=public` |
| Weekly report and inbox | `WEEKLY_INSIGHTS_MODE=public`, `WEEKLY_INSIGHTS_GENERATION_ENABLED=true` |

Read [experimental features](../release/experimental-features.md) first.

## Check that it works

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod http://127.0.0.1:5173/api/config
```

Each answer logs a `Stream timing` line, in milliseconds. `ttft_ms` is the time to the first text, `first_output_ms` to the
first visible output, and `total_ms` to the end. Time spent waiting for an approval isn't included.

For tests and pull requests, see [Contributing](../../CONTRIBUTING.md).
