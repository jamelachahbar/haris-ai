# Deployment settings (`azd up`)

**Start here** if you deploy Haris. Everything you can switch on, off or change is an **azd
environment variable**. You set it once, and every `azd up` after that uses it.

```bash
azd env set PREFLIGHT_MODE preview    # change a setting
azd up                                # deploy with it
```

For a first deployment, pick one of the [deployment profiles](../../README.md#step-2-pick-a-profile);
the Starter profile disables Entra app provisioning and optional MCP apps. The template defaults
deploy the fully featured profile; do not assume `azd up` is a
minimal or tenant-admin-free deployment without setting the switches explicitly.

## Chat throttling and MCP failures

“Haris is temporarily rate limited by its AI service” means the model request
was throttled, including token-rate quota failures. Wait for the displayed retry
delay, or wait a moment when none is supplied, then try again. Haris does not
automatically replay an agent run after tools have executed.

An MCP tool failure is separate from model throttling. Failed tool progress
stays marked as failed even if the assistant later responds. A known service
throttle asks you to wait; authentication failures suggest reconnecting the MCP
server; permission, input, and missing-scope failures suggest checking access,
inputs, or resource/subscription scope. For an unknown failure, check the server
connection and correlate diagnostics by request/time. Do not infer an HTTP status
from timestamp digits or assume nearby credential errors caused the failure.

## The three commands you need

| Command | What it does |
|---|---|
| `python scripts/haris_settings.py` | Lists every setting with its current value, marks what you changed (`*`), says which features are on, and warns about anything inconsistent |
| `python scripts/haris_settings.py setup` | Asks a few yes/no questions and runs the `azd env set` commands for you |
| `azd up` | Deploys. Before it starts, Haris checks the settings and stops on a mistake (for example, Preflight on with no allowed repositories) |

> **Don't change the API's settings in the Azure portal.** `azd up` rebuilds the Container App
> settings from these variables, so a value added by hand is gone after the next deployment.
> Set it with `azd env set` instead.

## Durable state requirement

The root API and job environment explicitly sets `ENVIRONMENT=production`.
Cosmos is required for durable application state even when optional features are
off; disabling Cosmos provisioning does not select a supported production SQLite
fallback. Existing accounts may be configured externally, with matching container
names and managed-identity data-plane roles. See [Cosmos policy/readiness](cosmos-db.md).
The template also creates the `preflight` container that Preflight needs. Apply changed
settings with `azd provision` or `azd up`; there is no automatic local-data migration.
Local `.env` examples explicitly use
`ENVIRONMENT=development`; auth/demo switches do not relax production persistence.

## Foundry tracing

`azd provision` connects the Haris Application Insights resource to the Foundry
account (connection `<account>-appinsights`, category `AppInsights`, shared to all
projects). The API already exports Agent Framework `gen_ai` spans to that resource,
so agent runs appear on the Foundry project **Tracing** page after the next chat.
Viewers also need read access to the Application Insights resource or its Log
Analytics workspace, for example **Log Analytics Reader**. Prompt and response
content is not recorded unless the API sets `ENABLE_SENSITIVE_DATA=true`.

## Recipes

**Try Haris.** Start with the [offline demo](../../README.md#1-local-demo),
or follow the recommended Azure starter settings above. azd prompts for the
application sign-in password when deploying. Subscription provisioning rights
are still required; application password sign-in is not an Entra admin account.

**Turn on the Preflight hub for your repositories**

```bash
azd env set PREFLIGHT_MODE preview
azd env set PREFLIGHT_ALLOWED_REPOS "<your GitHub owner>/*"
azd env set FEATURE_PREVIEW_PRINCIPALS "<your Entra object id>"
azd up
```

Then follow step 2b in the [Preflight guide](preflight-getting-started.md) to give GitHub the URL.

**…with measured usage and verified savings**

```bash
azd env set PREFLIGHT_CONTEXT_PROVIDER azure
azd env set PREFLIGHT_SUBSCRIPTIONS "<sub-id-1>,<sub-id-2>"
azd env set PREFLIGHT_VERIFY_ENABLED true
azd up
```

Give Haris' managed identity **Reader**, **Monitoring Reader**, **Log Analytics Reader** and **Cost
Management Reader** on those subscriptions.

**Turn on Weekly Insights**

```bash
azd env set WEEKLY_INSIGHTS_MODE preview
azd env set WEEKLY_INSIGHTS_GENERATION_ENABLED true
azd up
```

**Let someone approve skills**

```bash
azd env set SKILL_ADMINS "<your Entra object id>,<another object id>"
azd up
```

Until this is set, nobody can approve, reject or retire skills. See [Reusable skills](#reusable-skills).

**A smaller deployment (no optional MCP servers)**

```bash
azd env set DEPLOY_ARO_MCP false
azd env set DEPLOY_ANTVIS_MCP false
azd env set DEPLOY_SKAELVOX false
azd up
```

**Several environments.** Each azd environment keeps its own settings:
`azd env new haris-test`, set what differs, `azd up`. Switch with `azd env select <name>`.

## All settings

Values are text. `true`/`false` settings take exactly those words. Lists are comma-separated.

### Basics

| Variable | Default | What it does |
|---|---|---|
| `HARIS_LOCATION` | `eastus2` | Azure region for Haris' resources. On the first deployment the preprovision check sets it to the region azd asked for (`AZURE_LOCATION`), so you normally never set it. Environments that are already provisioned keep their region, because it is part of every resource name. To use another region, create a new azd environment |
| `AUTH_USERNAME` | `admin` | Password-login name for profiles A-C; not used for sign-in in Entra-only mode |
| `AUTH_PASSWORD` | *(required by current template)* | The parameters file defaults this to empty; azd may not prompt. Set a random value before `azd up`, even in Entra-only mode. It is not accepted for sign-in there; the current template requires it as a Container Apps secret and the backend uses it as a fallback download-signing key |
| `ENTRA_ONLY_SIGN_IN` | `false` | **Preview.** `true` removes the password form and refuses password sign-in, so only Entra ID works. Needs `DEPLOY_ENTRA_AUTH=true`. There is no break-glass account, and the HTTP eval suite (which signs in with the password) cannot run against this deployment. Haris is not production-certified |
| `SESSION_TTL_HOURS` | `2` | How long a sign-in lasts |
| `IDLE_TIMEOUT_MINUTES` | `30` | Minutes without activity before the web UI signs the user out of Haris, after a 2-minute warning. Entra sign-in for other apps is kept. Streaming answers count as activity. `0` turns it off. For tenant-wide session limits, use a Conditional Access [sign-in frequency](https://learn.microsoft.com/entra/identity/conditional-access/concept-session-lifetime) policy |
| `FEATURE_PREVIEW_PRINCIPALS` | *(empty)* | Entra object ids who see features set to `preview`. They must sign in with Entra; the password account never sees preview features. Empty: nobody sees preview features |

### Delegated MCP Setup

MCP setup uses no bootstrap principal list or shell command. The obsolete
administrator transport is removed from deployment templates and settings;
leftover runtime values neither grant nor deny backend setup authority.

Setup requires a verified delegated Entra caller in `ENTRA_TENANT_ID`, the
configured project endpoint, and `FOUNDRY_PROJECT_RESOURCE_ID` pinned to that
same runtime project. Existing federated OBO configuration uses
`ENTRA_API_CLIENT_ID`, `AZURE_CLIENT_ID`, the API application's delegated ARM
permission, and standard Entra consent. No new authority configuration is needed.

Create, import/register, approve and revoke are explicit delegated ARM connection
metadata writes. Azure enforces the caller's actual connection write authority;
the backend managed identity is never an ARM fallback. Successful matching
readback precedes local policy persistence. Readers may see advisory setup
availability but cannot publish or revoke through local storage alone. Admin
test validates metadata only and reports `connected=false`; it does not spend
backend model quota. Existing Action Center scope restrictions are unchanged.

In **Manage connections**, **Verify connection** is metadata-only. Publishing a
reviewed tool subset requires acknowledging **Discovery and cost access are not
verified** and explicitly choosing **Publish reviewed tools**. The resulting
delegated Azure write can still be denied; setup availability is advisory.

#### ARM connector consent check

The setup wizard reads the Foundry project's system-assigned identity through
the signed-in user's delegated Azure Resource Manager token. If it reports
**Unable to verify the project identity**, check consent before changing the
managed identity or project configuration:

1. In Microsoft Entra admin center, open **App registrations** → **Haris — haris
  `<environment>` API** → **API permissions**.
2. Confirm **Azure Service Management** has the delegated **user_impersonation**
  permission and that its status is **Granted for `<tenant>`**. A tenant admin
  with consent authority must grant it if missing. The permission lets the Haris
  API request an ARM token on behalf of the signed-in user; it does not grant
  Azure resource access by itself.
3. If consent was granted manually, leave
  `ENTRA_MANAGE_ADMIN_CONSENT=false` only after confirming the grant exists. If
  provisioning should manage the grant, set it to `true` and run `azd up` using
  an identity with the required Graph permission and tenant admin authority.
4. Ensure the signed-in person has **Haris.User** and read access to the Foundry
  project, then sign out of Haris and sign back in before selecting **Retry checks**.

When the wizard shows **Azure metadata verified**, it has verified the project
connection metadata only. It has not tested MCP tool discovery or cost access;
those are separate checks.

### ARM MCP access

Native ARM MCP tools run in Foundry as the **Foundry project's system-assigned
managed identity**, not as the signed-in user or Haris' backend identity. That
identity needs **Cost Management Reader** on every subscription Haris queries;
otherwise cost tools return `RBACAccessDenied`.

- **This subscription:** granted at deployment while `GRANT_PROJECT_COST_READER`
  is `true` (the default). Deploying needs the same role-assignment rights the
  other subscription roles already require.
- **Other subscriptions:** an Owner or User Access Administrator grants it once:

  ```powershell
  az role assignment create --assignee-object-id <project-principal-id> `
    --assignee-principal-type ServicePrincipal `
    --role "Cost Management Reader" --scope /subscriptions/<subscription-id>
  ```

  The ARM connector setup shows the exact principal ID. Reservation and
  benefit tools may additionally need **Reservations Reader**.

Connector setup never assigns roles: granting access from a web app would let
anyone who can onboard a connector widen what Haris can read. Role changes stay
with your deployment or an Azure administrator. See also
[identity and permission boundaries](../integrations/azure-mcp-identity.md#administrator-policy-for-custom-native-servers).

### Components (what gets deployed)

| Variable | Default | What it does |
|---|---|---|
| `DEPLOY_FRONTEND` | `true` | The web UI |
| `DEPLOY_ENTRA_AUTH` | `true` | Entra ID sign-in. The postprovision hook assigns **Haris.User** to the interactive deployment user; other intended users/groups are assigned separately |
| `ENTRA_MANAGE_ADMIN_CONSENT` | `true` | First deployment attempts tenant-wide delegated ARM consent (coordinate an Entra admin early). Set `false` only after that consent exists to leave it untouched; app/SP/FIC Graph reconciliation still requires rights. See [action execution](action-execution-obo.md) |
| `DEPLOY_COSMOS_MEMORY` | `true` | Cosmos DB for durable state. Keep on unless a supported external Cosmos setup is supplied; off does not enable a supported production disk fallback |
| `DEPLOY_AZURE_MCP` | `true` | Azure MCP Server. Provisioning reconciles its Entra app, identifier URIs and service principal through Graph, even on repeat deployments; the hook does not check Graph rights |
| `AZURE_MCP_MANAGE_APP_ROLE_GRANT` | `true` | Manages the backend identity's Azure MCP app-role grant. Set `false` only after the grant exists to leave it untouched; other MCP Graph writes remain |
| `AZURE_MCP_MODE` | `namespace` | How Azure MCP exposes tools. `namespace` gives one tool per service (about 2K tokens of tool definitions per model call); `all` gives one tool per operation (about 22K). In `namespace` mode the agent passes the operation as `command` |
| `DEPLOY_ARO_MCP` | `false` | ARO optimisation MCP server (OpenShift/Kubernetes cost tools). Enable only if you run ARO or AKS |
| `DEPLOY_ANTVIS_MCP` | `true` | Chart and visualisation MCP server |
| `DEPLOY_SKAELVOX` | `true` | VM Evolver MCP server |
| `DEPLOY_CUSTOM_ROLES` | `false` | Custom role definitions. Keep off on shared tenants close to the 5,000-role limit |
| `BASE_NAME` | `haris` | Base name for Foundry resources. Keep it stable on existing deployments to avoid changing resource names. |
| `GRANT_PROJECT_COST_READER` | `true` | Gives the Foundry project's managed identity **Cost Management Reader** on this subscription. Native ARM MCP cost tools run as that identity; without it they return `RBACAccessDenied`. For other subscriptions, see [ARM MCP access](#arm-mcp-access) |
| `GRANT_BACKEND_COST_READER` | `false` | Independently grants the backend managed identity **Cost Management Reader** across this subscription. Enable only after approval for direct backend cost reads. The project flag does not enable this grant. |

### Bootstrap and repeat provisioning

When Entra sign-in is enabled, postprovision assigns the `Haris.User` app role to
the interactive Azure CLI user. For CI/service-principal deployments, set
`HARIS_USER_OBJECT_ID` to the intended user's Entra object ID. The deployment
identity needs Microsoft Graph permission to assign app roles. This hook is
idempotent and does not remove existing assignments.

The deploying user is only the first assigned user. Assign the remaining intended
users—or a group—to **Haris.User** in the API Enterprise application. Group-based
assignment requires Microsoft Entra ID P1 or P2, and nested groups are not
included. See Microsoft's guidance on
[assigning users and groups to an enterprise application](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/assign-user-or-group-access-portal).
For pilot use, name the environment `haris-pilot` (not `haris-prod`) and assign
at least two intended users before relying on Entra-only access.

Before the first customer deployment, coordinate with an Entra administrator:
`ENTRA_MANAGE_ADMIN_CONSENT=true` (the default) attempts to grant tenant-wide
delegated ARM consent and requires the appropriate Graph permission and admin
authority. Set it to `false` only after that consent already exists.
The ARM MCP setup wizard also uses the signed-in user's delegated ARM token to
verify the Foundry project identity. If the grant is missing, its identity check
fails with a delegated authorization/consent message; the project's managed
identity and Cost Management Reader assignment do not replace this user consent.

Before provisioning, both platform hooks validate settings, then preserve the
verified deployed UI image in local azd settings. Either failure stops provisioning.
They do not create/delete a temporary Entra app, test Graph permissions, or prove
app-role assignment/admin-consent authority.

For initial setup with Entra sign-in or Azure MCP enabled, use an approved
provisioning identity with the required Graph and ARM rights. After an administrator
has established the corresponding grants, repeat provisioning can leave them
untouched using only the existing settings that apply:

```powershell
azd env set AZURE_MCP_MANAGE_APP_ROLE_GRANT false  # only after the backend MCP grant exists
azd env set ENTRA_MANAGE_ADMIN_CONSENT false      # only after the API's ARM consent exists
```

These flags skip only their respective grants, not all Graph writes. Azure MCP
still reconciles its application, identifier URI patch and service principal.
Entra auth independently reconciles API/SPA applications, service principals and
the API federated identity credential (FIC). The provisioning identity still needs
Graph app/SP management rights (such as `Application.ReadWrite.All` or applicable
owned-app rights), relevant read access and appropriate Entra roles for delegated
deployment. Managing the MCP grant additionally requires
`AppRoleAssignment.ReadWrite.All`; managing tenant delegated consent requires
`DelegatedPermissionGrant.ReadWrite.All` and appropriate administrator authority.
See [OBO prerequisites](action-execution-obo.md#infrastructure-prerequisites).

Neither flag verifies or repairs an absent grant. New environments, recreated
identities/apps or deleted grants need privileged provisioning again; re-enable
the applicable grant flag or have an administrator establish the correct grant
before leaving it unmanaged. This is not an existing-identity reuse mode or a
promise that an unprivileged principal can run `azd up`.

ARM resource writes and role assignments remain independent: subscription/scope
rights such as Owner, or Contributor plus Role Based Access Control Administrator,
are still needed where the template assigns roles. For **code-only** updates,
use `azd deploy` (or `azd deploy api` / `azd deploy ui`); it does not apply Graph
IaC or infrastructure changes, but still needs service deployment rights.

### Foundry Toolbox (optional)

Serve MCP tools through one [Foundry Toolbox](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox) with tool search on. Haris then sees `tool_search` and `call_tool` (plus any tools Foundry pins) instead of every tool schema, and discovers tools per question. The postprovision hook [configure_foundry_toolbox.py](../../scripts/configure_foundry_toolbox.py) creates or updates the Toolbox with `azd ai connection` and `azd ai toolbox`. Terraform receives the same Toolbox settings through `infra/main.tfvars.json`; its separate infrastructure validation must pass before deployment, and its stack does not provision the Bicep-only FinOps jobs.

```powershell
azd ext install microsoft.foundry          # once per machine
azd env set DEPLOY_FOUNDRY_TOOLBOX true
azd provision                              # infra + Toolbox; the running API image is kept
azd ai toolbox show haris-tools            # check tools and the MCP endpoint
```

| Variable | Default | What it does |
|---|---|---|
| `DEPLOY_FOUNDRY_TOOLBOX` | `false` | Creates the Toolbox after provisioning, points the API at its MCP endpoint and grants the backend identity **Foundry User** on the Foundry account |
| `FOUNDRY_TOOLBOX_NAME` | `haris-tools` | Toolbox name. Changes publish a new version; the endpoint always serves the default version |
| `MCP_TOOLBOX_SERVERS` | `microsoft_learn` | Server keys behind the Toolbox: `microsoft_learn`, `azure`, `aro_mcp`, `skaelvox_vm`, `antvis_chart`. Listed servers stop being called directly; others stay direct |
| `MCP_TOOLBOX_APPROVAL_MODE` | `always` | `always`: every Toolbox call except `tool_search` needs approval. `toolbox`: follow each tool's `require_approval` (`aro` and `skaelvox` are `always`; others `never`); a `call_tool` whose target is unknown is refused. `never`: no approval |
| `MCP_TOOLBOX_URL` | *(empty)* | Use an existing Toolbox endpoint (`.../toolboxes/<name>/mcp?api-version=v1`) instead of the managed one |

The Toolbox never blocks a call itself; Haris enforces the approval mode. `MCP_TOOLBOX_URL` must be an HTTPS Toolbox endpoint in the configured Foundry project; its published MCP sources must match `MCP_TOOLBOX_SERVERS`. In `toolbox` mode, discovered protected tools use `call_tool_with_approval` or a pinned tool to request human consent. In `toolbox` mode, Haris rechecks approval metadata against the current immutable Toolbox version before unapproved calls, and does not retry Toolbox calls after an ambiguous failure. If a user disables any routed source, the shared Toolbox is disabled for that user because individual sources cannot be filtered safely. Use the Toolbox source switches in the MCP Servers panel to re-enable sources; then enable the shared Toolbox if needed. When a replica observes a disabled source, it blocks subsequent calls; it does not cancel in-flight calls. Revocation is not transactional across replicas, so a call already being authorized may still dispatch after the switch changes. Do not rely on these switches as the sole authorization boundary for write-capable servers. Haris's own MCP server (`ask_finops`) is never added, because Haris would call itself.

**Agent guidance.** Following Foundry's [tool search best practices](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/tool-search#best-practices), when `tool_search` is in the tool list Haris appends a `<toolbox_tool_search>` block to its instructions ([toolbox_policy.py](../../src/backend/services/harness/toolbox_policy.py)). It names the routed sources and tells the model to call `tool_search` before deflecting or saying it cannot help, then `call_tool` with the exact returned name. Changing this block creates a new Foundry agent version on the next request. To skip the search round trip for a tool, or to add ranking keywords, set `pin` or `additional_search_text` in the tool's `tool_configs` (see [Fine-tune tool discovery](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/tool-search#fine-tune-tool-discovery)); the postprovision hook does not manage `tool_configs` yet.

**Reachability.** Foundry calls each server from its own network. Microsoft Learn is public and works as is. Haris's Azure MCP, ARO, Skaelvox and AntV apps use internal ingress, so Foundry cannot reach them. To add one, give it a Foundry-reachable https URL with `azd env set FOUNDRY_TOOLBOX_<KEY>_URL <url>` (for example `FOUNDRY_TOOLBOX_AZURE_URL`), typically through [private Toolbox networking](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox-network-isolation). Do not make these apps public: ARO, Skaelvox and AntV have no inbound authentication. `python scripts/haris_settings.py check` fails when a listed server has no URL.

**Azure MCP.** The hook creates the `haris-azure-mcp` connection (project managed identity, audience `api://<AZURE_MCP_ENTRA_CLIENT_ID>`). Grant the Foundry project's managed identity the Azure MCP app role in Entra; the template only grants it to the backend identity.

**Rollback.** `azd env set DEPLOY_FOUNDRY_TOOLBOX false`, then `azd provision`. The API calls the servers directly again; the Toolbox stays in Foundry until you delete it (`azd ai toolbox delete haris-tools`). Custom servers added in the UI always stay direct.

### AI models

Haris provisions an agent and an ADX helper in its Foundry account. The agent uses its
model name as its deployment name. The helper can have a separate deployment alias.
Deployment names must differ, ignoring case. Both underlying models must be available in the region.

For Terraform, keep `base_name` stable and set `azure_openai_model_name` to the model.
The optional `azure_openai_model_deployment_name` overrides only its deployment name.
`grant_backend_cost_reader` defaults to `false`, independently of `grant_project_cost_reader`.

| Variable | Default | What it does |
|---|---|---|
| `AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME` | `gpt-6.1-sol` | Agent model: answers questions and calls tools |
| `AZURE_AI_AGENT_MODEL_VERSION` | `2026-09-29` | Agent model version. Change it together with the name |
| `AZURE_AI_AGENT_MODEL_SKU` | `GlobalStandard` | `GlobalStandard` (any region) or `DataZoneStandard` (US/EU data residency) |
| `AZURE_AI_AGENT_MODEL_CAPACITY` | `300` | Agent capacity in thousands of tokens per minute. Below about 225, busy agent turns hit rate limits |
| `AZURE_OPENAI_MODEL_NAME` | `gpt-6-luna` | Small, fast helper model for ADX query generation |
| `AZURE_OPENAI_MODEL_DEPLOYMENT_NAME` | *(empty)* | Helper deployment alias. Leave unset to keep using `AZURE_OPENAI_MODEL_NAME`, including custom model names. |
| `AZURE_OPENAI_MODEL_VERSION` | `2026-09-22` | Helper model version |
| `AZURE_OPENAI_MODEL_SKU` | `GlobalStandard` | `GlobalStandard` or `DataZoneStandard` |
| `AZURE_OPENAI_MODEL_CAPACITY` | `500` | Helper capacity in thousands of tokens per minute |
| `REASONING_EFFORT` | `medium` | `minimal`, `low`, `medium`, `high`, `xhigh` or `max`. GPT-6.1 Sol accepts `low` to `max` |
| `REASONING_VERBOSITY` | `low` | `low`, `medium` or `high` |

Check quota before deploying: Foundry portal → **Quota**, or
`az cognitiveservices usage list --location <region>`. If quota is short, lower the capacity,
switch the SKU, or choose another region. Changing the SKU of an existing deployment replaces it;
match an environment's current deployment when you first apply these settings.
Previous template versions deployed `gpt-5.4` and `gpt-4.1-nano`; provisioning does not delete
them. Remove them in the Foundry portal once nothing uses them.

### Switching models and Model Router

Set `AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME` to the exact deployment name in your
Foundry project, including a Model Router deployment. The agent instructions
follow the model: GPT-4o and older GPT-4 deployments get `haris_agent-gpt4.xml`;
GPT-4.1, GPT-5, o-series and unrecognized names get `haris_agent.xml`. The agent keeps using the
Responses API, conversations, streaming, and human-controlled MCP approvals.
Microsoft also documents `auto` (deployment-free Model Router) as preview; verify
its availability in your project before choosing it. See the
[Model Router API guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/model-router-apis).

Haris omits `temperature` and `top_p` for newer GPT deployments, Model Router,
and unrecognized deployment aliases rather than assuming they support sampling.
Known legacy GPT-4/GPT-3.5 names keep their existing sampling settings. Reasoning
options are still sent only for previously recognized reasoning models; no
reasoning support or context-window size is inferred for an unknown model.
Use `MAX_CONTEXT_TOKENS` when the deployment needs an explicit context limit.

Skill authoring, background review and follow-up suggestions use the agent deployment
through the OpenAI v1 Chat Completions endpoint under `AZURE_OPENAI_ENDPOINT`;
`OPENAI_API_VERSION` does not control those calls. Infrastructure passes the resolved
ADX helper deployment name to the backend as `AZURE_OPENAI_MODEL_NAME`. For a local
backend, set that runtime variable directly to the deployment name. Keep the helper
on a deployment supported by its API.

For local changes, update the backend environment and restart the backend.
For Azure environment changes, use separately authorized `azd provision`;
code updates require `azd deploy`. Switching names does not deploy a model or
guarantee project access, regional availability, or quota. Local regression
tests do not certify a live model deployment.

### Cost data (FinOps hub)

| Variable | Default | What it does |
|---|---|---|
| `ADX_CLUSTER_URL` | *(empty)* | Your FinOps hub's Azure Data Explorer cluster URL. Empty: no hub |
| `ADX_DATABASE` | *(empty)* | Its database (usually `Hub`). Set both or neither |

### Weekly Insights

| Variable | Default | What it does |
|---|---|---|
| `WEEKLY_INSIGHTS_MODE` | `off` | `off`, `preview` or `public` |
| `WEEKLY_INSIGHTS_GENERATION_ENABLED` | `false` | Deploys the weekly digest Job. Needs the mode on |
| `WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED` | `false` | Sends digest notifications |
| `DEPLOY_INDEPENDENT_FINOPS_JOBS` | `false` | Extra cost, anomaly and Advisor evidence Jobs. Needs generation on |
| `HARIS_DIGEST_ACTION_OWNER_ID` | *(empty)* | Whose Savings Ledger the digest shows. Empty: savings shown as unavailable |

The agent only advertises its saved-weekly-report tool when Weekly Insights is
available to the signed-in caller (`public`, or an authorized `preview` identity).
Set `WEEKLY_INSIGHTS_MODE=off` to hide it entirely. Turning generation off only
disables new reports and scheduled Jobs; authorized callers can still read saved
reports. Apply Azure environment changes with `azd provision`; this tool-filtering
code change requires an updated backend image.

### Action Center

| Variable | Default | What it does |
|---|---|---|
| `HARIS_ACTIONS_EXECUTE` | `false` | `true` lets **approved** proposals change Azure. Off: proposals only |
| `HARIS_EXECUTION_IDENTITY` | `obo` | `obo`: changes run as the signed-in user (recommended). `managed_identity`: as Haris |

### Reusable skills

`SKILL_ADMINS` accepts comma-separated Entra object IDs or usernames. Use object
IDs: a username can later be given to someone else, who would then be an admin.
For password sign-in, use the `AUTH_USERNAME` value. Empty by default, it denies
everyone promotion,
rejection, retirement and leaderboard improvement. It does not grant tenant
access or authorize tool execution. See [skill review](reusable-skills.md)
and [team identity and metric keys](cosmos-db.md#metrics-and-signing). Metric
keys are generated in the evaluation store, independently of sign-in secrets.

### Preflight hub

Background: [Preflight guide](preflight-getting-started.md). Reference:
[preflight-hub.md](preflight-hub.md).

| Variable | Default | What it does |
|---|---|---|
| `PREFLIGHT_MODE` | `off` | `off`, `preview` or `public`. Off also closes the endpoints GitHub sends to |
| `PREFLIGHT_ALLOWED_REPOS` | *(empty)* | Repositories that may send results, e.g. `contoso/*`. Required when the mode is on |
| `PREFLIGHT_DELEGATED_REPORTERS` | *(empty)* | Central scan repositories (org scans) that may report for other repositories |
| `PREFLIGHT_ADMINS` | *(empty)* | User ids or usernames who may run verification by hand |
| `PREFLIGHT_VIEWERS` | *(empty)* | Limit who sees which repository: `owner/web-*=<id>,<id>;owner/*=<id>`. Empty: everyone with Preflight sees everything |
| `PREFLIGHT_CONTEXT_PROVIDER` | `none` | `azure`: reviews use measured usage and today's budget (read-only) |
| `PREFLIGHT_SUBSCRIPTIONS` | *(empty)* | Subscription ids Haris may read for usage and verification |
| `PREFLIGHT_REPO_SCOPES` | *(empty)* | Narrow each repository further: `owner/app=/subscriptions/<id>/resourceGroups/<rg>;owner/*=<sub-id>`. A repository that matches nothing gets no access |
| `PREFLIGHT_VERIFY_ENABLED` | `false` | About 3–4 weeks after a merge, compare the estimate with the bill |
| `PREFLIGHT_LEDGER_OWNER_ID` | *(empty)* | Whose Savings Ledger gets verified fix savings |

`PREFLIGHT_VIEWERS` and `PREFLIGHT_REPO_SCOPES` also accept JSON (`{"owner/*": ["id"]}`), but the
`glob=a,b;glob=c` form is easier with `azd env set` because it needs no quotes.

### Set automatically (don't change)

`HARIS_UI_APP_NAME`, `HARIS_UI_IMAGE`, `HARIS_UI_REGISTRY_SERVER` and `HARIS_UI_REGISTRY_IDENTITY`
are filled in by `scripts/preserve_ui_image.py` before each provision, so redeploying the
infrastructure keeps the UI that is already running. `azd deploy ui` publishes a new UI.

azd itself sets `SERVICE_API_RESOURCE_EXISTS` before each provision. When it is `true`, the API
and the scheduled Jobs keep the API image that is already running. `azd deploy api` publishes a
new one.

The hook reads Azure and fails closed on ambiguous or unhealthy revisions and mismatched
registries. After a partial first provision, it allows the public bootstrap image when no saved UI
settings, UI-tagged app, or app matching the templates' `-ui-` naming pattern exists. If an
existing UI is present but `frontendUrl` is missing, verify the Container App (tag
`azd-service-name=ui`) and restore its live FQDN:

```powershell
az containerapp show -g <resource-group> -n <ui-app-name> --query properties.configuration.ingress.fqdn -o tsv
azd env set frontendUrl https://<verified-fqdn>
```

## How it fits together

```
azd env set NAME value  ─►  .azure/<env>/.env
                               │
infra/main.parameters.json  "${NAME=default}"   (azd fills these in)
                               │
infra/main.bicep  param ...  ─►  API Container App setting NAME
```

To add a new option: add a Bicep `param` with a default and a `@description`, map it in
`infra/main.parameters.json` as `"${NAME=<same default>}"`, add it to `GROUPS` in
`scripts/haris_settings.py` and to the table above. `scripts/tests/test_haris_settings.py` fails if
any of these disagree.

The files in `infra/environments/` are different: they describe the dev and prod environments for
the Preflight cost check in pull requests, not for `azd`.
