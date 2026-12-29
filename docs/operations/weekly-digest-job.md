# Weekly FinOps Digest

> [!WARNING]
> Weekly Insights and its jobs are experimental. Don't use them in production or with production data. See
> [experimental features](../release/experimental-features.md).

Every Monday at 07:00 UTC, Haris can write a report with:

- the cost review and the change in spend since last week
- realized savings
- the top VM rightsizing recommendations
- cost anomalies, and the Azure changes that may explain them

If a section has no data, the report says so. It never shows missing data as zero.

## Turn it on

The jobs are off by default. In a non-production environment:

| Setting | Value |
| --- | --- |
| `WEEKLY_INSIGHTS_MODE` | `preview` or `public` |
| `WEEKLY_INSIGHTS_GENERATION_ENABLED` | `true` |
| `FEATURE_PREVIEW_PRINCIPALS` | With `preview`: who may see the reports |
| `HARIS_DIGEST_ACTION_OWNER_ID` | Optional: the user whose savings appear in the report. Without it, the savings section says it's unavailable |
| `DEPLOY_INDEPENDENT_FINOPS_JOBS` | Optional: `true` adds the [extra jobs](#extra-jobs) |

Set them with `azd env set`, then run `azd up`. The report covers the tenant in `DEFAULT_TENANT_ID`, or else
`ENTRA_TENANT_ID`.

When you turn the settings off, `azd provision` deletes the jobs. Reports and run history stay, and work that already
started isn't cancelled.

## Start it by hand

```powershell
if ((azd env get-value weeklyInsightsJobsDeployed) -ne 'true') { throw 'Weekly Insights jobs are not deployed.' }
$job = azd env get-value weeklyDigestJobName
$rg = azd env get-value resourceGroupName
az containerapp job start --name $job --resource-group $rg
az containerapp job execution list --name $job --resource-group $rg -o table
```

There is one report per week. If this week's report is finished, starting the job again does nothing. A failed run can
be started again.

## Update a report

**Generate updated report** on the latest report creates a new version with fresh data. Only you see it, and it sends no
notification. A week can have five versions, including the original. Older weeks can't be updated.

The API is `POST /api/insights/{insight_id}/refresh`. It returns 202 with a status address, 404 if you can't see the
report, 409 for an old week or too many versions, and 503 if storage is unavailable.

## Extra jobs

| Job | Runs (UTC) | What it does |
| --- | --- | --- |
| Cost collection | Daily 05:00 | Stores daily costs |
| Anomaly analysis | Daily 06:00 | Looks for anomalies in the stored costs |
| VM rightsizing | Sunday 06:00 | Stores Azure Advisor's VM recommendations |
| Weekly digest | Monday 07:00 | Writes the report from the stored results |

The times don't guarantee that an earlier job succeeded. Each job checks how old its input is and marks old or missing
data in the report.

## What the jobs can't do

- They only read Azure. They create no actions, change no resources and get no extra Azure roles.
  `HARIS_ACTIONS_EXECUTE` is always `false` for them.
- The AI writes the text, but numbers and resource names come from stored data and are checked by the server. The
  advice itself isn't checked, so review it before you act.
- They use the backend's identity, so a report can contain any cost data that identity can read.

## If something fails

- **429 from Cost Management:** Azure is limiting requests; it isn't a permission problem. Haris waits and retries.
  Don't keep starting the job.
- **The run failed:** every section was unavailable, or storage or settings are wrong. A failed notification doesn't
  fail the run.
- **The job runs old code:** `azd deploy` updates the jobs' image after the API. If you deploy another way, update the
  job images yourself.
- **Several copies of the app:** use Cosmos DB, so they share the reports.
