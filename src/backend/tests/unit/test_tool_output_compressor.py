"""Tests for ToolOutputCompressor service."""

import pytest
import json

from services.tool_output_compressor import (
    ToolOutputCompressor,
    CompressionResult,
    ToolOutputStats,
    compress_tool_output,
    get_compressor,
    record_compression_telemetry,
    get_compression_stats,
    _compression_stats,
)


@pytest.fixture(autouse=True)
def clear_state():
    """Clear compression stats before each test."""
    _compression_stats.clear()
    yield
    _compression_stats.clear()


class TestToolOutputStats:
    """Tests for ToolOutputStats dataclass."""

    def test_stats_creation(self):
        stats = ToolOutputStats(total_size=1000, token_count=250)
        assert stats.total_size == 1000
        assert stats.token_count == 250
        assert stats.is_table_data is False
        assert stats.is_json is False


class TestToolOutputCompressor:
    """Tests for ToolOutputCompressor."""

    def test_count_tokens(self):
        compressor = ToolOutputCompressor()
        tokens = compressor._count_tokens("This is a test message.")
        assert tokens > 0
        assert isinstance(tokens, int)

    def test_analyze_output_dict(self):
        compressor = ToolOutputCompressor()
        output = {
            "summary": "Test summary",
            "preview": [
                {"name": "vm1", "cost": 100},
                {"name": "vm2", "cost": 200},
            ]
        }
        stats = compressor._analyze_output(output)
        assert stats.is_json is True
        assert stats.has_summary is True
        assert stats.is_table_data is True
        assert stats.row_count == 2

    def test_analyze_output_list(self):
        compressor = ToolOutputCompressor()
        output = [
            {"id": 1, "value": "a"},
            {"id": 2, "value": "b"},
            {"id": 3, "value": "c"},
        ]
        stats = compressor._analyze_output(output)
        assert stats.is_table_data is True
        assert stats.row_count == 3

    def test_analyze_output_string(self):
        compressor = ToolOutputCompressor()
        output = "Just a plain string"
        stats = compressor._analyze_output(output)
        assert stats.is_json is False
        assert stats.is_table_data is False

    def test_should_compress_small_output(self):
        compressor = ToolOutputCompressor(max_output_tokens=1000)
        output = {"message": "small"}
        assert compressor.should_compress(output) is False

    def test_should_compress_large_output(self):
        compressor = ToolOutputCompressor(max_output_tokens=50)
        # Create output that exceeds threshold
        output = {"data": "x" * 500}
        assert compressor.should_compress(output) is True

    def test_extract_key_metrics(self):
        compressor = ToolOutputCompressor()
        output = {
            "summary": "Cost analysis",
            "totalCost": 1234.56,
            "rowCount": 50,
            "nested": {
                "average": 24.69,
                "max": 100.0
            }
        }
        metrics = compressor._extract_key_metrics(output)
        assert "totalCost" in metrics
        assert metrics["totalCost"] == 1234.56
        assert "rowCount" in metrics
        assert "nested.average" in metrics

    def test_deduplicate_table_rows_no_duplicates(self):
        compressor = ToolOutputCompressor()
        rows = [
            {"name": "a", "value": 1},
            {"name": "b", "value": 2},
            {"name": "c", "value": 3},
        ]
        compressed, removed = compressor._deduplicate_table_rows(rows)
        assert len(compressed) == 3
        assert removed == 0

    def test_deduplicate_table_rows_with_duplicates(self):
        compressor = ToolOutputCompressor()
        # Create 30 rows with many duplicates
        rows = [
            {"type": "vm", "region": "eastus", "cost": i}
            for i in range(30)
        ]
        compressed, removed = compressor._deduplicate_table_rows(rows, max_unique=10)
        assert len(compressed) <= 10
        assert removed > 0

    def test_smart_truncate_preserves_structure(self):
        compressor = ToolOutputCompressor()
        output = {
            "summary": "This is the summary",
            "headers": ["col1", "col2"],
            "preview": [{"col1": f"val{i}", "col2": i} for i in range(100)],
            "metadata": {"query": "test"}
        }
        truncated, headers = compressor._smart_truncate(output, target_tokens=500)
        
        assert "summary" in truncated
        assert truncated["summary"] == "This is the summary"
        assert "headers" in truncated
        assert "preview" in truncated
        assert len(truncated["preview"]) < 100
        assert "summary" in headers

    def test_compress_no_compression_needed(self):
        compressor = ToolOutputCompressor(max_output_tokens=10000)
        output = {"message": "small output"}
        result = compressor.compress(output)
        
        assert result.strategy_used == "none"
        assert result.compression_ratio == 1.0
        assert result.was_truncated is False

    def test_compress_table_deduplication(self):
        compressor = ToolOutputCompressor(max_output_tokens=200)
        output = {
            "summary": "Test data",
            "preview": [
                {"type": "compute", "name": f"vm{i % 5}", "cost": 100 + i}
                for i in range(50)
            ]
        }
        result = compressor.compress(output)
        
        assert result.was_truncated is True
        assert result.compression_ratio < 1.0
        assert result.compressed_tokens < result.original_tokens

    def test_compress_string_truncation(self):
        compressor = ToolOutputCompressor(max_output_tokens=50)
        output = "x" * 1000
        result = compressor.compress(output)
        
        assert result.strategy_used == "string_truncation"
        assert "truncated" in result.compressed_output

    def test_compress_preserves_metrics(self):
        compressor = ToolOutputCompressor(max_output_tokens=100)
        output = {
            "summary": "Cost report",
            "totalCost": 5000.0,
            "preview": [{"name": f"item{i}", "cost": i * 10} for i in range(100)]
        }
        result = compressor.compress(output)
        
        # Metrics should be preserved even after compression
        assert "totalCost" in result.preserved_metrics or 5000.0 in result.preserved_metrics.values()

    def test_compression_result_as_dict(self):
        result = CompressionResult(
            compressed_output='{"test": true}',
            original_tokens=100,
            compressed_tokens=50,
            compression_ratio=0.5,
            strategy_used="smart_truncation",
            was_truncated=True
        )
        d = result.as_dict()
        assert d["original_tokens"] == 100
        assert d["compressed_tokens"] == 50
        assert d["compression_ratio"] == 0.5
        assert d["strategy_used"] == "smart_truncation"


