# Contributing to Haris

Thank you for your interest in contributing to Haris! This guide will help you get started.

## Code of Conduct

Be respectful, inclusive, and constructive. See the [Code of Conduct](CODE_OF_CONDUCT.md).

## Getting Started

Follow [Get started](README.md#get-started) in the README. `pwsh ./scripts/dev.ps1` runs an offline
demo. The [local development guide](docs/development/local-development.md) explains live data and
experimental features.

## Preview versions

Haris is a preview and not for production use. Read the [changelog](CHANGELOG.md) before updating and
follow the [release guide](docs/release/release-guide.md). The `main` branch is the development version.

## How to Contribute

### Reporting Bugs

1. Check [existing issues](https://github.com/jamelachahbar/haris-ai/issues) first
2. Open a new issue with:
   - Clear title and description
   - Steps to reproduce
   - Expected vs actual behavior
   - Environment details (OS, Python version, browser)

### Suggesting Features

Open an issue with the `enhancement` label. Describe the use case, not just the solution.

### Pull Requests

1. **Fork** the repository
2. **Branch** from `main`: `git checkout -b feature/your-feature main`
3. **Implement** your changes
4. **Test**: `cd src/backend && uv run pytest tests/unit -q`
5. **Frontend checks**: `cd frontend && npm run lint && npm run build`
6. **Commit** with a clear message (see [Commit Messages](#commit-messages))
7. **Push** and open a PR against `main`

### Branch Naming

| Prefix | Purpose |
|--------|---------|
| `feature/` | New features |
| `fix/` | Bug fixes |
| `refactor/` | Code restructuring |
| `docs/` | Documentation only |
| `test/` | Test additions/fixes |

### Commit Messages

Write clear, imperative-style messages:

```
Add anomaly detection for storage accounts

- Implement IsolationForest-based detection for blob costs
- Add unit tests for multivariate detection pipeline
- Update agent instructions with new tool reference
```

**Don't**: `fixed stuff`, `WIP`, `changes`

## Project Structure

Repository scripts and generated-contract commands are described in the [scripts guide](scripts/README.md).

The root [README](README.md) is the repository map. Backend ownership and
request-flow details are in [src/backend/architecture.md](src/backend/architecture.md).

Optional GitHub Copilot agents, instructions, and skills live in `.github/`.
`.vscode/mcp.json` configures an optional [Serena](https://github.com/oraios/serena)
MCP server for code tracing; the instructions fall back to built-in search when
it is not installed.

## Code Standards

### Python (Backend)

- **Formatter**: Black (line length 100)
- **Linter**: Ruff (configuration in `src/backend/pyproject.toml`)
- **Type checker**: mypy (configured in `src/backend/pyproject.toml`)
- **Target**: Python 3.12

```bash
# Format
cd src/backend
uv run black <changed-files>

# Lint changed Python files
uv run ruff check <changed-files>

# Type check
uv run mypy <changed-files>
```

The repository currently has a large pre-existing Ruff baseline. Keep new
findings out of changed files rather than attempting an unrelated repo-wide
cleanup.

### TypeScript (Frontend)

- **Linter**: ESLint
- **Framework**: React 18 + Fluent UI v9

```bash
cd frontend
npm run lint
```

### Bicep (Infrastructure)

- Use [AVM](https://azure.github.io/Azure-Verified-Modules/) modules
- Validate before committing without generating a tracked ARM fallback:

```powershell
az bicep build --file infra/main.bicep --stdout | Out-Null
```

## Testing

### Unit Tests

```powershell
cd src/backend
uv run pytest tests/unit -q
```

Preview-feature tests need process-local feature opt-ins; see
[experimental features](docs/release/experimental-features.md). Use focused
test files while working on a specific behavior. Run frontend tests for
frontend changes. Documentation-only changes require link/path validation and
syntax checks for changed structured examples, not a full application build.

### Integration Tests

Only run tests marked `integration` or `live` when the required external services
and credentials are available:

```powershell
uv run pytest tests -m integration -q
```

### Writing Tests

- Place unit tests in `tests/unit/`, integration tests in `tests/integration/`
- Use `@pytest.mark.integration` for tests that need Azure
- Mock external services in unit tests
- See `tests/conftest.py` for shared fixtures

## Key Patterns to Follow

1. Reuse cached Azure credentials and clients; follow the owning service's retry behavior.
2. Preserve authentication, owner/tenant boundaries, feature gates, and explicit approval for resource changes.
3. Keep API routes thin and business logic in services or stateless tools.
4. Keep frontend and backend SSE contracts synchronized; test streaming and approval continuations.
5. Add focused tests against the real implementation, using fakes for external services.

## Documentation and Repository Hygiene

Write for someone who sees Haris for the first time:

- Start with what the reader has to do. Put reference tables last.
- Use short sentences and everyday words. Leave out details that are easier to find in the code.
- Keep warnings, limits and recovery steps. Don't suggest that Haris is certified for production.
- Correct or remove old text instead of adding to it, and link new guides from the
  [documentation index](docs/README.md).

Don't commit credentials, customer data, private deployment IDs, evaluation output or progress logs.
Use made-up examples, and keep plans and test results in issues and pull requests.

## Deployment

The root [`azure.yaml`](azure.yaml) and `infra/` directory are authoritative.
Review the AZD preview before provisioning; consult the root README and
[known limitations](docs/release/known-limitations.md) before deploying.

## Questions?

Open a [discussion](https://github.com/jamelachahbar/haris-ai/discussions) or reach out to the maintainers.
