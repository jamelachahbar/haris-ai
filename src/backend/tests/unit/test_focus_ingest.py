"""
Unit tests for FOCUS cost ingestion (no Azure required).

Covers:
  - FocusRecord.from_raw normalization (Decimal→float, datetime→ISO, Tags JSON→dict)
  - dedup_id determinism (idempotent re-upload) + to_cosmos_doc shaping
  - cost_store factory defaults to no-op without a backend; no-op methods are safe
  - the no-op ingest path reports validated-but-not-persisted
"""

import importlib
import pytest
import json
from datetime import datetime
from decimal import Decimal

from services.focus_models import DEFAULT_FOCUS_VERSION, FocusRecord


def _sample_raw():
    return {
        "BilledCost": Decimal("0.321600000000000000"),
        "EffectiveCost": Decimal("0.300000000000000000"),
        "ListCost": Decimal("0.500000000000000000"),
        "ContractedCost": Decimal("0.321600000000000000"),
        "BillingCurrency": "USD",
        "ChargePeriodStart": datetime(2026, 6, 11, 0, 0),
        "ChargeCategory": "Usage",
        "ServiceName": "Storage Accounts",
        "ServiceCategory": "Storage",
        "ResourceId": "/subscriptions/x/rg/aoenew-rg/.../aoenewsa",
        "ConsumedQuantity": Decimal("24.0"),
        "ConsumedUnit": "Units/Hour",
        "SkuId": "DZH318Z0BXB9",
        "Tags": '{"Environment":"Hybrid","Division":"Core"}',
        # Azure extension column — must pass through, coerced to JSON-safe.
        "x_BilledCostInUsd": Decimal("0.321600000000000000"),
        "x_BillingExchangeRateDate": datetime(2026, 6, 1, 0, 0),
    }


def test_from_raw_normalizes_types():
    rec = FocusRecord.from_raw(_sample_raw())
    # Decimal → float
    assert isinstance(rec.BilledCost, float) and rec.BilledCost == 0.3216
    assert isinstance(rec.EffectiveCost, float)
    # datetime → ISO string
    assert rec.ChargePeriodStart == "2026-06-11T00:00:00"
    # Tags JSON string → dict
    assert rec.Tags == {"Environment": "Hybrid", "Division": "Core"}
    # focus_version defaulted
    assert rec.focus_version == DEFAULT_FOCUS_VERSION


def test_extension_columns_pass_through_json_safe():
    rec = FocusRecord.from_raw(_sample_raw())
    dumped = rec.model_dump()
    # x_ columns retained
    assert "x_BilledCostInUsd" in dumped
    # and JSON-safe (no Decimal / datetime left)
    assert isinstance(dumped["x_BilledCostInUsd"], float)
    assert isinstance(dumped["x_BillingExchangeRateDate"], str)


def test_dedup_id_is_deterministic_and_distinct():
    a = FocusRecord.from_raw(_sample_raw())
    b = FocusRecord.from_raw(_sample_raw())
    assert a.dedup_id() == b.dedup_id()  # same row → same id (idempotent)

    other_raw = _sample_raw()
    other_raw["ResourceId"] = "/subscriptions/x/rg/other/.../res2"
    c = FocusRecord.from_raw(other_raw)
    assert c.dedup_id() != a.dedup_id()  # different row → different id


def test_to_cosmos_doc_shape():
    rec = FocusRecord.from_raw(_sample_raw())
    doc = rec.to_cosmos_doc(dataset_id="ds123", owner_id="default", tenant_id="default")
    assert doc["datasetId"] == "ds123"
    assert doc["docType"] == "cost_item"
    assert doc["id"].startswith("ds123:")
    assert doc["ownerId"] == "default"
    # cost metrics preserved distinctly
    assert {"BilledCost", "EffectiveCost", "ListCost", "ContractedCost"} <= doc.keys()


def test_from_raw_handles_missing_and_blank_fields():
    rec = FocusRecord.from_raw({"BilledCost": "", "Tags": "", "ChargePeriodStart": None})
    assert rec.BilledCost is None
    assert rec.Tags == {}
    assert rec.ChargePeriodStart is None


def test_from_raw_handles_bad_tags_gracefully():
    rec = FocusRecord.from_raw({"Tags": "not-json{{"})
    assert rec.Tags == {}


# --- cost_store factory ---------------------------------------------------


