# Known Limitations

Haris is an evolving open-source project. Repository availability does not imply
production certification, a managed service, or a support SLA. Evaluate the
release, configuration, permissions, and data handling before deployment.

## Experimental Features

Action Center, Weekly Insights, and Savings Ledger are development-only and
disabled by default. Do not enable them for production workloads or production
data. Their APIs and stored-data contracts may change. See
[experimental feature configuration](experimental-features.md).

Savings estimates and observed cost differences are not guaranteed financial
outcomes. See [savings measurement](../operations/savings-measurement.md) before
interpreting ledger results.

The `jamelachahbar/haris-preflight` GitHub Action is not public yet. Preflight pull request
reviews and weekly scans can't run in other repositories until it is; the
[command-line version](../operations/preflight.md#run-it-locally) is included.

## Security Review Status

Dependency advisories change over time. CI runs `npm audit --audit-level=moderate` for the frontend
and fails on moderate or higher findings, including dev dependencies; run the same audit, a backend
lockfile audit, and an image scan against your checkout before deploying. A
passing audit reflects advisory data on that date only.

The frontend pins `follow-redirects` to the upstream maintainer's immutable
`v1.16.2` source commit because that patched npm artifact was unavailable.
A cross-origin sensitive-header regression test and an explicit source-version
advisory check verify this mitigation. Backend image builds install the frozen
lock rather than resolving a different runtime dependency set. The backend uses
a public glibc-compatible Wolfi runtime with Python 3.12 and maintained media/ODBC
packages. Linux uses the official CPU-only PyTorch build; audio conversion and
chart rendering are retained and checked in the built image.

Audit results do not certify Git history,
every application path, future advisories, host infrastructure, or a deployment's
permissions and configuration. Rebuild and repeat dependency/image audits and
relevant regression tests when dependencies or base packages change.

Report security concerns using the [security policy](../../SECURITY.md). Do not
include credentials, tokens, customer data, or sensitive configuration in public
issues or logs.

## Data and Identity Boundaries

- Entra-only sign-in is a preview, with no break-glass password login; Haris is
  not production-certified. The postprovision hook assigns `Haris.User` to the
  deployer, not every user. Assign at least two intended users for a pilot.
  Group assignment is supported with Entra ID P1/P2; nested-group members do
  not inherit the assignment. Initial tenant-wide delegated ARM consent requires
  an appropriately privileged Entra administrator.
- Local demo mode uses synthetic data and authentication bypass. Keep it bound
  to loopback; it is not a secure shared deployment.
- Tool availability and data visibility depend on configured integrations and
  Azure permissions. Missing data must not be interpreted as zero spend.
- The Azure MCP integration currently uses its configured service identity, not
  each user's delegated Azure permissions. Its read-only configuration does not
  establish per-user Azure RBAC isolation. Review the
  [identity reference](../integrations/azure-mcp-identity.md).
- AI-generated explanations require review. Cost-source timestamps, currency,
  scope, and billing basis matter; open-period billing data can change.
- Replica-local files are development storage, not a shared durable store for
  multi-replica deployments. Review persistence and retention for your setup.
- The template leaves Cosmos DB, Key Vault, Speech and the container registry
  reachable from the internet. Access needs an Entra identity with the right role,
  and Cosmos account keys are disabled, but there is no network isolation. The
  Cosmos account also carries the tag `SecurityControl: Ignore`, which some
  organizations use to exempt a resource from their security policy. Review both with
  your security team; removing the tag can block the API from Cosmos where such a
  policy exists.
- Skill approval has no default administrator. Until `SKILL_ADMINS` is set, nobody
  can approve, reject or retire skills. Use Entra object IDs, because a username can
  later be given to someone else.

## Runtime safeguards

- Budget creation/update is disabled: there is no supported approval path.
  Use Azure Portal with authorized approval. Budget read tools remain available.
- Exports use private replica-local storage and signed/authenticated API downloads;
  `/static` exposes only charts. See [download exports](../operations/download-exports.md).
- The generic image proxy accepts exact approved HTTPS hosts and raster images only,
  with public-IP pinning, at most three redirects, and an 8 MiB wire/decoded limit.
  Arbitrary Container Apps hosts are not accepted; configured internal charts use
  the dedicated chart proxy.
- MCP runtime caches are process-local, owner/tenant/catalog-auth bound, limited to
  128 scopes and a five-minute lifetime. Auth/catalog changes reject stale wrappers;
  retry in a new request to rediscover tools. The warm connection pool is capped at
  128 connections; excess requests fail until idle connections can be reclaimed.
  These boundaries do not replace the configured service identity's Azure RBAC.

## Development and Compatibility

The backend lockfile uses public PyPI and official PyTorch CPU artifact URLs.
The frontend lockfile resolves from the public npm registry. If your machine
uses a private npm mirror, keep lockfile `resolved` URLs on the public registry
when updating dependencies. Existing local build/test success does not establish
that a new environment can install every locked dependency.

The repository has existing lint warnings and optional browser tests that require
explicit setup. Run relevant checks against your checkout; dependency audit
success is not a substitute for application and integration testing.

Root infrastructure and deployment configuration are authoritative. Configuration
changes and application-image deployment are separate operations. Review an
infrastructure preview before applying changes to an existing environment.

Bicep is the only supported deployment. The Terraform files lack Cosmos DB indexes
and full-text search, the scheduled jobs and several settings; see the
[Terraform status](../../infra/README-terraform.md).

The A2A server scaffold is not mounted by the application. Planned knowledge
search and Fabric SQL capabilities are not supported runtime features.

## Durable state versus transient process state

Production/staging durable records require Cosmos; development retains SQLite,
files and no-op stores. Required data-plane readiness blocks startup, but is not
continuous Cosmos outage monitoring or a backup/restore guarantee. Local schema
upgrades do not move data to Cosmos. Tenant skill changes can take a 60-second
cache interval to reach other replicas, longer if refresh fails. Background
reviews and team metrics are best effort. Historical usage is partial until
verified load history is reconciled. Missing steps, ratings and checks are not
reconstructed. See [upgrade and rollback](../operations/cosmos-db.md#upgrade-and-rollback).

Password and both-mode authentication remain supported. Their existing
`MemorySessionStore` TTL cookie sessions are transient: restart loses sessions,
and replicas do not share them (users may need to log in again/replica affinity).
Process caches, agent approvals/continuity and checkpoints are not new durable
backends; existing restart/replica limitations remain. Cosmos persistence does not
make those transient workflows restart-safe.
