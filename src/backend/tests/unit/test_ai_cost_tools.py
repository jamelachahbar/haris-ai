"""Fixture-driven unit tests for deterministic AI cost tools."""

from datetime import datetime, timedelta, timezone

import pytest

from user_functions import ai_cost_tools as tools


@pytest.fixture
def ai_rows():
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    return [
        {"ChargePeriodStart": recent, "BillingCurrency": "USD", "ServiceName": "Azure OpenAI",
         "ResourceName": "chat-prod", "ModelName": "gpt-4o", "x_SkuMeterName": "GPT-4o Input Tokens",
         "ConsumedQuantity": "1000000", "ConsumedUnit": "Tokens", "EffectiveCost": "5.00"},
        {"ChargePeriodStart": recent, "BillingCurrency": "USD", "ServiceName": "Azure OpenAI",
         "ResourceName": "chat-prod", "ModelName": "gpt-4o", "x_SkuMeterName": "GPT-4o Cached Input Tokens",
         "ConsumedQuantity": "500000", "ConsumedUnit": "Tokens", "EffectiveCost": "0.25"},
        {"ChargePeriodStart": recent, "BillingCurrency": "USD", "ServiceName": "Azure OpenAI",
         "ResourceName": "chat-prod", "ModelName": "gpt-4o", "x_SkuMeterName": "GPT-4o Output Tokens",
         "ConsumedQuantity": "250000", "ConsumedUnit": "Tokens", "EffectiveCost": "3.75"},
        {"ChargePeriodStart": recent, "BillingCurrency": "USD", "ServiceName": "Azure AI Foundry",
         "ResourceName": "batch-prod", "ModelName": "gpt-4o", "x_SkuMeterName": "Provisioned Throughput PTU",
         "ConsumedQuantity": "720", "ConsumedUnit": "Hours", "EffectiveCost": "72.00"},
        {"ChargePeriodStart": recent, "BillingCurrency": "USD", "ServiceName": "Azure OpenAI",
         "ResourceName": "chat-cheap", "ModelName": "gpt-4o-mini", "x_SkuMeterName": "GPT-4o-mini Input Tokens",
         "ConsumedQuantity": "2000000", "ConsumedUnit": "Tokens", "EffectiveCost": "2.00"},
        {"ChargePeriodStart": recent, "BillingCurrency": "USD", "ServiceName": "Azure OpenAI",
         "ResourceName": "chat-cheap", "ModelName": "gpt-4o-mini", "x_SkuMeterName": "GPT-4o-mini Output Tokens",
         "ConsumedQuantity": "1000000", "ConsumedUnit": "Tokens", "EffectiveCost": "3.00"},
    ]