def _reload_cost_store(monkeypatch):
    import services.cost_store as cs
    importlib.reload(cs)
    return cs


def test_cost_store_defaults_to_noop(monkeypatch):
    monkeypatch.delenv("COST_BACKEND", raising=False)
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    cs = _reload_cost_store(monkeypatch)
    store = cs.get_cost_store()
    assert store.enabled is False
    assert store.ingest([{"id": "x"}], dataset_id="d") == 0
    assert store.list_datasets() == []
    assert store.get_summary("d") == {}
    assert store.query_items("d") == []
    assert store.delete_dataset("d") == 0


def test_cost_store_cosmos_without_endpoint_falls_back(monkeypatch):
    monkeypatch.setenv("COST_BACKEND", "cosmos")
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    cs = _reload_cost_store(monkeypatch)
    store = cs.get_cost_store()
    assert store.enabled is False  # graceful fallback, no crash


def test_get_kpis_unwraps_select_value_scalars():
    """Regression: SELECT VALUE SUM(...) returns a raw scalar (e.g. 543.52),
    not a dict. get_kpis must unwrap that, else every aggregate is None and
    ESR/commitment/untagged silently become non-computable."""
    import services.cost_store as cs

    # A fake container whose query_items returns RAW scalars (as Cosmos does
    # for SELECT VALUE), keyed off what the query is asking for.
    class _FakeContainer:
        def query_items(self, query, parameters, partition_key):
            q = query
            if "SUM(c.EffectiveCost)" in q and "Tags" in q:
                return [3.0]      # untagged
            if "SUM(c.EffectiveCost)" in q and "CommitmentDiscountId" in q:
                return [60.0]     # committed
            if "SUM(c.EffectiveCost)" in q and "ChargeCategory" in q:
                return [0.0]      # credits
            if "SUM(c.EffectiveCost)" in q:
                return [100.0]    # total effective
            if "SUM(c.BilledCost)" in q:
                return [100.0]
            if "SUM(c.ListCost)" in q:
                return [125.0]
            if "COUNT(1)" in q:
                return [12]
            return []

    store = cs.CosmosCostStore.__new__(cs.CosmosCostStore)  # bypass __init__/Cosmos
    store._container = _FakeContainer()

    kpis = {k["id"]: k for k in store.get_kpis("ds1")}
    # ESR = 1 - 100/125 = 20% → computable + green (not N/A as before the fix)
    assert kpis["effective-savings-rate"]["computable"] is True
    assert abs(kpis["effective-savings-rate"]["value"] - 0.20) < 1e-9
    # Untagged 3/100 = 3% → computable green
    assert kpis["untagged-cost"]["computable"] is True
    assert abs(kpis["untagged-cost"]["value"] - 0.03) < 1e-9
    # Commitment 60/100 = 60% → computable
    assert kpis["commitment-coverage"]["computable"] is True


def test_get_kpis_zero_subset_is_computable_not_na():
    """Regression: Cosmos SUM over ZERO matching rows returns empty (→ None),
    not 0. A fully-tagged dataset (0 untagged spend) must show '0% green', NOT
    'N/A'. Subset sums (untagged/committed/credits) coalesce None→0 when the
    dataset has data."""
    import services.cost_store as cs

    class _FakeContainer:
        def query_items(self, query, parameters, partition_key):
            q = query
            # Subset filters match NOTHING → Cosmos returns [] (empty).
            if "SUM(c.EffectiveCost)" in q and ("Tags" in q or "CommitmentDiscountId" in q or "ChargeCategory" in q):
                return []
            if "SUM(c.EffectiveCost)" in q:
                return [970.0]   # total effective (dataset HAS data)
            if "SUM(c.BilledCost)" in q:
                return [970.0]
            if "SUM(c.ListCost)" in q:
                return [973.0]
            if "COUNT(1)" in q:
                return [12]
            return []

    store = cs.CosmosCostStore.__new__(cs.CosmosCostStore)
    store._container = _FakeContainer()
    kpis = {k["id"]: k for k in store.get_kpis("ds1")}
    # Untagged matched nothing → 0%, COMPUTABLE green (the bug made it N/A).
    assert kpis["untagged-cost"]["computable"] is True
    assert kpis["untagged-cost"]["value"] == 0.0
    assert kpis["untagged-cost"]["status"] == "green"
    # Commitment 0 → computable red (not N/A).
    assert kpis["commitment-coverage"]["computable"] is True
    assert kpis["commitment-coverage"]["value"] == 0.0


