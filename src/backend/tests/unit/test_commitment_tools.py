from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace

import pytest

from user_functions import commitment_tools


@pytest.fixture
def focus_rows() -> list[dict]:
    return [
        {
            "ChargePeriodStart": "2026-08-01T00:00:00Z",
            "ChargeCategory": "Usage",
            "ServiceCategory": "Compute",
            "ServiceName": "Virtual Machines",
            "ResourceType": "Microsoft.Compute/virtualMachines",
            "ResourceId": "/subscriptions/example/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/win-01",
            "ResourceName": "Windows VM",
            "SkuDescription": "Windows Server VM",
            "EffectiveCost": 100.0,
            "ListCost": 100.0,
            "BillingCurrency": "USD",
        },
        {
            "ChargePeriodStart": "2026-08-01T00:00:00Z",
            "ChargeCategory": "Usage",
            "EffectiveCost": 45.0,
            "ListCost": 60.0,
            "BillingCurrency": "USD",
            "CommitmentDiscountId": "reservation-1",
            "CommitmentDiscountCategory": "Reservation",
            "CommitmentDiscountStatus": "Used",
        },
        {
            "ChargePeriodStart": "2026-08-15T00:00:00Z",
            "ChargeCategory": "Usage",
            "EffectiveCost": 36.0,
            "ListCost": 50.0,
            "BillingCurrency": "USD",
            "CommitmentDiscountId": "plan-1",
            "CommitmentDiscountCategory": "Savings Plan",
            "CommitmentDiscountStatus": "Used",
        },
        {
            "ChargePeriodStart": "2026-08-15T00:00:00Z",
            "ChargeCategory": "Purchase",
            "EffectiveCost": 10.0,
            "BilledCost": 1200.0,
            "ListCost": 10.0,
            "BillingCurrency": "USD",
            "CommitmentDiscountId": "reservation-1",
            "CommitmentDiscountCategory": "Reservation",
            "CommitmentDiscountStatus": "Unused",
        },
    ]


