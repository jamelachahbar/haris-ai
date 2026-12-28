"""Haris Preflight as Haris uses it (vendored in src/backend/haris_preflight; see scripts/sync_preflight.py)."""

import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from haris_preflight.__main__ import main as cli
from haris_preflight.arm_eval import Context, Unknown, evaluate, is_unknown
from haris_preflight.engine import (
    OK,
    OVER_BUDGET,
    REVIEW,
    BicepIndex,
    Totals,
    build_report,
    diff,
    display_name,
    evaluate_policy,
    to_dict,
)
from haris_preflight.haris import parse_pr_url, review
from haris_preflight.model import (
    ADDED,
    ASSUMED,
    CHANGED,
    EXACT,
    FREE,
    REMOVED,
    UNCHANGED,
    UNKNOWN,
    Priced,
    Resource,
)
from haris_preflight.narrate import fmt_money, validate
from haris_preflight.policy import Environment, load_policy
from haris_preflight.pricers import Usage, _cron_runs_per_month, price
from haris_preflight.prices import PriceBook, PriceLookupError, parse_unit, select
from haris_preflight.render import MARKER, check, decode_data, render
from haris_preflight.render import review as review_payload
from haris_preflight.resolve import load_parameter_values, resolve_arm, resolve_terraform
from haris_preflight.testing import fixture_fetch

ROOT = Path(__file__).resolve().parents[4]
FIXTURE = Path(__file__).parent / "fixtures" / "preflight_prices.json"
# A frozen compile of infra/main.bicep (the registry modules can't be restored offline). It is a test
# snapshot, not the deployed template: the workflow always compiles main.bicep itself.
COMPILED = Path(__file__).parent / "fixtures" / "haris-main.compiled.json"


@pytest.fixture
def book():
    return PriceBook(currency="EUR", fetch=fixture_fetch(FIXTURE))


def res(rtype, **kw):
    defaults = dict(address=kw.pop("address", "mod/res"), type=rtype, name="r", module=kw.pop("module", "mod"),
                    location="eastus2")
    defaults.update(kw)
    return Resource(**defaults)


def aca(cpu="0.5", mem="1Gi", min_r=1, max_r=3, address="app"):
    return res("microsoft.app/containerapps", address=address, module=address, properties={
        "workloadProfileName": "Consumption",
        "template": {"containers": [{"name": "c", "image": Unknown("image"), "resources": {"cpu": cpu, "memory": mem}}],
                     "scale": {"minReplicas": min_r, "maxReplicas": max_r}}})


# ── Expression evaluator ─────────────────────────────────────────────────

class TestArmEval:
    def ctx(self, **params):
        return Context(parameters=params, variable_defs={"prefix": "[format('{0}-{1}', parameters('env'), 'app')]"})

    def test_functions_and_property_access(self):
        ctx = self.ctx(env="prod", cfg={"Scale": {"min": 2}})
        assert evaluate("[variables('prefix')]", ctx) == "prod-app"
        assert evaluate("[parameters('cfg').scale.min]", ctx) == 2
        assert evaluate("[if(equals(parameters('env'), 'PROD'), 1, 0)]", ctx) == 1
        assert evaluate("[coalesce(null(), 'x')]", ctx) == "x"
        assert evaluate("[tryGet(parameters('cfg'), 'missing')]", ctx) is None
        assert evaluate("[length(filter(createArray(1, 2, 3), lambda('n', greater(lambdaVariables('n'), 1))))]", ctx) == 2
        assert evaluate("[[literal]", ctx) == "[literal]"

    def test_runtime_values_are_unknown_and_propagate(self):
        ctx = self.ctx(env="prod")
        value = evaluate("[toLower(reference('x').outputs.id.value)]", ctx)
        assert is_unknown(value)
        # Short-circuiting keeps known answers known.
        assert evaluate("[and(false(), equals(reference('x').a, 1))]", ctx) is False
        assert evaluate("[or(true(), equals(reference('x').a, 1))]", ctx) is True
        # Containers keep unknown members instead of becoming unknown themselves.
        obj = evaluate("[createObject('id', reference('x').id, 'name', 'n')]", ctx)
        assert obj["name"] == "n" and is_unknown(obj["id"])

    def test_unique_string_is_deterministic(self):
        ctx = self.ctx()
        a = evaluate("[uniqueString(resourceGroup().id, 'x')]", ctx)
        assert a == evaluate("[uniqueString(resourceGroup().id, 'x')]", ctx) and len(a) == 13


