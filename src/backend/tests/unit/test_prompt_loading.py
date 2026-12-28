"""Tests for prompt file loading and model-aware routing."""

import os
import sys
import pytest
from pathlib import Path
from unittest.mock import patch

# Ensure backend is on sys.path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from core.config import get_prompt_path, MODEL_PROMPT_FILES, _AGENT_INSTRUCTIONS_DIR
from services.agent_runner import load_prompt


class TestGetPromptPath:
    """Test the model → prompt file routing in config.get_prompt_path()."""

    def test_gpt5_routes_to_main_prompt(self):
        path = get_prompt_path("gpt-5.2-chat")
        assert path.endswith("haris_agent.xml")
        assert "gpt4" not in path

    def test_gpt6_models_use_main_prompt_and_reasoning_options(self):
        from core.config import get_max_context_tokens, is_reasoning_model, supports_sampling

        for model in ("gpt-6.1-sol", "gpt-6-luna"):
            assert get_prompt_path(model).endswith("haris_agent.xml")
            assert is_reasoning_model(model) and not supports_sampling(model)
        assert get_max_context_tokens("gpt-6.1-sol") == 1050000

    def test_gpt4o_routes_to_gpt4_prompt(self):
        path = get_prompt_path("gpt-4o")
        assert path.endswith("haris_agent-gpt4.xml")

    def test_gpt4o_mini_routes_to_gpt4_prompt(self):
        path = get_prompt_path("gpt-4o-mini")
        assert path.endswith("haris_agent-gpt4.xml")

    def test_gpt41_routes_to_main_prompt(self):
        path = get_prompt_path("gpt-4.1")
        assert path.endswith("haris_agent.xml")
        assert "gpt4" not in path

    def test_o3_routes_to_main_prompt(self):
        path = get_prompt_path("o3")
        assert path.endswith("haris_agent.xml")

    def test_o4_mini_routes_to_main_prompt(self):
        path = get_prompt_path("o4-mini")
        assert path.endswith("haris_agent.xml")

    def test_unknown_model_falls_back_to_default(self):
        path = get_prompt_path("some-unknown-model")
        assert path.endswith("haris_agent.xml")

    def test_none_model_falls_back_to_default(self):
        path = get_prompt_path(None)
        assert path.endswith("haris_agent.xml")

    @patch.dict(os.environ, {"PROMPT_PATH": "/custom/override.xml"})
    def test_env_var_override_wins(self):
        path = get_prompt_path("gpt-5.2-chat")
        assert path == "/custom/override.xml"