@pytest.fixture
def freeze_commitment_clock(monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed_now = cls(2026, 8, 15, tzinfo=timezone.utc)
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(commitment_tools, "datetime", FixedDateTime)


def test_demo_uses_focus_to_calculate_coverage_utilization_and_options(
    monkeypatch, focus_rows, freeze_commitment_clock
):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(
        commitment_tools,
        "load_demo_cost_rows",
        lambda: (focus_rows, "C:/demo/focus.csv"),
    )

    result = commitment_tools.analyze_commitment_savings()

    assert result["data_status"] == "available"
    assert result["provenance"]["source"] == "local-focus:C:/demo/focus.csv"
    assert result["provenance"]["currency"] == "USD"
    assert result["provenance"]["window"] == "2026-08-01..2026-08-15"
    assert result["commitment_coverage"]["covered_effective_cost"] == 81.0
    assert result["commitment_coverage"]["reservation_effective_cost"] == 45.0
    assert result["commitment_coverage"]["savings_plan_effective_cost"] == 36.0
    assert result["commitment_coverage"]["coverage_rate"] == pytest.approx(round(81 / 181, 4))
    assert result["commitment_utilization"]["rate"] == pytest.approx(round(81 / 91, 4))
    assert [option["term"] for option in result["purchase_options"]] == ["P1Y", "P3Y"]
    assert all(option["action"] == "recommend_only" for option in result["purchase_options"])
    assert all(option["break_even_months"] == 22.76 for option in result["purchase_options"])
    assert all(option["observed_commitment_purchase_cost_proxy"] == 1200.0 for option in result["purchase_options"])
    assert result["azure_hybrid_benefit"]["candidate_count"] == 1
    assert result["azure_hybrid_benefit"]["eligible_windows_vm_effective_cost"] == 100.0
    assert result["azure_hybrid_benefit"]["estimated_savings"] is None


def test_demo_commitment_scope_filters_by_subscription_and_resource_group(monkeypatch):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: True)
    today = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(
        commitment_tools,
        "load_demo_cost_rows",
        lambda: ([
            {
                "ChargePeriodStart": today, "ChargeCategory": "Usage",
                "SubscriptionId": "sub-a", "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-a/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/a",
                "EffectiveCost": 10, "BillingCurrency": "USD",
            },
            {
                "ChargePeriodStart": today, "ChargeCategory": "Usage",
                "SubscriptionId": "sub-b", "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-b/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/b",
                "EffectiveCost": 1000, "BillingCurrency": "USD",
            },
            {
                "ChargePeriodStart": (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat(),
                "ChargeCategory": "Usage", "SubscriptionId": "sub-a",
                "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-a/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/future",
                "EffectiveCost": 5000, "BillingCurrency": "USD",
            },
        ], "fixture.csv"),
    )

    result = commitment_tools.analyze_commitment_savings(
        scope="/subscriptions/sub-a/resourceGroups/rg-prod"
    )

    assert result["usage_effective_cost"] == 10
    assert result["provenance"]["scope"] == "/subscriptions/sub-a/resourceGroups/rg-prod"


def test_empty_demo_data_is_explicit_no_data(monkeypatch):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(commitment_tools, "load_demo_cost_rows", lambda: ([], None))

    result = commitment_tools.analyze_commitment_savings()

    assert result["data_status"] == "no_data"
    assert result["commitment_coverage"]["coverage_rate"] is None
    assert result["commitment_utilization"]["rate"] is None
    assert result["purchase_options"] == []
    assert result["azure_hybrid_benefit"]["candidate_count"] == 0
    assert "No FOCUS cost rows" in result["notes"][0]
    assert set(result["provenance"]) == {"source", "scope", "window", "currency", "as_of"}


def test_utilization_is_not_inferred_from_coverage(monkeypatch):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(
        commitment_tools,
        "load_demo_cost_rows",
        lambda: ([{
            "ChargePeriodStart": "2026-09-15",
            "ChargeCategory": "Usage",
            "EffectiveCost": 25,
            "ListCost": 30,
            "BillingCurrency": "USD",
            "CommitmentDiscountId": "opaque-id",
        }], None),
    )

    result = commitment_tools.analyze_commitment_savings()

    assert result["commitment_coverage"]["coverage_rate"] == 1.0
    assert result["commitment_utilization"]["rate"] is None
    assert result["commitment_utilization"]["status"] == "unavailable"
    assert result["purchase_options"] == []


def test_duration_argument_is_bounded(monkeypatch):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(commitment_tools, "load_demo_cost_rows", lambda: ([], None))
    assert commitment_tools.analyze_commitment_savings(500)["provenance"]["window"] == "last_365_days"
    assert commitment_tools.analyze_commitment_savings("bad")["provenance"]["window"] == "last_90_days"


def test_break_even_requires_observed_purchase_cost(
    monkeypatch, focus_rows, freeze_commitment_clock
):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: True)
    rows = [dict(row) for row in focus_rows]
    rows[-1].pop("BilledCost")
    monkeypatch.setattr(commitment_tools, "load_demo_cost_rows", lambda: (rows, "focus.csv"))

    result = commitment_tools.analyze_commitment_savings()

    assert len(result["purchase_options"]) == 2
    assert all(option["break_even_months"] is None for option in result["purchase_options"])
    assert all(option["observed_commitment_purchase_cost_proxy"] is None for option in result["purchase_options"])


def test_live_recommendations_use_consumption_api_and_expose_break_even_limit(monkeypatch):
    calls = {}

    def arm_request(method, path, api_version, **kwargs):
        calls.update(method=method, path=path, api_version=api_version, **kwargs)
        return {
            "value": [{
                "sku": "Standard_D2s_v5",
                "properties": {
                    "term": "P1Y", "recommendedQuantity": 2,
                    "netSavings": {"currency": "USD", "value": 120},
                    "location": "eastus", "scope": "Single",
                },
            }],
            "nextLink": "https://management.azure.com/next",
        }

    monkeypatch.setitem(
        sys.modules,
        "user_functions.arm_cost_tools",
        SimpleNamespace(
            _subscription_scope=lambda scope: scope,
            _arm_request=arm_request,
            get_benefit_recommendations=lambda scope=None: json.dumps(
                {"value": [{"kind": "SavingsPlan"}]}
            ),
        ),
    )

    result = commitment_tools._read_live_recommendations("/subscriptions/sub-a")

    assert calls["method"] == "GET"
    assert calls["path"] == "/subscriptions/sub-a/providers/Microsoft.Consumption/reservationRecommendations"
    assert calls["api_version"] == "2023-05-01"
    assert "Last30Days" in calls["params"]["$filter"]
    recommendation = result["reservation_recommendations"][0]
    assert recommendation["sku"] == "Standard_D2s_v5"
    assert recommendation["net_savings"] == 120
    assert recommendation["break_even_months"] is None
    assert recommendation["action"] == "recommend_only"
    assert result["reservation_recommendations_truncated"] is True
    assert result["benefit_recommendations"]["value"][0]["kind"] == "SavingsPlan"