# ── Resolver ─────────────────────────────────────────────────────────────

def nested_template(condition="[parameters('deployCache')]"):
    return {
        "parameters": {"location": {"type": "string", "defaultValue": "westeurope"},
                       "deployCache": {"type": "bool", "defaultValue": False},
                       "replicas": {"type": "int", "defaultValue": 2}},
        "resources": {
            "registry": {"type": "Microsoft.Resources/deployments", "name": "registryDeployment",
                         "properties": {"expressionEvaluationOptions": {"scope": "inner"},
                                        "parameters": {"sku": {"value": "Premium"},
                                                       "location": {"value": "[parameters('location')]"}},
                                        "template": {"parameters": {"sku": {"type": "string"},
                                                                    "location": {"type": "string"},
                                                                    "roles": {"$ref": "#/definitions/roles"}},
                                                     "definitions": {"roles": {"type": "array", "nullable": True}},
                                                     "resources": {
                                                         "registry": {"type": "Microsoft.ContainerRegistry/registries",
                                                                      "name": "acr", "location": "[parameters('location')]",
                                                                      "sku": {"name": "[parameters('sku')]"}},
                                                         "roles": {"type": "Microsoft.Authorization/roleAssignments",
                                                                   "copy": {"name": "r", "count": "[length(coalesce(parameters('roles'), createArray()))]"},
                                                                   "name": "[guid('x', string(copyIndex()))]"}}}}},
            "cache": {"type": "Microsoft.Cache/redis", "name": "cache", "condition": condition},
            "app": {"type": "Microsoft.Graph/applications@v1.0", "name": "app"},
            "apps": {"type": "Microsoft.Web/serverfarms", "name": "[format('plan-{0}', copyIndex())]",
                     "copy": {"name": "apps", "count": "[parameters('replicas')]"}, "sku": {"name": "P1v3"}},
        },
    }


