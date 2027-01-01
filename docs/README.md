# Haris Documentation

Haris is a preview and not for production use. Read the [changelog](../CHANGELOG.md) and
[release guide](release/release-guide.md).

## Get Started

- [Quick start](../README.md#get-started): try the demo or deploy to Azure.
- [Local development](development/local-development.md): run Haris on your computer, with demo or live data.
- [Known limitations](release/known-limitations.md): read this before you share Haris with others.

## Use Haris

- [Prompt examples](prompts/examples.md): questions to ask.
- [Memory](operations/memory.md): the notes Haris keeps about you, and how to change them.
- [Reusable skills](operations/reusable-skills.md): how Haris learns your team's routines, and who approves them.

## Set Up and Run

- [Deployment settings](operations/deployment-settings.md): **start here.** Every option, with recipes.
- [Azure MCP identity](integrations/azure-mcp-identity.md): connect the cost tools, and who can see what.
- [Cosmos DB](operations/cosmos-db.md): storage, backup, upgrade and rollback.
- [Download exports](operations/download-exports.md): where CSV and JSON files are kept.
- [Preflight](operations/preflight-getting-started.md): see the cost of a template change before you deploy. Reference:
  [Preflight](operations/preflight.md) · [Preflight hub](operations/preflight-hub.md).
- [Chart server](integrations/antv-charts.md): charts in chat.

**Experimental, not for production use:**

- [Experimental features](release/experimental-features.md): how to turn them on and off.
- [Action execution](operations/action-execution-obo.md): approved changes in Azure, as the signed-in user.
- [Weekly FinOps digest](operations/weekly-digest-job.md): the Monday report.
- [Savings measurements](operations/savings-measurement.md): how to read the numbers.

## Develop and Contribute

- [Contributing](../CONTRIBUTING.md) · [Code of conduct](../CODE_OF_CONDUCT.md) · [Support](../SUPPORT.md)
- [Backend architecture](../src/backend/architecture.md) · [Deployment topology](assets/haris-architecture.svg)
- [Frontend](../frontend/README.md) · [Approval flow](../frontend/docs/approvals.md) ·
  [Tests in VS Code](../frontend/docs/testing.md)
- [MCP servers API](integrations/mcp-servers-api.md): manage MCP servers from code.
- [Haris as an MCP server](integrations/haris-mcp-server.md): use Haris from another tool.
- [Repository scripts](../scripts/README.md)
- [Memory test plan](development/memory-test-plan.md)
- [Terraform](../infra/README-terraform.md): not supported yet.
- [Federated credential template](integrations/entra-haris-obo-federated-credential.json)

Report vulnerabilities privately through the [security policy](../SECURITY.md).
