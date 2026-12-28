"""Tests for DynamicPromptBuilder service.

Skipped: services.dynamic_prompt_builder module not yet implemented (REFACTOR planned).
"""

import pytest

try:
    from services.dynamic_prompt_builder import (
        DynamicPromptBuilder,
        DynamicPromptResult,
        PromptMetrics,
        build_dynamic_prompt,
        get_prompt_builder,
        record_prompt_metrics,
        get_prompt_metrics_summary,
        _prompt_metrics_history,
    )
except ImportError:
    pytest.skip("services.dynamic_prompt_builder not yet implemented", allow_module_level=True)

from unittest.mock import patch, MagicMock


@pytest.fixture(autouse=True)
def clear_state():
    """Clear all session state before each test."""
    _prompt_metrics_history.clear()
    yield
    _prompt_metrics_history.clear()


class TestPromptMetrics:
    """Tests for PromptMetrics dataclass."""

    def test_prompt_metrics_creation(self):
        metrics = PromptMetrics(
            total_tokens=1000,
            base_prompt_tokens=800,
            facts_tokens=100,
            summary_tokens=100,
            tools_tokens=0,
        )
        assert metrics.total_tokens == 1000
        assert metrics.base_prompt_tokens == 800

    def test_prompt_metrics_as_dict(self):
        metrics = PromptMetrics(
            total_tokens=1000,
            base_prompt_tokens=800,
            facts_tokens=100,
            summary_tokens=100,
            tools_tokens=0,
        )
        d = metrics.as_dict()
        assert d["total_tokens"] == 1000
        assert d["base_prompt_tokens"] == 800
        assert "timestamp" in d


class TestDynamicPromptBuilder:
    """Tests for DynamicPromptBuilder."""

    def test_count_tokens(self):
        builder = DynamicPromptBuilder()
        tokens = builder._count_tokens("This is a test message.")
        assert tokens > 0
        assert isinstance(tokens, int)

    def test_format_facts_section_empty(self):
        builder = DynamicPromptBuilder()
        facts = SessionFacts()
        section = builder._format_facts_section(facts)
        assert section == ""

    def test_format_facts_section_with_preferences(self):
        builder = DynamicPromptBuilder()
        facts = SessionFacts()
        facts.add_fact(KeyFact(category="preference", key="output_format", value="csv"))
        facts.add_fact(KeyFact(category="entity", key="subscription", value="my-sub-123"))
        
        section = builder._format_facts_section(facts)
        assert "<conversation_context>" in section
        assert "output_format: csv" in section
        assert "my-sub-123" in section

    def test_format_facts_section_truncates_long_facts(self):
        builder = DynamicPromptBuilder(max_facts_tokens=50)
        facts = SessionFacts()
        # Add many facts to exceed limit
        for i in range(20):
            facts.add_fact(KeyFact(category="metric", key=f"cost_{i}", value=f"${i*1000}"))
        
        section = builder._format_facts_section(facts)
        assert "[... facts truncated ...]" in section

    def test_format_summary_section_empty(self):
        builder = DynamicPromptBuilder()
        section = builder._format_summary_section("")
        assert section == ""

    def test_format_summary_section_with_content(self):
        builder = DynamicPromptBuilder()
        summary = "The user asked about Azure costs. Total monthly spend is $5000."
        section = builder._format_summary_section(summary)
        
        assert "<conversation_summary>" in section
        assert "$5000" in section

    def test_format_summary_section_truncates_long_summary(self):
        builder = DynamicPromptBuilder(max_summary_tokens=50)
        summary = "This is a very long summary. " * 100
        section = builder._format_summary_section(summary)
        
        assert "[... summary truncated ...]" in section

    def test_detect_relevant_tools_default(self):
        builder = DynamicPromptBuilder()
        tools = builder._detect_relevant_tools()
        
        assert "query_adx_database" in tools
        assert "query_resource_graph" in tools

    def test_detect_relevant_tools_from_cost_query(self):
        builder = DynamicPromptBuilder()
        tools = builder._detect_relevant_tools(query="What is my monthly cost breakdown?")
        
        assert "query_adx_database" in tools
        assert "query_costs" in tools

    def test_detect_relevant_tools_from_export_query(self):
        builder = DynamicPromptBuilder()
        tools = builder._detect_relevant_tools(query="Export the resources to CSV")
        
        assert "generate_azure_resource_csv" in tools or "generate_azure_resource_json" in tools

    def test_detect_relevant_tools_from_anomaly_query(self):
        builder = DynamicPromptBuilder()
        tools = builder._detect_relevant_tools(query="Detect anomalies in my spending")
        
        assert "robust_analyze_timeseries_anomalies" in tools

    def test_detect_relevant_tools_from_facts(self):
        builder = DynamicPromptBuilder()
        facts = SessionFacts()
        facts.add_fact(KeyFact(category="preference", key="output_format", value="csv"))
        
        tools = builder._detect_relevant_tools(facts=facts)
        assert "generate_azure_resource_csv" in tools or "generate_azure_resource_json" in tools

    @patch('services.dynamic_prompt_builder.load_prompt_smart')
    def test_build_prompt_basic(self, mock_load):
        mock_load.return_value = "<haris_agent>Test prompt</haris_agent>"
        
        builder = DynamicPromptBuilder()
        result = builder.build_prompt()
        
        assert isinstance(result, DynamicPromptResult)
        assert result.metrics.total_tokens > 0
        assert result.prompt is not None

    @patch('services.dynamic_prompt_builder.load_prompt_smart')
    def test_build_prompt_with_session_facts(self, mock_load):
        mock_load.return_value = "<haris_agent>Test prompt</haris_agent>"
        
        # Set up session facts
        session_id = "test-session-123"
        facts = SessionFacts()
        facts.add_fact(KeyFact(category="preference", key="format", value="table"))
        session_facts[session_id] = facts
        
        builder = DynamicPromptBuilder()
        result = builder.build_prompt(session_id=session_id)
        
        assert result.has_facts is True
        assert "<conversation_context>" in result.prompt

    @patch('services.dynamic_prompt_builder.load_prompt_smart')
    def test_build_prompt_with_session_summary(self, mock_load):
        mock_load.return_value = "<haris_agent>Test prompt</haris_agent>"
        
        # Set up session summary
        session_id = "test-session-456"
        session_summaries[session_id] = "Previous conversation about Azure costs."
        
        builder = DynamicPromptBuilder()
        result = builder.build_prompt(session_id=session_id)
        
        assert result.has_summary is True
        assert "<conversation_summary>" in result.prompt

    @patch('services.dynamic_prompt_builder.load_prompt_smart')
    def test_build_prompt_force_static(self, mock_load):
        mock_load.return_value = "<haris_agent>Static prompt</haris_agent>"
        
        # Set up facts that should be ignored
        session_id = "test-session-789"
        facts = SessionFacts()
        facts.add_fact(KeyFact(category="preference", key="test", value="ignored"))
        session_facts[session_id] = facts
        
        builder = DynamicPromptBuilder()
        result = builder.build_prompt(session_id=session_id, force_static=True)
        
        assert result.has_facts is False
        assert result.has_summary is False
        assert "<conversation_context>" not in result.prompt

    @patch('services.dynamic_prompt_builder.load_prompt_smart')
    def test_build_prompt_includes_tools(self, mock_load):
        mock_load.return_value = "Test prompt"
        
        builder = DynamicPromptBuilder()
        result = builder.build_prompt(query="What is my cost?")
        
        assert len(result.included_tools) > 0
        assert "query_adx_database" in result.included_tools