# --- FinOps KPI calculations (pure, no Azure) -----------------------------


def test_kpis_effective_savings_rate_bands():
    from services.focus_kpis import compute_kpis

    # 25% savings → green
    kpis = {k["id"]: k for k in compute_kpis({"total_effective": 75.0, "total_list": 100.0})}
    esr = kpis["effective-savings-rate"]
    assert esr["computable"] is True
    assert abs(esr["value"] - 0.25) < 1e-9
    assert esr["status"] == "green"

    # 1% savings → red
    kpis = {k["id"]: k for k in compute_kpis({"total_effective": 99.0, "total_list": 100.0})}
    assert kpis["effective-savings-rate"]["status"] == "red"


def test_kpis_untagged_and_commitment():
    from services.focus_kpis import compute_kpis

    kpis = {
        k["id"]: k
        for k in compute_kpis({
            "total_effective": 100.0,
            "total_list": 100.0,
            "untagged_effective": 30.0,   # 30% → red
            "committed_effective": 10.0,  # 10% → red
        })
    }
    assert kpis["untagged-cost"]["status"] == "red"
    assert abs(kpis["untagged-cost"]["value"] - 0.30) < 1e-9
    assert kpis["commitment-coverage"]["status"] == "red"


def test_kpis_mark_non_computable_when_inputs_missing():
    from services.focus_kpis import compute_kpis

    # No ListCost → ESR not computable, not a fake 0.
    kpis = {k["id"]: k for k in compute_kpis({"total_effective": 100.0})}
    esr = kpis["effective-savings-rate"]
    assert esr["computable"] is False
    assert esr["status"] == "na"
    assert "ListCost" in esr["missing_inputs"]


def test_kpis_informational_metrics():
    from services.focus_kpis import compute_kpis

    kpis = {
        k["id"]: k
        for k in compute_kpis({
            "total_effective": 120.0,
            "total_billed": 100.0,
            "total_list": 150.0,
            "day_count": 12,
        })
    }
    assert abs(kpis["amortization-delta"]["value"] - 20.0) < 1e-9
    assert abs(kpis["daily-burn-rate"]["value"] - 10.0) < 1e-9
    assert kpis["amortization-delta"]["status"] == "info"


def test_noop_cost_store_get_kpis(monkeypatch):
    monkeypatch.delenv("COST_BACKEND", raising=False)
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    cs = _reload_cost_store(monkeypatch)
    store = cs.get_cost_store()
    assert store.get_kpis("d") == []


# --- Batched ingest (transactional batch + per-row fallback) ---------------


def test_ingest_uses_batches_of_100():
    import services.cost_store as cs

    class _BatchContainer:
        def __init__(self):
            self.batch_sizes = []
            self.row_upserts = 0
        def execute_item_batch(self, batch_operations, partition_key):
            self.batch_sizes.append(len(batch_operations))
            return [{"statusCode": 200} for _ in batch_operations]
        def upsert_item(self, body):
            self.row_upserts += 1

    store = cs.CosmosCostStore.__new__(cs.CosmosCostStore)
    store._container = _BatchContainer()

    docs = [{"id": f"ds:{i}", "datasetId": "ds", "EffectiveCost": 1.0} for i in range(250)]
    written = store.ingest(docs, dataset_id="ds", manifest={"name": "x"})

    # 250 rows → batches of 100, 100, 50
    assert store._container.batch_sizes == [100, 100, 50]
    assert written == 250
    # manifest written as a single upsert (not via batch)
    assert store._container.row_upserts == 1


def test_ingest_falls_back_to_per_row_on_batch_failure():
    import services.cost_store as cs

    class _FlakyContainer:
        def __init__(self):
            self.row_upserts = 0
        def execute_item_batch(self, batch_operations, partition_key):
            raise RuntimeError("batch not supported / too large")
        def upsert_item(self, body):
            self.row_upserts += 1

    store = cs.CosmosCostStore.__new__(cs.CosmosCostStore)
    store._container = _FlakyContainer()

    docs = [{"id": f"ds:{i}", "datasetId": "ds", "EffectiveCost": 1.0} for i in range(5)]
    written = store.ingest(docs, dataset_id="ds")  # no manifest

    # Batch failed → fell back to 5 per-row upserts, all counted.
    assert written == 5
    assert store._container.row_upserts == 5



