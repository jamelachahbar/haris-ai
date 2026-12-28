# Haris Documentation

## Get Started

- [Quick start](../README.md#get-started): run Haris locally.
- [Local development](development/local-development.md): demo behavior, live mode, and local checks.
- [Known limitations](release/known-limitations.md): experimental status, identity boundaries, and security-review caveats.

## Use Haris

- [Prompt examples](prompts/examples.md)
- [Reusable skills](operations/reusable-skills.md)

Examples depend on configured tools and permissions. They do not enable
experimental features or authorize resource changes.

## Configure and Operate

- [Experimental features](release/experimental-features.md): default-off controls and restrictions.
- [Action execution identity](operations/action-execution-obo.md): OBO prerequisites, permissions, and troubleshooting.
- [Weekly digest jobs](operations/weekly-digest-job.md): scheduling, storage, and report refresh.
- [Savings measurements](operations/savings-measurement.md): evidence, estimates, and attribution limitations.
- [Deployment settings: start here](operations/deployment-settings.md): every `azd up` option in one place, recipes, and `scripts/haris_settings.py` to see and set them.
- [Preflight: start here](operations/preflight-getting-started.md): what Preflight and the Preflight hub are, and how to set them up step by step. Reference: [Preflight](operations/preflight.md) · [Preflight hub](operations/preflight-hub.md).
- [Azure MCP identity](integrations/azure-mcp-identity.md): service identity and delegated-access limitations.
- [AntV chart server](integrations/antv-charts.md): chart integration setup.
- [Download exports](operations/download-exports.md): private storage, signing, and retention.
- [Cosmos DB persistence](operations/cosmos-db.md): storage configuration and troubleshooting.
- [Entra federated credential template](integrations/entra-haris-obo-federated-credential.json)

## Architecture and Contribution

- [Memory test plan](development/memory-test-plan.md): offline retrieval checks and isolated live-test guidance.
- [Backend architecture](../src/backend/architecture.md)
- [Deployment topology](assets/haris-architecture.svg)
- [Proactive services and MCP](integrations/haris-mcp-server.md)
- [Contributing](../CONTRIBUTING.md)
- [Repository scripts](../scripts/README.md): purpose, safe usage, and deployment hooks.
- [Code of conduct](../CODE_OF_CONDUCT.md)
- [Support](../SUPPORT.md)
- [Frontend development](../frontend/README.md)
- [Frontend approval flow](../frontend/docs/approvals.md)
- [VS Code test discovery](../frontend/docs/testing.md)
- [Terraform infrastructure](../infra/README-terraform.md): not supported yet; for contributors.

Report vulnerabilities privately through the [security policy](../SECURITY.md).
