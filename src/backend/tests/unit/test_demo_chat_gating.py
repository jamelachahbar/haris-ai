"""Regression tests locking in the DEMO_CHAT_MODE hard-gate guarantee.

These tests exist to make the claim in ``services/harness/demo_chat.py``'s
module docstring and ``services/harness/runner.py:stream_response``'s comment
("routing only happens based on the explicit demo-chat flag, live failures
are never silently caught and routed here") a tested contract instead of just
a comment. They also lock in the commitment-savings percentage formatting fix
(coverage/utilization rates are 0-1 ratios from ``commitment_tools`` and must
render as human percentages, not raw decimals).
"""

from __future__ import annotations

import importlib
import json
import os

import pytest

from core import config
from services.harness import demo_chat, runner


@pytest.fixture
def demo_focus_data(monkeypatch):
    from demo.generate import generate_focus_dataframe
    from services.cost_data_source import DemoCostDataSource
    from user_functions import ai_cost_tools

    frame = generate_focus_dataframe()
    rows = frame.to_dict(orient="records")
    monkeypatch.setattr(DemoCostDataSource, "load_focus_dataframe", lambda self: frame.copy())
    monkeypatch.setattr(ai_cost_tools, "load_demo_cost_rows", lambda: (rows, "demo-fixture.parquet"))


def _collect_sse_payloads(chunks):
    payloads = []
    for chunk in chunks:
        assert chunk.startswith("data: ")
        payloads.append(json.loads(chunk[len("data: "):].strip()))
    return payloads


def test_demo_chat_mode_short_circuits_before_any_live_setup(monkeypatch):
    """stream_response must route straight to demo_chat and never touch the
    live Foundry/tool-registration path when DEMO_CHAT_MODE is enabled -- even
    if live config is invalid. This proves the gate is a hard early return,
    not a try/except fallback from a live failure.
    """
    monkeypatch.setattr(config, "DEMO_CHAT_MODE", True)
    # Deliberately break live-path prerequisites; if the live path were ever
    # reached, it would raise/yield an error referencing this sentinel.
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "", raising=False)

    def _boom(*_args, **_kwargs):
        raise AssertionError("live agent setup must not run in demo-chat mode")

    # Any of these being called would mean the gate failed to short-circuit.
    monkeypatch.setattr(runner, "get_mcp_tool_functions_cached", _boom, raising=False)
    monkeypatch.setattr(runner, "load_prompt", _boom, raising=False)

    chunks = list(runner.stream_response("What are my top 5 cost drivers last month?", "test-session"))
    payloads = _collect_sse_payloads(chunks)
    assert any(p.get("event_type") == "done" for p in payloads)
    assert not any(p.get("event_type") == "error" for p in payloads)


def _reload_config_with_env(demo_chat_value, demo_mode_value):
    """Set HARIS_DEMO_CHAT/HARIS_DEMO_MODE directly in os.environ (not via
    monkeypatch, whose teardown runs *after* the test body and would leave
    the shared `core.config` singleton reloaded against the wrong, already
    monkeypatched-away env) and reload core.config so its module-level
    gating logic re-runs against the new values. Returns the previous env
    values so the caller can restore them deterministically.
    """
    previous = {
        "HARIS_DEMO_CHAT": os.environ.get("HARIS_DEMO_CHAT"),
        "HARIS_DEMO_MODE": os.environ.get("HARIS_DEMO_MODE"),
    }
    if demo_chat_value is None:
        os.environ.pop("HARIS_DEMO_CHAT", None)
    else:
        os.environ["HARIS_DEMO_CHAT"] = demo_chat_value
    os.environ["HARIS_DEMO_MODE"] = demo_mode_value
    importlib.reload(config)
    return previous


def _restore_env_and_reload_config(previous):
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    importlib.reload(config)


