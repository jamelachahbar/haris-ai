# Repository scripts

Scripts are either local developer commands, maintenance tools, or hooks that
`azure.yaml` runs during `azd up`. Start from the repository root unless a
command says otherwise. Do not run deployment hooks by hand: they expect an
active, selected azd environment and can change Azure resources.

## Developer commands

| Script | Purpose and use |
| --- | --- |
| [`dev.ps1`](dev.ps1) | Start the local UI and backend in offline demo mode: `pwsh ./scripts/dev.ps1`. Use `-Live` for the configured Foundry agent. See [local development](../docs/development/local-development.md). |
| [`haris_settings.py`](haris_settings.py) | Inspect and configure azd deployment options: `python scripts/haris_settings.py` or `python scripts/haris_settings.py setup`. `azure.yaml` also runs its `check` command before provisioning. See [deployment settings](../docs/operations/deployment-settings.md). |

## Maintainer commands

| Script | Purpose and use |
| --- | --- |
| [`export_contract.py`](export_contract.py) | Regenerate `contracts/sse-contract.schema.json` from the backend SSE models after changing the streaming contract: `python scripts/export_contract.py`. Commit the generated schema with the model changes. The backend contract test checks that they match. |
| [`sync_preflight.py`](sync_preflight.py) | Vendor a released `haris-preflight` version into `src/backend/haris_preflight`: `python scripts/sync_preflight.py <release-tag>`. Requires read access to `jamelachahbar/haris-preflight` releases; set `GH_TOKEN` or `GITHUB_TOKEN` if that repository is not public to you. Contributors do not need it: the vendored copy is already committed. Replaces the existing vendored package. See [Preflight operations](../docs/operations/preflight.md). |

## Automatic `azd` hooks

`azure.yaml` invokes these during deployment. Let `azd up` run them; they are
not standalone setup commands.

| Script | Hook | Effect |
| --- | --- | --- |
| [`preserve_ui_image.py`](preserve_ui_image.py) | `preprovision` | Reads the selected Azure environment and preserves the verified deployed UI image in local azd environment settings. Fails closed on ambiguous or unhealthy deployment state. See [deployment settings](../docs/operations/deployment-settings.md). |
| [`assign_haris_user_role.py`](assign_haris_user_role.py) | `postprovision` | Idempotently assigns the Entra `Haris.User` app role to the deploying user. Set `HARIS_USER_OBJECT_ID` for non-interactive deployments. |
| [`reconcile_weekly_insights_jobs.py`](reconcile_weekly_insights_jobs.py) | `postprovision` | Removes Weekly Insights Container Apps Jobs that are disabled by the selected deployment settings. This changes Azure resources. |
| [`configure_foundry_toolbox.py`](configure_foundry_toolbox.py) | `postprovision` | When `DEPLOY_FOUNDRY_TOOLBOX=true`, creates or updates the Foundry Toolbox with `azd ai connection` and `azd ai toolbox` (needs `azd ext install microsoft.foundry`). Otherwise does nothing. See [Foundry Toolbox](../docs/operations/deployment-settings.md#foundry-toolbox-optional). |
| [`sync_finops_job_images.py`](sync_finops_job_images.py) | `postdeploy` | Updates the image on provisioned FinOps Container Apps Jobs to match the newly deployed API image; it does not start job executions. This changes Azure resources. |

[`deployment_cli.py`](deployment_cli.py) is a shared module, not a command:
it resolves `az` and `azd` executables for the deployment hooks above.

## Tests

[`tests/`](tests/) contains offline guards for deployment scripts and
infrastructure wiring. Backend CI runs these tests when `scripts/**` changes.
Run them from `src/backend/` with `uv run pytest ../../scripts/tests -q`.
