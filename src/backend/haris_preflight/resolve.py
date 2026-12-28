"""Turn ARM templates (compiled Bicep) and Terraform plans into Resources."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .arm_eval import Context, Unknown, evaluate, get_ci, is_unknown
from .model import Resource, normalize_region

_AZD_VAR = re.compile(r"^\$\{([A-Za-z0-9_]+)(?:=([^}]*))?\}$")


class ResolveError(ValueError):
    pass


def compile_bicep(path: Path) -> dict:
    """Compile Bicep with the bicep CLI or `az bicep build`."""
    candidates = []
    if shutil.which("bicep"):
        candidates.append(["bicep", "build", str(path), "--stdout"])
    if shutil.which("az"):
        candidates.append(["az", "bicep", "build", "--file", str(path), "--stdout"])
    if not candidates:
        raise ResolveError("Bicep input needs the bicep CLI or Azure CLI (`az bicep build`)")
    errors = []
    for cmd in candidates:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=300)
            return json.loads(result.stdout)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            errors.append(getattr(exc, "stderr", "") or str(exc))
    raise ResolveError(f"Bicep build failed: {errors[-1].strip()[:500]}")


def load_template(path: Path) -> dict:
    if path.suffix.lower() == ".bicep":
        return compile_bicep(path)
    return json.loads(path.read_text(encoding="utf-8"))


def load_parameter_values(path: Path | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Read an ARM parameters file. azd `${VAR=default}` placeholders use their default."""
    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    values: dict[str, Any] = {}
    for name, entry in (data.get("parameters") or {}).items():
        if not isinstance(entry, dict):
            continue
        if "reference" in entry:
            values[name] = Unknown(f"parameter {name} comes from Key Vault")
            continue
        values[name] = _substitute_azd(entry.get("value"), env or {})
    return values


