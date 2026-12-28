"""One pricer per Azure resource type.

Every pricer returns a :class:`Priced` whose ``basis`` says how the number was
obtained. A pricer never returns zero for something it could not price: it
returns ``UNKNOWN`` with the reason, so the report can show it as an open item.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from . import catalog
from .arm_eval import contains_unknown, get_ci, is_unknown
from .model import ASSUMED, EXACT, FREE, OBSERVED, UNKNOWN, Component, Priced, Resource
from .prices import (
    DAYS_PER_MONTH,
    HOURS_PER_MONTH,
    SECONDS_PER_MONTH,
    PriceBook,
    PriceLookupError,
    has_all,
    has_any,
    parse_unit,
    per_unit,
    select,
    time_base_seconds,
    words,
)

D0 = Decimal(0)

# Resource types with no direct charge. Their cost, if any, lands on another meter.
FREE_TYPES: dict[str, str] = {
    "microsoft.authorization/roleassignments": "Role assignment",
    "microsoft.authorization/roledefinitions": "Role definition",
    "microsoft.authorization/locks": "Resource lock",
    "microsoft.authorization/policyassignments": "Policy assignment",
    "microsoft.managedidentity/userassignedidentities": "Managed identity",
    "microsoft.managedidentity/userassignedidentities/federatedidentitycredentials": "Federated credential",
    "microsoft.insights/diagnosticsettings": "Diagnostic setting (ingestion billed on the destination)",
    "microsoft.insights/actiongroups": "Action group (notifications billed per use)",
    "microsoft.keyvault/vaults/secrets": "Key Vault secret (operations billed on the vault)",
    "microsoft.keyvault/vaults/accesspolicies": "Key Vault access policy",
    "microsoft.app/managedenvironments/storages": "Container Apps storage mount",
    "microsoft.app/managedenvironments/certificates": "Container Apps certificate",
    "microsoft.app/managedenvironments/daprcomponents": "Dapr component",
    "microsoft.cognitiveservices/accounts/projects": "Foundry project (usage billed on the account)",
    "microsoft.cognitiveservices/accounts/raipolicies": "Content filter policy",
    "microsoft.cognitiveservices/accounts/connections": "Foundry connection",
    "microsoft.resources/tags": "Tags",
    "microsoft.resources/deploymentscripts": "Deployment script (runs once)",
    "microsoft.operationalinsights/workspaces/tables": "Log Analytics table (ingestion billed on the workspace)",
    "microsoft.operationalinsights/workspaces/savedsearches": "Saved search",
    "microsoft.documentdb/databaseaccounts/sqlroleassignments": "Cosmos DB role assignment",
    "microsoft.documentdb/databaseaccounts/sqlroledefinitions": "Cosmos DB role definition",
    "microsoft.network/networksecuritygroups": "Network security group",
    "microsoft.network/routetables": "Route table",
    "microsoft.network/virtualnetworks": "Virtual network (peering and egress billed per use)",
    "microsoft.network/virtualnetworks/subnets": "Subnet",
    "microsoft.network/networkinterfaces": "Network interface",
    "microsoft.network/applicationsecuritygroups": "Application security group",
    "microsoft.network/ipgroups": "IP group",
    "microsoft.network/firewallpolicies": "Firewall policy (billed through the firewall)",
    "microsoft.network/firewallpolicies/rulecollectiongroups": "Firewall rule collection group",
    "microsoft.network/localnetworkgateways": "Local network gateway",
    "microsoft.network/connections": "Gateway connection (tunnels billed on the gateway)",
    "microsoft.network/privateendpoints/privatednszonegroups": "Private DNS zone group",
    "microsoft.network/virtualwans": "Virtual WAN (billed per hub and gateway)",
    "microsoft.network/virtualhubs/hubvirtualnetworkconnections": "Hub connection (data billed on the hub)",
    "microsoft.network/virtualhubs/hubroutetables": "Hub route table",
    "microsoft.network/virtualhubs/routingintent": "Routing intent",
    "microsoft.network/networkwatchers": "Network Watcher",
    "microsoft.network/dnsresolvers": "DNS resolver (billed per endpoint)",
    "microsoft.network/dnsforwardingrulesets/forwardingrules": "Forwarding rule",
    "microsoft.network/dnsforwardingrulesets/virtualnetworklinks": "Ruleset link",
    "microsoft.network/frontdoorwebapplicationfirewallpolicies": "Front Door WAF policy (Premium includes managed rules)",
}

# Child resources with no charge of their own: record sets, links, Front Door routing objects.
FREE_PREFIXES: dict[str, str] = {
    "microsoft.network/dnszones/": "DNS record set (billed on the zone)",
    "microsoft.network/privatednszones/": "Private DNS record set or link (billed on the zone)",
    "microsoft.cdn/profiles/": "Front Door endpoint, route or origin (billed on the profile)",
    "microsoft.sql/servers/databases/": "Database setting (billed on the database)",
    "microsoft.sql/servers/elasticpools/": "Elastic pool setting",
    "microsoft.sql/managedinstances/": "Managed Instance database or setting (billed on the instance)",
    "microsoft.dbforpostgresql/flexibleservers/": "PostgreSQL database or setting (billed on the server)",
    "microsoft.dbformysql/flexibleservers/": "MySQL database or setting (billed on the server)",
    "microsoft.cache/redis/": "Redis setting (billed on the cache)",
    "microsoft.servicebus/namespaces/": "Queue, topic or rule (billed on the namespace)",
    "microsoft.eventhub/namespaces/": "Event hub or consumer group (billed on the namespace)",
    "microsoft.storage/storageaccounts/": "Container, share or service setting (billed on the account)",
}

# Server-level SQL resources without a charge of their own (databases and pools are priced).
_SQL_SERVER_FREE = ("firewallrules", "virtualnetworkrules", "administrators", "azureadonlyauthentications",
                    "auditingsettings", "extendedauditingsettings", "securityalertpolicies",
                    "vulnerabilityassessments", "connectionpolicies", "encryptionprotector", "keys",
                    "outboundfirewallrules", "privateendpointconnections", "failovergroups")
FREE_TYPES["microsoft.sql/servers"] = "SQL logical server (databases and pools are billed)"
for _child in _SQL_SERVER_FREE:
    FREE_TYPES[f"microsoft.sql/servers/{_child}"] = "SQL server setting"


# ── Usage assumptions ────────────────────────────────────────────────────

class Usage:
    """Usage assumptions from cost-policy.yml, matched to resources by address, module or name."""

    def __init__(self, entries: dict[str, dict] | None = None, observed: dict[str, dict] | None = None):
        self.entries = {str(k).lower(): v for k, v in (entries or {}).items() if isinstance(v, dict)}
        self.observed = {str(k).lower(): v for k, v in (observed or {}).items() if isinstance(v, dict)}

    def _keys(self, resource: Resource) -> list[str]:
        module = resource.module
        keys = [resource.address, module, module.replace("Deployment", ""), resource.name,
                f"type:{resource.type}"]
        return [k.lower() for k in keys if k]

    def lookup(self, resource: Resource, field: str) -> tuple[Any, str] | None:
        """Return (value, basis) for a usage field; observed data wins over assumptions."""
        for source, basis in ((self.observed, OBSERVED), (self.entries, ASSUMED)):
            for key in self._keys(resource):
                entry = source.get(key)
                if entry and field in entry:
                    return entry[field], basis
        return None

    def number(self, resource: Resource, field: str) -> tuple[Decimal, str] | None:
        found = self.lookup(resource, field)
        if not found:
            return None
        try:
            return Decimal(str(found[0])), found[1]
        except Exception:
            return None


# ── Helpers ──────────────────────────────────────────────────────────────

def _unknown(resource: Resource, service: str, note: str, summary: str = "") -> Priced:
    return Priced(resource, UNKNOWN, service=service, note=note, summary=summary)


def _items(book: PriceBook, **filters) -> list[dict]:
    return book.items({k: v for k, v in filters.items() if v})


def _cpu(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _gib(value: Any) -> Decimal | None:
    if value is None or is_unknown(value):
        return None
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(gi|g|mi|m)?b?\s*$", str(value), re.IGNORECASE)
    if not match:
        return None
    number = Decimal(match.group(1))
    unit = (match.group(2) or "gi").lower()
    return number / 1024 if unit in ("mi", "m") else number


def _fmt(d: Decimal) -> str:
    text = f"{d.normalize():f}"
    return text


def _sizes(containers: Any) -> tuple[Decimal, Decimal] | None:
    """Sum vCPU and GiB across containers; only the size fields need to be known."""
    if not isinstance(containers, list) or not containers:
        return None
    cpu, mem = D0, D0
    for c in containers:
        if not isinstance(c, dict):
            return None
        res = get_ci(c, "resources") or {}
        if not isinstance(res, dict):
            return None
        c_cpu, c_mem = _cpu(get_ci(res, "cpu")), _gib(get_ci(res, "memory"))
        if c_cpu is None or c_mem is None:
            return None
        cpu, mem = cpu + c_cpu, mem + c_mem
    return cpu, mem


def _override(resource: Resource, usage: Usage, service: str) -> Priced | None:
    """`monthly: 25` in usage is an explicit, owner-provided estimate."""
    found = usage.number(resource, "monthly")
    if not found:
        return None
    amount, basis = found
    note = usage.lookup(resource, "note")
    return Priced(resource, basis, monthly=amount, service=service,
                  summary="owner-provided monthly estimate",
                  note=str(note[0]) if note else "", assumptions=[f"{resource.module}: monthly {amount}"])


# ── Container Apps ───────────────────────────────────────────────────────

def _aca_rates(book: PriceBook, region: str) -> dict[str, Any] | str:
    items = _items(book, serviceName="Azure Container Apps", armRegionName=region, priceType="Consumption")
    rates = {}
    for key, needles in (("vcpu_active", ("vcpu", "active")), ("vcpu_idle", ("vcpu", "idle")),
                         ("mem_active", ("memory", "active")), ("mem_idle", ("memory", "idle"))):
        item = select(items, region, lambda i, n=needles: has_all(words(i), *n) and not has_any(
            words(i), "dedicated", "gpu", "session", "workload profile", "flex", "management"))
        if item is None:
            return f"no unique Container Apps meter for {' '.join(needles)} in {region}"
        _, base = parse_unit(item.get("unitOfMeasure", ""))
        seconds = time_base_seconds(base) or Decimal(1)
        rates[key] = per_unit(item) / seconds  # per vCPU-second or GiB-second
        rates[key + "_meter"] = item.get("meterName", "")
    return rates


def price_container_app(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Container Apps"
    props = resource.properties
    profile = get_ci(props, "workloadProfileName") or "Consumption"
    template = get_ci(props, "template") or {}
    containers = get_ci(template, "containers") if isinstance(template, dict) else None
    scale = (get_ci(template, "scale") if isinstance(template, dict) else None) or {}
    sizes = _sizes(containers)
    if sizes is None:
        return _unknown(resource, service, "Container CPU or memory is only known at deployment time")
    cpu, mem = sizes
    min_r = get_ci(scale, "minReplicas", 0) if isinstance(scale, dict) else 0
    max_r = get_ci(scale, "maxReplicas", 10) if isinstance(scale, dict) else 10
    if is_unknown(min_r) or is_unknown(max_r) or not cpu:
        return _unknown(resource, service, "Replica count or container size unresolved")
    min_r, max_r = int(min_r or 0), int(max_r or 10)
    summary = f"{_fmt(cpu)} vCPU · {_fmt(mem)} GiB · min {min_r} / max {max_r} replicas"
    if str(profile).lower() != "consumption":
        return _unknown(resource, service, f"Dedicated workload profile '{profile}' is billed per profile node",
                        summary)
    try:
        rates = _aca_rates(book, resource.location)
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), summary)
    if isinstance(rates, str):
        return _unknown(resource, service, rates, summary)
    seconds = SECONDS_PER_MONTH * min_r
    active = Component("vCPU (active)", cpu * seconds, "vCPU-s", rates["vcpu_active"], rates["vcpu_active_meter"]), \
        Component("Memory (active)", mem * seconds, "GiB-s", rates["mem_active"], rates["mem_active_meter"])
    idle_total = (cpu * rates["vcpu_idle"] + mem * rates["mem_idle"]) * seconds
    active_total = sum((c.monthly for c in active), D0)
    ratio = usage.number(resource, "active_ratio")
    basis = EXACT
    assumptions = []
    if ratio:
        r, basis = ratio
        r = max(D0, min(Decimal(1), r))
        point = idle_total + (active_total - idle_total) * r
        assumptions.append(f"{resource.module}: active {r:.0%} of the time")
    else:
        point = active_total
    note = "Upper bound at the active rate; the range starts at the idle rate."
    if min_r == 0:
        note = "Scales to zero: no baseline cost. Scale-out and requests are usage-based."
    return Priced(resource, basis, monthly=point, low=idle_total, high=active_total, components=list(active),
                  service=service, summary=summary, note=note, assumptions=assumptions)


def _cron_runs_per_month(expr: str) -> Decimal | None:
    parts = str(expr).split()
    if len(parts) != 5:
        return None

    def expand(field: str, lo: int, hi: int) -> int | None:
        total = set()
        for chunk in field.split(","):
            step = 1
            if "/" in chunk:
                chunk, step_text = chunk.split("/", 1)
                step = int(step_text)
            if chunk in ("*", ""):
                start, end = lo, hi
            elif "-" in chunk:
                start, end = (int(x) for x in chunk.split("-", 1))
            else:
                start = end = int(chunk)
                if step != 1:
                    end = hi
            total.update(range(start, end + 1, step))
        return len(total)

    try:
        minutes, hours = expand(parts[0], 0, 59), expand(parts[1], 0, 23)
        if parts[2] != "*" and parts[4] != "*":
            days = Decimal(expand(parts[2], 1, 31)) + Decimal(expand(parts[4], 0, 6)) * DAYS_PER_MONTH / 7
        elif parts[2] != "*":
            days = Decimal(expand(parts[2], 1, 31))
        elif parts[4] != "*":
            days = Decimal(expand(parts[4], 0, 6)) * DAYS_PER_MONTH / 7
        else:
            days = DAYS_PER_MONTH
        months = Decimal(expand(parts[3], 1, 12)) / 12 if parts[3] != "*" else Decimal(1)
    except ValueError:
        return None
    return Decimal(minutes) * Decimal(hours) * days * months


def price_container_app_job(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Container Apps Jobs"
    props = resource.properties
    config = get_ci(props, "configuration") or {}
    template = get_ci(props, "template") or {}
    containers = get_ci(template, "containers") if isinstance(template, dict) else None
    sizes = _sizes(containers)
    if sizes is None:
        return _unknown(resource, service, "Job container CPU or memory unresolved")
    cpu, mem = sizes
    timeout = get_ci(config, "replicaTimeout")
    schedule = get_ci(get_ci(config, "scheduleTriggerConfig") or {}, "cronExpression")
    runs = usage.number(resource, "runs_per_month")
    runs = runs[0] if runs else (_cron_runs_per_month(schedule) if isinstance(schedule, str) else None)
    summary = f"{_fmt(cpu)} vCPU · {_fmt(mem)} GiB" + (f" · cron {schedule}" if isinstance(schedule, str) else "")
    if runs is None:
        return _unknown(resource, service, "Runs per month unknown; set runs_per_month in cost-policy usage", summary)
    try:
        rates = _aca_rates(book, resource.location)
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), summary)
    if isinstance(rates, str):
        return _unknown(resource, service, rates, summary)
    per_second = cpu * rates["vcpu_active"] + mem * rates["mem_active"]
    duration = usage.number(resource, "duration_minutes")
    ceiling = per_second * runs * Decimal(str(timeout)) if isinstance(timeout, (int, float)) else None
    if duration:
        seconds, basis = duration[0] * 60, duration[1]
        point = per_second * runs * seconds
        return Priced(resource, basis if basis == OBSERVED else ASSUMED, monthly=point, low=point, high=ceiling or point,
                      service=service, summary=summary + f" · {_fmt(runs.quantize(Decimal('0.1')))} runs/mo",
                      note="Ceiling assumes every run lasts until replicaTimeout.",
                      assumptions=[f"{resource.module}: {duration[0]} min per run"])
    if ceiling is not None:
        return Priced(resource, ASSUMED, monthly=None, low=D0, high=ceiling, service=service,
                      summary=summary + f" · {_fmt(runs.quantize(Decimal('0.1')))} runs/mo",
                      note="Run duration unknown: range is 0 up to every run hitting replicaTimeout. "
                           "Set duration_minutes in cost-policy usage.")
    return _unknown(resource, service, "Run duration unknown; set duration_minutes in cost-policy usage", summary)


def price_managed_environment(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    profiles = get_ci(resource.properties, "workloadProfiles") or []
    dedicated = [p for p in profiles if isinstance(p, dict) and str(get_ci(p, "workloadProfileType", "")).lower() != "consumption"]
    if dedicated:
        return _unknown(resource, "Container Apps", "Dedicated workload profiles are billed per node; not priced yet")
    return Priced(resource, FREE, monthly=D0, service="Container Apps",
                  summary="Consumption environment", note="No charge for a consumption-only environment")


# ── Container Registry ───────────────────────────────────────────────────

def price_container_registry(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Container Registry"
    sku = get_ci(resource.sku, "name")
    if not isinstance(sku, str) or not sku:
        return _unknown(resource, service, "Registry SKU unresolved")
    if sku.lower() == "classic":
        return _unknown(resource, service, "Classic registries are retired", sku)
    try:
        items = _items(book, serviceName="Container Registry", armRegionName=resource.location, priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), sku)
    item = select(items, resource.location, lambda i: str(i.get("meterName", "")).lower() == f"{sku.lower()} registry unit")
    if item is None:
        return _unknown(resource, service, f"No unique '{sku} Registry Unit' meter", sku)
    _, base = parse_unit(item.get("unitOfMeasure", ""))
    days = DAYS_PER_MONTH if "day" in base else Decimal(1)
    comp = Component(f"{sku} registry", days, "days", per_unit(item), item.get("meterName", ""))
    return Priced(resource, EXACT, monthly=comp.monthly, components=[comp], service=service, summary=sku,
                  note="Storage above the included amount and build minutes are usage-based.")


def price_registry_replication(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    replica = Resource(**{**resource.__dict__, "sku": {"name": "Premium"}})
    priced = price_container_registry(replica, book, usage)
    priced.resource = resource
    priced.summary = "Premium geo-replica"
    return priced


# ── Log Analytics / Application Insights ─────────────────────────────────

def price_log_analytics(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Log Analytics"
    props = resource.properties
    sku = get_ci(get_ci(props, "sku") or {}, "name") or "PerGB2018"
    retention = get_ci(props, "retentionInDays") or 30
    daily = usage.number(resource, "ingestion_gb_per_day")
    summary = f"{sku} · {retention} days retention"
    if is_unknown(sku):
        return _unknown(resource, service, "Workspace SKU unresolved")
    if str(sku).lower() == "capacityreservation":
        return _unknown(resource, service, "Commitment tiers are not priced yet", summary)
    if daily is None:
        return _unknown(resource, service, "Ingestion volume unknown; set ingestion_gb_per_day in cost-policy usage",
                        summary)
    gb_day, basis = daily
    try:
        items = _items(book, serviceName="Log Analytics", armRegionName=resource.location, priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), summary)
    ingest = select(items, resource.location, lambda i: "data ingestion" in words(i) and has_any(
        words(i), "pay-as-you-go", "analytics logs") and not has_any(
        words(i), "basic", "auxiliary", "commitment", "free", "search", "restore", "archive", "dedicated"))
    if ingest is None:
        return _unknown(resource, service, "No unique Analytics Logs ingestion meter", summary)
    gb_month = gb_day * DAYS_PER_MONTH
    components = [Component("Analytics Logs ingestion", gb_month, "GB", per_unit(ingest), ingest.get("meterName", ""),
                            basis)]
    retention = int(retention) if isinstance(retention, (int, float)) else 30
    if retention > 31:
        keep = select(items, resource.location, lambda i: "data retention" in words(i) and not has_any(
            words(i), "basic", "auxiliary", "archive", "long-term", "free"))
        if keep is not None:
            stored = gb_day * Decimal(retention - 31)
            components.append(Component(f"Retention beyond 31 days ({retention - 31} days)", stored, "GB-month",
                                        per_unit(keep), keep.get("meterName", ""), basis))
    total = sum((c.monthly for c in components), D0)
    return Priced(resource, basis, monthly=total, components=components, service=service,
                  summary=summary + f" · {_fmt(gb_day)} GB/day",
                  note="The 5 GB/month free allowance per billing account is not applied.",
                  assumptions=[f"{resource.module}: {gb_day} GB/day ingestion"])


def price_app_insights(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    workspace = get_ci(resource.properties, "WorkspaceResourceId")
    if workspace:
        return Priced(resource, FREE, monthly=D0, service="Application Insights",
                      summary="workspace-based", note="Telemetry is billed as Log Analytics ingestion")
    return _unknown(resource, "Application Insights", "Classic Application Insights is billed per GB ingested")


# ── Key Vault ────────────────────────────────────────────────────────────

def price_key_vault(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Key Vault"
    sku = get_ci(get_ci(resource.properties, "sku") or {}, "name") or "standard"
    ops = usage.number(resource, "operations_per_month")
    if ops is None:
        return _unknown(resource, service, "Billed per 10K operations; set operations_per_month in cost-policy usage",
                        str(sku))
    count, basis = ops
    try:
        items = _items(book, serviceName="Key Vault", armRegionName=resource.location, priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), str(sku))
    item = select(items, resource.location, lambda i: str(i.get("meterName", "")).lower() == "operations"
                  and str(i.get("skuName", "")).lower() == str(sku).lower())
    if item is None:
        return _unknown(resource, service, "No unique Key Vault operations meter", str(sku))
    comp = Component("Operations", count, "operations", per_unit(item), item.get("meterName", ""), basis)
    return Priced(resource, basis, monthly=comp.monthly, components=[comp], service=service,
                  summary=f"{sku} · {_fmt(count)} ops/mo")


# ── AI services ──────────────────────────────────────────────────────────

def price_cognitive_account(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    kind = (resource.kind or "").lower()
    sku = str(get_ci(resource.sku, "name") or "")
    service = {"speechservices": "AI Speech", "openai": "Foundry", "aiservices": "Foundry"}.get(kind, "AI services")
    if sku.upper() == "F0":
        return Priced(resource, FREE, monthly=D0, service=service, summary=f"{resource.kind} F0", note="Free tier")
    if kind in ("openai", "aiservices"):
        return Priced(resource, FREE, monthly=D0, service=service, summary=f"{resource.kind} {sku}",
                      note="No fixed fee; model usage is priced on each deployment")
    override = _override(resource, usage, service)
    if override:
        return override
    return _unknown(resource, service, f"{resource.kind or 'Account'} {sku} is billed per request or audio hour; "
                    "set monthly (an owner estimate) in cost-policy usage",
                    f"{resource.kind} {sku}".strip())


def _deployment_variant(sku_name: str) -> str:
    name = sku_name.lower().replace("-", "")
    if "datazone" in name:
        return "Data Zone"
    if "global" in name:
        return "Global"
    return "Regional"


def price_cognitive_deployment(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Foundry models"
    sku_name = str(get_ci(resource.sku, "name") or "")
    capacity = get_ci(resource.sku, "capacity")
    model = get_ci(resource.properties, "model") or {}
    model_name = str(get_ci(model, "name") or "") if isinstance(model, dict) else ""
    summary = f"{model_name or 'model'} · {sku_name} · capacity {capacity}"
    if not sku_name or contains_unknown(model):
        return _unknown(resource, service, "Model deployment unresolved")
    variant = _deployment_variant(sku_name)
    if "provisioned" in sku_name.lower():
        if not isinstance(capacity, int) or capacity <= 0:
            return _unknown(resource, service, "PTU capacity unresolved", summary)
        try:
            items = _items(book, serviceName="Foundry Models", armRegionName=resource.location,
                           priceType="Consumption", productName="Azure OpenAI")
        except PriceLookupError as exc:
            return _unknown(resource, service, str(exc), summary)
        item = select(items, resource.location, lambda i: i.get("meterName") == f"Provisioned Managed {variant} Unit")
        if item is None:
            return _unknown(resource, service, f"No unique Provisioned Managed {variant} meter", summary)
        comp = Component(f"{capacity} PTU", HOURS_PER_MONTH * capacity, "PTU-hours", per_unit(item),
                         item.get("meterName", ""))
        return Priced(resource, EXACT, monthly=comp.monthly, components=[comp], service=service, summary=summary,
                      note="Hourly PTU rate; monthly or yearly PTU reservations are cheaper.")
    tokens_in = usage.number(resource, "input_tokens_per_day")
    tokens_out = usage.number(resource, "output_tokens_per_day")
    if not tokens_in and not tokens_out:
        return _unknown(resource, service,
                        f"Pay-per-token: capacity {capacity}K TPM is a rate limit, not a cost; "
                        "set input_tokens_per_day and output_tokens_per_day in cost-policy usage", summary)
    try:
        items = _items(book, serviceName="Foundry Models", armRegionName=resource.location, priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), summary)
    model_key = re.sub(r"[^a-z0-9.]", "", model_name.lower())

    def meter_for(direction: str):
        def pred(item):
            meter = str(item.get("meterName", "")).lower()
            flat = re.sub(r"[^a-z0-9.]", "", meter)
            if model_key not in flat or has_any(meter, "cached", "batch", "fine", "training", "hosting", "realtime",
                                                 "audio", "image", "priority"):
                return False
            if direction == "in" and not has_any(meter, " inp", "input"):
                return False
            if direction == "out" and not has_any(meter, " outp", "output"):
                return False
            text = words(item)
            if variant == "Global":
                return "glbl" in flat or "global" in text
            if variant == "Data Zone":
                return "dzone" in flat or "data zone" in text or "datazone" in flat
            return not has_any(text, "global", "glbl", "data zone", "dzone")
        return select(items, resource.location, pred)

    model_words = re.sub(r"[-_]+", " ", model_name.lower()).strip()
    variant_words = {"Global": ("glbl", "global", "gl"), "Data Zone": ("data zone", "dzone", "dz"),
                     "Regional": ("regnl", "regional", "rg")}[variant]
    # GPT-5 family meters drop the "gpt" prefix: "5.4 inp Gl 1M Tokens" / "5.4 opt Gl 1M Tokens".
    model_forms = {model_words, re.sub(r"^gpt\s+", "", model_words)}

    def exact_meter(direction: str):
        tokens = ("inp",) if direction == "in" else ("outp", "opt")
        names = {f"{m} {t} {v} {suffix}tokens" for m in model_forms for t in tokens for v in variant_words
                 for suffix in ("", "1m ")}
        return select(items, resource.location, lambda i: " ".join(str(i.get("meterName", "")).lower().split()) in names)

    components, basis = [], ASSUMED
    for direction, found, label in (("in", tokens_in, "Input tokens"), ("out", tokens_out, "Output tokens")):
        if not found:
            continue
        item = exact_meter(direction) or meter_for(direction)
        if item is None:
            return _unknown(resource, service, f"No unique {variant} {direction}put token meter for {model_name}",
                            summary)
        per_day, b = found
        basis = OBSERVED if b == OBSERVED and basis != ASSUMED else b
        components.append(Component(label, per_day * DAYS_PER_MONTH, "tokens", per_unit(item),
                                    item.get("meterName", ""), b))
    total = sum((c.monthly for c in components), D0)
    return Priced(resource, basis, monthly=total, components=components, service=service, summary=summary,
                  assumptions=[f"{resource.module}: {c.label.lower()} {_fmt(c.quantity / DAYS_PER_MONTH)}/day"
                               for c in components])


# ── Cosmos DB ────────────────────────────────────────────────────────────

def price_cosmos_account(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    caps = get_ci(resource.properties, "capabilities") or []
    names = {str(get_ci(c, "name", "")).lower() for c in caps if isinstance(c, dict)}
    override = _override(resource, usage, "Cosmos DB")
    if override:
        return override
    if "enableserverless" in names:
        return _unknown(resource, "Cosmos DB", "Serverless: billed per request unit consumed and GB stored; set monthly (an owner estimate) "
                        "in cost-policy usage",
                        "serverless")
    return Priced(resource, FREE, monthly=D0, service="Cosmos DB", summary="provisioned account",
                  note="Throughput is priced on databases/containers; storage is usage-based")


def price_cosmos_throughput(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "Cosmos DB"
    opts =get_ci(resource.properties, "options") or {}
    throughput = get_ci(opts, "throughput") if isinstance(opts, dict) else None
    autoscale = get_ci(get_ci(opts, "autoscaleSettings") or {}, "maxThroughput") if isinstance(opts, dict) else None
    if not throughput and not autoscale:
        return Priced(resource, FREE, monthly=D0, service=service, summary="shared or serverless throughput",
                      note="No dedicated throughput on this resource")
    if contains_unknown([throughput, autoscale]):
        return _unknown(resource, service, "Throughput unresolved")
    try:
        items = _items(book, serviceName="Azure Cosmos DB", armRegionName=resource.location, priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc))
    item = select(items, resource.location, lambda i: str(i.get("meterName", "")).lower() == "100 ru/s"
                  and not has_any(words(i), "multi", "reserved", "autoscale", "free", "serverless"))
    if item is None:
        return _unknown(resource, service, "No unique provisioned throughput meter",
                        f"autoscale max {autoscale} RU/s" if autoscale else f"{throughput} RU/s")
    if autoscale:
        # Autoscale is billed per hour at the highest RU/s reached, at 1.5x the standard rate.
        rate = per_unit(item) * Decimal("1.5")
        high = Decimal(int(autoscale)) / 100 * HOURS_PER_MONTH * rate
        return Priced(resource, ASSUMED, monthly=high, low=high / 10, high=high, service=service,
                      components=[Component(f"autoscale up to {autoscale} RU/s", Decimal(int(autoscale)) / 100 *
                                            HOURS_PER_MONTH, "100 RU/s-hours", rate, item.get("meterName", "") +
                                            " × 1.5 (autoscale)")],
                      summary=f"autoscale 10%–100% of {autoscale} RU/s",
                      note="Billed at the highest RU/s reached each hour; low end is 10% of max. Single region.")
    comp = Component(f"{throughput} RU/s", Decimal(int(throughput)) / 100 * HOURS_PER_MONTH, "100 RU/s-hours",
                     per_unit(item), item.get("meterName", ""))
    return Priced(resource, EXACT, monthly=comp.monthly, components=[comp], service=service,
                  summary=f"{throughput} RU/s provisioned", note="Single write region; storage is usage-based.")


# ── Classic compute and storage (ported from the original checker) ───────

def _vm_windows(props: dict) -> bool:
    storage = get_ci(props, "storageProfile") if isinstance(props, dict) else None
    storage = storage if isinstance(storage, dict) else {}
    os_disk = get_ci(storage, "osDisk")
    image = get_ci(storage, "imageReference")
    publisher = str(get_ci(image, "publisher", "") if isinstance(image, dict) else "").lower()
    return (str(props.get("_os", "")).lower() == "windows"
            or (isinstance(os_disk, dict) and str(get_ci(os_disk, "osType", "")).lower() == "windows")
            or publisher in ("microsoftwindowsserver", "microsoftwindowsdesktop", "microsoftsqlserver"))


def _vm_compute(resource: Resource, book: PriceBook, size: Any, windows: bool) -> Priced:
    service = "Virtual Machines"
    if not isinstance(size, str) or not size:
        return _unknown(resource, service, "VM size unresolved")
    try:
        items = _items(book, serviceName="Virtual Machines", armRegionName=resource.location, armSkuName=size,
                       priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), size)
    item = select(items, resource.location, lambda i: str(i.get("unitOfMeasure", "")).lower() == "1 hour"
                  and ("windows" in words(i)) == windows and not has_any(words(i), "spot", "low priority", "promo",
                                                                         "cloud services", "dedicated host"))
    if item is None:
        return _unknown(resource, service, f"No unique {'Windows' if windows else 'Linux'} meter for {size}", size)
    comp = Component(size, HOURS_PER_MONTH, "hours", per_unit(item), item.get("meterName", ""))
    return Priced(resource, EXACT, monthly=comp.monthly, components=[comp], service=service,
                  summary=f"{size} · {'Windows' if windows else 'Linux'}",
                  commitments=_vm_commitments(resource, book, size, item, windows))


def _vm_commitments(resource: Resource, book: PriceBook, size: str, item: dict, windows: bool) -> dict[str, Decimal]:
    """Monthly compute cost of one VM under savings plans (any OS) and reservations (Linux rate)."""
    out: dict[str, Decimal] = {}
    for plan in item.get("savingsPlan") or []:
        term = {"1 Year": "1y", "3 Years": "3y"}.get(str(plan.get("term")))
        try:
            rate = Decimal(str(plan.get("retailPrice", plan.get("unitPrice"))))
        except Exception:
            continue
        if term and rate > 0:
            out[f"savings_plan_{term}"] = rate * HOURS_PER_MONTH
    if windows:
        return out  # Windows reservations cover compute only; the licence stays pay-as-you-go
    try:
        reserved = book.items({"serviceName": "Virtual Machines", "armRegionName": resource.location,
                               "armSkuName": size, "priceType": "Reservation"})
    except PriceLookupError:
        return out
    for term, months in (("1 Year", 12), ("3 Years", 36)):
        hits = [i for i in reserved if i.get("reservationTerm") == term and "windows" not in words(i)
                and str(i.get("armRegionName", "")).lower() in (resource.location.lower(), "")]
        prices = {Decimal(str(i["retailPrice"])) for i in hits}
        if len(prices) == 1:
            out[f"reservation_{'1y' if months == 12 else '3y'}"] = prices.pop() / months
    return out


def _scale_commitments(priced: Priced, count: int | Decimal, extra: Decimal = D0) -> dict[str, Decimal]:
    return {k: v * count + extra for k, v in priced.commitments.items()}


def _managed_disks(resource: Resource, book: PriceBook, usage: Usage, storage: Any) -> tuple[list[Component], list[str]]:
    """OS and empty data disks declared inline on a VM, priced with the managed-disk catalog entry."""
    if not isinstance(storage, dict):
        return [], []
    entry = catalog.builtin().get("microsoft.compute/disks")
    disks = []
    os_disk = get_ci(storage, "osDisk")
    if isinstance(os_disk, dict):
        disks.append(("OS disk", os_disk, 30))
    for i, d in enumerate(get_ci(storage, "dataDisks") or []):
        if isinstance(d, dict) and str(get_ci(d, "createOption", "Empty")).lower() == "empty":
            disks.append((f"Data disk {i + 1}", d, None))
    components, notes = [], []
    for label, disk, default_size in disks:
        managed = get_ci(disk, "managedDisk") or {}
        sku = get_ci(managed, "storageAccountType") if isinstance(managed, dict) else None
        size = get_ci(disk, "diskSizeGB", default_size)
        if entry is None or not sku or size is None or contains_unknown([sku, size]):
            notes.append(f"{label.lower()} size or type unresolved")
            continue
        stub = Resource(resource.address, "microsoft.compute/disks", resource.name, resource.module, resource.location,
                        sku={"name": sku}, properties={"diskSizeGB": size})
        priced = catalog.price_entry(entry, stub, book, usage)
        if priced.monthly is None:
            notes.append(f"{label.lower()}: {priced.note}")
            continue
        for c in priced.components:
            components.append(Component(f"{label} ({priced.summary.split(' · ')[0]})", c.quantity, c.unit,
                                        c.unit_price, c.meter))
    return components, notes


def price_vm(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    props = resource.properties
    size = get_ci(get_ci(props, "hardwareProfile") or {}, "vmSize")
    windows = _vm_windows(props)
    priced = _vm_compute(resource, book, size, windows)
    if priced.monthly is None:
        return priced
    disks, notes = _managed_disks(resource, book, usage, get_ci(props, "storageProfile"))
    priced.components += disks
    priced.monthly = sum((c.monthly for c in priced.components), D0)
    priced.commitments = _scale_commitments(priced, 1, sum((c.monthly for c in disks), D0))
    priced.note = "Networking and attached existing disks are separate."
    if not disks and not notes:
        priced.note = "Compute only: disks, networking and licences are separate."
    if notes:
        priced.note += " Not included: " + "; ".join(notes) + "."
    return priced


def price_vm_scale_set(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    sku = resource.sku or {}
    count = get_ci(sku, "capacity", 1)
    profile = get_ci(resource.properties, "virtualMachineProfile")
    profile = profile if isinstance(profile, dict) else {}
    if is_unknown(count) or not isinstance(count, int):
        return _unknown(resource, "Virtual Machine Scale Sets", "Instance count unresolved")
    one = _vm_compute(resource, book, get_ci(sku, "name"), _vm_windows(profile))
    if one.monthly is None:
        one.service = "Virtual Machine Scale Sets"
        return one
    disks, notes = _managed_disks(resource, book, usage, get_ci(profile, "storageProfile"))
    per_instance = one.components + disks
    components = [Component(f"{c.label} × {count}", c.quantity * count, c.unit, c.unit_price, c.meter)
                  for c in per_instance]
    total = sum((c.monthly for c in components), D0)
    commitments = _scale_commitments(one, count, sum((c.monthly for c in disks), D0) * count)
    note = "Autoscale above the configured capacity is usage-based."
    if notes:
        note += " Not included: " + "; ".join(notes) + "."
    return Priced(resource, EXACT, monthly=total, components=components, service="Virtual Machine Scale Sets",
                  summary=f"{one.summary} × {count} instances", note=note, commitments=commitments)


def _pool_count(pool: dict) -> tuple[Any, Any]:
    if get_ci(pool, "enableAutoScaling") is True:
        return get_ci(pool, "minCount", 1), get_ci(pool, "maxCount", get_ci(pool, "minCount", 1))
    count = get_ci(pool, "count", 1)
    return count, count


def _price_pools(resource: Resource, book: PriceBook,
                 pools: list[dict]) -> tuple[list[Component], Decimal, Decimal, list[str], dict[str, Decimal]]:
    components, low, high, notes = [], D0, D0, []
    commitments: dict[str, Decimal] | None = None
    for pool in pools:
        name = get_ci(pool, "name", "pool")
        lo, hi = _pool_count(pool)
        size = get_ci(pool, "vmSize")
        if contains_unknown([lo, hi, size]) or not isinstance(lo, int) or not isinstance(hi, int):
            notes.append(f"node pool {name}: size or node count unresolved")
            continue
        node = _vm_compute(resource, book, size, str(get_ci(pool, "osType", "Linux")).lower() == "windows")
        if node.monthly is None:
            notes.append(f"node pool {name}: {node.note}")
            continue
        rate = node.components[0].unit_price
        components.append(Component(f"Node pool {name}: {size} × {lo}" + (f" (autoscale to {hi})" if hi != lo else ""),
                                    HOURS_PER_MONTH * lo, "node-hours", rate, node.components[0].meter))
        low += node.monthly * lo
        high += node.monthly * hi
        # A commitment option counts only when every node pool has it (minimum node counts).
        mine = _scale_commitments(node, lo)
        commitments = mine if commitments is None else {k: v + mine[k] for k, v in commitments.items() if k in mine}
    return components, low, high, notes, commitments or {}


def price_aks(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "AKS"
    props = resource.properties
    tier = str(get_ci(resource.sku, "tier", "Free") or "Free")
    if str(get_ci(resource.sku, "name", "")).lower() == "automatic":
        return _unknown(resource, service, "AKS Automatic is billed per pod resource; not priced yet", "Automatic")
    pools = [p for p in (get_ci(props, "agentPoolProfiles") or []) if isinstance(p, dict)]
    components, low, high, notes, commitments = _price_pools(resource, book, pools)
    fixed = D0
    if tier.lower() in ("standard", "premium"):
        try:
            items = _items(book, serviceName="Azure Kubernetes Service", armRegionName=resource.location,
                           priceType="Consumption")
        except PriceLookupError as exc:
            return _unknown(resource, service, str(exc), tier)
        meters = [("Uptime SLA (control plane)", "standard uptime sla")]
        if tier.lower() == "premium":
            meters.append(("Long-term support", "standard long term support"))
        for label, meter in meters:
            item = select(items, resource.location, lambda i, m=meter: str(i.get("meterName", "")).lower() == m)
            if item is None:
                return _unknown(resource, service, f"No unique AKS {label} meter", tier)
            comp = Component(label, HOURS_PER_MONTH, "hours", per_unit(item), item.get("meterName", ""))
            components.append(comp)
            low += comp.monthly
            high += comp.monthly
            fixed += comp.monthly
    if not components:
        return _unknown(resource, service, "; ".join(notes) or "No node pools declared on the cluster", tier)
    point = sum((c.monthly for c in components), D0)
    note = "Node OS disks, load balancers and egress are billed separately."
    if notes:
        note += " Not included: " + "; ".join(notes) + "."
    return Priced(resource, EXACT, monthly=point, low=low, high=high if high > low else None, components=components,
                  service=service, summary=f"{tier} tier · {len(pools)} node pool{'s' if len(pools) != 1 else ''}",
                  note=note, commitments={k: v + fixed for k, v in commitments.items()} if not notes else {})


def price_aks_pool(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    components, low, high, notes, commitments = _price_pools(resource, book,
                                                             [{**resource.properties, "name": resource.name}])
    if not components:
        return _unknown(resource, "AKS", "; ".join(notes) or "Node pool unresolved")
    return Priced(resource, EXACT, monthly=low, low=low, high=high if high > low else None, components=components,
                  service="AKS", summary=components[0].label, commitments=commitments)


def _price_elastic_plan(resource: Resource, book: PriceBook, sku: str, capacity: int,
                        size: tuple[int, Decimal]) -> Priced:
    workflow = sku.startswith("WS")
    service = "Logic Apps Standard" if workflow else "Functions Premium"
    minimum = max(int(get_ci(resource.properties, "minimumElasticInstanceCount", capacity) or capacity), 1) \
        if not workflow else max(capacity, 1)
    try:
        if workflow:
            items = _items(book, serviceName="Logic Apps", armRegionName=resource.location, priceType="Consumption")
            names = ("standard vcpu duration", "standard memory duration")
        else:
            items = _items(book, serviceName="Functions", productName="Premium Functions",
                           armRegionName=resource.location, priceType="Consumption")
            names = ("premium vcpu duration", "premium memory duration")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), sku)
    found = [select(items, resource.location, lambda i, n=n: str(i.get("meterName", "")).lower() == n) for n in names]
    if any(f is None for f in found):
        return _unknown(resource, service, f"No unique {service} vCPU/memory meter", sku)
    vcpu, gib = size
    components = [Component(f"vCPU ({vcpu} × {minimum} instance{'s' if minimum != 1 else ''})",
                            HOURS_PER_MONTH * vcpu * minimum, "vCPU-hours", per_unit(found[0]), found[0]["meterName"]),
                  Component(f"Memory ({_fmt(gib)} GiB × {minimum})", HOURS_PER_MONTH * gib * minimum, "GiB-hours",
                            per_unit(found[1]), found[1]["meterName"])]
    total = sum((c.monthly for c in components), D0)
    return Priced(resource, EXACT, monthly=total, components=components, service=service,
                  summary=f"{sku} · {minimum} always-ready instance{'s' if minimum != 1 else ''}",
                  note="Scale-out above the minimum instances is usage-based.")


def price_app_service_plan(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    service = "App Service"
    sku = get_ci(resource.sku, "name")
    capacity = get_ci(resource.sku, "capacity", 1) or 1
    linux = get_ci(resource.properties, "reserved") is True or str(resource.kind).lower().find("linux") >= 0
    if not isinstance(sku, str) or not isinstance(capacity, int):
        return _unknown(resource, service, "Plan SKU or worker count unresolved")
    if sku.upper() in ("F1", "FREE"):
        return Priced(resource, FREE, monthly=D0, service=service, summary=sku, note="Free tier")
    sizes = {"EP1": (1, Decimal("3.5")), "EP2": (2, Decimal(7)), "EP3": (4, Decimal(14)),
             "WS1": (1, Decimal("3.5")), "WS2": (2, Decimal(7)), "WS3": (4, Decimal(14))}
    if sku.upper() in sizes:
        return _price_elastic_plan(resource, book, sku.upper(), capacity, sizes[sku.upper()])
    if sku.upper() in ("Y1", "FC1", "DYNAMIC", "FLEXCONSUMPTION"):
        override = _override(resource, usage, "Functions")
        return override or _unknown(resource, "Functions", "Consumption plans are billed per execution and GB-second; "
                                    "set monthly (an owner estimate) in cost-policy usage", sku)
    try:
        items = _items(book, serviceName="Azure App Service", armRegionName=resource.location, priceType="Consumption")
    except PriceLookupError as exc:
        return _unknown(resource, service, str(exc), sku)
    key = re.sub(r"\W", "", sku).lower()
    item = select(items, resource.location, lambda i: str(i.get("unitOfMeasure", "")).lower() == "1 hour"
                  and re.sub(r"\W", "", str(i.get("meterName", ""))).lower().startswith(key + "app")
                  and ("linux" in str(i.get("productName", "")).lower()) == linux)
    if item is None:
        return _unknown(resource, service, f"No unique meter for {sku} ({'Linux' if linux else 'Windows'})", sku)
    comp = Component(f"{sku} × {capacity}", HOURS_PER_MONTH * capacity, "instance-hours", per_unit(item),
                     item.get("meterName", ""))
    return Priced(resource, EXACT, monthly=comp.monthly, components=[comp], service=service,
                  summary=f"{sku} × {capacity} · {'Linux' if linux else 'Windows'}")


PRICERS: dict[str, Callable[[Resource, PriceBook, Usage], Priced]] = {
    "microsoft.app/containerapps": price_container_app,
    "microsoft.app/jobs": price_container_app_job,
    "microsoft.app/managedenvironments": price_managed_environment,
    "microsoft.containerregistry/registries": price_container_registry,
    "microsoft.containerregistry/registries/replications": price_registry_replication,
    "microsoft.operationalinsights/workspaces": price_log_analytics,
    "microsoft.insights/components": price_app_insights,
    "microsoft.keyvault/vaults": price_key_vault,
    "microsoft.cognitiveservices/accounts": price_cognitive_account,
    "microsoft.cognitiveservices/accounts/deployments": price_cognitive_deployment,
    "microsoft.documentdb/databaseaccounts": price_cosmos_account,
    "microsoft.documentdb/databaseaccounts/sqldatabases": price_cosmos_throughput,
    "microsoft.documentdb/databaseaccounts/sqldatabases/containers": price_cosmos_throughput,
    "microsoft.compute/virtualmachines": price_vm,
    "microsoft.compute/virtualmachinescalesets": price_vm_scale_set,
    "microsoft.containerservice/managedclusters": price_aks,
    "microsoft.containerservice/managedclusters/agentpools": price_aks_pool,
    "microsoft.web/serverfarms": price_app_service_plan,
}


def price(resource: Resource, book: PriceBook, usage: Usage) -> Priced:
    if resource.type.startswith("microsoft.graph/"):
        return Priced(resource, FREE, monthly=D0, service="No direct charge",
                      summary="Microsoft Entra object (app, service principal or grant)")
    if resource.type in FREE_TYPES:
        return Priced(resource, FREE, monthly=D0, service="No direct charge", summary=FREE_TYPES[resource.type])
    for prefix, label in FREE_PREFIXES.items():
        if resource.type.startswith(prefix):
            return Priced(resource, FREE, monthly=D0, service="No direct charge", summary=label)
    unresolved = resource.properties.get("_unresolved") if isinstance(resource.properties, dict) else None
    if is_unknown(unresolved):  # a resolver could not map the source without guessing (Terraform HCL mode)
        return _unknown(resource, resource.short_type, unresolved.reason)
    pricer = PRICERS.get(resource.type)
    entry = catalog.builtin().get(resource.type) if pricer is None else None
    if entry is not None:
        override = _override(resource, usage, entry.service)
        priced = override or catalog.price_entry(entry, resource, book, usage)
        if resource.conditional_unknown:
            priced.note = (priced.note + " " if priced.note else "") + "Deployment condition could not be evaluated."
        return priced
    if pricer is None:
        override = _override(resource, usage, resource.short_type)
        if override:
            return override
        return _unknown(resource, resource.short_type, "Resource type not priced by Preflight yet; "
                        "set monthly (an owner estimate) in cost-policy usage")
    priced = pricer(resource, book, usage)
    if resource.conditional_unknown:
        priced.note = (priced.note + " " if priced.note else "") + "Deployment condition could not be evaluated."
    return priced
