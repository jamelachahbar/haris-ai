# Known Limitations

Haris is a preview and not for production use. It's under active development. Features, settings and defaults can
change between versions, and there is no support agreement. Use it to evaluate and learn. Check the version, settings,
permissions and data handling yourself before you deploy it.

## Who can see what

- **Azure tools use a shared identity.** The Azure MCP server and the ARM cost tools don't use each person's own Azure
  permissions. Everyone who can use a tool sees what that identity can read. See
  [Azure MCP identity](../integrations/azure-mcp-identity.md).
- **Entra-only sign-in is a preview.** There is no emergency password. Assign at least two people. The deployment gives
  access only to the person who deploys; groups need Entra ID P1 or P2, and nested groups don't count.
- **An Entra administrator** must approve the first deployment with Entra sign-in.
- **Skills need an administrator.** Nobody can approve or retire skills until you set `SKILL_ADMINS`.
- **Demo mode has no sign-in.** Use it only on your own computer.

## Network

The template doesn't isolate the network. Cosmos DB, Key Vault, Speech and the container registry can be reached from the
internet. Access needs an Entra identity with the right role, and Cosmos DB account keys are turned off.

The Cosmos DB account also has the tag `SecurityControl: Ignore`, which some organizations use to skip their security
policy. Review it with your security team. Without the tag, such a policy can block Haris from its database.

## Answers and cost data

- Check AI answers before you act on them.
- Missing data doesn't mean zero cost. The bill for the current period can still change.
- Savings are estimates or observed differences, not guaranteed results. See
  [savings measurements](../operations/savings-measurement.md).

## Features that aren't ready

- **Action Center, Weekly Insights and Savings Ledger** are experimental and off by default. Don't use them with
  production resources or data. See [experimental features](experimental-features.md).
- **Preflight reviews and scans** can't run in other repositories yet, because the GitHub Action is private. The
  [command line](../operations/preflight.md#run-it-locally) works.
- **Creating or changing budgets** is turned off. Use the Azure portal. Reading budgets works.
- **Terraform** isn't supported. Deploy with Bicep. See [Terraform status](../../infra/README-terraform.md).
- **The A2A server, knowledge search and Fabric SQL** aren't available.

## Running it

- **Azure needs Cosmos DB.** Local files are only for development. The start-up check isn't monitoring or a backup. See
  [Cosmos DB](../operations/cosmos-db.md).
- **A restart ends password sign-ins**, waiting approvals and answers in progress. Several copies of the app don't share
  them, so users may have to sign in again.
- **Exports** stay on the copy of the app that made them, and can disappear after a deployment. Any signed-in user with
  the link can open one. See [download exports](../operations/download-exports.md).
- **Skill changes** can take about a minute to reach every copy of the app. Background reviews and team statistics are
  best effort, and old use is counted only partly.
- **MCP connections** are limited to 128 per copy of the app. Above that, requests fail until one is free.
- **Images** in chat load only from approved HTTPS sites, up to 8 MiB.

## Security checks

CI checks the frontend's packages with `npm audit --audit-level=moderate` and fails on moderate or worse findings. That
covers known problems on that day only. It doesn't check your settings, permissions or infrastructure.

Before you deploy, run your own check of the frontend, the backend lock file and the container image. Repeat it when
packages change.

`follow-redirects` comes from the maintainer's `v1.16.2` source, because the fixed npm package wasn't available. Tests
cover that fix.

Report security problems [privately](../../SECURITY.md). Never put passwords, tokens or customer data in public issues.

## For contributors

- Keep `resolved` addresses in the lock files on the public registries, even if you use a private mirror.
- The code has existing lint warnings, and some browser tests need extra setup.
- Look at `azd provision --preview` before you change an existing environment.
