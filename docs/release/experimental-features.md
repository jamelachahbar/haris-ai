# Experimental Features

**Action Center**, **Weekly Insights** and **Savings Ledger** are experimental and off by default.

> [!WARNING]
> Don't use them in production, or with production resources or data. Their APIs and stored data can still change.

## What they cost and can access

- **Weekly Insights** calls your AI model and runs Container Apps jobs. Both cost money. Reports can contain any cost
  data the backend's identity can read, and notifications send that content to the channels you configure.
- **Action Center** can change Azure resources after someone approves. Turning it off doesn't undo a change.

## Settings

Everything here is off or empty by default.

| Setting | Values |
| --- | --- |
| `ACTION_CENTER_MODE` * | `off`, `preview` or `public`: proposals and reviews |
| `SAVINGS_LEDGER_MODE` * | `off`, `preview` or `public`: savings and measurements |
| `WEEKLY_INSIGHTS_MODE` | `off`, `preview` or `public`: reports and background jobs |
| `WEEKLY_INSIGHTS_GENERATION_ENABLED` | `true` allows new reports and jobs |
| `WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED` | `true` sends notifications |
| `HARIS_ACTIONS_EXECUTE` | `true` allows live Azure changes. Approve this separately; see [action execution](../operations/action-execution-obo.md) |
| `FEATURE_PREVIEW_PRINCIPALS` | Who may use `preview`: Entra object IDs separated by commas. For password users, use JSON: `[{"user_id":"...","tenant_id":null}]` |
| `FEATURE_PREVIEW_TENANTS` * | JSON list of tenant IDs in which everyone may use `preview` |

\* `azd env set` doesn't change these. See
[settings the template doesn't pass](../operations/deployment-settings.md#settings-the-template-doesnt-pass).

- `public` means every signed-in user, not everyone on the internet.
- `preview` needs an exact match, including upper and lower case. Invalid values turn the feature off.
- The backend enforces these settings. Hiding a menu item isn't access control.
- In `preview`, the optional shared-token MCP server doesn't offer these tools, because it can't tell users apart.
- Turning off Weekly Insights also stops cost collection, anomaly scans, VM rightsizing and the monthly close pack.

## Try one safely

1. Use a non-production environment, with test data or data you're allowed to use.
2. Turn on **one** feature in `preview`, for named users.
3. Leave report generation, notifications and live changes off until each is approved.
4. Run `azd provision`, and check that other users can't open the feature.
5. Test turning it off again.

## Turn it off

1. Set the feature's mode to `off`. For Weekly Insights, also set generation and notifications to `false`.
2. Run `azd provision`. It also removes the scheduled jobs.
3. Check that the API refuses requests. Open browsers update within about a minute.

Stored reports and records stay. Check Azure changes that were already running yourself.

## Before production use

None of these features is approved for production. That needs an explicit decision by the maintainers, and at least:

- a named owner, and product, security and operations approval
- documented audience, limits and data retention
- passing tests for sign-in, separation between tenants, retries, approvals and turning the feature off
- monitoring, support, incident response and a tested rollback
- a review of cost and capacity
