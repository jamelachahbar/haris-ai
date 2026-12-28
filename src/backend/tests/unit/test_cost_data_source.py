from datetime import date, timedelta

import pandas as pd


def test_demo_cost_source_queries_focus_rows_without_azure(tmp_path):
    from services.cost_data_source import DemoCostDataSource

    today = date.today()
    data = pd.DataFrame(
        [
            {
                "ChargePeriodStart": (today - timedelta(days=1)).isoformat(),
                "BilledCost": 12.0,
                "EffectiveCost": 10.0,
                "BillingCurrency": "USD",
                "ServiceName": "Azure OpenAI",
                "ResourceType": "Microsoft.CognitiveServices/accounts",
                "SubAccountId": "sub-a",
                "x_ResourceGroupName": "rg-ai",
                "Tags": {"team": "ml"},
            },
            {
                "ChargePeriodStart": (today - timedelta(days=2)).isoformat(),
                "BilledCost": 5.0,
                "EffectiveCost": 4.0,
                "BillingCurrency": "USD",
                "ServiceName": "Virtual Machines",
                "ResourceType": "Microsoft.Compute/virtualMachines",
                "SubAccountId": "sub-b",
                "x_ResourceGroupName": "rg-vm",
                "Tags": {},
            },
        ]
    )
    path = tmp_path / "focus.csv"
    data.to_csv(path, index=False)
    source = DemoCostDataSource(path)

    result = source.query_cost_management(
        days_back=7,
        timeframe="Custom",
        granularity="Daily",
        group_by=["ServiceName"],
        include_amortized=False,
        resource_types=None,
        resource_groups=None,
        tags=None,
        scope=None,
        export_file=None,
    )

    assert result["source"] == "demo-focus"
    assert result["currency"] == "USD"
    assert result["total_cost"] == 17.0
    assert result["record_count"] == 2
    assert result["breakdown"]["ServiceName"] == {
        "Azure OpenAI": 12.0,
        "Virtual Machines": 5.0,
    }
    assert len(result["daily_costs"]) == 2

    amortized = source.query_cost_management(
        days_back=7,
        timeframe="Custom",
        granularity="None",
        group_by=["ServiceName"],
        include_amortized=True,
        resource_types=None,
        resource_groups=None,
        tags=None,
        scope="/subscriptions/sub-a",
        export_file=None,
    )
    assert amortized["total_cost"] == 10.0
    assert amortized["record_count"] == 1


def test_demo_mode_is_resolved_from_environment(monkeypatch):
    from services.cost_data_source import get_cost_data_source

    monkeypatch.setenv("HARIS_DEMO_MODE", "true")
    assert get_cost_data_source().is_demo is True
    monkeypatch.setenv("HARIS_DEMO_MODE", "false")
    assert get_cost_data_source().is_demo is False