# --- Live (ADX) KPIs reuse the same calculator -----------------------------


def test_live_kpis_compute_from_aggregates(monkeypatch):
    """get_live_kpis feeds ADX aggregates into the same compute_kpis()."""
    import services.live_cost_kpis as live

    monkeypatch.setattr(live, "_aggregates_from_adx", lambda days_back: {
        "total_effective": 75.0,
        "total_billed": 75.0,
        "total_list": 100.0,      # → 25% ESR (green, clear of the 20% boundary)
        "untagged_effective": 2.0,  # 2.7% (green)
        "committed_effective": 60.0,  # 80% (green)
        "credits_effective": 0.0,
        "day_count": 30,
    })
    kpis = {k["id"]: k for k in live.get_live_kpis(30)}
    assert kpis["effective-savings-rate"]["status"] == "green"
    assert kpis["commitment-coverage"]["status"] == "green"
    assert kpis["untagged-cost"]["status"] == "green"


def test_live_kpis_empty_when_no_data(monkeypatch):
    import services.live_cost_kpis as live
    monkeypatch.setattr(live, "_aggregates_from_adx", lambda days_back: {})
    assert live.get_live_kpis(30) == []


def test_live_kpis_handles_adx_failure(monkeypatch):
    import services.live_cost_kpis as live
    def _boom(days_back):
        raise RuntimeError("ADX down")
    monkeypatch.setattr(live, "_aggregates_from_adx", _boom)
    assert live.get_live_kpis(30) == []  # swallowed, no crash





# --- Live KPI source separation -----------------------------


def test_live_kpi_accepts_arm_cost_result_without_faking_esr(monkeypatch):
    import services.live_cost_kpis as live

    context = live.get_live_kpi_context(
        30,
        arm_cost_result={
            "daily_costs": [
                {"date": "2026-12-01", "cost": 10.0},
                {"date": "2026-12-02", "cost": 20.0},
            ],
            "currency": "USD",
            "cost_metric": "BilledCost",
            "record_count": 2,
        },
    )

    assert context["source"] == "arm-mcp-cost-management"
    kpis = {item["id"]: item for item in context["kpis"]}
    assert kpis["effective-savings-rate"]["computable"] is False
    assert kpis["commitment-coverage"]["computable"] is False
    assert "daily-burn-rate" not in kpis

def test_analyze_live_kpi_accepts_arm_result_without_adx(monkeypatch):
    import services.live_cost_kpis as live

    monkeypatch.setattr(live, "ADX_CLUSTER_URL", None)
    monkeypatch.setattr(live, "ADX_DATABASE", None)

    from user_functions.cost_analysis_tool import analyze_live_cost_kpis

    result = analyze_live_cost_kpis(
        30,
        arm_cost_result={
            "daily_costs": [{"date": "2026-12-01", "cost": 10.0}],
            "currency": "USD",
            "cost_metric": "BilledCost",
            "record_count": 1,
        },
    )

    assert "error" not in result
    assert result["source"] == "arm-mcp-cost-management"

def test_live_kpi_missing_adx_does_not_recommend_uploaded_focus(monkeypatch):
    import services.live_cost_kpis as live

    monkeypatch.setattr(live, "ADX_CLUSTER_URL", None)
    monkeypatch.setattr(live, "ADX_DATABASE", None)
    monkeypatch.setattr(live, "demo_mode_enabled", lambda: False, raising=False)

    from user_functions.cost_analysis_tool import analyze_live_cost_kpis

    with monkeypatch.context() as scoped:
        scoped.setattr("services.cost_data_source.demo_mode_enabled", lambda: False)
        scoped.setattr("user_functions.arm_cost_tools.query_costs",
                       lambda **_: json.dumps({"error": "AuthorizationFailed"}))
        result = analyze_live_cost_kpis(30)

    assert "error" in result
    assert "uploaded FOCUS" in result["error"]
    assert "AuthorizationFailed" in result["error"]
    assert "Live FinOps Hub (ADX) is not configured" not in result["error"]


