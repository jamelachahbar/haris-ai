# Deployment Settings

**Start here** if you deploy Haris. You change Haris with azd environment variables. Set one once, and every later
deployment uses it:

```powershell
azd env set PREFLIGHT_MODE preview    # change a setting
azd up                                # deploy with it
```

For a first deployment, choose one of the [profiles in the README](../../README.md#step-2-pick-a-profile). Without any
changes, `azd up` deploys the full profile, which needs an Entra administrator.

## The three commands you need

| Command | What it does |
|---|---|
| `python scripts/haris_settings.py` | Lists every setting, marks what you changed (`*`) and warns about mistakes |
| `python scripts/haris_settings.py setup` | Asks a few questions and sets the values for you |
| `azd up` | Checks the settings, then deploys. It stops on a mistake |

> [!IMPORTANT]
> Don't change the API's settings in the Azure portal. The next deployment removes them. Use `azd env set`.

## Recipes

**Turn on the Preflight hub**

```powershell
azd env set PREFLIGHT_MODE preview
azd env set PREFLIGHT_ALLOWED_REPOS "<your GitHub owner>/*"
azd env set FEATURE_PREVIEW_PRINCIPALS "<your Entra object ID>"
azd up
```

Then connect GitHub with the [Preflight guide](preflight-getting-started.md).

**Add measured usage and verified savings to Preflight**

```powershell
azd env set PREFLIGHT_CONTEXT_PROVIDER azure
azd env set PREFLIGHT_SUBSCRIPTIONS "<sub-id-1>,<sub-id-2>"
azd env set PREFLIGHT_VERIFY_ENABLED true
azd up
```

Give Haris's managed identity **Reader**, **Monitoring Reader**, **Log Analytics Reader** and **Cost Management Reader**
on those subscriptions.

**Turn on Weekly Insights** ([experimental](../release/experimental-features.md))

```powershell
azd env set WEEKLY_INSIGHTS_MODE preview
azd env set WEEKLY_INSIGHTS_GENERATION_ENABLED true
azd env set FEATURE_PREVIEW_PRINCIPALS "<your Entra object ID>"
azd up
```

**Let someone approve skills**

```powershell
azd env set SKILL_ADMINS "<your Entra object ID>,<another object ID>"
azd provision
```

**Deploy without the optional MCP servers**

```powershell
azd env set DEPLOY_ARO_MCP false
azd env set DEPLOY_ANTVIS_MCP false
azd env set DEPLOY_SKAELVOX false
azd up
```

**Use several environments.** Each one keeps its own settings. Create one with `azd env new haris-test`, and switch with
`azd env select <name>`.

## All settings

`true`/`false` settings take exactly those words. Lists are separated by commas.

### Basics

| Variable | Default | What it does |
|---|---|---|
| `HARIS_LOCATION` | `eastus2` | Azure region. A new environment uses the region you gave azd, so you normally don't set this. An existing environment can't move; create a new one |
| `AUTH_USERNAME` | `admin` | Name for password sign-in |
| `AUTH_PASSWORD` | *(required)* | Password for that name. azd may not ask for it, so set it before `azd up`. With Entra-only sign-in, use a random value: nobody signs in with it, but it can sign download links |
| `ENTRA_ONLY_SIGN_IN` | `false` | **Preview.** `true` turns off password sign-in. Needs `DEPLOY_ENTRA_AUTH=true`. There is no emergency account, and the HTTP eval suite can't run |
| `SESSION_TTL_HOURS` | `2` | How long a sign-in lasts |
| `IDLE_TIMEOUT_MINUTES` | `30` | Signs the user out of Haris after this long without activity, with a 2-minute warning. `0` turns it off. For the whole tenant, use a Conditional Access [sign-in frequency](https://learn.microsoft.com/entra/identity/conditional-access/concept-session-lifetime) policy |
| `FEATURE_PREVIEW_PRINCIPALS` | *(empty)* | Entra object IDs of the people who see features set to `preview`. Empty: nobody |

### Components

| Variable | Default | What it does |
|---|---|---|
| `DEPLOY_FRONTEND` | `true` | The web UI |
| `DEPLOY_ENTRA_AUTH` | `true` | Entra ID sign-in |
| `ENTRA_MANAGE_ADMIN_CONSENT` | `true` | Grants tenant-wide consent for Haris to call Azure as the signed-in user. Set `false` only after that consent exists |
| `DEPLOY_COSMOS_MEMORY` | `true` | Cosmos DB. Haris [needs it in Azure](cosmos-db.md), so turn it off only if you supply your own account |
| `DEPLOY_AZURE_MCP` | `true` | Azure MCP server |
| `AZURE_MCP_MANAGE_APP_ROLE_GRANT` | `true` | Gives the backend its role on the Azure MCP server. Set `false` only after that role exists |
| `AZURE_MCP_MODE` | `namespace` | `namespace`: one tool per Azure service (about 2K tokens per model call). `all`: one per operation (about 22K) |
| `DEPLOY_ARO_MCP` | `false` | Cost tools for OpenShift and Kubernetes. Only useful if you run ARO or AKS |
| `DEPLOY_ANTVIS_MCP` | `true` | Chart server |
| `DEPLOY_SKAELVOX` | `true` | VM Evolver server |
| `DEPLOY_CUSTOM_ROLES` | `false` | Custom role definitions. Keep off if your tenant is close to its 5,000-role limit |
| `BASE_NAME` | `haris` | Part of the Foundry resource names. Don't change it on an existing deployment |
| `GRANT_PROJECT_COST_READER` | `true` | Gives the Foundry project **Cost Management Reader** on this subscription. The [ARM cost tools](#arm-mcp-access) need it |
| `GRANT_BACKEND_COST_READER` | `false` | Gives the backend the same role on the whole subscription. Turn on only after approval |

### AI models

Haris deploys two models: an agent that answers questions, and a small helper that writes data queries. Their deployment
names must differ.

| Variable | Default | What it does |
|---|---|---|
| `AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME` | `gpt-6.1-sol` | Agent model |
| `AZURE_AI_AGENT_MODEL_VERSION` | `2026-09-29` | Agent model version. Change it together with the name |
| `AZURE_AI_AGENT_MODEL_SKU` | `GlobalStandard` | Or `DataZoneStandard`, to keep processing in the US or EU |
| `AZURE_AI_AGENT_MODEL_CAPACITY` | `300` | Thousands of tokens per minute. Below about 225, long answers hit rate limits |
| `AZURE_OPENAI_MODEL_NAME` | `gpt-6-luna` | Helper model |
| `AZURE_OPENAI_MODEL_DEPLOYMENT_NAME` | *(empty)* | Helper deployment name, if it differs from the model name |
| `AZURE_OPENAI_MODEL_VERSION` | `2026-09-22` | Helper model version |
| `AZURE_OPENAI_MODEL_SKU` | `GlobalStandard` | Or `DataZoneStandard` |
| `AZURE_OPENAI_MODEL_CAPACITY` | `500` | Thousands of tokens per minute |
| `REASONING_EFFORT` | `medium` | `minimal`, `low`, `medium`, `high`, `xhigh` or `max`. GPT-6.1 Sol accepts `low` to `max` |
| `REASONING_VERBOSITY` | `low` | `low`, `medium` or `high` |

**Check your quota first**, in the Foundry portal under **Quota** or with
`az cognitiveservices usage list --location <region>`. If it's too low, reduce the capacity, change the SKU or use
another region. Changing the SKU replaces the deployment. Old model deployments aren't deleted; remove them in the
Foundry portal.

### Switching models and Model Router

Set `AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME` to the model the agent should use, then run `azd provision`. Locally,
point `.env` at an existing deployment and restart the backend. The name alone doesn't create quota or access.

`azd provision` names the deployment after the model, so set the name, version, SKU and capacity together. Set them in
the azd environment: if you change the variable only on the container app, the next `azd deploy` resets it.

- [Model Router](https://learn.microsoft.com/azure/foundry/openai/how-to/model-router-apis) works too. Its `auto` option
  is a preview; check that your project has it. For example, with the version one deployment uses:

  ```powershell
  azd env set AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME model-router
  azd env set AZURE_AI_AGENT_MODEL_VERSION 2025-11-18
  azd env set AZURE_AI_AGENT_MODEL_SKU GlobalStandard
  azd env set AZURE_AI_AGENT_MODEL_CAPACITY <units-your-quota-allows>
  azd provision
  ```

  Use the version the Foundry model catalog offers in your region. Model Router needs its own quota.
- Haris picks its instructions by model: `haris_agent-gpt4.xml` for GPT-4o and older GPT-4 models, `haris_agent.xml` for
  all others.
- For a model Haris doesn't know, it sends no sampling or reasoning options. Set `MAX_CONTEXT_TOKENS` if the model needs
  a limit.
- Skill drafts, reviews and follow-up suggestions use the agent model.

#### Model Router routing mode and models

Model Router picks a model for each request. You can change two things:
[how it chooses](https://learn.microsoft.com/azure/foundry/openai/how-to/model-router-configure#choose-a-routing-mode),
and which models it can use. The Haris deployment settings don't include these yet, so change them on the deployment
itself.

| Routing mode | How it chooses |
|---|---|
| `balanced` (default) | The cheapest model within a small quality range of the best one |
| `cost` | The cheapest model within a wider quality range. Suits high volume and simple questions |
| `quality` | The best model for each prompt, regardless of cost |

To change an existing deployment, send the full deployment body again with a `routing` object. Leave out `models` to
route across every model available in your region. Changes take up to five minutes to apply.

**In the Foundry portal**, you can set these only when you create a deployment: in the model catalog, select
`model-router` > **Deploy** > **Custom settings**, then choose a **Routing mode** and, optionally,
**Route to a subset of models**. The portal can't change them on an existing deployment, including the one `azd`
creates, so use the command below for that.

```powershell
$sub = az account show --query id -o tsv
$url = "https://management.azure.com/subscriptions/$sub/resourceGroups/<resource-group>/providers/" +
  "Microsoft.CognitiveServices/accounts/<foundry-resource>/deployments/model-router?api-version=2025-10-01-preview"
@{
  sku        = @{ name = 'GlobalStandard'; capacity = <current-capacity> }
  properties = @{
    model   = @{ format = 'OpenAI'; name = 'model-router'; version = '2025-11-18' }
    routing = @{
      mode   = 'cost'
      # Optional. Use exact values from the supported models list.
      models = @(
        @{ format = 'OpenAI'; name = '<model>'; version = '<version>' }
        @{ format = 'OpenAI'; name = '<model>'; version = '<version>' }
      )
    }
  }
} | ConvertTo-Json -Depth 6 | Set-Content routing.json
az rest --method put --url $url --body "@routing.json"
az rest --method get --url $url --query "properties.routing"
```

- Keep the current SKU and capacity in the body. Check them first with the same `az rest --method get` command.
- If you set a model list, pick at least two so Model Router can switch when one fails. Use the exact names and versions
  from the [supported models](https://learn.microsoft.com/azure/foundry/openai/concepts/model-router-models#supported-models).
  New models aren't added to a list automatically, and Claude models need their own deployment in the same resource.
- The usable context window is the smallest one among the listed models. Haris assumes 128K for Model Router. If a
  listed model has less, set `MAX_CONTEXT_TOKENS` on the API container app.
- Haris sends no reasoning settings to Model Router, so `REASONING_EFFORT` and `REASONING_VERBOSITY` don't apply.
- **Check the routing again after `azd provision`.** The deployment template has no routing settings, so provisioning
  may reset them to `balanced` and every model. Send the same request again if it does.
- A deployment you created yourself under another name works for testing. Haris can only use it if you change
  `AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME` on the API container app, and `azd` resets that change.

### ARM MCP access

The ARM cost tools run as the **Foundry project's managed identity**, not as the signed-in user. That identity needs
**Cost Management Reader** on every subscription Haris should query. Without it, the tools return `RBACAccessDenied`.

- **This subscription:** the deployment grants the role while `GRANT_PROJECT_COST_READER` is `true`.
- **Other subscriptions:** an Owner or User Access Administrator grants it once. The connector setup in Haris shows the
  ID to use:

  ```powershell
  az role assignment create --assignee-object-id <project-principal-id> `
    --assignee-principal-type ServicePrincipal `
    --role "Cost Management Reader" --scope /subscriptions/<subscription-id>
  ```

Reservation tools may also need **Reservations Reader**. Haris never assigns roles itself, so nobody can widen its access
from the web app. See [Azure MCP identity](../integrations/azure-mcp-identity.md).

#### ARM connector consent check

If the setup says **Unable to verify the project identity**, check the consent first:

1. In the Microsoft Entra admin center, open **App registrations** → **Haris — haris `<environment>` API** → **API
   permissions**.
2. **Azure Service Management** → **user_impersonation** must show **Granted for `<tenant>`**. If not, a tenant
   administrator must grant it. It gives no access to Azure resources by itself.
3. To let the deployment grant it, set `ENTRA_MANAGE_ADMIN_CONSENT` to `true` and run `azd up` as an administrator.
4. The person setting up the connector needs **Haris.User** and read access to the Foundry project. Sign out and in
   again, then select **Retry checks**.

### Cost data (FinOps hub)

| Variable | Default | What it does |
|---|---|---|
| `ADX_CLUSTER_URL` | *(empty)* | Address of your FinOps hub's Azure Data Explorer cluster |
| `ADX_DATABASE` | *(empty)* | Its database, usually `Hub`. Set both or neither |

### Reusable skills

| Variable | Default | What it does |
|---|---|---|
| `SKILL_ADMINS` | *(empty)* | Who may approve, reject and retire [skills](reusable-skills.md). Use Entra object IDs, because a username can later be given to someone else. For password sign-in, use the `AUTH_USERNAME` value. Empty: nobody |

### Preflight hub

Guide: [Preflight](preflight-getting-started.md). Reference: [Preflight hub](preflight-hub.md).

| Variable | Default | What it does |
|---|---|---|
| `PREFLIGHT_MODE` | `off` | `off`, `preview` or `public`. Off also closes the endpoints GitHub sends to |
| `PREFLIGHT_ALLOWED_REPOS` | *(empty)* | Repositories that may send results, such as `contoso/*`. Required when the mode is on |
| `PREFLIGHT_DELEGATED_REPORTERS` | *(empty)* | Central repositories that may send scans for other repositories |
| `PREFLIGHT_ADMINS` | *(empty)* | User IDs or usernames that may start a verification by hand |
| `PREFLIGHT_VIEWERS` | *(empty)* | Who sees which repository: `owner/web-*=<id>,<id>;owner/*=<id>`. Empty: everyone with Preflight sees everything |
| `PREFLIGHT_CONTEXT_PROVIDER` | `none` | `azure`: use measured usage and the current budget |
| `PREFLIGHT_SUBSCRIPTIONS` | *(empty)* | Subscriptions Haris may read for this |
| `PREFLIGHT_REPO_SCOPES` | *(empty)* | Limits a repository further: `owner/app=/subscriptions/<id>/resourceGroups/<rg>;owner/*=<sub-id>`. A repository that matches nothing gets no access |
| `PREFLIGHT_VERIFY_ENABLED` | `false` | Compares the estimate with the bill, 3 to 4 weeks after a merge |
| `PREFLIGHT_LEDGER_OWNER_ID` | *(empty)* | Whose Savings Ledger gets the verified savings |

### Weekly Insights

Experimental; see [Weekly FinOps digest](weekly-digest-job.md). Saved reports stay readable when you turn off only the
generation.

| Variable | Default | What it does |
|---|---|---|
| `WEEKLY_INSIGHTS_MODE` | `off` | `off`, `preview` or `public` |
| `WEEKLY_INSIGHTS_GENERATION_ENABLED` | `false` | Creates the weekly job |
| `WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED` | `false` | Sends notifications |
| `DEPLOY_INDEPENDENT_FINOPS_JOBS` | `false` | Adds the cost, anomaly and VM jobs. Needs generation on |
| `HARIS_DIGEST_ACTION_OWNER_ID` | *(empty)* | Whose savings the report shows. Empty: shown as unavailable |

### Action Center

Experimental; read [Action execution](action-execution-obo.md) first.

| Variable | Default | What it does |
|---|---|---|
| `HARIS_ACTIONS_EXECUTE` | `false` | `true` lets **approved** proposals change Azure |
| `HARIS_EXECUTION_IDENTITY` | `obo` | `obo`: as the signed-in user (recommended). `managed_identity`: as Haris |

### MCP tool approval

Catalog-reviewed MCP reads (the built-in Microsoft Learn searches and the Azure Resource Manager cost
reads) run without approval by default.

| Variable | Default | What it does |
|---|---|---|
| `HARIS_REVIEWED_READS` | `allow` | `allow`: reviewed reads run without approval. `ask`: they ask first |

To require approval for them:

```powershell
azd env set HARIS_REVIEWED_READS ask
azd provision
```

Any value other than `allow` or `ask` counts as `ask`. Explicit server modes win: `always` always asks,
and `never` never asks. This includes the built-in Microsoft Learn server when
`HARIS_MCP_EXECUTION=local`. Foundry Toolbox rules are unchanged. Start a new request after provisioning.

### Foundry Toolbox (optional)

A [Foundry Toolbox](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox) puts several MCP servers behind
one address. Haris then searches for the right tool per question instead of loading every tool.

```powershell
azd ext install microsoft.foundry          # once per machine
azd env set DEPLOY_FOUNDRY_TOOLBOX true
azd provision
azd ai toolbox show haris-tools            # check the result
```

| Variable | Default | What it does |
|---|---|---|
| `DEPLOY_FOUNDRY_TOOLBOX` | `false` | Creates the Toolbox and gives the backend **Foundry User** on the Foundry account |
| `FOUNDRY_TOOLBOX_NAME` | `haris-tools` | Its name |
| `MCP_TOOLBOX_SERVERS` | `microsoft_learn` | Servers behind it: `microsoft_learn`, `azure`, `aro_mcp`, `skaelvox_vm`, `antvis_chart` |
| `MCP_TOOLBOX_APPROVAL_MODE` | `always` | `always`: every call except the search needs approval. `toolbox`: follow each tool's own setting. `never`: no approval |
| `MCP_TOOLBOX_URL` | *(empty)* | Use an existing Toolbox in the same Foundry project. Its servers must match `MCP_TOOLBOX_SERVERS` |

- **Foundry must be able to reach each server.** Microsoft Learn works as it is. The other Haris servers are internal:
  use [private Toolbox networking](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/toolbox-network-isolation)
  and set `FOUNDRY_TOOLBOX_<KEY>_URL`, such as `FOUNDRY_TOOLBOX_AZURE_URL`. **Don't make them public:** the ARO, VM
  Evolver and chart servers have no sign-in of their own.
- **For Azure MCP**, also give the Foundry project's managed identity the Azure MCP app role in Entra.
- **Turning off one server** in the MCP Servers panel turns off the whole Toolbox for that user. Calls that already
  started still finish, so don't use this switch as the only protection for servers that can write.
- **To go back**, set `DEPLOY_FOUNDRY_TOOLBOX` to `false` and run `azd provision`. Delete the Toolbox yourself with
  `azd ai toolbox delete haris-tools`.

Haris adds a short [instruction block](../../src/backend/services/harness/toolbox_policy.py) that tells the model to
search first.

### Settings the template doesn't pass

`azd env set` has no effect on backend settings that aren't in the tables above, such as `ACTION_CENTER_MODE`,
`SAVINGS_LEDGER_MODE`, `HARIS_MCP_EXECUTION`, `SKILL_FACTORY_AUTO_TRIGGER` or `DOWNLOAD_TOKEN_SECRET`. On your own
computer, put them in `src/backend/.env`. In Azure, add them to `apiEnvironment` in
[main.bicep](../../infra/main.bicep) and run `azd provision`:

```bicep
{
  name: 'SKILL_FACTORY_AUTO_TRIGGER'
  value: '0'
}
```

Never write a password or key in this file. Use a Container Apps secret, as `AUTH_PASSWORD` does.

### Set automatically

Don't change `HARIS_UI_APP_NAME`, `HARIS_UI_IMAGE`, `HARIS_UI_REGISTRY_SERVER`, `HARIS_UI_REGISTRY_IDENTITY` or
`SERVICE_API_RESOURCE_EXISTS`. They keep the running app version when you change the infrastructure.

If a deployment stops because `frontendUrl` is missing, find the UI app (tag `azd-service-name=ui`) and restore its
address:

```powershell
az containerapp show -g <resource-group> -n <ui-app-name> --query properties.configuration.ingress.fqdn -o tsv
azd env set frontendUrl https://<verified-address>
```

## Bootstrap and repeat provisioning

**Access to Haris.** The deployment gives **Haris.User** to the person who deploys. In CI, set `HARIS_USER_OBJECT_ID` to
the right user's object ID. [Assign everyone else](https://learn.microsoft.com/entra/identity/enterprise-apps/assign-user-or-group-access-portal)
yourself, in **Enterprise applications** → **Haris — haris `<environment>` API** → **Users and groups**. Groups need Entra
ID P1 or P2, and nested groups don't count.

**Rights to deploy:**

| For | You need |
|---|---|
| Azure resources and roles | Owner, or Contributor and Role Based Access Control Administrator |
| Entra sign-in or Azure MCP | `Application.ReadWrite.All` |
| Tenant-wide consent | `DelegatedPermissionGrant.ReadWrite.All` and a suitable administrator role |
| The Azure MCP role | `AppRoleAssignment.ReadWrite.All` |

The check before a deployment doesn't test these rights.

**Later deployments.** Once an administrator has granted the consent and the role, you can leave them alone:

```powershell
azd env set AZURE_MCP_MANAGE_APP_ROLE_GRANT false
azd env set ENTRA_MANAGE_ADMIN_CONSENT false
```

You still need `Application.ReadWrite.All`, because each deployment updates the Entra apps. After you delete or recreate
an app or identity, an administrator must grant both again.

To update only the code, use `azd deploy`. It changes no Entra settings and no infrastructure.

## Tracing

The deployment connects Application Insights to Foundry, so chats appear on the Foundry project's **Tracing** page. To see
them, people need read access such as **Log Analytics Reader**. Questions and answers aren't recorded unless
`ENABLE_SENSITIVE_DATA` is `true`.

## Common messages

- **"Haris is temporarily rate limited by its AI service":** the model's token limit was reached. Wait, then try again.
  If it happens often, raise the capacity.
- **A tool is marked as failed:** this is separate from the model. Sign-in errors: reconnect the server under
  **MCP Servers**. Permission errors: check the roles. Otherwise, look up the time in the logs.

## Add a new setting

1. Add a Bicep `param` with a default and a `@description`, and pass it to the API in `infra/main.bicep`.
2. Map it in `infra/main.parameters.json` as `"${NAME=<same default>}"`.
3. Add it to `GROUPS` in `scripts/haris_settings.py`, and to a table on this page.

`scripts/tests/test_haris_settings.py` fails if these don't match. The files in `infra/environments/` are only for
Preflight's cost check.