class TestResolve:
    def test_nested_inner_scope_conditions_and_copy(self):
        resources, notes = resolve_arm(nested_template(), {"location": "West Europe"})
        by_addr = {r.address: r for r in resources}
        assert by_addr["registry/registry"].sku == {"name": "Premium"}
        assert by_addr["registry/registry"].location == "westeurope"
        assert "cache" not in by_addr  # condition false
        assert by_addr["app"].type == "microsoft.graph/applications"  # extension version stripped
        assert [r.name for r in resources if r.type == "microsoft.web/serverfarms"] == ["plan-0", "plan-1"]
        assert not any(r.type == "microsoft.authorization/roleassignments" for r in resources)  # nullable $ref
        assert any("condition is false" in n for n in notes)

    def test_unknown_condition_is_flagged_not_dropped(self):
        resources, _ = resolve_arm(nested_template("[equals(reference('x').a, 1)]"))
        cache = next(r for r in resources if r.address == "cache")
        assert cache.conditional_unknown

    def test_azd_placeholders_use_their_default(self, tmp_path):
        p = tmp_path / "p.json"
        p.write_text(json.dumps({"parameters": {"a": {"value": "${X=obo}"}, "b": {"value": "${Y}"},
                                                "c": {"reference": {"keyVault": {}}}}}))
        values = load_parameter_values(p)
        assert values["a"] == "obo" and is_unknown(values["b"]) and is_unknown(values["c"])
        assert load_parameter_values(p, {"Y": "set"})["b"] == "set"

    def test_haris_infra_resolves_every_container_app(self):
        template = json.loads(COMPILED.read_text())
        params = load_parameter_values(ROOT / "infra" / "environments" / "main.parameters.prod.json")
        resources, _ = resolve_arm(template, params)
        apps = [r for r in resources if r.type == "microsoft.app/containerapps"]
        assert len(apps) >= 4
        assert not any(r.conditional_unknown for r in resources)
        for app in apps:
            scale = app.properties["template"]["scale"]
            assert isinstance(scale["minReplicas"], int)
            assert all(isinstance(c["resources"]["cpu"], str) for c in app.properties["template"]["containers"])

    def test_terraform_plan_before_and_after(self):
        plan = {"resource_changes": [
            {"type": "azurerm_container_registry", "address": "azurerm_container_registry.acr",
             "change": {"actions": ["update"], "before": {"sku": "Basic", "location": "eastus2"},
                        "after": {"sku": "Premium", "location": "eastus2"}}},
            {"type": "azurerm_linux_virtual_machine", "address": "module.vm.azurerm_linux_virtual_machine.x",
             "change": {"actions": ["create"], "before": None,
                        "after": {"size": "Standard_D2s_v5", "location": "East US 2"}}},
        ]}
        before, after, _ = resolve_terraform(plan)
        assert [r.sku for r in before] == [{"name": "Basic"}]
        assert after[1].module == "module.vm" and after[1].location == "eastus2"


# ── Prices and pricers ───────────────────────────────────────────────────

