# Preflight: start here

> **Preview:** Preflight cost reviews and scans are in preview. Estimates can
> be incomplete; review the evidence and unknowns before making decisions.
>
> **Not public yet:** the `jamelachahbar/haris-preflight` GitHub Action is still private, so pull request
> reviews and weekly scans can't run in your repositories. The [command-line version](preflight.md#run-it-locally)
> is included in this repository.

This page explains Preflight from scratch and walks you through setting it up, one step at a time.
The details live in the reference pages ([Preflight](preflight.md), [Preflight hub](preflight-hub.md)).

## Open the in-app walkthrough

In Haris, open **Workspace > Preflight > Preflight walkthrough** beside Refresh.
The guide is built into the UI, so reading it does not require access to a private
demo repository. Its link uses `/preflight?guide=preflight` and can be bookmarked
or shared with users who have access to Preflight on the same Haris instance.
It remains available on the page even when report loading fails.

The walkthrough covers connecting GitHub, reviewing increases and unknown prices,
`cost-review` / `cost-approved`, scans and proposed fixes, confirming hub ingestion,
and distinguishing estimates from verified savings. It does not grant GitHub
approval, merge, or Azure deployment permissions.

Use **Needs decision** above Recent reviews to show received, unmerged reviews
that need review or are over budget. **All reviews** restores the full received
list. This filter is not a live GitHub inventory: a missing report is not an
approval. The compact opportunity chart shows estimated potential; only the
separate Realized savings value represents billed-cost verification.

## Use the evidence in Haris

- **Report receipts** shows the last scan and review received for each repository.
  A scan older than eight days is a freshness warning, not proof authentication
  failed. **Inspect Actions** opens that repository's workflows. For missing or
  old reports, check the Actions repository variable `HARIS_URL`, backend repository
  allowlist, OIDC permissions and **Report to Haris** step, then rerun the workflow.
  Uploading a GitHub artifact alone does not send its report to Haris.
- **Scan pricing** counts priced versus billable resources in the received scan.
  Missing counts mean coverage unavailable, not fully priced. Review cards count
  only received changed resources; a truncated report is explicitly incomplete.
  Unknown costs are excluded from known subtotals. **Unknown total** is not a
  zero-cost change, while a genuine priced zero delta remains zero.
- Open a repository to follow a finding to its **reported fix PRs** and review
  outcome. A merge is not a deployment signal: Haris does not track deployment
  events here. Only a successful billed-cost verification supports a verified
  outcome; unresolved or pending checks do not prove savings.
- **Ask Haris** beside a finding prepares an owner-scoped chat message containing
  the repository, environment, estimate and trade-off. Review and send it yourself.
  It neither executes a fix nor approves a PR. If session storage is unavailable,
  Haris shows an error instead of opening an empty chat.

## What is it?

Your Azure resources are described in template files in the `infra/` folder (Bicep or Terraform).
This is called *infrastructure as code* (IaC). Changing a template changes what you pay for, but a
template doesn't tell you how much.

**Preflight tells you the cost before you deploy.**

| Name | What it is | Where it runs |
|---|---|---|
| **Preflight** | Prices template changes and finds waste. Comments on pull requests ("+$27/mo in prod"), and once a week opens pull requests that fix waste ("save $650/mo") | In GitHub Actions |
| **Preflight hub** | The part of Haris that collects Preflight's results from your repositories, shows them on the **Preflight** page, adds real usage from Azure, and checks afterwards that predicted savings really showed up on your bill | In Haris |

"IaC cost check" is the old name of Preflight; nothing of the old check is left. Preflight works without Haris. Connecting it to
Haris (the hub) is optional.

## What already happens, with no setup

In `haris-ai`, Preflight already runs as two workflows (GitHub → **Actions**):

| Workflow | File | When |
|---|---|---|
| **Preflight: PR cost review** | `.github/workflows/preflight-pr.yml` | Every pull request that changes `infra/` |
| **Preflight: weekly cost scan** | `.github/workflows/preflight-scan.yml` | Mondays, after `infra/` changes on `main`, or by hand (**Run workflow**) |

What they do:

- **On every pull request that changes `infra/`**: it posts one comment with the cost change per
  environment, a check named **Haris Preflight**, and one-click suggestions on the changed lines.
- **Every Monday** (and after changes to `infra/` on `main`): a **cost scan** of what `main`
  deploys. It keeps one issue labelled `cost-scan` up to date and proposes one pull request per
  kind of fix (branch `preflight/fix-<rule>`).

You review those pull requests like any other: merge the ones you agree with, close the others.
A closed fix is not proposed again.

## Step 1: let the scan open pull requests (1 minute)

GitHub blocks workflows from opening pull requests until you allow it.

1. In `haris-ai` on GitHub, open **Settings → Actions → General**.
2. Under **Workflow permissions**, tick **Allow GitHub Actions to create and approve pull requests**.
3. Click **Save**.