def test_live_tool_returns_api_recommendations_without_demo_derived_options(monkeypatch):
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: False)
    monkeypatch.setattr(
        commitment_tools, "_read_live_rows",
        lambda days, scope=None: [{"ChargePeriodStart": "2026-09-01", "EffectiveCost": 100, "ListCost": 120}],
    )
    monkeypatch.setattr(
        commitment_tools, "_read_live_recommendations",
        lambda scope=None, days_back=30: {
            "reservation_recommendations": [{"term": "P1Y", "action": "recommend_only"}],
            "reservation_recommendations_truncated": False,
            "benefit_recommendations": {"value": []},
            "lookback_period": "Last30Days",
        },
    )

    result = commitment_tools.analyze_commitment_savings(days_back=30)

    assert result["purchase_options"] == []
    assert result["purchase_recommendations"] == [{"term": "P1Y", "action": "recommend_only"}]
    assert result["recommendations_status"] == "available"
    assert result["recommendations_provenance"]["source"] == "azure-consumption-reservation-recommendations"
    assert result["benefit_recommendations"] == {"value": []}


def test_live_scope_filter_is_narrow_and_rejects_unsupported_scope():
    assert commitment_tools._scope_filter("/subscriptions/sub-a") == (
        " | where tolower(SubAccountId) == 'sub-a'"
    )
    assert commitment_tools._scope_filter("/subscriptions/sub-a/resourceGroups/rg-a") == (
        " | where tolower(SubAccountId) == 'sub-a' and tolower(ResourceGroupName) == 'rg-a'"
    )
    with pytest.raises(ValueError, match="subscription"):
        commitment_tools._scope_filter("/providers/Microsoft.Management/managementGroups/group-a")


def test_live_adx_query_applies_scope_and_detects_more_than_row_limit(monkeypatch):
    calls = {}
    azure = ModuleType("azure")
    kusto = ModuleType("azure.kusto")
    data = ModuleType("azure.kusto.data")
    helpers = ModuleType("azure.kusto.data.helpers")
    helpers.dataframe_from_result_table = lambda table: SimpleNamespace(
        empty=False, to_dict=lambda orient: []
    )
    clients = ModuleType("utils.azure_clients")

    class Client:
        def execute(self, database, query):
            calls.update(database=database, query=query)
            return SimpleNamespace(primary_results=[object()])

    clients.get_kusto_client = lambda url: Client()
    for name, module in (
        ("azure", azure),
        ("azure.kusto", kusto),
        ("azure.kusto.data", data),
        ("azure.kusto.data.helpers", helpers),
        ("utils.azure_clients", clients),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(commitment_tools, "_ADX_CLUSTER_URL", "https://cluster")
    monkeypatch.setattr(commitment_tools, "_ADX_DATABASE", "finops")

    rows = commitment_tools._read_live_rows(90, "/subscriptions/sub-a")

    assert rows == []
    assert calls["database"] == "finops"
    assert "tolower(SubAccountId) == 'sub-a'" in calls["query"]
    assert "| take 5001" in calls["query"]


def test_truncated_live_rows_are_disclosed_and_not_used_for_purchase_options(monkeypatch):
    calls = {}
    monkeypatch.setattr(commitment_tools, "demo_mode_enabled", lambda: False)
    monkeypatch.setattr(
        commitment_tools,
        "_read_live_rows",
        lambda days, scope=None: (
            calls.update(scope=scope) or [
                {"ChargePeriodStart": "2026-09-15", "EffectiveCost": 1, "ListCost": 2}
                for _ in range(commitment_tools._MAX_ROWS + 1)
            ]
        ),
    )
    monkeypatch.setattr(
        commitment_tools,
        "_read_live_recommendations",
        lambda scope=None, days_back=30: {
            "reservation_recommendations": [],
            "reservation_recommendations_truncated": False,
            "benefit_recommendations": {},
            "lookback_period": "Last30Days",
        },
    )

    result = commitment_tools.analyze_commitment_savings(scope="/subscriptions/sub-a")

    assert calls["scope"] == "/subscriptions/sub-a"
    assert result["data_status"] == "partial"
    assert result["purchase_options"] == []
    assert any("newest 5,000 rows" in note for note in result["notes"])
