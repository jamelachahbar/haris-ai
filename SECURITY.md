# Security Policy

Haris is a preview and not for production use. No production certification,
supported release matrix, or guaranteed response SLA is currently published.
Review the [known limitations](docs/release/known-limitations.md) before deployment.

## Version Policy

Security fixes go into the newest `0.x` version only. Older versions get no fixes.

## Reporting a Vulnerability

Do not disclose vulnerabilities, exploit details, credentials, or customer data
in public GitHub issues, discussions, or pull requests.

### How to Report

Use [GitHub private vulnerability reporting](https://github.com/jamelachahbar/haris-ai/security/advisories/new)
when available. If it is unavailable, contact the maintainer privately using the
contact information on the [maintainer profile](https://github.com/jamelachahbar).

Include the affected commit or release, component, sanitized reproduction steps,
expected and observed behavior, and potential impact. Include a proposed fix
only if you have one. Never send live tokens or customer datasets; use a minimal
synthetic reproduction.

### What to Expect

Maintainers will triage reports and coordinate remediation and disclosure as
capacity permits. Response and fix timelines are not guaranteed. Please discuss
public disclosure timing and attribution privately with the maintainers.

## Deployment Responsibilities

Operators are responsible for reviewing their deployment's authentication,
authorization, network access, secret handling, dependencies, and retention.

- Keep local demo mode on loopback. Its authentication bypass is for local
   synthetic-data testing, not a shared or production deployment.
- Use authenticated application access and least-privilege Azure permissions.
   Review each integration's identity boundary; service identity access is not
   the same as per-user delegated Azure RBAC.
- Keep secrets in approved secret stores or ignored local configuration. Do not
   commit credentials, bearer tokens, connection strings, or customer exports.
- Review infrastructure changes before applying them. An application-image
   deployment does not by itself update infrastructure or environment settings.
- Audit both application and development dependencies for the release you use.
   A historical dependency update or a passing build is not a security clearance.
- Keep Action Center, Weekly Insights, and Savings Ledger off for production
   workloads and production data; they remain experimental and development-only.

## Scope

Reports may include authentication and session issues, authorization bypasses,
injection, sensitive-data exposure, CSRF, SSRF, unsafe resource execution, and
dependency vulnerabilities that affect Haris. For an upstream dependency issue,
include the relevant advisory and explain its impact on this application.

Only test systems and data you are authorized to assess. Do not perform
destructive testing, access another user's data, or test a live customer
deployment without explicit authorization.