class TestConvenienceFunctions:
    """Tests for module-level convenience functions."""

    def test_get_compressor_singleton(self):
        c1 = get_compressor()
        c2 = get_compressor()
        assert c1 is c2

    def test_compress_tool_output(self):
        output = {"message": "test"}
        result = compress_tool_output(output)
        assert result == json.dumps(output)

    def test_compress_tool_output_large(self):
        output = {"preview": [{"x": i} for i in range(1000)]}
        result = compress_tool_output(output, max_length=1000)
        parsed = json.loads(result)
        assert len(parsed.get("preview", [])) < 1000

    def test_record_compression_telemetry(self):
        record_compression_telemetry("test_tool", 0.5)
        record_compression_telemetry("test_tool", 0.6)
        record_compression_telemetry("test_tool", 0.7)
        
        stats = get_compression_stats()
        assert "test_tool" in stats
        assert stats["test_tool"]["count"] == 3
        assert stats["test_tool"]["avg_ratio"] == pytest.approx(0.6, rel=0.01)

    def test_compression_stats_max_entries(self):
        # Record more than 100 entries
        for i in range(150):
            record_compression_telemetry("flood_tool", 0.5)
        
        # Should only keep last 100
        assert len(_compression_stats["flood_tool"]) == 100


class TestEdgeCases:
    """Tests for edge cases."""

    def test_compress_empty_dict(self):
        compressor = ToolOutputCompressor()
        result = compressor.compress({})
        assert result.compressed_output == "{}"

    def test_compress_empty_list(self):
        compressor = ToolOutputCompressor()
        result = compressor.compress([])
        assert result.compressed_output == "[]"

    def test_compress_nested_structure(self):
        compressor = ToolOutputCompressor(max_output_tokens=500)
        output = {
            "level1": {
                "level2": {
                    "level3": {
                        "data": [i for i in range(100)]
                    }
                }
            },
            "summary": "Nested data"
        }
        result = compressor.compress(output)
        # Should complete without error
        assert result.compressed_output is not None

    def test_compress_with_special_characters(self):
        compressor = ToolOutputCompressor()
        output = {
            "message": "Test with émojis 🎉 and spëcial chars"
        }
        result = compressor.compress(output)
        # JSON may escape unicode, so check the decoded output
        parsed = json.loads(result.compressed_output)
        assert "émojis" in parsed["message"]

    def test_analyze_json_string(self):
        compressor = ToolOutputCompressor()
        json_str = '{"summary": "test", "count": 5}'
        stats = compressor._analyze_output(json_str)
        assert stats.has_summary is True
        assert stats.is_json is True
