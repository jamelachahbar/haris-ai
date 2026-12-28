# Haris-AI Monorepo Guide

## Repository map

- `src/backend/` — FastAPI backend, Python 3.12+, `uv`, and `pytest`.
- `frontend/` — React 18 + TypeScript + Vite frontend, managed with npm.
- `infra/` — shared Azure infrastructure in Bicep. The Terraform files are not
  supported yet. Root `azure.yaml` is the azd entry point for backend and UI services.
- `docs/` — architecture, operations, and product documentation.
- `.github/` — repository-wide Copilot agents, scoped instructions, skills, and
  workflows. Frontend instructions apply to `frontend/**`.

## API and streaming contract

The FastAPI routes and public streaming endpoints live in
`src/backend/api/routes.py` (`/api/ask-stream` and `/api/approval-response`).
The UI client is in `frontend/src/services/api.ts`; SSE event handling and
message ordering are owned by `frontend/src/components/ChatWindow.tsx`.
Keep changes to event names, payloads, and response shapes synchronized across
these locations.

## Build and test

Backend:

```powershell
cd src/backend
uv sync --extra dev
uv run pytest tests/unit -q
```

UI:

```powershell
cd frontend
npm ci
npm run lint
npm run build
```

Infrastructure/deployment:

```powershell
azd up
```

Use `azd provision` after infrastructure changes and `azd deploy` for code-only
deployment updates. Bicep is under `infra/main.bicep`. Terraform under `infra/`
is not a supported deployment; see `infra/README-terraform.md`.

Use root `azure.yaml` and root `infra/` for the monorepo deployment. Component
directories do not maintain a separate deployment definition.

For local development, run the backend from `src/backend` and the UI from
`frontend` in separate terminals. See the root `README.md` for configuration
and Azure prerequisites.