def test_demo_chat_true_forces_demo_mode_even_if_caller_set_it_false():
    """Reviewer item 3 (core fix): HARIS_DEMO_CHAT=true + HARIS_DEMO_MODE=false
    is the exact dangerous combo -- demo_chat.py's handlers call the *same*
    tool functions the live agent uses (get_azure_cost_management_data,
    analyze_azure_ai_costs, ...), and every one of those tools decides
    demo-vs-live purely from HARIS_DEMO_MODE via
    services.cost_data_source.demo_mode_enabled() /
    user_functions.finops_demo_data.demo_mode_enabled() -- NOT from
    DEMO_CHAT_MODE. If HARIS_DEMO_MODE stayed false, those tools would take
    their live branch (real CostManagementClient + ManagedIdentityCredential/
    AzureCliCredential, real network call) while the reply was still labeled
    "[DEMO MODE]". core/config.py must force HARIS_DEMO_MODE on as soon as
    DEMO_CHAT_MODE resolves true, so every downstream demo_mode_enabled()
    check -- not just this module's own derived flag -- agrees.
    """
    previous = _reload_config_with_env("true", "false")
    try:
        assert config.DEMO_CHAT_MODE is True
        assert config.DEMO_MODE is True, (
            "DEMO_MODE must be forced True once DEMO_CHAT_MODE is True; "
            "otherwise tool-layer demo_mode_enabled() checks still see "
            "HARIS_DEMO_MODE=false and take the live Azure branch."
        )
        assert os.environ["HARIS_DEMO_MODE"].strip().lower() == "true"
    finally:
        _restore_env_and_reload_config(previous)


def test_demo_chat_handlers_never_reach_live_azure_sdk_even_with_dangerous_combo(monkeypatch, demo_focus_data):
    """Behavioral proof, not a string-search proxy: actually invoke the two
    demo_chat handlers that go through get_azure_cost_management_data (the
    one tool with a real live Azure SDK branch) with HARIS_DEMO_CHAT=true /
    HARIS_DEMO_MODE=false supplied by the *caller* -- i.e. exactly the combo
    the reviewer flagged -- while every live Azure SDK entry point that
    branch would use is patched to raise AssertionError if constructed. If
    core/config.py's forced-demo-mode invariant (previous test) ever
    regressed, or if get_azure_cost_management_data's own demo_mode_enabled()
    gate were bypassed, this test would fail with that raised error instead
    of returning a normal offline result.
    """
    previous = _reload_config_with_env("true", "false")
    try:
        assert config.DEMO_MODE is True  # invariant from previous test, re-asserted as a precondition

        def _boom(*_args, **_kwargs):
            raise AssertionError(
                "live Azure SDK entry point constructed from a demo-chat request"
            )

        monkeypatch.setattr("user_functions.azure_cost_management.CostManagementClient", _boom)
        monkeypatch.setattr("user_functions.azure_cost_management.ManagedIdentityCredential", _boom)
        monkeypatch.setattr("user_functions.azure_cost_management.AzureCliCredential", _boom)
        monkeypatch.setattr("user_functions.azure_cost_management.ChainedTokenCredential", _boom)

        tool_name, result, text = demo_chat._handle_cost_drivers(
            "What are my top 5 cost drivers last month?"
        )
        assert tool_name == "get_azure_cost_management_data"
        assert not result.get("error")
        assert "cost driver" in text.lower()

        tool_name2, result2, text2 = demo_chat._handle_anomaly("any cost anomalies recently?")
        assert tool_name2 == "analyze_timeseries_anomalies"
        assert not result2.get("error")
        assert text2
    finally:
        _restore_env_and_reload_config(previous)