class TestPricing:
    def test_unit_parsing(self):
        assert parse_unit("100 Hours") == (Decimal(100), "hours")
        assert parse_unit("1/Day") == (Decimal(1), "day")
        assert parse_unit("10K") == (Decimal(10000), "")
        assert parse_unit("1 GiB Second") == (Decimal(1), "gib second")

    def test_ambiguous_meter_fails_closed(self):
        items = [{"meterId": "a", "retailPrice": 1, "meterName": "x", "unitOfMeasure": "1 Hour"},
                 {"meterId": "b", "retailPrice": 2, "meterName": "x", "unitOfMeasure": "1 Hour"}]
        assert select(items, "", lambda i: True) is None

    def test_primary_region_meter_wins_but_secondary_is_accepted(self):
        secondary = {"meterId": "s", "retailPrice": 1, "meterName": "x", "unitOfMeasure": "1 Hour",
                     "isPrimaryMeterRegion": False}
        primary = {**secondary, "meterId": "p", "retailPrice": 2, "isPrimaryMeterRegion": True}
        assert select([secondary], "", lambda i: True)["meterId"] == "s"
        assert select([secondary, primary], "", lambda i: True)["meterId"] == "p"

    def test_throttling_is_retried(self):
        from urllib.error import HTTPError
        calls = []

        def flaky(url):
            calls.append(url)
            if len(calls) < 3:
                raise HTTPError(url, 429, "Too Many Requests", {"Retry-After": "1"}, None)
            return {"Items": [{"meterName": "ok"}], "NextPageLink": None}

        book = PriceBook(fetch=flaky)
        book.sleep = lambda s: None
        assert book.items({"serviceName": "x"}) == [{"meterName": "ok"}] and len(calls) == 3
        book_down = PriceBook(fetch=lambda u: (_ for _ in ()).throw(HTTPError(u, 403, "no", {}, None)))
        with pytest.raises(PriceLookupError):
            book_down.items({"serviceName": "y"})

    def test_cosmos_provisioned_and_autoscale(self, book):
        fixed = price(res("microsoft.documentdb/databaseaccounts/sqldatabases",
                          properties={"options": {"throughput": 400}}), book, Usage())
        assert fixed.basis == EXACT and fixed.monthly == Decimal("0.0074") * 4 * 730  # not the free-tier meter
        auto = price(res("microsoft.documentdb/databaseaccounts/sqldatabases",
                         properties={"options": {"autoscaleSettings": {"maxThroughput": 1000}}}), book, Usage())
        assert auto.high == Decimal("0.0074") * Decimal("1.5") * 10 * 730 and auto.low == auto.high / 10

    def test_container_app_range_and_scale_to_zero(self, book):
        p = price(aca(), book, Usage())
        assert p.basis == EXACT and p.low < p.monthly == p.high
        seconds = Decimal(730 * 3600)
        assert p.monthly == (Decimal("0.5") * Decimal("0.0000221") + Decimal("0.0000028")) * seconds
        zero = price(aca(min_r=0), book, Usage())
        assert zero.monthly == 0 and "Scales to zero" in zero.note

    def test_active_ratio_assumption(self, book):
        p = price(aca(address="api"), book, Usage({"api": {"active_ratio": 0.5}}))
        assert p.basis == ASSUMED and p.low < p.monthly < p.high

    def test_registry_and_free_types(self, book):
        acr = price(res("microsoft.containerregistry/registries", sku={"name": "Standard"}), book, Usage())
        assert acr.basis == EXACT and round(acr.monthly, 2) == round(Decimal("0.618") * Decimal(730) / 24, 2)
        free = price(res("microsoft.authorization/roleassignments"), book, Usage())
        assert free.basis == FREE and free.monthly == 0
        entra = price(res("microsoft.graph/serviceprincipals"), book, Usage())
        assert entra.basis == FREE

    def test_usage_based_resources_are_unknown_until_assumed(self, book):
        la = res("microsoft.operationalinsights/workspaces", module="logAnalyticsDeployment",
                 properties={"sku": {"name": "PerGB2018"}, "retentionInDays": 90})
        assert price(la, book, Usage()).basis == UNKNOWN
        priced = price(la, book, Usage({"logAnalytics": {"ingestion_gb_per_day": 2}}))
        assert priced.basis == ASSUMED and len(priced.components) == 2
        assert round(priced.components[0].quantity, 6) == round(Decimal(2) * Decimal(730) / 24, 6)

    def test_foundry_tokens_and_ptu(self, book):
        model = {"model": {"name": "gpt-5.4"}}
        dep = res("microsoft.cognitiveservices/accounts/deployments", module="aiFoundryDeployment",
                  sku={"name": "GlobalStandard", "capacity": 100}, properties=model)
        assert "rate limit, not a cost" in price(dep, book, Usage()).note
        tokens = price(dep, book, Usage({"aiFoundry": {"input_tokens_per_day": 1_000_000}}))
        assert tokens.basis == ASSUMED
        assert round(tokens.monthly, 2) == round(Decimal("1.15") * Decimal(730) / 24, 2)
        # Live naming: "gpt 4.1 mini Inp glbl Tokens" next to batch, cached and the bigger model.
        live = [{"meterId": m, "meterName": m, "productName": "Azure OpenAI", "unitOfMeasure": "1K", "retailPrice": p}
                for m, p in (("gpt 4.1 mini Inp glbl Tokens", 0.000359), ("gpt 4.1 mini Batch Inp glbl Tokens", 0.00018),
                             ("gpt 4.1 mini cached Inp glbl Tokens", 0.00009), ("gpt 4.1 Inp glbl Tokens", 0.0018),
                             ("gpt 4.1 mini Inp regnl Tokens", 0.000395))]
        live_book = PriceBook(fetch=lambda url: {"Items": live, "NextPageLink": None})
        mini = res("microsoft.cognitiveservices/accounts/deployments", module="m",
                   sku={"name": "GlobalStandard", "capacity": 10}, properties={"model": {"name": "gpt-4.1-mini"}})
        priced_mini = price(mini, live_book, Usage({"m": {"input_tokens_per_day": 1000}}))
        assert priced_mini.components[0].meter == "gpt 4.1 mini Inp glbl Tokens"
        gpt5 = [{"meterId": m, "meterName": m, "productName": "Azure OpenAI GPT5", "unitOfMeasure": "1M",
                 "retailPrice": p} for m, p in (("5.4 inp Gl 1M Tokens", 2.24), ("5.4 opt Gl 1M Tokens", 13.4),
                                                 ("5.4 cd inp Gl 1M Tokens", 0.22), ("5.4 longco batch inp Gl 1M Tokens", 2.2),
                                                 ("5.4 inp Dz 1M Tokens", 2.47))]
        dep54 = res("microsoft.cognitiveservices/accounts/deployments", module="m",
                    sku={"name": "GlobalStandard", "capacity": 550}, properties={"model": {"name": "gpt-5.4"}})
        p54 = price(dep54, PriceBook(fetch=lambda url: {"Items": gpt5, "NextPageLink": None}),
                    Usage({"m": {"input_tokens_per_day": 1_000_000, "output_tokens_per_day": 100_000}}))
        assert [c.meter for c in p54.components] == ["5.4 inp Gl 1M Tokens", "5.4 opt Gl 1M Tokens"]
        ptu = res("microsoft.cognitiveservices/accounts/deployments",
                  sku={"name": "GlobalProvisionedManaged", "capacity": 15}, properties=model)
        assert price(ptu, book, Usage()).monthly == Decimal("0.92") * 730 * 15

    def test_offline_and_unsupported_never_zero(self):
        offline = PriceBook(offline=True)
        p = price(aca(), offline, Usage())
        assert p.basis == UNKNOWN and p.monthly is None
        other = price(res("microsoft.cache/redis"), offline, Usage())
        assert other.basis == UNKNOWN and other.monthly is None
        with pytest.raises(PriceLookupError):
            offline.items({"serviceName": "x"})

    def test_owner_monthly_override(self, book):
        speech = res("microsoft.cognitiveservices/accounts", module="speechServiceDeployment", kind="SpeechServices",
                     sku={"name": "S0"})
        assert price(speech, book, Usage()).basis == UNKNOWN
        assert price(speech, book, Usage({"speechService": {"monthly": 20}})).monthly == 20

    def test_cron_runs(self):
        assert _cron_runs_per_month("0 6 * * 1") == pytest.approx(Decimal(730) / 24 / 7)
        assert _cron_runs_per_month("*/15 * * * *") == pytest.approx(4 * 24 * Decimal(730) / 24)


