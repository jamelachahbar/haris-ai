"""Show, check and set the Haris deployment settings that `azd up` uses.

Every option in infra/main.bicep that you may want to change is read from an azd environment
variable (see infra/main.parameters.json). This script is the readable view of those variables.

    python scripts/haris_settings.py           # what is set, what is on, and anything inconsistent
    python scripts/haris_settings.py setup     # answer a few questions; runs `azd env set` for you
    python scripts/haris_settings.py check     # used by the preprovision hook: exit 1 on errors

Guide: docs/operations/deployment-settings.md
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PARAMETERS = ROOT / "infra" / "main.parameters.json"


@dataclass(frozen=True)
class Setting:
    name: str
    help: str
    choices: tuple[str, ...] = ()


TRUE_FALSE = ("true", "false")

GROUPS: list[tuple[str, list[Setting]]] = [
    ("Basics", [
        Setting("BASE_NAME", "Base name for Foundry resources; keep stable for existing deployments"),
        Setting("HARIS_LOCATION", "Region for Haris' resources. Set automatically on the first deploy "
                "to the region azd asked for; existing environments keep theirs"),
        Setting("AUTH_USERNAME", "Break-glass sign-in name (the password is asked once by azd and kept secret)"),
        Setting("ENTRA_ONLY_SIGN_IN",
                "Preview: Entra ID sign-in only, no password form (needs DEPLOY_ENTRA_AUTH=true)", TRUE_FALSE),
        Setting("SESSION_TTL_HOURS", "How long a sign-in lasts, in hours"),
        Setting("IDLE_TIMEOUT_MINUTES", "Minutes without activity before the web UI signs users out (0 = off)"),
        Setting("FEATURE_PREVIEW_PRINCIPALS",
                "Entra object ids (comma-separated) who see features set to 'preview'"),
    ]),
    ("Components (what gets deployed)", [
        Setting("DEPLOY_FRONTEND", "The web UI", TRUE_FALSE),
        Setting("DEPLOY_ENTRA_AUTH", "Entra ID sign-in app registrations", TRUE_FALSE),
        Setting("ENTRA_MANAGE_ADMIN_CONSENT",
                "Create the tenant-wide ARM consent (needs an Entra admin; false once it exists)", TRUE_FALSE),
        Setting("DEPLOY_COSMOS_MEMORY", "Cosmos DB for durable memory, sessions and Preflight data", TRUE_FALSE),
        Setting("DEPLOY_AZURE_MCP", "Azure MCP Server (provisioning needs Graph app/SP management rights, even on repeat deploys)", TRUE_FALSE),
        Setting("AZURE_MCP_MANAGE_APP_ROLE_GRANT",
            "Create the Azure MCP backend app-role grant (false once the grant exists)", TRUE_FALSE),
        Setting("AZURE_MCP_MODE",
                "Azure MCP tools: namespace = one per service (smaller prompt), all = one per operation",
                ("namespace", "all", "consolidated")),
        Setting("DEPLOY_ARO_MCP", "ARO optimisation MCP server (only for ARO/AKS)", TRUE_FALSE),
        Setting("DEPLOY_ANTVIS_MCP", "Chart/visualisation MCP server", TRUE_FALSE),
        Setting("DEPLOY_SKAELVOX", "VM Evolver MCP server", TRUE_FALSE),
        Setting("DEPLOY_CUSTOM_ROLES", "Custom role definitions (off on shared tenants near the role limit)",
                TRUE_FALSE),
        Setting("GRANT_PROJECT_COST_READER",
                "Cost Management Reader for the Foundry project identity on this subscription (ARM MCP cost tools)",
                TRUE_FALSE),
        Setting("GRANT_BACKEND_COST_READER",
            "Opt in to subscription Cost Management Reader for the backend managed identity", TRUE_FALSE),
    ]),
    ("Foundry Toolbox (MCP tools through tool_search / call_tool)", [
        Setting("DEPLOY_FOUNDRY_TOOLBOX", "Create the Toolbox after provisioning and route MCP servers through it",
                TRUE_FALSE),
        Setting("FOUNDRY_TOOLBOX_NAME", "Toolbox name"),
        Setting("MCP_TOOLBOX_SERVERS", "Server keys behind the Toolbox; others need FOUNDRY_TOOLBOX_<KEY>_URL"),
        Setting("MCP_TOOLBOX_APPROVAL_MODE", "Approval for Toolbox tool calls", ("always", "toolbox", "never")),
        Setting("HARIS_REVIEWED_READS", "Approval for catalog-reviewed MCP reads", ("allow", "ask")),
        Setting("MCP_TOOLBOX_URL", "Use an existing Toolbox endpoint instead (empty = the managed one)"),
    ]),
    ("AI models", [
        Setting("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "Agent model (deployment and model name)"),
        Setting("AZURE_AI_AGENT_MODEL_VERSION", "Agent model version"),
        Setting("AZURE_AI_AGENT_MODEL_SKU", "Agent model deployment type", ("globalstandard", "datazonestandard")),
        Setting("AZURE_AI_AGENT_MODEL_CAPACITY", "Agent model capacity, thousands of tokens per minute"),
        Setting("AZURE_OPENAI_MODEL_NAME", "Small helper model for ADX queries"),
        Setting("AZURE_OPENAI_MODEL_DEPLOYMENT_NAME", "ADX helper deployment alias (empty uses the helper model name)"),
        Setting("AZURE_OPENAI_MODEL_VERSION", "Helper model version"),
        Setting("AZURE_OPENAI_MODEL_SKU", "Helper model deployment type", ("globalstandard", "datazonestandard")),
        Setting("AZURE_OPENAI_MODEL_CAPACITY", "Helper model capacity, thousands of tokens per minute"),
        Setting("REASONING_EFFORT", "Reasoning effort (GPT-6.1 Sol: low to max)",
                ("minimal", "low", "medium", "high", "xhigh", "max")),
        Setting("REASONING_VERBOSITY", "Answer verbosity", ("low", "medium", "high")),
    ]),
    ("Cost data (FinOps hub / Azure Data Explorer)", [
        Setting("ADX_CLUSTER_URL", "ADX cluster URL; empty = no FinOps hub"),
        Setting("ADX_DATABASE", "ADX database name"),
    ]),
    ("Weekly Insights", [
        Setting("WEEKLY_INSIGHTS_MODE", "Who sees it", ("off", "preview", "public")),
        Setting("WEEKLY_INSIGHTS_GENERATION_ENABLED", "Deploy the scheduled digest Jobs", TRUE_FALSE),
        Setting("WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED", "Send digest notifications", TRUE_FALSE),
        Setting("DEPLOY_INDEPENDENT_FINOPS_JOBS", "Extra cost, anomaly and Advisor evidence Jobs", TRUE_FALSE),
        Setting("HARIS_DIGEST_ACTION_OWNER_ID", "Savings Ledger owner shown in the digest; empty = no savings"),
    ]),
    ("Action Center", [
        Setting("HARIS_ACTIONS_EXECUTE", "Let approved proposals change Azure", TRUE_FALSE),
        Setting("HARIS_EXECUTION_IDENTITY", "Who makes the change", ("obo", "managed_identity")),
    ]),
    ("Preflight hub (IaC cost reviews from GitHub)", [
        Setting("PREFLIGHT_MODE", "Who sees the Preflight page; off also closes the GitHub endpoints",
                ("off", "preview", "public")),
        Setting("PREFLIGHT_ALLOWED_REPOS", "Repositories that may send results, e.g. owner/*"),
        Setting("PREFLIGHT_DELEGATED_REPORTERS", "Central scan repos that may report for other repos"),
        Setting("SKILL_ADMINS", "Skill reviewers (Entra object IDs, comma-separated; empty: nobody can approve skills)"),
        Setting("PREFLIGHT_ADMINS", "Users who may run verification by hand"),
        Setting("PREFLIGHT_VIEWERS", "Limit who sees which repo: glob=id,id;glob=id (empty = everyone)"),
        Setting("PREFLIGHT_CONTEXT_PROVIDER", "Use measured Azure usage in reviews", ("none", "azure")),
        Setting("PREFLIGHT_SUBSCRIPTIONS", "Subscription ids Haris may read (comma-separated)"),
        Setting("PREFLIGHT_REPO_SCOPES", "Narrow per repo: glob=/subscriptions/x/resourceGroups/y;..."),
        Setting("PREFLIGHT_VERIFY_ENABLED", "Compare estimates with the bill after merge", TRUE_FALSE),
        Setting("PREFLIGHT_LEDGER_OWNER_ID", "Savings Ledger that receives verified savings"),
    ]),
]

_PLACEHOLDER = re.compile(r"^\$\{([A-Z0-9_]+)=(.*)\}$")
_TOOLBOX_URL = re.compile(r"^FOUNDRY_TOOLBOX_[A-Z0-9_]+_URL$")


def defaults() -> dict[str, str]:
    """Variable -> default, read from infra/main.parameters.json (the single source of truth)."""
    params = json.loads(PARAMETERS.read_text(encoding="utf-8"))["parameters"]
    found: dict[str, str] = {}
    for entry in params.values():
        match = _PLACEHOLDER.match(str(entry.get("value", "")))
        if match:
            found[match.group(1)] = match.group(2)
    return found


def azd_values() -> dict[str, str]:
    try:
        out = subprocess.run(["azd", "env", "get-values"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return {}
    values: dict[str, str] = {}
    for line in out.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip().strip('"')
    return values


def effective(env: dict[str, str]) -> dict[str, str]:
    merged = defaults()
    merged.update({k: v for k, v in env.items() if k in merged or _TOOLBOX_URL.match(k)})
    return merged


def problems(values: dict[str, str]) -> tuple[list[str], list[str]]:
    """(errors, warnings). Errors would fail the deployment or leave a feature broken."""
    errors: list[str] = []
    warnings: list[str] = []
    for _, settings in GROUPS:
        for s in settings:
            value = values.get(s.name, "")
            if s.choices and value.lower() not in s.choices:
                errors.append(f"{s.name}={value!r}: use one of {', '.join(s.choices)}")
    on = lambda name: values.get(name, "").lower() == "true"
    helper = values.get("AZURE_OPENAI_MODEL_DEPLOYMENT_NAME", "").strip() or values.get("AZURE_OPENAI_MODEL_NAME", "")
    if helper.casefold() == values.get("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "").casefold():
        errors.append("Set AZURE_OPENAI_MODEL_DEPLOYMENT_NAME: helper and agent deployment names must differ")
    if on("GRANT_BACKEND_COST_READER"):
        warnings.append("GRANT_BACKEND_COST_READER=true grants subscription-wide cost access to the backend identity")
    if values.get("PREFLIGHT_MODE", "off") != "off" and not values.get("PREFLIGHT_ALLOWED_REPOS"):
        errors.append("PREFLIGHT_MODE is on but PREFLIGHT_ALLOWED_REPOS is empty: no repository could send results")
    if values.get("PREFLIGHT_CONTEXT_PROVIDER") == "azure" and not values.get("PREFLIGHT_SUBSCRIPTIONS"):
        warnings.append("PREFLIGHT_CONTEXT_PROVIDER=azure needs PREFLIGHT_SUBSCRIPTIONS, or Haris reads nothing")
    if on("PREFLIGHT_VERIFY_ENABLED") and not values.get("PREFLIGHT_SUBSCRIPTIONS"):
        warnings.append("PREFLIGHT_VERIFY_ENABLED needs PREFLIGHT_SUBSCRIPTIONS to read the bill")
    preview = "preview" in (values.get("PREFLIGHT_MODE"), values.get("WEEKLY_INSIGHTS_MODE"))
    if preview and not values.get("FEATURE_PREVIEW_PRINCIPALS"):
        warnings.append("A feature is in 'preview' but FEATURE_PREVIEW_PRINCIPALS is empty: nobody sees it")
    if values.get("WEEKLY_INSIGHTS_MODE") == "off" and on("WEEKLY_INSIGHTS_GENERATION_ENABLED"):
        warnings.append("WEEKLY_INSIGHTS_GENERATION_ENABLED has no effect while WEEKLY_INSIGHTS_MODE=off")
    if on("DEPLOY_INDEPENDENT_FINOPS_JOBS") and not on("WEEKLY_INSIGHTS_GENERATION_ENABLED"):
        warnings.append("DEPLOY_INDEPENDENT_FINOPS_JOBS needs Weekly Insights generation on")
    if on("HARIS_ACTIONS_EXECUTE"):
        warnings.append("HARIS_ACTIONS_EXECUTE=true: approved Action Center proposals will change Azure")
    if on("DEPLOY_FOUNDRY_TOOLBOX"):
        for key in filter(None, (k.strip() for k in values.get("MCP_TOOLBOX_SERVERS", "").split(","))):
            if key != "microsoft_learn" and not values.get(f"FOUNDRY_TOOLBOX_{key.upper()}_URL"):
                errors.append(f"MCP_TOOLBOX_SERVERS includes {key} but FOUNDRY_TOOLBOX_{key.upper()}_URL is empty: "
                              "Foundry cannot reach Haris's internal MCP apps")
    if values.get("MCP_TOOLBOX_APPROVAL_MODE") == "never" and (
            on("DEPLOY_FOUNDRY_TOOLBOX") or values.get("MCP_TOOLBOX_URL")):
        warnings.append("MCP_TOOLBOX_APPROVAL_MODE=never: Toolbox tools run without human approval")
    if on("ENTRA_ONLY_SIGN_IN") and not on("DEPLOY_ENTRA_AUTH"):
        errors.append("ENTRA_ONLY_SIGN_IN=true needs DEPLOY_ENTRA_AUTH=true, or nobody could sign in")
    if bool(values.get("ADX_CLUSTER_URL")) != bool(values.get("ADX_DATABASE")):
        warnings.append("Set both ADX_CLUSTER_URL and ADX_DATABASE, or neither")
    return errors, warnings


def features_on(values: dict[str, str]) -> list[str]:
    on = lambda name: values.get(name, "").lower() == "true"
    lines = []
    if on("ENTRA_ONLY_SIGN_IN"):
        lines.append("Sign-in: Entra ID only (preview)")
    if values.get("WEEKLY_INSIGHTS_MODE", "off") != "off":
        jobs = "with scheduled Jobs" if on("WEEKLY_INSIGHTS_GENERATION_ENABLED") else "no Jobs"
        lines.append(f"Weekly Insights: {values['WEEKLY_INSIGHTS_MODE']} ({jobs})")
    if values.get("PREFLIGHT_MODE", "off") != "off":
        extras = [x for x, ok in (("Azure usage", values.get("PREFLIGHT_CONTEXT_PROVIDER") == "azure"),
                                  ("verification", on("PREFLIGHT_VERIFY_ENABLED"))) if ok]
        lines.append(f"Preflight hub: {values['PREFLIGHT_MODE']} for {values.get('PREFLIGHT_ALLOWED_REPOS')}"
                     + (f" + {', '.join(extras)}" if extras else ""))
    if on("HARIS_ACTIONS_EXECUTE"):
        lines.append(f"Action Center can change Azure (as {values.get('HARIS_EXECUTION_IDENTITY')})")
    if on("DEPLOY_FOUNDRY_TOOLBOX") or values.get("MCP_TOOLBOX_URL"):
        lines.append(f"Foundry Toolbox: {values.get('MCP_TOOLBOX_SERVERS')} "
                     f"(approval {values.get('MCP_TOOLBOX_APPROVAL_MODE')})")
    if values.get("ADX_CLUSTER_URL"):
        lines.append(f"FinOps hub data: {values['ADX_CLUSTER_URL']}")
    return lines


def show(env: dict[str, str]) -> int:
    values, base = effective(env), defaults()
    for title, settings in GROUPS:
        print(f"\n{title}")
        for s in settings:
            value = values.get(s.name, "")
            mark = "*" if env.get(s.name, base.get(s.name)) != base.get(s.name) else " "
            print(f" {mark} {s.name:<40} {value or '(empty)':<24} {s.help}")
    print("\n* = changed from the default.  Change one: azd env set NAME value   then: azd up")
    print("\nOn: " + ("; ".join(features_on(values)) or "only the core assistant"))
    return report(values)


def report(values: dict[str, str]) -> int:
    errors, warnings = problems(values)
    for w in warnings:
        print(f"  ! {w}")
    for e in errors:
        print(f"  x {e}")
    return 1 if errors else 0


def ask(question: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{question}{suffix}: ").strip()
    return answer or default


def yes(question: str, default: bool = False) -> bool:
    return ask(question + " (y/n)", "y" if default else "n").lower().startswith("y")


def setup(env: dict[str, str]) -> int:
    values = effective(env)
    changes: dict[str, str] = {}

    def put(name: str, value: str) -> None:
        if value != values.get(name):
            changes[name] = value
        values[name] = value

    print("Answer a few questions. Enter keeps the current value. Nothing is deployed until `azd up`.\n")
    put("HARIS_LOCATION", ask("Azure region", env.get("HARIS_LOCATION") or env.get("AZURE_LOCATION")
                              or values["HARIS_LOCATION"]))
    if yes("Turn on the Preflight hub (IaC cost reviews from GitHub)?", values["PREFLIGHT_MODE"] != "off"):
        put("PREFLIGHT_MODE", ask("Who sees it: preview or public", values["PREFLIGHT_MODE"].replace("off", "preview")))
        put("PREFLIGHT_ALLOWED_REPOS", ask("Repositories that may send results (e.g. owner/*)",
                                           values["PREFLIGHT_ALLOWED_REPOS"]))
        if yes("Use measured Azure usage and verify savings after merge?",
               values["PREFLIGHT_CONTEXT_PROVIDER"] == "azure"):
            put("PREFLIGHT_CONTEXT_PROVIDER", "azure")
            put("PREFLIGHT_VERIFY_ENABLED", "true")
            put("PREFLIGHT_SUBSCRIPTIONS", ask("Subscription ids Haris may read (comma-separated)",
                                               values["PREFLIGHT_SUBSCRIPTIONS"]))
    else:
        put("PREFLIGHT_MODE", "off")
    if yes("Turn on Weekly Insights?", values["WEEKLY_INSIGHTS_MODE"] != "off"):
        put("WEEKLY_INSIGHTS_MODE", ask("Who sees it: preview or public",
                                        values["WEEKLY_INSIGHTS_MODE"].replace("off", "preview")))
        put("WEEKLY_INSIGHTS_GENERATION_ENABLED", "true" if yes("Generate it every week?", True) else "false")
    else:
        put("WEEKLY_INSIGHTS_MODE", "off")
    if "preview" in (values["PREFLIGHT_MODE"], values["WEEKLY_INSIGHTS_MODE"]):
        put("FEATURE_PREVIEW_PRINCIPALS", ask("Entra object ids who see preview features (comma-separated)",
                                              values["FEATURE_PREVIEW_PRINCIPALS"]))
    if yes("Connect a FinOps hub (Azure Data Explorer)?", bool(values["ADX_CLUSTER_URL"])):
        put("ADX_CLUSTER_URL", ask("ADX cluster URL", values["ADX_CLUSTER_URL"]))
        put("ADX_DATABASE", ask("ADX database", values["ADX_DATABASE"] or "Hub"))

    if not changes:
        print("\nNothing changed.")
        return report(values)
    print("\nRunning:")
    for name, value in changes.items():
        print(f"  azd env set {name} {shlex.quote(value)}")
        subprocess.run(["azd", "env", "set", name, value], check=True)
    print("\nDone. Deploy with: azd up")
    return report(values)


def pin_location(env: dict[str, str]) -> None:
    """Pin HARIS_LOCATION once. The region is part of every resource name, so a new environment
    follows the region azd asked for (AZURE_LOCATION) and a provisioned one keeps the old default."""
    if env.get("HARIS_LOCATION"):
        return
    provisioned = bool(env.get("AZURE_CONTAINER_REGISTRY_ENDPOINT") or env.get("containerAppName"))
    region = defaults()["HARIS_LOCATION"] if provisioned else env.get("AZURE_LOCATION", "")
    if not region:
        return
    print(f"Pinning HARIS_LOCATION={region} "
          f"({'keeps the existing resources' if provisioned else 'the region azd asked for'})")
    subprocess.run(["azd", "env", "set", "HARIS_LOCATION", region], check=True)
    env["HARIS_LOCATION"] = region


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "show"
    env = azd_values()
    if command == "show":
        return show(env)
    if command == "check":
        pin_location(env)
        values = effective(env)
        print("Haris settings: " + ("; ".join(features_on(values)) or "core assistant only")
              + "  (details: python scripts/haris_settings.py)")
        return report(values)
    if command == "setup":
        return setup(env)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