def _substitute_azd(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, str):
        match = _AZD_VAR.match(value.strip())
        if match:
            name, default = match.groups()
            if name in env:
                return env[name]
            if default is not None:
                return default
            return Unknown(f"azd variable {name} not set")
        return value
    if isinstance(value, dict):
        return {k: _substitute_azd(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_azd(v, env) for v in value]
    return value


# ── ARM ──────────────────────────────────────────────────────────────────

class _Collector:
    def __init__(self, file: str):
        self.file = file
        self.resources: list[Resource] = []
        self.notes: list[str] = []
        self.skipped_by_condition = 0


def resolve_arm(template: dict, parameters: dict[str, Any] | None = None, region: str = "eastus2",
                file: str = "") -> tuple[list[Resource], list[str]]:
    """Return the resources a template would deploy, with notes on what could not be resolved."""
    if not isinstance(template, dict) or not isinstance(template.get("resources"), (list, dict)):
        raise ResolveError("Expected an ARM template with a resources array or symbolic-name map")
    collector = _Collector(file)
    ctx = _template_context(template, parameters or {}, region)
    _walk(template, ctx, (), collector, conditional=False)
    if collector.skipped_by_condition:
        collector.notes.append(f"{collector.skipped_by_condition} resource(s) skipped because their condition is false")
    return collector.resources, collector.notes


def _template_context(template: dict, supplied: dict[str, Any], region: str) -> Context:
    functions = {}
    for ns in template.get("functions") or []:
        if isinstance(ns, dict) and ns.get("namespace"):
            functions[ns["namespace"]] = ns.get("members") or {}
    ctx = Context(parameters={}, variable_defs=template.get("variables") or {}, functions=functions,
                  region=region)
    definitions = template.get("definitions") or {}
    for name, definition in (template.get("parameters") or {}).items():
        ref = definition.get("$ref") if isinstance(definition, dict) else None
        if isinstance(ref, str) and ref.startswith("#/definitions/"):
            target = definitions.get(ref.rsplit("/", 1)[-1])
            if isinstance(target, dict):
                definition = {**target, **{k: v for k, v in definition.items() if k != "$ref"}}
        value = get_ci(supplied, name, _MISSING)
        if value is _MISSING:
            if isinstance(definition, dict) and "defaultValue" in definition:
                value = evaluate(definition["defaultValue"], ctx)
            elif isinstance(definition, dict) and definition.get("nullable"):
                value = None
            else:
                value = Unknown(f"parameter {name} has no value")
        ctx.parameters[name] = value
    # resourceGroup().location follows the template's location parameter when known.
    location = get_ci(ctx.parameters, "location")
    if isinstance(location, str) and location:
        ctx.region = normalize_region(location)
    return ctx


_MISSING = object()


def _entries(resources):
    if isinstance(resources, dict):
        return list(resources.items())
    return [(None, item) for item in resources]


def _walk(template: dict, ctx: Context, path: tuple, out: _Collector, conditional: bool) -> None:
    for symbolic, item in _entries(template.get("resources") or []):
        if not isinstance(item, dict) or item.get("existing") is True:
            continue
        copy = item.get("copy")
        if isinstance(copy, dict):
            count = evaluate(copy.get("count"), ctx)
            if is_unknown(count):
                out.notes.append(f"{symbolic or item.get('type')}: copy count unknown, counted once")
                _walk_one(symbolic, item, ctx, path, out, conditional=True, index=None)
                continue
            for i in range(int(count)):
                loop_ctx = ctx.child(copy_index={**ctx.copy_index, copy.get("name"): i})
                _walk_one(symbolic, item, loop_ctx, path, out, conditional, index=i)
        else:
            _walk_one(symbolic, item, ctx, path, out, conditional, index=None)


def _walk_one(symbolic, item, ctx, path, out, conditional, index):
    condition = item.get("condition", True)
    if condition is not True:
        value = evaluate(condition, ctx)
        if value is False or value is None:
            out.skipped_by_condition += 1
            return
        if is_unknown(value):
            conditional = True
    rtype = str(item.get("type", "")).lower().split("@", 1)[0]  # extension types carry "@v1.0"
    name = evaluate(item.get("name"), ctx)
    label = symbolic or (name if isinstance(name, str) else rtype.split("/")[-1])
    if index is not None:
        label = f"{label}[{index}]"
    here = path + (label,)

    if rtype == "microsoft.resources/deployments":
        _walk_deployment(item, ctx, here, out, conditional)
        return

    location = evaluate(item.get("location"), ctx) if "location" in item else ctx.region
    sku = evaluate(item.get("sku") or {}, ctx)
    kind = evaluate(item.get("kind", ""), ctx)
    props = evaluate(item.get("properties") or {}, ctx)
    tags = evaluate(item["tags"], ctx) if "tags" in item else None
    out.resources.append(Resource(
        address="/".join(here),
        type=rtype,
        name=name if isinstance(name, str) else f"<{label}>",
        module=here[0],
        location=normalize_region(location) if isinstance(location, str) else ctx.region,
        sku=sku if isinstance(sku, dict) else {},
        kind=kind if isinstance(kind, str) else "",
        properties=props if isinstance(props, dict) else {},
        conditional_unknown=conditional,
        tags=tags,
        file=out.file,
    ))
    # Language v1 child resources nested inside a resource.
    for child in item.get("resources") or []:
        if isinstance(child, dict):
            child = dict(child)
            ctype = str(child.get("type", ""))
            if "/" not in ctype or not ctype.lower().startswith("microsoft."):
                child["type"] = f"{rtype}/{ctype}"
            _walk({"resources": [child]}, ctx, here, out, conditional)


def _walk_deployment(item, ctx, here, out, conditional):
    props = item.get("properties") or {}
    nested = props.get("template")
    if not isinstance(nested, dict):
        out.notes.append(f"{here[-1]}: linked or external template not expanded")
        return
    scope = str((props.get("expressionEvaluationOptions") or {}).get("scope", "outer")).lower()
    if scope == "inner":
        supplied = {}
        for name, entry in (props.get("parameters") or {}).items():
            if isinstance(entry, dict) and "value" in entry:
                supplied[name] = evaluate(entry["value"], ctx)
            elif isinstance(entry, dict) and "reference" in entry:
                supplied[name] = Unknown(f"parameter {name} comes from Key Vault")
        inner = _template_context(nested, supplied, ctx.region)
        inner.deployment_name = here[-1]
        _walk(nested, inner, here, out, conditional)
    else:
        _walk(nested, ctx, here, out, conditional)


# ── Terraform ────────────────────────────────────────────────────────────

def _first(value):
    if isinstance(value, list):
        return value[0] if value else {}
    return value or {}


def _tf_to_arm(tf_type: str, a: dict) -> tuple[str, dict, str, dict] | None:
    """Map an azurerm resource to the ARM shape the pricers understand."""
    if tf_type in ("azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine", "azurerm_virtual_machine"):
        os_type = "windows" if tf_type == "azurerm_windows_virtual_machine" else "linux"
        return ("microsoft.compute/virtualmachines", {}, "",
                {"hardwareProfile": {"vmSize": a.get("size") or a.get("vm_size")}, "_os": os_type})
    if tf_type in ("azurerm_service_plan", "azurerm_app_service_plan"):
        sku = _first(a.get("sku"))
        name = a.get("sku_name") or sku.get("size")
        os_type = str(a.get("os_type") or "").lower()
        return ("microsoft.web/serverfarms", {"name": name, "capacity": a.get("worker_count", 1)}, "",
                {"reserved": os_type == "linux", "_os": os_type})
    if tf_type == "azurerm_storage_account":
        return ("microsoft.storage/storageaccounts",
                {"name": f"{a.get('account_tier', '')}_{a.get('account_replication_type', '')}"},
                a.get("account_kind") or "StorageV2",
                {"accessTier": a.get("access_tier", "Hot"), "isHnsEnabled": bool(a.get("is_hns_enabled"))})
    if tf_type == "azurerm_cognitive_deployment":
        sku, model = _first(a.get("sku")), _first(a.get("model"))
        return ("microsoft.cognitiveservices/accounts/deployments",
                {"name": sku.get("name"), "capacity": sku.get("capacity")}, "",
                {"model": {"name": model.get("name"), "version": model.get("version")}})
    if tf_type == "azurerm_cognitive_account":
        return ("microsoft.cognitiveservices/accounts", {"name": a.get("sku_name")}, a.get("kind", ""), {})
    if tf_type == "azurerm_container_app":
        template = _first(a.get("template"))
        containers = [{"name": c.get("name"), "resources": {"cpu": c.get("cpu"), "memory": c.get("memory")}}
                      for c in template.get("container") or []]
        return ("microsoft.app/containerapps", {}, "",
                {"workloadProfileName": a.get("workload_profile_name") or "Consumption",
                 "template": {"containers": containers,
                              "scale": {"minReplicas": template.get("min_replicas", 0),
                                        "maxReplicas": template.get("max_replicas", 10)}}})
    if tf_type == "azurerm_container_registry":
        return ("microsoft.containerregistry/registries", {"name": a.get("sku")}, "", {})
    if tf_type == "azurerm_log_analytics_workspace":
        return ("microsoft.operationalinsights/workspaces", {}, "",
                {"sku": {"name": a.get("sku")}, "retentionInDays": a.get("retention_in_days"),
                 "workspaceCapping": {"dailyQuotaGb": a.get("daily_quota_gb")}})
    if tf_type == "azurerm_application_insights":
        return ("microsoft.insights/components", {}, "web", {"WorkspaceResourceId": a.get("workspace_id")})
    if tf_type == "azurerm_key_vault":
        return ("microsoft.keyvault/vaults", {}, "", {"sku": {"name": a.get("sku_name")}})
    if tf_type == "azurerm_cosmosdb_account":
        caps = [{"name": c.get("name")} for c in a.get("capabilities") or []]
        return ("microsoft.documentdb/databaseaccounts", {}, "", {"capabilities": caps})
    if tf_type == "azurerm_container_app_environment":
        return ("microsoft.app/managedenvironments", {}, "", {})
    return _tf_networking(tf_type, a) or _tf_data(tf_type, a)


_PG_TIERS = {"B": "Burstable", "GP": "GeneralPurpose", "MO": "MemoryOptimized"}


def _sql_sku(name: str | None) -> dict:
    """'GP_Gen5_2' -> tier/family/capacity; 'S1' -> DTU tier."""
    name = str(name or "")
    parts = name.split("_")
    tiers = {"GP": "GeneralPurpose", "BC": "BusinessCritical", "HS": "Hyperscale"}
    if parts[0] in tiers:
        sku = {"name": name, "tier": tiers[parts[0]], "family": "Gen5"}
        if parts[-1].isdigit():
            sku["capacity"] = int(parts[-1])
        return sku
    dtu = {"B": "Basic", "S": "Standard", "P": "Premium"}.get(name[:1].upper(), "")
    return {"name": "Basic" if name.lower() == "basic" else name, "tier": dtu or name}


def _tf_data(tf_type: str, a: dict) -> tuple[str, dict, str, dict] | None:
    if tf_type == "azurerm_mssql_server":
        return ("microsoft.sql/servers", {}, "", {})
    if tf_type == "azurerm_mssql_database":
        props = {"licenseType": "BasePrice" if a.get("license_type") == "BasePrice" else "LicenseIncluded",
                 "autoPauseDelay": a.get("auto_pause_delay_in_minutes", 60), "minCapacity": a.get("min_capacity")}
        if a.get("max_size_gb"):
            props["maxSizeBytes"] = int(a["max_size_gb"]) * 1073741824
        if a.get("elastic_pool_id"):
            props["elasticPoolId"] = a["elastic_pool_id"]
        return ("microsoft.sql/servers/databases", _sql_sku(a.get("sku_name")), "", props)
    if tf_type == "azurerm_mssql_elasticpool":
        sku = _first(a.get("sku"))
        props = {"licenseType": "BasePrice" if a.get("license_type") == "BasePrice" else "LicenseIncluded"}
        if a.get("max_size_gb"):
            props["maxSizeBytes"] = int(float(a["max_size_gb"]) * 1073741824)
        return ("microsoft.sql/servers/elasticpools",
                {"name": sku.get("name"), "tier": sku.get("tier"), "family": sku.get("family"),
                 "capacity": sku.get("capacity")}, "", props)
    if tf_type == "azurerm_mssql_managed_instance":
        sku = _sql_sku(a.get("sku_name"))
        return ("microsoft.sql/managedinstances", sku, "",
                {"vCores": a.get("vcores"), "storageSizeInGB": a.get("storage_size_in_gb"),
                 "licenseType": a.get("license_type")})
    if tf_type in ("azurerm_postgresql_flexible_server", "azurerm_mysql_flexible_server"):
        prefix, _, size = str(a.get("sku_name") or "").partition("_")
        ha = _first(a.get("high_availability"))
        if tf_type.startswith("azurerm_postgresql"):
            storage_gb = (a.get("storage_mb") or 32768) / 1024
            rtype = "microsoft.dbforpostgresql/flexibleservers"
        else:
            storage_gb = _first(a.get("storage")).get("size_gb") or 20
            rtype = "microsoft.dbformysql/flexibleservers"
        return (rtype, {"name": size, "tier": _PG_TIERS.get(prefix, prefix)}, "",
                {"storage": {"storageSizeGB": storage_gb},
                 "highAvailability": {"mode": ha.get("mode") if ha else "Disabled"}})
    if tf_type == "azurerm_redis_cache":
        return ("microsoft.cache/redis", {}, "",
                {"sku": {"name": a.get("sku_name"), "family": a.get("family"), "capacity": a.get("capacity")},
                 "shardCount": a.get("shard_count") or 1, "replicasPerPrimary": a.get("replicas_per_primary") or 1})
    if tf_type == "azurerm_servicebus_namespace":
        return ("microsoft.servicebus/namespaces", {"name": a.get("sku"), "capacity": a.get("capacity") or 1}, "", {})
    if tf_type == "azurerm_eventhub_namespace":
        return ("microsoft.eventhub/namespaces", {"name": a.get("sku"), "capacity": a.get("capacity") or 1}, "", {})
    if tf_type == "azurerm_eventhub_cluster":
        units = str(a.get("sku_name") or "Dedicated_1").rsplit("_", 1)[-1]
        return ("microsoft.eventhub/clusters", {"name": "Dedicated", "capacity": int(units) if units.isdigit() else 1},
                "", {})
    if tf_type == "azurerm_managed_disk":
        props = {"diskSizeGB": a.get("disk_size_gb")}
        if a.get("tier"):
            props["tier"] = a["tier"]
        return ("microsoft.compute/disks", {"name": a.get("storage_account_type")}, "", props)
    return None


# Terraform types with no charge of their own, mapped to the ARM type the pricer knows is free.
_TF_FREE = {
    "azurerm_resource_group": "microsoft.resources/tags",
    "azurerm_virtual_network": "microsoft.network/virtualnetworks",
    "azurerm_subnet": "microsoft.network/virtualnetworks/subnets",
    "azurerm_network_security_group": "microsoft.network/networksecuritygroups",
    "azurerm_network_security_rule": "microsoft.network/networksecuritygroups",
    "azurerm_subnet_network_security_group_association": "microsoft.network/networksecuritygroups",
    "azurerm_route_table": "microsoft.network/routetables",
    "azurerm_route": "microsoft.network/routetables",
    "azurerm_subnet_route_table_association": "microsoft.network/routetables",
    "azurerm_network_interface": "microsoft.network/networkinterfaces",
    "azurerm_application_security_group": "microsoft.network/applicationsecuritygroups",
    "azurerm_ip_group": "microsoft.network/ipgroups",
    "azurerm_firewall_policy": "microsoft.network/firewallpolicies",
    "azurerm_firewall_policy_rule_collection_group": "microsoft.network/firewallpolicies/rulecollectiongroups",
    "azurerm_local_network_gateway": "microsoft.network/localnetworkgateways",
    "azurerm_virtual_network_gateway_connection": "microsoft.network/connections",
    "azurerm_virtual_wan": "microsoft.network/virtualwans",
    "azurerm_virtual_hub_connection": "microsoft.network/virtualhubs/hubvirtualnetworkconnections",
    "azurerm_private_dns_zone_virtual_network_link": "microsoft.network/privatednszones/virtualnetworklinks",
    "azurerm_private_dns_resolver": "microsoft.network/dnsresolvers",
    "azurerm_role_assignment": "microsoft.authorization/roleassignments",
    "azurerm_user_assigned_identity": "microsoft.managedidentity/userassignedidentities",
    "azurerm_monitor_diagnostic_setting": "microsoft.insights/diagnosticsettings",
    "azurerm_management_lock": "microsoft.authorization/locks",
    "azurerm_cdn_frontdoor_endpoint": "microsoft.cdn/profiles/afdendpoints",
    "azurerm_cdn_frontdoor_origin_group": "microsoft.cdn/profiles/origingroups",
    "azurerm_cdn_frontdoor_origin": "microsoft.cdn/profiles/origingroups/origins",
    "azurerm_cdn_frontdoor_route": "microsoft.cdn/profiles/afdendpoints/routes",
    "azurerm_cdn_frontdoor_custom_domain": "microsoft.cdn/profiles/customdomains",
}


def _tf_networking(tf_type: str, a: dict) -> tuple[str, dict, str, dict] | None:
    if tf_type in _TF_FREE:
        return (_TF_FREE[tf_type], {}, "", {})
    if tf_type.startswith(("azurerm_dns_", "azurerm_private_dns_")) and tf_type.endswith("_record"):
        return ("microsoft.network/dnszones/records", {}, "", {})
    if tf_type == "azurerm_firewall":
        return ("microsoft.network/azurefirewalls", {}, "",
                {"sku": {"name": a.get("sku_name"), "tier": a.get("sku_tier")}})
    if tf_type == "azurerm_public_ip":
        return ("microsoft.network/publicipaddresses", {"name": a.get("sku"), "tier": a.get("sku_tier")}, "",
                {"publicIPAllocationMethod": a.get("allocation_method"),
                 "publicIPAddressVersion": a.get("ip_version") or "IPv4"})
    if tf_type == "azurerm_public_ip_prefix":
        return ("microsoft.network/publicipprefixes", {"name": a.get("sku"), "tier": a.get("sku_tier")}, "",
                {"prefixLength": a.get("prefix_length")})
    if tf_type == "azurerm_nat_gateway":
        return ("microsoft.network/natgateways", {"name": a.get("sku_name") or "Standard"}, "", {})
    if tf_type == "azurerm_bastion_host":
        return ("microsoft.network/bastionhosts", {"name": a.get("sku") or "Basic"}, "",
                {"scaleUnits": a.get("scale_units", 2)})
    if tf_type == "azurerm_lb":
        # Rules are separate Terraform resources, so the count is unknown from the load balancer alone.
        return ("microsoft.network/loadbalancers", {"name": a.get("sku") or "Basic"}, "",
                {"loadBalancingRules": Unknown("azurerm_lb_rule count"), "outboundRules": []})
    if tf_type == "azurerm_application_gateway":
        sku, scale = _first(a.get("sku")), _first(a.get("autoscale_configuration"))
        props: dict = {"sku": {"name": sku.get("name"), "tier": sku.get("tier"), "capacity": sku.get("capacity")}}
        if scale:
            props["autoscaleConfiguration"] = {"minCapacity": scale.get("min_capacity"),
                                               "maxCapacity": scale.get("max_capacity")}
        return ("microsoft.network/applicationgateways", {}, "", props)
    if tf_type == "azurerm_virtual_network_gateway":
        return ("microsoft.network/virtualnetworkgateways", {}, "",
                {"gatewayType": a.get("type"), "sku": {"name": a.get("sku")}})
    if tf_type == "azurerm_virtual_hub":
        return ("microsoft.network/virtualhubs", {}, "",
                {"sku": a.get("sku") or "Standard",
                 "virtualRouterAutoScaleConfiguration": {"minCapacity": a.get("virtual_router_auto_scale_min_capacity", 2)}})
    if tf_type == "azurerm_vpn_gateway":
        return ("microsoft.network/vpngateways", {}, "", {"vpnGatewayScaleUnit": a.get("scale_unit", 1)})
    if tf_type == "azurerm_point_to_site_vpn_gateway":
        return ("microsoft.network/p2svpngateways", {}, "", {"vpnGatewayScaleUnit": a.get("scale_unit", 1)})
    if tf_type == "azurerm_express_route_gateway":
        return ("microsoft.network/expressroutegateways", {}, "",
                {"autoScaleConfiguration": {"bounds": {"min": a.get("scale_units", 1)}}})
    if tf_type == "azurerm_network_ddos_protection_plan":
        return ("microsoft.network/ddosprotectionplans", {}, "", {})
    if tf_type == "azurerm_cdn_frontdoor_profile":
        return ("microsoft.cdn/profiles", {"name": a.get("sku_name")}, "", {})
    if tf_type == "azurerm_dns_zone":
        return ("microsoft.network/dnszones", {}, "", {})
    if tf_type == "azurerm_private_dns_zone":
        return ("microsoft.network/privatednszones", {}, "", {})
    if tf_type == "azurerm_private_dns_resolver_inbound_endpoint":
        return ("microsoft.network/dnsresolvers/inboundendpoints", {}, "", {})
    if tf_type == "azurerm_private_dns_resolver_outbound_endpoint":
        return ("microsoft.network/dnsresolvers/outboundendpoints", {}, "", {})
    if tf_type == "azurerm_private_dns_resolver_dns_forwarding_ruleset":
        return ("microsoft.network/dnsforwardingrulesets", {}, "", {})
    if tf_type == "azurerm_private_endpoint":
        return ("microsoft.network/privateendpoints", {}, "", {})
    return None


def resolve_terraform(plan: dict, file: str = "") -> tuple[list[Resource], list[Resource], list[str]]:
    """Return (before, after) resources from `terraform show -json` output."""
    if not isinstance(plan, dict) or not isinstance(plan.get("resource_changes"), list):
        raise ResolveError("Expected Terraform plan JSON with resource_changes (terraform show -json)")
    before, after, notes = [], [], []
    for change in plan["resource_changes"]:
        if change.get("mode", "managed") != "managed":
            continue
        body = change.get("change") or {}
        tf_type, address = change.get("type", ""), change.get("address", change.get("type", ""))
        for state, bucket in ((body.get("before"), before), (body.get("after"), after)):
            if not isinstance(state, dict):
                continue
            mapped = _tf_to_arm(tf_type, state)
            if mapped is None:
                rtype, sku, kind, props = f"terraform/{tf_type}", {}, "", {}
            else:
                rtype, sku, kind, props = mapped
            bucket.append(Resource(address=address, type=rtype, name=str(state.get("name") or address),
                                   module=".".join(address.split(".")[:2]) if address.startswith("module.") else address,
                                   location=normalize_region(state.get("location")), sku=sku, kind=kind,
                                   properties=props, source="terraform", file=file))
    return before, after, notes