# ── Diff, policy and rendering ───────────────────────────────────────────

def priced(address, monthly, basis=EXACT, summary="s"):
    return Priced(res("x", address=address, module=address), basis,
                  monthly=None if monthly is None else Decimal(str(monthly)), summary=summary)


class TestDiffAndPolicy:
    def test_diff_actions(self):
        base = [priced("a", 10), priced("b", 5), priced("c", 1)]
        head = [priced("a", 12, summary="t"), priced("b", 5), priced("d", 3)]
        actions = {c.address: c.action for c in diff(base, head)}
        assert actions == {"a": CHANGED, "b": UNCHANGED, "d": ADDED, "c": REMOVED}

    def test_thresholds_budget_and_new_unknowns(self):
        env = Environment("prod", review_threshold_monthly=Decimal(50), budget_monthly=Decimal(100))
        changes = diff([priced("a", 10)], [priced("a", 70, summary="t")])
        status_, reasons = evaluate_policy(env, Totals(Decimal(10)), Totals(Decimal(70)), changes, True)
        assert status_ == REVIEW and "review threshold" in reasons[0]
        assert evaluate_policy(env, Totals(Decimal(10)), Totals(Decimal(120)), changes, True)[0] == OVER_BUDGET
        unknown = diff([], [priced("n", None, UNKNOWN)])
        assert evaluate_policy(Environment("dev"), Totals(), Totals(), unknown, True)[0] == REVIEW
        assert evaluate_policy(Environment("dev"), Totals(), Totals(), [], True)[0] == OK