class TestConvenienceFunctions:
    """Tests for module-level convenience functions."""

    def test_get_prompt_builder_singleton(self):
        b1 = get_prompt_builder()
        b2 = get_prompt_builder()
        assert b1 is b2

    @patch('services.dynamic_prompt_builder.load_prompt_smart')
    def test_build_dynamic_prompt(self, mock_load):
        mock_load.return_value = "Test prompt"
        result = build_dynamic_prompt()
        assert isinstance(result, DynamicPromptResult)

    def test_record_prompt_metrics(self):
        metrics = PromptMetrics(
            total_tokens=1000,
            base_prompt_tokens=800,
            facts_tokens=100,
            summary_tokens=100,
            tools_tokens=0,
        )
        record_prompt_metrics(metrics)
        
        assert len(_prompt_metrics_history) == 1

    def test_get_prompt_metrics_summary_empty(self):
        summary = get_prompt_metrics_summary()
        assert summary["count"] == 0

    def test_get_prompt_metrics_summary_with_data(self):
        for i in range(5):
            metrics = PromptMetrics(
                total_tokens=1000 + i * 100,
                base_prompt_tokens=800,
                facts_tokens=100 + i * 10,
                summary_tokens=100,
                tools_tokens=0,
            )
            record_prompt_metrics(metrics)
        
        summary = get_prompt_metrics_summary()
        assert summary["count"] == 5
        assert summary["avg_total_tokens"] > 0
        assert summary["max_total_tokens"] == 1400

    def test_prompt_metrics_max_history(self):
        # Record more than 100 entries
        for i in range(150):
            metrics = PromptMetrics(
                total_tokens=1000,
                base_prompt_tokens=800,
                facts_tokens=100,
                summary_tokens=100,
                tools_tokens=0,
            )
            record_prompt_metrics(metrics)
        
        # Should only keep 100
        assert len(_prompt_metrics_history) == 100


class TestDynamicPromptResult:
    """Tests for DynamicPromptResult dataclass."""

    def test_result_creation(self):
        metrics = PromptMetrics(
            total_tokens=1000,
            base_prompt_tokens=800,
            facts_tokens=100,
            summary_tokens=100,
            tools_tokens=0,
        )
        result = DynamicPromptResult(
            prompt="Test prompt",
            metrics=metrics,
            included_tools={"query_adx_database"},
            has_facts=True,
            has_summary=False,
        )
        
        assert result.prompt == "Test prompt"
        assert result.has_facts is True
        assert result.has_summary is False
        assert "query_adx_database" in result.included_tools
