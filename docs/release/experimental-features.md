# Experimental Features

## Purpose and current posture

Action Center, Weekly Insights, and Savings Ledger are experimental,
development-only features. They are still in active development, their APIs and
data contracts may change, and they must not be enabled or used in production or
with production workloads/data. Their modes default off. The backend is
authoritative; hiding a menu item is not access control. Existing action
evidence, saved insights, and job history are retained when a feature is
disabled. Disabling a feature does not undo an Azure action that was already
executed.

The rollout gates below are preparation for a future release decision, not
production approval. Production use requires an explicit product/engineering
declaration that the feature has exited experimental development, in addition
to the listed release approvals and acceptance evidence.

**Cost and data access.** When enabled, Weekly Insights generation calls your
Foundry model deployment and runs Container Apps Jobs; both are billable.
Notifications send report content to the configured channels. Generation reads
cost and inventory data through the backend's configured identity, so reports
can include any subscription data that identity can read. Action Center
execution changes Azure resources after human approval.

## Configuration

Set these environment variables on the backend:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ACTION_CENTER_MODE` | `off` | `off`, `preview`, or `public` for proposal creation, review, and lifecycle APIs/tools. |
| `WEEKLY_INSIGHTS_MODE` | `off` | `off`, `preview`, or `public` for insights, proactive jobs, reports, and report refresh. |
| `SAVINGS_LEDGER_MODE` | `off` | `off`, `preview`, or `public` for ledger summaries and measurements. |
| `FEATURE_PREVIEW_TENANTS` | `[]` | JSON array of exact tenant IDs allowed in preview. Any authenticated user in a listed tenant is included. |
| `FEATURE_PREVIEW_PRINCIPALS` | `[]` | JSON array of exact identity pairs, for example `[{"user_id":"...","tenant_id":"..."}]`. Use `"tenant_id": null` for a password-authenticated identity. |
| `WEEKLY_INSIGHTS_GENERATION_ENABLED` | `false` | Separate kill switch required for new jobs, refreshes, retries, and worker generation. |
| `WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED` | `false` | Separate switch for sending weekly insight notifications. |

`public` means available to every authenticated application user, not anonymous
access. `preview` requires an authenticated principal and an exact tenant or
principal match. Invalid modes and malformed allowlists fail closed. User and
tenant IDs are case-sensitive exact matches. For password-authenticated users,
preview matching uses `tenant_id: null`; the resolved default tenant is only a
storage partition and does not grant preview access. The UI obtains capabilities from
`GET /api/auth/capabilities`; it cannot grant itself access.

The optional shared-token MCP server has no per-user identity context. Preview
mode therefore does not enable its Insights or proposal tools. Enable those MCP
tools only in `public` mode or add identity propagation before using MCP for a
preview cohort.

The proactive API router currently owns the broader `/api/insights/*` and
`/api/jobs/*` surfaces. Consequently, disabling Weekly Insights also hides the
proactive inbox and gates daily cost collection, anomaly scans, VM rightsizing,
monthly close packs, and their worker dispatch/execution paths. The Bicep
deployment also omits the scheduled Weekly Insights Job unless the mode is
`preview`/`public` and generation is enabled; independent producer Jobs also
require `deployWithIndependentFinopsJobs=true`. An `azd provision` postprovision
hook removes those exact Container Apps Job resources when their gates turn off.
Stored reports and run history remain intact. `HARIS_ACTIONS_EXECUTE` remains an
independent execution safety control; do not turn it on as part of feature
rollout without a separate approval.

When only Savings Ledger is enabled, its summary omits Action Center proposal
estimates and its shared timeline contains measurement records only. When only
Action Center is enabled, the shared timeline remains available for proposal
history. This keeps stored measurement evidence visible without exposing the
disabled feature's proposal surface.

Apply backend setting changes through the deployment configuration and restart
or roll the backend revision so every API and worker process receives the same
policy. HTTP authorization changes when the new revision is serving. The
browser refreshes capabilities at identity changes, focus/visibility changes,
and once per minute; backend checks remain immediate and authoritative. Run
`azd provision` after changing the Bicep Weekly Insights job gates; its
postprovision hook removes the specifically named jobs omitted by incremental
deployment. Keep the frontend and backend revisions compatible during rollout.

## Rollout and readiness gates

1. **Containment:** all three product modes and both weekly operational switches
   remain off. Verify capabilities are all false, direct routes are blocked,
   feature APIs return unavailable, and no new job, notification, proposal, or
   execution occurs. Confirm old reports and evidence remain stored.
2. **Reliability:** close high-severity issues; test cross-tenant authorization,
   stale-session handling, report freshness and evidence provenance, job
   retries and idempotency, notification suppression, execution approval and
   rollback, and monitoring/alert ownership. Use synthetic or explicitly
   authorized non-production data for end-to-end testing.
3. **Internal preview:** obtain named product/security approval and an owner for
   support. Configure an exact tenant or identity allowlist. Enable one feature
   at a time; keep generation and notifications off until separately approved.
   Exercise enable/disable, worker restart, and stale browser-session behavior.
4. **Future public release (not currently approved):** only after the features
   have exited experimental development, publish release notes and
   support/incident procedures; obtain product, security, and operations
   sign-off; run authenticated end-to-end tests on the release candidate; then
   set only approved modes to `public`. Enable generation and notifications
   separately after their own acceptance and capacity checks.

## Rollback

Set the affected product mode to `off`; for Weekly Insights also set generation
and notification switches to `false` unless the incident specifically requires
continued report delivery. Roll the backend revision to apply policy to all
workers. Confirm the capability endpoint reports false, direct API access is
blocked, pending notification work is suppressed, and no new generation starts.
The UI removes those surfaces after its next capability refresh. Preserve stored
records for investigation and customer support. Review already-running Azure
actions separately; a feature flag cannot reverse them.

## Evidence required before public release

- Named decision owner and explicit product/security/operations approvals.
- Documented supported workflows, audience, limitations, and data retention.
- Passing authenticated browser and API tests for all independent feature
  combinations, unauthorized identities, and flag rollback.
- Verified job ownership, tenant isolation, report provenance/freshness,
  notification retries, and execution safety controls.
- Dashboards, alerts, support ownership, incident response, and rollback drill.
- Capacity/cost review and approval for generation and notification volume.
- Confirmed deployment settings and healthy backend, worker, and frontend
  revisions.