@pytest.fixture
def pr(tmp_path):
    """A base and head checkout of the real Haris infra, with three cost changes in the head."""
    for side in ("base", "head"):
        (tmp_path / side / "infra" / "environments").mkdir(parents=True)
        shutil.copy(COMPILED, tmp_path / side / "infra" / "main.json")
        shutil.copy(ROOT / "infra" / "main.bicep", tmp_path / side / "infra" / "main.bicep")
        for f in (ROOT / "infra" / "environments").glob("*.json"):
            shutil.copy(f, tmp_path / side / "infra" / "environments" / f.name)
        (tmp_path / side / "infra" / "cost-policy.json").write_text(json.dumps({
            "template": "infra/main.json", "currency": "EUR",
            "environments": {"prod": {"parameters": "infra/environments/main.parameters.prod.json",
                                      "review_threshold_monthly": 10, "budget_monthly": 2000}},
            "usage": {"logAnalytics": {"ingestion_gb_per_day": 1}}}))
    head = tmp_path / "head" / "infra" / "main.json"
    template = json.loads(head.read_text())
    for r in template["resources"]:
        if r.get("name") == "containerRegistryDeployment":
            r["properties"]["parameters"]["acrSku"] = {"value": "Premium"}
        if r.get("name") == "containerAppDeploymentSkaelvox":
            r["properties"]["parameters"]["containers"]["value"][0]["resources"] = {"cpu": "1.0", "memory": "2Gi"}
    head.write_text(json.dumps(template))
    # The same two edits in the Bicep source, so line numbers map to the PR diff.
    bicep = tmp_path / "head" / "infra" / "main.bicep"
    text = bicep.read_text().replace("acrSku: 'Standard'", "acrSku: 'Premium'", 1)
    text = text.replace("cpu: '2.25'\n          memory: '4.5Gi'", "cpu: '1.0'\n          memory: '2Gi'", 1)
    bicep.write_text(text)
    return tmp_path


class TestBudget:
    def envs(self, delta):
        from haris_preflight.engine import EnvReport
        added = priced("new", delta)
        e = EnvReport("prod", None, [], [added], diff([], [added]), Totals(Decimal(600)),
                      Totals(Decimal(600) + Decimal(delta)), None, OK, [])
        return [e]

    def policy(self, **kw):
        from haris_preflight.policy import Budget, Policy
        return Policy(currency="USD", budget=Budget("HarisDemoBudget", Decimal(3750), "USD", forecast_monthly=Decimal("1800.50"),
                                                   as_of="2026-11-13", environments=["prod"], **kw))

    def test_forecast_plus_change_against_alert_thresholds(self):
        from haris_preflight.engine import check_budget
        ok = check_budget(self.policy(), self.envs(100))
        assert ok["status"] == OK and round(ok["percent"], 1) == round((Decimal("1900.50") / 3750 * 100), 1)
        envs = self.envs(1300)  # 3,100.50 → 82.7%: past the 80% alert
        review = check_budget(self.policy(), envs)
        assert review["status"] == REVIEW and envs[0].status == REVIEW and "80%" in envs[0].reasons[0]
        envs = self.envs(2000)  # 3,800.50 → 101%
        assert check_budget(self.policy(), envs)["status"] == OVER_BUDGET and envs[0].status == OVER_BUDGET

    def test_currency_mismatch_is_not_compared(self):
        from haris_preflight.engine import check_budget
        policy = self.policy()
        policy.currency = "EUR"
        result = check_budget(policy, self.envs(5000))
        assert result["status"] == "unknown" and "not compared" in result["note"]

    def test_policy_file_budget_parses(self):
        policy = load_policy(ROOT / "infra" / "cost-policy.yml")
        assert policy.currency == "USD" and policy.budget.name == "HarisDemoBudget"
        assert policy.budget.amount == Decimal(3750) and policy.budget.environments == ["prod"]