def test_demo_chat_ai_cost_never_reaches_live_adx_even_with_dangerous_combo(monkeypatch, demo_focus_data):
    """AI-cost is the demo-chat handler with a live FinOps Hub ADX branch.

    This drives the actual handler while the caller supplies
    HARIS_DEMO_CHAT=true / HARIS_DEMO_MODE=false and patches the live ADX
    client factory to explode. A regression that stops core.config from
    forcing HARIS_DEMO_MODE=true, or that bypasses ai_cost_tools' demo gate,
    would take the live branch and fail here.
    """
    previous = _reload_config_with_env("true", "false")
    try:
        assert config.DEMO_MODE is True
        monkeypatch.setenv("ADX_CLUSTER_URL", "https://sentinel.example.kusto.windows.net")
        monkeypatch.setenv("ADX_DATABASE", "SentinelCosts")

        def _boom(*_args, **_kwargs):
            raise AssertionError("live ADX client constructed from a demo-chat AI-cost request")

        monkeypatch.setattr("utils.azure_clients.get_kusto_client", _boom)

        tool_name, result, text = demo_chat._handle_ai_cost("show ai token cost")
        assert tool_name == "analyze_azure_ai_costs"
        assert not result.get("error")
        assert result["provenance"]["source"] == "local-focus-demo"
        assert "AI / token cost analysis" in text
    finally:
        _restore_env_and_reload_config(previous)


def test_demo_chat_module_requires_no_azure_credential_imports():
    """Static guard (kept in addition to, not instead of, the behavioral
    tests above): the demo adapter module itself should never need to import
    Azure credential/SDK symbols at all -- it only calls user_functions tool
    wrappers, which own the real demo/live branching.
    """
    import inspect

    source = inspect.getsource(demo_chat)
    for forbidden in ("DefaultAzureCredential", "AzureCliCredential", "ClientSecretCredential"):
        assert forbidden not in source


def test_commitments_handler_formats_rates_as_percentages(monkeypatch):
    """Reviewer item B: coverage_rate/utilization rate are 0-1 ratios from
    commitment_tools.analyze_commitment_savings; the demo chat renderer must
    show them as percentages (e.g. "82.3%"), not raw decimals (e.g. "0.823").
    """
    def _fake_analyze_commitment_savings(days_back=90):
        return {
            "data_status": "ok",
            "commitment_coverage": {"coverage_rate": 0.8234, "covered_effective_cost": 1234.5},
            "commitment_utilization": {"rate": 0.9123, "status": "estimated_from_focus_commitment_status"},
            "notes": [],
        }

    monkeypatch.setattr(
        "user_functions.commitment_tools.analyze_commitment_savings",
        _fake_analyze_commitment_savings,
    )

    tool_name, result, text = demo_chat._handle_commitments("commitment savings")
    assert tool_name == "analyze_commitment_savings"
    assert "82.3%" in text
    assert "91.2%" in text
    # The raw ratio must not leak into the rendered text unformatted.
    assert "0.8234" not in text
    assert "0.9123" not in text


@pytest.mark.parametrize("ratio, expected", [
    (0.0, "0.0%"),
    (1.0, "100.0%"),
    (0.5, "50.0%"),
    (None, "n/a"),
    ("not-a-number", "n/a"),
])
def test_pct_helper(ratio, expected):
    assert demo_chat._pct(ratio) == expected


def test_forecast_handler_reads_the_actual_forecast_field(monkeypatch):
    """forecast_month_end() / _forecast_points() return each point's projected
    total under the key "forecast" (see user_functions/forecast_tools.py).
    The demo chat renderer previously looked for "projected_total"/"projected",
    which never exist, so every forecast silently rendered as "n/a" instead of
    a real number even when the tool succeeded. Lock in the correct field name
    plus the confidence-band line.
    """
    def _fake_forecast_month_end(scope=None, history_months=6, cost_field="EffectiveCost"):
        return {
            "forecasts": [{
                "month": "2026-10",
                "actual_to_date": 123.45,
                "forecast": 4567.89,
                "lower_bound": 4000.0,
                "upper_bound": 5100.0,
                "band_available": True,
            }],
            "confidence_method": "test-method",
        }

    monkeypatch.setattr(
        "user_functions.forecast_tools.forecast_month_end",
        _fake_forecast_month_end,
    )

    tool_name, result, text = demo_chat._handle_forecast("forecast my spend")
    assert tool_name == "forecast_month_end"
    assert "$4,567.89" in text
    assert "$123.45" in text
    assert "$4,000.00-$5,100.00" in text
    assert "n/a (simulated)" not in text