def test_live_kpi_fetches_cost_management_when_no_arm_result_or_adx(monkeypatch):
    import services.live_cost_kpis as live

    monkeypatch.setattr(live, "ADX_CLUSTER_URL", None)
    monkeypatch.setattr(live, "ADX_DATABASE", None)
    calls = []

    def fake_query_costs(**kwargs):
        calls.append(kwargs)
        if kwargs.get("include_amortized"):
            return json.dumps({
                "daily_costs": [{"date": "2026-12-01", "cost": 10.0}, {"date": "2026-12-02", "cost": 12.0}],
                "breakdown": {"PricingModel": {"OnDemand": 15.0, "Reservation": 7.0}},
                "currency": "EUR",
                "record_count": 4,
            })
        return json.dumps({"total_cost": 20.0, "currency": "EUR"})

    from user_functions.cost_analysis_tool import analyze_live_cost_kpis

    with monkeypatch.context() as scoped:
        scoped.setattr("services.cost_data_source.demo_mode_enabled", lambda: False)
        scoped.setattr("user_functions.arm_cost_tools.query_costs", fake_query_costs)
        result = analyze_live_cost_kpis(14)

    assert "error" not in result
    assert result["source"] == "arm-mcp-cost-management"
    assert calls[0] == {"days_back": 14, "granularity": "Daily", "group_by": ["PricingModel"], "include_amortized": True}
    kpis = {k["id"]: k for k in result["kpis"]}
    assert kpis["commitment-coverage"]["value"] == pytest.approx(7.0 / 22.0)
    assert kpis["amortization-delta"]["value"] == pytest.approx(2.0)
    assert kpis["daily-burn-rate"]["value"] == pytest.approx(11.0)
    assert kpis["effective-savings-rate"]["computable"] is False


def test_live_kpi_parses_raw_cost_management_rows_from_arm_mcp(monkeypatch):
    import services.live_cost_kpis as live

    raw = {
        "id": "subscriptions/x/providers/Microsoft.CostManagement/query/q1",
        "properties": {
            "columns": [{"name": "PreTaxCost"}, {"name": "UsageDate"}, {"name": "Currency"}],
            "rows": [[10.0, 20261201, "USD"], [12.5, 20261202, "USD"]],
        },
    }
    context = live.get_live_kpi_context(30, arm_cost_result=json.dumps(raw))

    assert context["source"] == "arm-mcp-cost-management"
    assert context["window_start"] == "2026-12-01" and context["window_end"] == "2026-12-02"


def test_finops_kpi_skill_separates_live_and_uploaded_sources():
    from pathlib import Path

    skill_path = Path(__file__).resolve().parents[2] / "skills_catalog" / "finops-kpis" / "SKILL.md"
    skill = skill_path.read_text(encoding="utf-8")
    assert "Do not substitute uploaded FOCUS data" in skill
    assert "offer the uploaded-file path instead" not in skill
# --- agent cost-analysis tools (no-op store path) -------------------------


def test_cost_tools_handle_disabled_store(monkeypatch):
    monkeypatch.delenv("COST_BACKEND", raising=False)
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    # Reset the cost store singleton so the tools see the no-op backend.
    import services.cost_store as cs
    importlib.reload(cs)
    import user_functions.cost_analysis_tool as t
    importlib.reload(t)

    listed = t.list_cost_datasets()
    assert listed["count"] == 0
    assert "note" in listed and listed["note"]

    summ = t.summarize_cost_dataset("anything")
    assert "error" in summ

    items = t.query_cost_items("anything", limit=10)
    assert "error" in items


def test_cost_tools_require_dataset_id(monkeypatch):
    # Force an "enabled" store via monkeypatch so we exercise the arg guard,
    # not the disabled-store short-circuit.
    import user_functions.cost_analysis_tool as t
    importlib.reload(t)

    class _FakeEnabledStore:
        enabled = True
        def get_summary(self, d):
            return {"datasetId": d, "total_effective_cost": 1.0,
                    "total_billed_cost": 1.0, "total_list_cost": 2.0,
                    "estimated_savings_vs_list": 1.0, "by_service_category": []}
        def query_items(self, d, limit=50):
            return [{"id": "x"}]
        def list_datasets(self):
            return [{"datasetId": "ds1"}]

    monkeypatch.setattr(t, "get_cost_store", lambda: _FakeEnabledStore())

    assert "error" in t.summarize_cost_dataset("")  # blank id rejected
    assert "error" in t.query_cost_items("   ", limit=10)

    ok = t.summarize_cost_dataset("ds1")
    assert ok["datasetId"] == "ds1" and ok["total_list_cost"] == 2.0

    capped = t.query_cost_items("ds1", limit=9999)  # over max → still returns
    assert capped["count"] == 1

