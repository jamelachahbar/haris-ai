# Haris — AI-Powered FinOps Assistant for Azure

<p align="center">
  <img src="./docs/assets/haris-logo.png" alt="Haris Logo" width="200"/>
</p>

<p align="center">
  <a href="https://github.com/jamelachahbar/haris-ai/actions/workflows/backend-ci.yml"><img src="https://github.com/jamelachahbar/haris-ai/actions/workflows/backend-ci.yml/badge.svg?branch=main" alt="Backend CI"/></a>
  <a href="https://github.com/jamelachahbar/haris-ai/actions/workflows/frontend-ci.yml"><img src="https://github.com/jamelachahbar/haris-ai/actions/workflows/frontend-ci.yml/badge.svg?branch=main" alt="Frontend CI"/></a>
  <img src="https://img.shields.io/badge/python-3.12-blue?style=flat-square&logo=python&logoColor=white" alt="Python 3.12"/>
  <img src="https://img.shields.io/badge/React-18-61DAFB?style=flat-square&logo=react&logoColor=black" alt="React 18"/>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green?style=flat-square" alt="License: MIT"/></a>
</p>

<p align="center">
  <a href="#get-started">Get started</a> •
  <a href="#deploy-to-azure">Deploy to Azure</a> •
  <a href="#after-deploying">After deploying</a> •
  <a href="#see-it-in-action">See it in action</a> •
  <a href="#what-haris-can-do">Capabilities</a> •
  <a href="#architecture">Architecture</a> •
  <a href="docs/README.md">Docs</a>
</p>

<p align="center">
  <strong>Ask questions in plain English about Azure cost and resource data.</strong><br/>
  Built on Microsoft Foundry · Microsoft Agent Framework · Python 3.12 + FastAPI · React + Fluent UI
</p>

Instead of writing KQL, browsing the portal or calling Cost Management APIs, ask:

- *"What are my top 5 cost drivers this month?"*
- *"Show me VM optimization opportunities in East US"*
- *"Find underutilized resources that could be downsized"*
- *"Generate a CSV report of all virtual machines in my subscription"*

<p align="center">
  <img src="docs/assets/haris-top-services.png" alt="Haris ranking the top 5 costly Azure services over the last 30 days in a table, with a one-line recommendation and follow-up suggestions" width="900"/>
</p>

> [!IMPORTANT]
> Haris is not production-certified. Review [known limitations](docs/release/known-limitations.md)
> before sharing a deployment. Experimental features (Action Center execution, Weekly Insights,
> Savings Ledger, Preflight hub) are off by default; see [experimental features](docs/release/experimental-features.md).

---

## Get started