Without this, the scan still pushes its fix branches and lists them in the `cost-scan` issue
with a link to open each pull request yourself.

## Step 2 (optional): connect Preflight to Haris

Do this when you want Preflight's results inside Haris, and better estimates from real usage.

### How the connection works

Haris doesn't log in to GitHub. GitHub sends the results to Haris:

```
GitHub Actions run ──HTTPS──▶ https://<your Haris backend>/api/preflight/ingest ──▶ Preflight page in Haris
```

- The address is your Haris **backend** URL, the same one the Haris website uses.
- To prove who is sending, each run attaches a short-lived ID that GitHub signs, valid only for
  that run. Haris checks the signature and that the repository is on its allowed list. There is no
  password or token to create, store or rotate.
- If Haris can't be reached, Preflight carries on in GitHub as before. Haris is never required.

### 2a. Turn the hub on in Haris

Set these with azd and deploy (all settings: [deployment-settings.md](deployment-settings.md)):

```bash
azd env set PREFLIGHT_MODE preview                 # or public for everyone
azd env set PREFLIGHT_ALLOWED_REPOS "<your GitHub owner>/*"   # only these repos may send results
azd env set FEATURE_PREVIEW_PRINCIPALS "<your Entra object id>"   # who sees preview features
azd up
```

Don't add them in the Azure portal: the next `azd up` would remove them.

### 2b. Tell GitHub where Haris is

1. Find the backend URL with `azd env get-value applicationUrl`. Or, in the Azure portal, open the
   Haris backend Container App and copy the **Application Url** from its Overview.
2. In `haris-ai` on GitHub, open **Settings → Secrets and variables → Actions → Variables → New
   repository variable**.
3. Set the name to `HARIS_URL` and paste the URL as the value. Save.

That's all. The next pull request or scan appears on the **Preflight** page in Haris (Workspace menu).

### 2c. (Optional) Real usage and verified savings

These let Haris read your Azure estate. Haris only reads, and only in the subscriptions you list.

```bash
azd env set PREFLIGHT_CONTEXT_PROVIDER azure     # reviews use measured usage and today's budget
azd env set PREFLIGHT_SUBSCRIPTIONS "<sub-id-1>,<sub-id-2>"   # where Haris may look
azd env set PREFLIGHT_VERIFY_ENABLED true        # compare estimates with the bill after merge
azd up
```

Verified savings from fix pull requests go to the **Savings Ledger**.

Give Haris' managed identity these roles on those subscriptions: **Reader**, **Monitoring Reader**,
**Log Analytics Reader** and **Cost Management Reader**.

## If Haris is on a private network

GitHub's hosted runners are on the internet, so they can't reach a Haris that is only reachable
inside your network. Choose one of these:

| Option | What you do | Good for |
|---|---|---|
| **1. Run the workflows inside your network** (recommended) | Either [self-hosted runners](https://docs.github.com/actions/hosting-your-own-runners) on a VM or container in your Azure virtual network, or GitHub's own runners placed in your network with [Azure private networking](https://docs.github.com/en/organizations/managing-organization-settings/about-azure-private-networking-for-github-hosted-runners-in-your-organization). The second needs a GitHub **organization** on the Team or Enterprise plan and *larger* (paid) runners; repositories under a personal account can't use it. Point the Preflight jobs at those runners with `runs-on:` and set `HARIS_URL` to the private address | Teams that already keep CI inside the network |
| **2. Publish only the Preflight endpoints** | Put Azure Front Door, Application Gateway or API Management in front of Haris, and forward only `/api/preflight/ingest` and `/api/preflight/context`. Everything else stays private. Set `HARIS_URL` to that public address. GitHub's own architecture guidance lists this pattern ("an API gateway with OpenID Connect") | A private Haris with standard GitHub runners. The GitHub-signed ID still protects the endpoints; a gateway can also check it before forwarding |
| **3. Haris fetches from GitHub** | Haris pulls results from GitHub with a GitHub App, using outbound traffic only. *Not built yet* | Networks that allow no inbound traffic at all |

If you choose none of these, Preflight keeps working fully inside GitHub; only the Haris page stays
empty.

## For more than one repository

Platform and FinOps teams can scan many repositories from one central repository and open the same
fix everywhere it applies ("campaigns"). That needs a GitHub App. See *Org-wide scans and
campaigns* in the [haris-preflight README](https://github.com/jamelachahbar/haris-preflight#org-wide-scans-and-campaigns).

## Quick answers

- **Do I have to merge Preflight's pull requests?** No. They are suggestions with the saving and the
  trade-off written in them.
- **Does Preflight change production?** Fixes meant for dev and test only change those
  environments' own settings, never values production uses.
- **What if a price can't be found?** It shows as "not priced" with the reason. It is never counted
  as zero.
- **Where do I set usage assumptions?** In `infra/cost-policy.yml` under `usage:`. See the
  [reference](preflight.md#configure-infracost-policyyml).
