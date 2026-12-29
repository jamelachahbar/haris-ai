# Preflight: Start Here

> [!NOTE]
> **Preview.** Estimates can be incomplete, so check them before you decide.
>
> **Not public yet.** The `jamelachahbar/haris-preflight` GitHub Action is still private, so pull request reviews and
> weekly scans can't run in your repositories. You can already use the [command line](preflight.md#run-it-locally).

## What is it?

Your Azure resources are described in template files, in Bicep or Terraform. Changing a template changes what you pay,
but the template doesn't say how much. **Preflight tells you the cost before you deploy.**

| Name | What it does | Where |
|---|---|---|
| **Preflight** | Comments on pull requests ("+$27/mo in prod"). Once a week, it opens pull requests that remove waste ("save $650/mo") | GitHub Actions |
| **Preflight hub** (optional) | Collects the results of all your repositories, adds real usage from Azure, and checks later whether the savings appeared on the bill | Haris |

## What runs in GitHub

| Workflow | When | Result |
|---|---|---|
| **PR cost review** | A pull request changes `infra/` | One comment with the cost change, a **Haris Preflight** check, and suggestions you can accept with one click |
| **Weekly cost scan** | Mondays, after `infra/` changes on `main`, or by hand | One issue labelled `cost-scan`, and one pull request per kind of fix |

You decide what to merge. If you close a fix, Preflight doesn't propose it again.

In this repository, both workflows are off until the repository variable `PREFLIGHT_WORKFLOWS` is `on`. They need access
to the Action.

## Step 1: let the scan open pull requests

In your repository on GitHub, open **Settings → Actions → General**. Under **Workflow permissions**, select **Allow GitHub
Actions to create and approve pull requests** and save.

Without this, the scan still creates branches and lists them in the `cost-scan` issue.

## Step 2 (optional): connect Preflight to Haris

GitHub sends the results to Haris. Haris never signs in to GitHub, and there is no password to manage: each run carries a
short-lived ID signed by GitHub, and Haris checks it against your list of repositories. If Haris can't be reached,
Preflight keeps working in GitHub.

**1. Turn on the hub:**

```powershell
azd env set PREFLIGHT_MODE preview
azd env set PREFLIGHT_ALLOWED_REPOS "<your GitHub owner>/*"
azd env set FEATURE_PREVIEW_PRINCIPALS "<your Entra object ID>"   # who sees the Preflight page
azd up
```

**2. Tell GitHub where Haris is.** Get the address with `azd env get-value applicationUrl`. In your repository, open
**Settings → Secrets and variables → Actions → Variables**, and add `HARIS_URL` with that address.

The next review or scan appears in Haris under **Workspace** → **Preflight**.

**3. Optional: use real usage and verify savings.** Haris only reads, and only in the subscriptions you list:

```powershell
azd env set PREFLIGHT_CONTEXT_PROVIDER azure
azd env set PREFLIGHT_SUBSCRIPTIONS "<sub-id-1>,<sub-id-2>"
azd env set PREFLIGHT_VERIFY_ENABLED true
azd up
```

Give Haris's managed identity **Reader**, **Monitoring Reader**, **Log Analytics Reader** and **Cost Management Reader** on
those subscriptions.

## Read the results in Haris

**Preflight walkthrough**, next to **Refresh**, explains the page. The most important points:

- **Needs decision** shows open reviews that need approval or are over budget. If a report is missing, that is not an
  approval.
- **Unknown** costs are never counted as zero.
- **Potential** savings are estimates. Only **Realized savings** were checked against the bill.
- **Merged doesn't mean deployed.** Haris doesn't see your deployments.
- **Ask Haris** writes a question about a finding for you to send. It changes and approves nothing.

**Nothing arrives, or the last scan is more than eight days old?** Check `HARIS_URL`, the allowed repositories, the
`id-token: write` permission and the **Report to Haris** step. Then run the workflow again.

## If Haris is on a private network

GitHub's own runners can't reach a private Haris. Choose one:

| Option | How |
|---|---|
| **Run the workflows inside your network** (recommended) | Use [self-hosted runners](https://docs.github.com/actions/hosting-your-own-runners), or GitHub's runners with [Azure private networking](https://docs.github.com/en/organizations/managing-organization-settings/about-azure-private-networking-for-github-hosted-runners-in-your-organization). The second needs an organization on a Team or Enterprise plan |
| **Publish only two addresses** | Put a gateway in front of Haris that forwards only `/api/preflight/ingest` and `/api/preflight/context`. Set `HARIS_URL` to the gateway's address |
| **Leave the hub off** | Preflight keeps working in GitHub |

## Questions

- **Do I have to merge Preflight's pull requests?** No. Each one explains the saving and the trade-off.
- **Can a fix change production?** Fixes for dev and test change only those environments' own settings.
- **Where do I set usage assumptions?** Under `usage:` in
  [`infra/cost-policy.yml`](preflight.md#configure-infracost-policyyml).
- **Can one repository scan many others?** Yes, with a GitHub App. The `haris-preflight` README describes this; it isn't
  public yet.

More detail: [Preflight reference](preflight.md) and [Preflight hub reference](preflight-hub.md).