class TestReport:
    def build(self, pr, book):
        policy = load_policy(pr / "head" / "infra" / "cost-policy.json")
        return build_report(policy, pr / "head", pr / "base", book, head_ref="abcdef1234")

    def test_report_numbers_status_and_recommendations(self, pr, book):
        report = self.build(pr, book)
        env = report.primary
        changed = {display_name(c.current.resource): c for c in env.changes if c.action == CHANGED}
        assert set(changed) == {"containerRegistry", "containerAppSkaelvox"}
        assert changed["containerRegistry"].delta > 0 and changed["containerAppSkaelvox"].delta < 0
        assert round(env.delta, 6) == round(sum(c.delta for c in changed.values()), 6)
        # The total goes down, so the 10/month review threshold on the change is not hit.
        assert env.status == OK
        assert {r.id.split(":")[0] for r in env.recommendations} >= {"aca-scale-to-zero", "acr-standard"}
        assert validate(report.summary, to_dict(report)) == []

    def test_comment_is_grounded_and_round_trips(self, pr, book):
        report = self.build(pr, book)
        body = render(report)
        assert body.startswith(MARKER)
        assert "[!TIP]" in body and "What this PR changes" in body
        assert "containerAppAPI" not in body.split("#### What this PR changes")[1].split("####")[0]  # unchanged hidden
        data = decode_data(body)
        assert data["schema"] == "preflight/v1" and data["status"] == OK
        assert check(report)["needs_review"] is False and check(report)["conclusion"] == "success"

    def test_increase_above_threshold_needs_review(self, pr, book):
        head = pr / "head" / "infra" / "main.json"
        template = json.loads(head.read_text())
        for r in template["resources"]:
            if r.get("name") == "containerAppDeploymentSkaelvox":
                r["properties"]["parameters"]["containers"]["value"][0]["resources"] = {"cpu": "2.25", "memory": "4.5Gi"}
        head.write_text(json.dumps(template))
        report = self.build(pr, book)
        assert report.status == REVIEW and "[!WARNING]" in render(report)
        result = check(report)
        assert result["needs_review"] is True and result["conclusion"] == "neutral"  # warn mode
        assert result["output"]["title"].endswith("needs review")
        report.policy.mode = "block"
        assert check(report)["conclusion"] == "failure" and "cost-approved" in check(report)["output"]["title"]

    def test_changes_render_as_diff_by_default_and_table_on_request(self, pr, book):
        report = self.build(pr, book)
        body = render(report)
        block = body.split("```diff\n", 1)[1].split("```", 1)[0].splitlines()
        assert block[0].startswith("@@ prod · ") and block[0].endswith("@@")
        registry = [ln for ln in block if "containerRegistry" in ln]
        assert registry[0].startswith("- ") and "Standard" in registry[0]
        assert registry[1].startswith("+ ") and "Premium" in registry[1] and registry[1].rstrip().endswith(
            fmt_money(next(c.delta for c in report.primary.changes if "Registry" in c.address), "EUR", signed=True))
        report.policy.changes_style = "table"
        table = render(report)
        assert "```diff" not in table and "| | Resource | Change |" in table

    def test_annotations_land_on_the_changed_bicep_lines(self, pr, book):
        report = self.build(pr, book)
        lines = (pr / "head" / "infra" / "main.bicep").read_text().splitlines()
        notes = {a["title"].split(" · ")[1].split(" (")[0]: a for a in check(report)["output"]["annotations"]}
        assert lines[notes["containerRegistry"]["start_line"] - 1].strip() == "acrSku: 'Premium'"
        assert lines[notes["containerAppSkaelvox"]["start_line"] - 1].strip() == "cpu: '1.0'"
        assert notes["containerRegistry"]["annotation_level"] == "warning"
        assert notes["containerAppSkaelvox"]["annotation_level"] == "notice"
        assert notes["containerRegistry"]["path"] == "infra/main.bicep"

    def test_review_holds_only_suggestions_on_changed_lines(self, pr, book):
        report = self.build(pr, book)
        index = BicepIndex(pr / "head" / "infra" / "main.bicep", pr / "base" / "infra" / "main.bicep")
        line, text = index.find("containerAppDeploymentSkaelvox", r"scaleMinReplicas")
        assert "scaleMinReplicas: containerAppSkaelvoxScaleMinReplicas" in text
        assert line not in index.changed
        payload = review_payload(report, str(pr / "head"))
        # Scale-to-zero targets an unchanged line, so only the registry suggestion can be a review comment.
        assert payload["event"] == "COMMENT" and [c["line"] for c in payload["comments"]] == [
            lines for lines in index.changed if "acrSku" in index.lines[lines - 1]]
        assert "```suggestion\n    acrSku: 'Standard'\n```" in payload["comments"][0]["body"]

    def test_job_summary_shows_pricing_evidence(self, pr, book):
        summary = render(self.build(pr, book), for_summary=True)
        evidence = summary.split("#### Pricing evidence", 1)[1]
        assert "| Meter | Quantity /mo | Unit price |" in evidence
        assert "Standard vCPU Active Usage" in evidence and "Premium Registry Unit" in evidence

    def test_cli_writes_all_outputs(self, pr):
        out = pr / "out"
        code = cli(["--head", str(pr / "head"), "--base", str(pr / "base"), "--policy", "infra/cost-policy.json",
                    "--prices-fixture", str(FIXTURE), "--out-dir", str(out)])
        assert code == 0
        assert {p.name for p in out.iterdir()} == {"comment.md", "summary.md", "report.json", "review.json",
                                                   "check.json"}
        assert MARKER not in (out / "summary.md").read_text()