@pytest.fixture
def use_demo(monkeypatch, ai_rows):
    monkeypatch.setattr(tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(tools, "load_demo_cost_rows", lambda: (ai_rows, "demo/data/ai-focus.csv"))


def test_breakdown_groups_cost_by_deployment_model_and_meter(use_demo):
    result = tools.analyze_azure_ai_costs()
    assert result["totals"]["cost"] == pytest.approx(86)
    assert result["totals"]["ptu_cost"] == pytest.approx(72)
    assert result["totals"]["tokens"] == {
        "input": 3_000_000, "output": 1_250_000, "cached_input": 500_000, "unclassified": 0
    }
    assert {row["model"] for row in result["breakdown"]} == {"gpt-4o", "gpt-4o-mini"}
    assert {row["deployment"] for row in result["breakdown"]} == {"chat-prod", "batch-prod", "chat-cheap"}
    assert result["provenance"]["source"] == "local-focus-demo"
    assert result["provenance"]["currency"] == "USD"


def test_token_rates_use_non_ptu_metered_costs(use_demo):
    result = tools.calculate_ai_cost_per_1k_tokens(model="gpt-4o")
    assert result["rates"]["input"]["cost_per_1k_tokens"] == pytest.approx(0.005)
    assert result["rates"]["cached_input"]["cost_per_1k_tokens"] == pytest.approx(0.0005)
    assert result["rates"]["output"]["cost_per_1k_tokens"] == pytest.approx(0.015)
    assert result["provenance"]["window"] == "last 30 days"


def test_ptu_break_even_uses_observed_weighted_payg_rate(use_demo):
    result = tools.analyze_ptu_payg_break_even()
    assert result["monthly_ptu_cost"] == pytest.approx(72)
    assert result["payg_cost_per_1k_tokens"] == pytest.approx(14 / 4_750_000 * 1000)
    assert result["break_even_tokens_per_month"] == pytest.approx(72 / (14 / 4_750_000))
    assert result["observed_volume_above_break_even"] is False
    assert result["provenance"]["currency"] == "USD"


def test_model_mix_outputs_labeled_suggestions(use_demo):
    result = tools.suggest_ai_model_mix_optimization(min_savings_pct=5)
    suggestion = next(row for row in result["suggestions"] if row["current_model"] == "gpt-4o")
    assert suggestion["candidate_model"] == "gpt-4o-mini"
    assert suggestion["type"] == "suggestion"
    assert "Suggestions only" in result["note"]
    assert result["provenance"]["source"] == "local-focus-demo"


def test_conversation_cost_uses_observed_rates(use_demo):
    result = tools.estimate_ai_conversation_cost("gpt-4o", 12_000, 1_500, 2_000)
    assert result["cost_by_token_type"]["input"] == pytest.approx(0.05)
    assert result["cost_by_token_type"]["cached_input"] == pytest.approx(0.001)
    assert result["cost_by_token_type"]["output"] == pytest.approx(0.0225)
    assert result["estimated_cost"] == pytest.approx(0.0735)
    assert result["assumptions"] == []
    assert result["provenance"]["currency"] == "USD"


def test_no_demo_fixture_returns_explicit_error(monkeypatch):
    monkeypatch.setattr(tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(tools, "load_demo_cost_rows", lambda: ([], None))
    result = tools.analyze_azure_ai_costs()
    assert "No local FOCUS cost rows" in result["error"]
    assert "breakdown" not in result
    assert result["provenance"]["source"] == "local-focus-demo"


@pytest.fixture
def no_adx(monkeypatch):
    monkeypatch.setattr(tools, "demo_mode_enabled", lambda: False)
    monkeypatch.delenv("ADX_CLUSTER_URL", raising=False)
    monkeypatch.delenv("ADX_DATABASE", raising=False)
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/sub-1")
    monkeypatch.delenv("HARIS_ALLOWED_COST_SCOPES", raising=False)
    monkeypatch.setattr(tools, "_CM_CACHE", {})


def test_without_adx_reads_cost_management(no_adx, monkeypatch):
    from user_functions import arm_cost_tools

    calls = []

    def fake_request(method, path, api_version, *, body=None, **_):
        calls.append((path, body))
        return {"properties": {
            "columns": [{"name": "Cost"}, {"name": "UsageQuantity"}, {"name": "Meter"},
                        {"name": "UnitOfMeasure"}, {"name": "Currency"}],
            "rows": [[30.0, 10000.0, "5.4 inp Gl 1M Tokens", "1K", "USD"],
                     [60.0, 5000.0, "5.4 opt Gl 1M Tokens", "1K", "USD"],
                     [1.0, 2000.0, "5.4 cd inp Gl 1M Tokens", "1K", "USD"]],
        }}

    monkeypatch.setattr(arm_cost_tools, "_arm_request", fake_request)

    result = tools.analyze_azure_ai_costs()

    assert "error" not in result, result
    assert result["provenance"]["source"] == "cost-management-api"
    assert calls[0][0] == "/subscriptions/sub-1/providers/Microsoft.CostManagement/query"
    assert calls[0][1]["dataset"]["filter"]["dimensions"]["name"] == "ServiceName"
    assert [g["name"] for g in calls[0][1]["dataset"]["grouping"]] == ["Meter", "UnitOfMeasure"]
    rates = tools.calculate_ai_cost_per_1k_tokens(model="5.4")["rates"]
    assert set(rates) == {"input", "output", "cached_input"}
    assert abs(rates["input"]["cost_per_1k_tokens"] - 0.003) < 1e-9
    break_even = tools.analyze_ptu_payg_break_even()
    assert len(calls) == 1  # one Cost Management query serves all AI tools in the window
    assert "error" not in break_even and break_even["break_even_computable"] is False
    assert break_even["monthly_payg_token_cost"] > 0


def test_without_adx_reports_cost_management_failure(no_adx, monkeypatch):
    from user_functions import arm_cost_tools

    monkeypatch.setattr(arm_cost_tools, "_arm_request", lambda *a, **k: {"error": "ARM 403"})
    result = tools.calculate_ai_cost_per_1k_tokens()
    assert "ARM 403" in result["error"]
    assert "rates" not in result



def test_live_arm_result_works_for_ai_breakdown(monkeypatch):
    monkeypatch.setattr(tools, "demo_mode_enabled", lambda: False)
    arm_result = {
        "structuredContent": {
            "raw_data": [{
                "ChargePeriodStart": "2026-12-10",
                "BillingCurrency": "USD",
                "ServiceName": "Azure OpenAI",
                "ResourceName": "chat-prod",
                "ModelName": "gpt-4o",
                "x_SkuMeterName": "GPT-4o Input Tokens",
                "ConsumedQuantity": 1000,
                "ConsumedUnit": "1K Tokens",
                "EffectiveCost": 5,
            }]
        }
    }
    result = tools.analyze_azure_ai_costs(days_back=30, arm_cost_result=arm_result)
    assert "error" not in result
    assert result["totals"]["cost"] == 5
    assert result["breakdown"][0]["model"] == "gpt-4o"
    assert result["provenance"]["source"] == "arm-mcp-cost-management"

def test_demo_window_excludes_stale_rows(use_demo, ai_rows):
    ai_rows[0]["ChargePeriodStart"] = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    result = tools.analyze_azure_ai_costs(days_back=30)
    assert result["row_count"] == 5
    assert result["totals"]["cost"] == pytest.approx(81)


def test_mixed_currencies_are_not_aggregated(use_demo, ai_rows):
    ai_rows[0]["BillingCurrency"] = "EUR"
    result = tools.analyze_azure_ai_costs()
    assert "multiple billing currencies" in result["error"]
    assert result["provenance"]["currency"] == "MIXED"


def test_invalid_conversation_counts_return_error():
    result = tools.estimate_ai_conversation_cost("gpt-4o", -1, 2)
    assert "non-negative integers" in result["error"]
    assert result["provenance"]


def test_token_rates_normalize_thousand_token_units(use_demo, ai_rows):
    ai_rows[0]["ConsumedQuantity"] = "1000"
    ai_rows[0]["ConsumedUnit"] = "1K Tokens"
    result = tools.calculate_ai_cost_per_1k_tokens(model="gpt-4o")
    assert result["rates"]["input"]["cost_per_1k_tokens"] == pytest.approx(0.005)


def test_parallel_ai_tools_share_one_cost_management_query(no_adx, monkeypatch):
    import threading
    import time
    from user_functions import arm_cost_tools

    calls = []

    def slow_request(*args, **kwargs):
        calls.append(1)
        time.sleep(0.2)
        return {"properties": {"columns": [{"name": "Cost"}, {"name": "UsageQuantity"}, {"name": "Meter"},
                                           {"name": "UnitOfMeasure"}, {"name": "Currency"}],
                               "rows": [[1.0, 1.0, "5.4 inp Gl 1M Tokens", "1M", "USD"]]}}

    monkeypatch.setattr(arm_cost_tools, "_arm_request", slow_request)
    threads = [threading.Thread(target=tools.analyze_azure_ai_costs) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 1


def test_model_mix_reprices_usage_on_the_catalog(no_adx, monkeypatch):
    from services import ai_model_catalog
    from user_functions import arm_cost_tools

    monkeypatch.setattr(arm_cost_tools, "_arm_request", lambda *a, **k: {"properties": {
        "columns": [{"name": "Cost"}, {"name": "UsageQuantity"}, {"name": "Meter"},
                    {"name": "UnitOfMeasure"}, {"name": "Currency"}],
        "rows": [[25.0, 10.0, "5.4 inp Gl 1M Tokens", "1M", "USD"],
                 [15.0, 1.0, "5.4 opt Gl 1M Tokens", "1M", "USD"]]}})
    catalog = {
        ("OpenAI GPT5", "5.4", "global"): {"input": 0.0025, "output": 0.015},
        ("OpenAI GPT5", "5.4 mini", "global"): {"input": 0.00075, "output": 0.0045},
        ("OpenAI GPT5", "5.4 nano", "global"): {"input": 0.0001, "output": 0.0005},
        ("MAI", "cyber 1.1", "global"): {"input": 0.0005, "output": 0.003},
        ("OpenAI", "gpt 4.1", "datazone"): {"input": 0.0001, "output": 0.0001},
    }
    monkeypatch.setattr(ai_model_catalog, "get_catalog", lambda: (catalog, {"models": "5"}, None))

    result = tools.suggest_ai_model_mix_optimization()

    [usage] = result["models"]
    assert (usage["current_model"], usage["deployment"], usage["baseline"]) == ("5.4", "global", "list price")
    assert usage["baseline_monthly_cost"] == 40.0
    # nano falls below the default price band; cyber is specialized; gpt 4.1 is another deployment type.
    assert [alt["model"] for alt in usage["alternatives"]] == ["5.4 mini"]
    assert usage["alternatives"][0]["estimated_savings_pct"] == 70.0

    wide = tools.suggest_ai_model_mix_optimization(min_price_ratio=0)
    assert [alt["model"] for alt in wide["models"][0]["alternatives"]] == ["5.4 nano", "5.4 mini"]