class TestPromptFileExists:
    """Verify that all mapped prompt files actually exist on disk."""

    def test_all_mapped_files_exist(self):
        seen = set()
        for key, filename in MODEL_PROMPT_FILES.items():
            if filename in seen:
                continue
            seen.add(filename)
            full_path = os.path.join(_AGENT_INSTRUCTIONS_DIR, filename)
            assert os.path.exists(full_path), (
                f"Prompt file for model key '{key}' not found: {full_path}"
            )

    def test_default_prompt_exists(self):
        path = get_prompt_path(None)
        assert os.path.exists(path), f"Default prompt file not found: {path}"

    def test_prompt_files_are_valid_xml(self):
        """Ensure the XML prompt files parse without errors."""
        import xml.etree.ElementTree as ET

        seen = set()
        for filename in MODEL_PROMPT_FILES.values():
            if filename in seen:
                continue
            seen.add(filename)
            full_path = os.path.join(_AGENT_INSTRUCTIONS_DIR, filename)
            if not os.path.exists(full_path):
                pytest.skip(f"File not found: {full_path}")
            ET.parse(full_path)  # Raises ParseError if invalid

    def test_prompt_files_are_not_empty(self):
        seen = set()
        for filename in MODEL_PROMPT_FILES.values():
            if filename in seen:
                continue
            seen.add(filename)
            full_path = os.path.join(_AGENT_INSTRUCTIONS_DIR, filename)
            if not os.path.exists(full_path):
                pytest.skip(f"File not found: {full_path}")
            size = os.path.getsize(full_path)
            # Prompt files should be substantive (> 1KB)
            assert size > 1000, (
                f"Prompt file {filename} is suspiciously small ({size} bytes) — "
                f"may not contain full instructions"
            )

    def test_historical_forecast_uses_one_tool_call_for_totals_and_bounds(self):
        path = get_prompt_path("gpt-5.4")
        with open(path, encoding="utf-8") as prompt_file:
            prompt = prompt_file.read()
        assert "forecast_monthly_costs(months_ahead=3, history_months=6)" in prompt
        assert "do not call forecast_confidence_bands for the same forecast" in prompt

    @pytest.mark.parametrize("model", ["gpt-5.4", "gpt-4o"])
    def test_cost_routing_has_one_compact_decision_table(self, model):
        import xml.etree.ElementTree as ET

        root = ET.parse(get_prompt_path(model)).getroot()
        routing = root.findall(".//cost_data_routing")
        assert len(routing) == 1
        table = routing[0].text
        assert "| Intent | Primary tool | Fallback / boundary |" in table
        for name in ("query_costs", "query_adx_database",
                     "forecast_costs", "forecast_monthly_costs"):
            assert name in table
        assert "get_azure_cost_management_data" not in "".join(root.itertext())
        assert "query_cost_data_specialized" not in "".join(root.itertext())
        assert "isolation_forest" in "".join(root.itertext())

    @pytest.mark.parametrize("model", ["gpt-5.4", "gpt-4o"])
    def test_azure_and_arm_mcp_boundaries_are_explicit(self, model):
        import xml.etree.ElementTree as ET

        root = ET.parse(get_prompt_path(model)).getroot()
        boundary = root.find(".//mcp_server_boundaries")
        assert boundary is not None
        for marker in ("azmcp", "https://mcp.management.azure.com/", "pricing_get",
                       "query_costs", "forecast_monthly_costs", "discovered"):
            assert marker in boundary.text

    @pytest.mark.parametrize("model", ["gpt-5.4", "gpt-4o"])
    def test_routine_cost_fast_path_has_no_adx_reference_or_skill_prerequisite(self, model):
        import xml.etree.ElementTree as ET

        root = ET.parse(get_prompt_path(model)).getroot()
        routing = root.find(".//cost_data_routing").text
        assert "Routine cost fast path:" in routing
        assert 'granularity="None"' in routing
        assert '| Daily/monthly trend, historical comparison, broader supported scope | query_costs |' in routing
        assert '| Anomaly daily input | query_costs(granularity="Daily") |' in routing
        assert "ARM MCP first; ADX fallback if available" in routing
        assert "No local cost-API query fallback" in routing
        assert "azure_resource_manager__query_costs" in routing
        assert "adx_output=arm_result" in "".join(root.itertext())
        prompt = "".join(root.itertext())
        assert "Skill-loading gate:" in prompt
        assert "A human rejection is not a technical failure" in prompt
        assert "empty ranking table" in prompt
        assert 'First action: Use get_kql_reference("cost by service")' not in prompt
        assert "Use ADX time series first" not in prompt
        assert "Call get_kql_reference(topic) BEFORE" not in prompt
        assert '"all subscriptions" or no scope specified' not in prompt
        assert "immediately query ADX" not in prompt
        assert "First action: Use query_adx_database" not in prompt
        assert "at least two fallback attempts" not in prompt
        assert "after 3 tries" not in prompt
        assert "after 3 attempts" not in prompt


class TestLoadPrompt:
    """Test the load_prompt() function from agent_runner."""

    def test_load_prompt_returns_xml_content(self):
        import services.agent_runner as ar

        # Clear cache to force a fresh load
        ar._prompt_cache = None
        try:
            content = load_prompt("gpt-5.2-chat")
            assert len(content) > 1000, (
                f"Loaded prompt is only {len(content)} chars — "
                f"likely using fallback instead of XML file"
            )
            assert "<agent>" in content or "<system>" in content, (
                "Prompt content doesn't contain expected XML tags"
            )
        finally:
            # Reset cache so we don't affect other tests
            ar._prompt_cache = None

    def test_load_prompt_caches_result(self):
        import services.agent_runner as ar

        ar._prompt_cache = None
        try:
            first = load_prompt("gpt-5.2-chat")
            second = load_prompt("gpt-5.2-chat")
            assert first is second, "Expected cached result (same object)"
        finally:
            ar._prompt_cache = None

    def test_load_prompt_fallback_on_missing_file(self):
        import services.agent_runner as ar

        ar._prompt_cache = None
        try:
            with patch("core.config.get_prompt_path", return_value="/nonexistent/path.xml"):
                content = load_prompt("gpt-5.2-chat")
            assert "FinOps" in content, "Fallback should mention FinOps"
            assert len(content) < 500, "Fallback should be short"
        finally:
            ar._prompt_cache = None


@pytest.mark.parametrize("name", ["haris_agent.xml", "haris_agent-gpt4.xml"])
def test_cost_routing_stops_without_source_and_reports_rejections_as_decisions(name):
    text = (Path(__file__).resolve().parents[2] / "agent_instructions" / name).read_text(encoding="utf-8")
    assert "one authorized ADX query only if query_adx_database is in your tool list" in text
    assert "one Toolbox search returns none" in text or "that one search returns none" in text
    assert "never suggest re-running with approval enabled" in text
    assert "never call learn first" in text
    assert "use the quota tool" in text
    assert "Do not call subscription_list" in text
    assert "FinOps healthcheck/health review: do not call subscription_list" in text