| Path | Best for | You need |
| --- | --- | --- |
| [**1. Local demo**](#1-local-demo) | A 5-minute look at the UI with synthetic data | Python 3.12, Node.js 22, `uv`, PowerShell 7. No Azure account |
| [**2. Local, live data**](#2-local-with-an-existing-foundry-project) | Real answers from an existing Foundry project, without deploying | Foundry project access and read access to cost data |
| [**3. Deploy to Azure**](#deploy-to-azure) | Your own hosted Haris for a team | Subscription Owner (or Contributor + RBAC Administrator); Entra profiles also need Graph rights |

### 1. Local demo

From the repository root:

```powershell
pwsh ./scripts/dev.ps1
```

Open `http://127.0.0.1:5173` and ask **"What are my top 5 cost drivers last month?"**
Demo mode uses synthetic data, calls no Azure service or LLM, and bypasses sign-in on
loopback only. Don't expose it to your network.
More options: [local development](docs/development/local-development.md).

### 2. Local with an existing Foundry project

Follow the [live setup](docs/development/local-development.md#live-agent), then:

```powershell
pwsh ./scripts/dev.ps1 -Live
```

This creates no Entra apps and grants no permissions.

---

## Deploy to Azure

### Step 1. Check prerequisites

- [`azd`](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd), the
  [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) and Python 3.12.
- **Subscription rights:** Owner, or Contributor + Role Based Access Control Administrator.
- **Model quota** in your region: the template deploys `gpt-6.1-sol` (agent, 300K tokens per
  minute) and `gpt-6-luna` (helper, 500K), both GlobalStandard. If quota is short, change the
  capacity, SKU or models; see [AI models](docs/operations/deployment-settings.md#ai-models).
- **Cost:** Container Apps, Container Registry, Cosmos DB, Log Analytics/Application Insights,
  Key Vault, Speech, optional MCP server apps, plus model usage. Estimate with the
  [pricing calculator](https://azure.microsoft.com/pricing/calculator/).
- **Entra profiles:** involve a tenant administrator before deployment. Initial setup may
  create app registrations/service principals and grant tenant-wide delegated ARM consent.
  Group-based app assignment requires Entra ID P1 or P2; nested group membership does not count.

### Step 2. Pick a profile

Every profile deploys the API, web UI, a Foundry project with both models, Cosmos DB,
monitoring, Key Vault and Speech, and grants the Foundry project **Cost Management Reader**
on the subscription. All preview features and the ARO/AKS server stay off.

| Profile | Sign-in | Adds | Extra permissions |
| --- | --- | --- | --- |
| **A. Starter** | Password | Core assistant only. Live ARM cost tools need Entra sign-in to connect; use B–D or a [FinOps hub](#add-ons) | None |
| **B. Starter + Entra ID** | Entra ID + password | Entra app registrations; deployer gets **Haris.User** automatically | Graph app/service-principal management, tenant-wide delegated consent |
| **C. Fully featured** (default) | Entra ID + password | B + Azure MCP Server, chart server, VM Evolver | B + `AppRoleAssignment.ReadWrite.All` |
| **D. Entra ID only** (preview) | Entra ID | Same as C, password sign-in disabled | Same as C |

Not sure? Use **B** if you can manage Entra apps, otherwise **A**.

Profile D is a preview and Haris is not production-certified. Use a pilot-named
environment such as `haris-pilot`, not `haris-prod`, for a trial. It has no
break-glass password login. Before customer use, arrange tenant-admin consent
and assign at least two intended users, or an eligible security group, the
**Haris.User** role.

### Step 3. Deploy

```powershell
az login
azd auth login
azd env new haris-pilot --subscription <subscription-id> --location <region>

# Profile switches (skip for C):
#   A: azd env set DEPLOY_ENTRA_AUTH false; then the three lines for B
#   B: azd env set DEPLOY_AZURE_MCP false
#      azd env set DEPLOY_ANTVIS_MCP false
#      azd env set DEPLOY_SKAELVOX false
#   D: azd env set ENTRA_ONLY_SIGN_IN true

# AUTH_PASSWORD is required by the current Container Apps template; azd may not prompt.
# Profiles A-C: choose a strong password you intend to use for local sign-in.
azd env set AUTH_PASSWORD "replace-with-a-strong-password"
# Profile D only: password sign-in is disabled, so use a random placeholder instead.
# $secret = python -c "import secrets; print(secrets.token_urlsafe(48))"
# azd env set AUTH_PASSWORD $secret
# $secret = $null

python scripts/haris_settings.py check   # shows what will be deployed, stops on contradictions
azd provision --preview                  # optional: review changes first
azd up
```

In profiles A-C, `AUTH_PASSWORD` is the password for `AUTH_USERNAME` (default `admin`).
In profile D, password sign-in is disabled; the random value only satisfies the
current infrastructure secret and download-signing configuration.

Prefer questions over flags? `python scripts/haris_settings.py setup` asks a few yes/no
questions and runs `azd env set` for you.

### After deploying

1. **Open the UI** at the `frontendUrl` printed by azd.
2. **Give people access (B–D).** Postprovision assigns **Haris.User** to the
  interactive deployment user automatically. Sign out and back in to refresh
  that user's token. For CI, set `HARIS_USER_OBJECT_ID` to the intended user's
  Entra object ID. Additional users still need the role assigned in Entra ID →
  Enterprise applications → **Haris — haris &lt;env&gt; API** → Users and groups.
  You can assign a group instead of each person; group assignment requires
  Entra ID P1/P2 and does not include nested-group members. Assign at least two
  people for a pilot, either directly or through that group.
3. **Connect ARM MCP cost tools (B–D).** Sign in with Entra ID as someone who can create
   connections on the Foundry project (for example Contributor). Go to **MCP Servers** →
   **Manage connections**, choose the **Azure Resource Manager** preset, review the
   read-only tools and select **Publish reviewed tools**.
  This setup checks the signed-in user's delegated ARM access. If it reports that
  the project identity cannot be verified, confirm tenant-wide `user_impersonation`
  consent was granted to the Haris API; setting `ENTRA_MANAGE_ADMIN_CONSENT=false`
  before that grant exists skips the grant and leaves this check blocked.
  See the [ARM connector setup and verification guide](docs/integrations/azure-mcp-identity.md#connect-arm-mcp-from-the-haris-ui)
  for what each wizard stage proves and what still needs a live test.
4. **Choose who approves skills.** Nobody can approve, reject or retire skills until you do:

   ```powershell
   azd env set SKILL_ADMINS "<Entra object ID>,<another object ID>"
   azd provision
   ```

   Use object IDs, because a username can later be given to someone else. With password
   sign-in only, use the `AUTH_USERNAME` value. More: [reusable skills](docs/operations/reusable-skills.md).
5. **Try it:** *"What are my top 5 costly services over the last 30 days?"*

To query other subscriptions, grant the Foundry project identity Cost Management Reader there;
see [ARM MCP access](docs/operations/deployment-settings.md#arm-mcp-access).

### Add-ons

Set with `azd env set NAME value`, then `azd up`.

| Add-on | Settings |
| --- | --- |
| FinOps hub (Azure Data Explorer) | `ADX_CLUSTER_URL`, `ADX_DATABASE` |
| ARO/AKS optimisation | `DEPLOY_ARO_MCP=true` |
| Foundry Toolbox | `DEPLOY_FOUNDRY_TOOLBOX=true` (needs `azd ext install microsoft.foundry`) |
| Different models | `AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME`, `AZURE_OPENAI_MODEL_NAME`; see [switching models](docs/operations/deployment-settings.md#switching-models-and-model-router) |
| Experimental features | See [experimental features](docs/release/experimental-features.md) |

Every setting, recipe and permission: [deployment settings](docs/operations/deployment-settings.md).

### Update and remove

| Task | Command |
| --- | --- |
| Change a setting or the infrastructure | `azd env set ...`, then `azd provision`. The running app version is kept |
| Update to a newer version of Haris | `git pull`, then `azd up`. If you already have data, read [upgrade and rollback](docs/operations/cosmos-db.md#upgrade-and-rollback) first |
| Ship code only | `azd deploy api` / `azd deploy ui` |
| Remove everything | `azd down` (add `--purge` to also purge soft-deleted Key Vault and AI resources) |

Repeat deployments with Entra or Azure MCP still need Graph rights; see
[bootstrap and repeat provisioning](docs/operations/deployment-settings.md#bootstrap-and-repeat-provisioning).

---

## See it in action

**Start from a prompt card or ask anything.** The home page groups common FinOps questions;
cards marked ✨ build interactive widgets.

<p align="center">
  <img src="docs/assets/haris-home.png" alt="Haris home page with prompt cards for cost overview, optimization, AI and anomalies, and planning" width="800"/>
</p>

**Build a FinOps scorecard from live data.** One prompt asks for KPI tiles with red/amber/green
states and sparklines. Haris loads the scorecard skill, queries costs, budgets and tags, and
renders the result as an interactive widget. Where data is missing, it says so instead of
inventing a trend.

<table>
  <tr>
    <td width="50%"><img src="docs/assets/haris-scorecard-activity.png" alt="Activity panel listing the six tools Haris ran to build the scorecard: load_skill, analyze_live_cost_kpis, query_costs, calculate_budget_variance, query_resource_graph and render_widget"/></td>
    <td width="50%"><img src="docs/assets/haris-scorecard.png" alt="FinOps scorecard widget with tiles for 30-day spend, month-over-month change, budget burn, tag coverage and commitment coverage, each with a status and sparkline"/></td>
  </tr>
  <tr>
    <td><sub>Every tool call is visible, with its inputs and results.</sub></td>
    <td><sub>Spend, month-over-month change, budget burn, tag coverage and commitment coverage.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/assets/haris-scorecard-formulas.png" alt="Scorecard tiles expanded to show each KPI formula and its green, amber and red thresholds"/></td>
    <td><img src="docs/assets/haris-scorecard-budget-chart.png" alt="Interactive December cumulative budget burn chart with a dashed 100 percent budget limit and a hover tooltip"/></td>
  </tr>
  <tr>
    <td><sub>Show formulas and thresholds: every number is traceable.</sub></td>
    <td><sub>Drill into a tile for an interactive chart.</sub></td>
  </tr>
</table>

**Reshape the visual by asking.** Follow up with the layout, controls or style you want and Haris
rebuilds the widget from the same data: here with toggles for partial days and a prior-period
comparison, plus a trend explorer. Widgets follow the light or dark theme.

<p align="center">
  <img src="docs/assets/haris-scorecard-restyled.png" alt="Restyled scorecard titled Spend with confidence, with toggle buttons and a trend explorer comparing daily spend with the prior period" width="600"/>
</p>

**Describe the widget you need.** Ask for a specific analysis and layout, here a Pareto chart with
a cumulative line and an 80%/95% cutoff toggle, and Haris builds it from live cost data with a
ranked table underneath.

<p align="center">
  <img src="docs/assets/haris-pareto-widget.png" alt="Interactive service cost Pareto widget: an 80 and 95 percent cutoff toggle, summary tiles showing 6 of 28 services reach 80 percent of spend, bars by cost with a cumulative percentage line, and a ranked service table" width="800"/>
</p>

**Spot unusual days at a glance.** Pick the **Daily spend heatmap** card, or ask: *"Show a calendar
heatmap of my daily spend for the last 90 days with anomaly days outlined; hovering a day shows its
cost and top service."* Darker days cost more, and days flagged as unusual have a red outline.

<table>
  <tr>
    <td width="50%"><img src="docs/assets/haris-spend-heatmap.png" alt="Calendar heatmap of 90 days of Azure spend: tiles for period spend, daily average and 9 anomaly days, darker squares for higher spend, red outlines around the anomaly days, and details of a selected day with its top service"/></td>
    <td width="50%"><img src="docs/assets/haris-spend-heatmap-anomalies.png" alt="The same heatmap with Focus anomaly days switched on: normal days are faded, and the selected day, 8 October 2026, shows its cost, top service API Management and a 20.4 percent increase over its prior baseline with low confidence"/></td>
  </tr>
  <tr>
    <td><sub>Hover a day for its cost and top service, or click to keep it selected.</sub></td>
    <td><sub>Focus on the anomaly days to compare each one with its earlier baseline.</sub></td>
  </tr>
</table>

**Catch cost anomalies.** Haris runs an ensemble of detectors over daily cost, charts the result
and explains it: impact, baseline, confidence, and whether the spike looks isolated or sustained.

<p align="center">
  <img src="docs/assets/haris-anomalies.png" alt="Haris detecting one cost anomaly in the last 30 days: a summary of impact and confidence, an explanation of the December 12 spike against its baseline, and a time-series chart with the anomaly marked" width="800"/>
</p>

**Find waste, and double-check it.** Haris combines Advisor, Resource Graph and cost data to find
idle or orphaned resources, prices each finding, and flags when Advisor contradicts the live state
instead of recommending a blind delete.

<p align="center">
  <img src="docs/assets/haris-idle-resources.png" alt="Haris answer to find unattached disks and idle resources: a table of a deallocated VM, its disk, a retained public IP and an App Service plan with 30-day costs, plus a caution not to delete the plan based on Advisor alone" width="700"/>
</p>

**Check governance and export the full list.** Ask for untagged resources and Haris queries
Resource Graph, shows a readable selection in chat and attaches the complete list as a CSV download.

<p align="center">
  <img src="docs/assets/haris-untagged-resources.png" alt="Haris answer to list untagged resources: 71 resources without tags, a table of selected resources with type and resource group, and a CSV download link for the complete list" width="650"/>
</p>

**Plan a cheaper model mix.** Haris prices your AI workloads from the observed token mix, suggests
cheaper models, and only keeps candidates that are GA and stay supported, checked against
Microsoft's [model retirement schedule](https://learn.microsoft.com/azure/foundry/openai/concepts/model-retirement-schedule).
Refine it in plain English, for example to exclude open-weight models.

<table>
  <tr>
    <td width="50%"><img src="docs/assets/haris-model-mix.png" alt="Haris suggesting a cheaper model mix: a table of current models, suggested replacements with version and retirement date, current and projected monthly cost and savings, totalling 75 percent"/></td>
    <td width="50%"><img src="docs/assets/haris-model-mix-closed.png" alt="Follow-up answer after the user asks for no open weight models: a closed-weight alternative per model with retirement dates and a 68.5 percent saving"/></td>
  </tr>
  <tr>
    <td><sub>Retirement-verified replacements with projected savings.</sub></td>
    <td><sub>Follow-up: "no open weight models".</sub></td>
  </tr>
</table>

**Charts on request.** Ask for a breakdown and Haris draws it with the chart MCP server, ready to
download as PNG.

<p align="center">
  <img src="docs/assets/haris-cost-by-region.png" alt="Haris answer to show cost by region for the last 30 days: a summary that East US 2 leads with 56.6 percent of spend, and a horizontal bar chart of cost per region" width="650"/>
</p>

**You approve before it runs.** Tools that need approval pause with their exact parameters, and
every call stays visible in the Activity panel with its input and result.

<table>
  <tr>
    <td width="50%"><img src="docs/assets/haris-approval-dialog.png" alt="Action confirmation dialog asking to approve forecast_costs with its scope, date range and granularity, with Decide later, Reject and Approve buttons"/></td>
    <td width="50%"><img src="docs/assets/haris-tool-activity.png" alt="Activity panel for the completed forecast_costs call, showing source, status, duration, input payload and result payload"/></td>
  </tr>
  <tr>
    <td><sub>Approve, reject or decide later.</sub></td>
    <td><sub>Inputs and results stay inspectable. Subscription details are blurred here.</sub></td>
  </tr>
</table>

**Drill down in plain English.** Follow-up questions keep the context, for example breaking one
service's spend down by resource and day.

<p align="center">
  <img src="docs/assets/haris-cost-breakdown-summary.png" alt="End of a cost breakdown answer with a table of other resources, an insight about cost reductions, and follow-up suggestions" width="700"/>
</p>

---

## What Haris Can Do

| Capability | Status |
| --- | --- |
| **Cost analytics** via Azure Cost Management (ARM MCP) and FinOps hub | Available with a connected source |
| **Resource optimization**: inventory, VM comparisons, rightsizing | Available with configured tools and permissions |
| **Anomaly detection** on daily cost | Available |
| **FOCUS upload**: analyze Parquet/CSV cost exports in chat | Available |
| **Reports**: CSV/JSON exports | Available |
| **Memory**: notes about your preferences, and search across your own past chats | Available |
| **Reusable skills**: Haris drafts a skill on its own when you need the same steps again, or when you ask for one. An administrator reviews it, then your team can use it | Available after you [name an administrator](#after-deploying) |
| **Skill leaderboard**: which skills your team uses, how they are rated and which have problems | Available |
| **Interactive widgets** rendered inline in chat | On by default |
| **Voice**: transcription and speech | Optional |
| **MCP tools** with human approval | Optional integrations |
| **Action Center, Weekly Insights, Savings Ledger** | Experimental, off by default; not for production |

Azure MCP is read-only; see [Azure MCP identity](docs/integrations/azure-mcp-identity.md).

---

## Architecture

<p align="center">
  <img src="docs/assets/haris-architecture.svg" alt="Illustrative Haris deployment topology" width="900"/>
</p>

| Component | Technology |
| --- | --- |
| Backend | Python 3.12, FastAPI, Microsoft Foundry, Microsoft Agent Framework |
| Frontend | React, TypeScript, Vite, Fluent UI |
| Data sources | Cost Management (ARM MCP), Resource Graph, ADX / Fabric Eventhouse, uploaded FOCUS data |
| Auth | Entra ID and/or password sessions; managed identity for Azure access |
| Observability | OpenTelemetry, Application Insights, Foundry tracing |
| Infrastructure | Azure Container Apps, Bicep (AVM), Azure Developer CLI. [Terraform](infra/README-terraform.md) is not supported yet |

Details: [backend architecture](src/backend/architecture.md) ·
[streaming contract](contracts/sse-contract.schema.json) ·
[agent instructions](src/backend/agent_instructions/).

---

## Documentation and support

| | |
| --- | --- |
| [Deployment settings](docs/operations/deployment-settings.md) | Every `azd` option, recipes, permissions |
| [Known limitations](docs/release/known-limitations.md) | Security review and data-handling caveats |
| [Experimental features](docs/release/experimental-features.md) | Default-off features and their restrictions |
| [Cosmos DB](docs/operations/cosmos-db.md) | Persistence and troubleshooting |
| [Documentation index](docs/README.md) | All guides |
| [Security](SECURITY.md) | Reporting vulnerabilities |
| [Contributing](CONTRIBUTING.md) | Workflow and checks; pull requests target `main` |

Questions and bugs: [Issues](https://github.com/jamelachahbar/haris-ai/issues) ·
[Discussions](https://github.com/jamelachahbar/haris-ai/discussions).
Licensed under the [MIT license](LICENSE).

### Acknowledgements

[Third-party notices](THIRD_PARTY_NOTICES.md) ·
[Microsoft Agent Framework](https://github.com/microsoft/agent-framework) ·
[Microsoft Foundry](https://learn.microsoft.com/azure/ai-foundry/) ·
[Azure Verified Modules](https://azure.github.io/Azure-Verified-Modules/) ·
[Model Context Protocol](https://modelcontextprotocol.io/) ·
[Fluent UI](https://react.fluentui.dev/)

## Authors & Contributors

The original contributors to this project:

- **Jamel Achahbar** — [jamelachahbar](https://github.com/jamelachahbar)
- **Youssef Achoukhi**
- **Zouhair Ramram**
- **GitHub Copilot**

For a full list of contributors, see the [contributors page](https://github.com/jamelachahbar/haris-ai/graphs/contributors).

<p align="right">(<a href="#haris--ai-powered-finops-assistant-for-azure">back to top</a>)</p>