# ── Grounding and the Haris tool ─────────────────────────────────────────

class TestGrounding:
    DATA = {"schema": "preflight/v1", "summary": "Adds €28.20.", "environments": [{"delta": 28.2, "head": {"monthly": 1005.1}}]}

    def test_validate_flags_invented_amounts(self):
        assert validate("It adds €28.20 and totals €1,005.10.", self.DATA) == []
        assert validate("It adds €999.00.", self.DATA) == ["€999.00"]

    def test_money_format(self):
        assert fmt_money(Decimal("-56.9"), "EUR", signed=True) == "−€56.90"
        assert fmt_money(Decimal("1234.5"), "EUR") == "€1,234.50"
        assert fmt_money(Decimal("3"), "SEK", signed=True) == "+3.00 SEK"

    def test_review_from_pr_comment(self):
        report_body = "<!-- iac-cost-check -->\nhello\n"
        import base64
        import zlib
        blob = base64.b64encode(zlib.compress(json.dumps(self.DATA).encode())).decode()
        comments = [[{"body": "unrelated"}, {"body": report_body + f"<!-- preflight-data:{blob} -->",
                      "html_url": "https://github.com/o/r/pull/1#c"}]]

        def fake_get(url, token):
            return comments.pop(0) if comments else []

        result = review("https://github.com/o/r/pull/1", get=fake_get)
        assert result["status"] == "ok" and result["summary_grounded"]
        assert result["report"]["comment_url"].endswith("#c")
        with pytest.raises(ValueError):
            parse_pr_url("https://example.com/o/r/pull/1")


def test_vendored_release_is_recorded():
    import haris_preflight

    tag, sha = (Path(haris_preflight.__file__).parent / "VERSION").read_text().split()
    assert tag.lstrip("v") == haris_preflight.__version__ and len(sha) == 40


def test_agent_tool_reads_the_vendored_package():
    from user_functions.iac_cost_tools import review_iac_change  # noqa: F401
