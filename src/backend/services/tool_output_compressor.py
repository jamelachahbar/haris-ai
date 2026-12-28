"""
Tool Output Compression Service.

US-004: Intelligently compress tool outputs while preserving relevant information.
Replaces the simple truncation approach with intelligent compression.
"""

import json
import logging
import re
import tiktoken
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union
from datetime import datetime

from core import config

logger = logging.getLogger(__name__)

# Token encoder for accurate counting
try:
    _encoding = tiktoken.get_encoding("cl100k_base")
except Exception:
    _encoding = None


@dataclass
class CompressionResult:
    """Result of tool output compression."""
    compressed_output: str
    original_tokens: int
    compressed_tokens: int
    compression_ratio: float
    strategy_used: str
    preserved_headers: List[str] = field(default_factory=list)
    preserved_metrics: Dict[str, Any] = field(default_factory=dict)
    was_truncated: bool = False
    full_data_hash: Optional[str] = None  # Reference for export

    def as_dict(self) -> Dict[str, Any]:
        return {
            "original_tokens": self.original_tokens,
            "compressed_tokens": self.compressed_tokens,
            "compression_ratio": self.compression_ratio,
            "strategy_used": self.strategy_used,
            "was_truncated": self.was_truncated,
        }


@dataclass 
class ToolOutputStats:
    """Statistics about tool output for compression decisions."""
    total_size: int
    token_count: int
    is_table_data: bool = False
    is_json: bool = False
    row_count: int = 0
    column_count: int = 0
    has_summary: bool = False
    has_headers: bool = False
    unique_row_patterns: int = 0


class ToolOutputCompressor:
    """
    Intelligently compresses tool outputs while preserving relevant information.
    
    Strategies (in order of preference):
    1. No compression - if under threshold
    2. Table deduplication - collapse similar rows with counts
    3. Smart truncation - preserve headers, metrics, summary
    4. LLM summarization - for very large unstructured outputs
    """

    def __init__(
        self,
        max_output_tokens: Optional[int] = None,
        compression_threshold: float = 0.7,
        enable_llm_summarization: bool = False,
    ):
        self.max_output_tokens = max_output_tokens or config.MAX_TOOL_OUTPUT_LENGTH // 4  # Rough char-to-token
        self.compression_threshold = compression_threshold
        self.enable_llm_summarization = enable_llm_summarization

    def _count_tokens(self, text: str) -> int:
        """Count tokens in text using tiktoken."""
        if _encoding is None:
            return len(text) // 4  # Rough estimate
        try:
            return len(_encoding.encode(text))
        except Exception:
            return len(text) // 4

    def _analyze_output(self, output: Any) -> ToolOutputStats:
        """Analyze tool output structure to determine best compression strategy."""
        if isinstance(output, str):
            try:
                parsed = json.loads(output)
                return self._analyze_output(parsed)
            except json.JSONDecodeError:
                return ToolOutputStats(
                    total_size=len(output),
                    token_count=self._count_tokens(output),
                    is_json=False,
                )

        serialized = json.dumps(output) if not isinstance(output, str) else output
        stats = ToolOutputStats(
            total_size=len(serialized),
            token_count=self._count_tokens(serialized),
            is_json=isinstance(output, (dict, list)),
        )

        if isinstance(output, dict):
            stats.has_summary = "summary" in output or "description" in output
            stats.has_headers = "headers" in output or "columns" in output
            
            # Check for table-like data
            if "preview" in output and isinstance(output["preview"], list):
                stats.is_table_data = True
                stats.row_count = len(output["preview"])
                if stats.row_count > 0 and isinstance(output["preview"][0], dict):
                    stats.column_count = len(output["preview"][0])
                    # Count unique row patterns (for deduplication)
                    patterns = set()
                    for row in output["preview"][:100]:  # Sample first 100
                        pattern = tuple(sorted(row.keys()))
                        patterns.add(pattern)
                    stats.unique_row_patterns = len(patterns)

            if "values" in output and isinstance(output["values"], list):
                stats.is_table_data = True
                stats.row_count = len(output["values"])
                if stats.row_count > 0 and isinstance(output["values"][0], (list, tuple)):
                    stats.column_count = len(output["values"][0])

        elif isinstance(output, list):
            stats.is_table_data = True
            stats.row_count = len(output)
            if stats.row_count > 0 and isinstance(output[0], dict):
                stats.column_count = len(output[0])

        return stats

    def should_compress(self, output: Any, stats: Optional[ToolOutputStats] = None) -> bool:
        """Determine if output needs compression."""
        if stats is None:
            stats = self._analyze_output(output)
        return stats.token_count > (self.max_output_tokens * self.compression_threshold)

    def _extract_key_metrics(self, output: Dict[str, Any]) -> Dict[str, Any]:
        """Extract key metrics and numbers from output."""
        metrics = {}
        
        # Common metric patterns
        metric_keys = [
            "total", "count", "sum", "average", "avg", "min", "max",
            "cost", "price", "amount", "percentage", "rate", "ratio",
            "totalCost", "totalCount", "rowCount", "estimatedCost",
        ]
        
        def extract_recursive(obj: Any, prefix: str = "") -> None:
            if isinstance(obj, dict):
                for key, value in obj.items():
                    full_key = f"{prefix}.{key}" if prefix else key
                    if any(mk in key.lower() for mk in metric_keys):
                        if isinstance(value, (int, float)):
                            metrics[full_key] = value
                        elif isinstance(value, str) and re.match(r'^[\d,.]+$', value):
                            metrics[full_key] = value
                    elif isinstance(value, (dict, list)):
                        extract_recursive(value, full_key)
            elif isinstance(obj, list) and len(obj) > 0:
                extract_recursive(obj[0], prefix)
        
        extract_recursive(output)
        return metrics

    def _deduplicate_table_rows(
        self, 
        rows: List[Dict[str, Any]], 
        max_unique: int = 20
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Deduplicate similar rows by grouping and counting.
        Returns (compressed_rows, total_duplicates_removed).
        """
        if len(rows) <= max_unique:
            return rows, 0

        # Group rows by a subset of key columns (first 3 non-numeric columns)
        def get_row_key(row: Dict[str, Any]) -> str:
            key_cols = []
            for k, v in sorted(row.items())[:5]:
                if not isinstance(v, (int, float)):
                    key_cols.append(f"{k}:{v}")
            return "|".join(key_cols)

        groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            key = get_row_key(row)
            if key not in groups:
                groups[key] = []
            groups[key].append(row)

        # Take representative rows with counts
        compressed = []
        for key, group in sorted(groups.items(), key=lambda x: -len(x[1]))[:max_unique]:
            representative = group[0].copy()
            if len(group) > 1:
                representative["_count"] = len(group)
                representative["_note"] = f"Represents {len(group)} similar entries"
            compressed.append(representative)

        total_removed = len(rows) - len(compressed)
        return compressed, total_removed

    def _smart_truncate(
        self, 
        output: Dict[str, Any], 
        target_tokens: int
    ) -> Tuple[Dict[str, Any], List[str]]:
        """
        Smart truncation that preserves structure.
        Returns (truncated_output, preserved_headers).
        """
        preserved_headers = []
        result = {}

        # Always preserve these keys
        preserve_keys = ["summary", "description", "headers", "columns", "metadata", "query", "error"]
        for key in preserve_keys:
            if key in output:
                result[key] = output[key]
                preserved_headers.append(key)

        # Preserve key metrics
        metrics = self._extract_key_metrics(output)
        if metrics:
            result["_extracted_metrics"] = metrics

        # Handle preview/values data
        data_keys = ["preview", "values", "data", "results", "rows"]
        for key in data_keys:
            if key in output and isinstance(output[key], list):
                data = output[key]
                # Deduplicate first
                if len(data) > 0 and isinstance(data[0], dict):
                    compressed, removed = self._deduplicate_table_rows(data)
                    if removed > 0:
                        result[key] = compressed
                        result["_data_note"] = f"Compressed from {len(data)} to {len(compressed)} rows"
                    else:
                        # Just take first/last samples
                        sample_size = min(25, len(data))
                        result[key] = data[:sample_size]
                        if len(data) > sample_size:
                            result["_data_note"] = f"Showing {sample_size} of {len(data)} rows"
                else:
                    result[key] = data[:50]
                preserved_headers.append(key)
                break

        # Check if still too large
        current_tokens = self._count_tokens(json.dumps(result))
        if current_tokens > target_tokens:
            # Further reduce data
            for key in data_keys:
                if key in result and isinstance(result[key], list):
                    result[key] = result[key][:10]
                    result["_data_note"] = f"Further truncated to 10 rows due to size limits"

        return result, preserved_headers

    def compress(
        self, 
        output: Any,
        tool_name: Optional[str] = None,
    ) -> CompressionResult:
        """
        Main compression entry point.
        Returns CompressionResult with compressed output and metadata.
        """
        # Serialize if needed
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except json.JSONDecodeError:
                pass

        original_str = json.dumps(output) if not isinstance(output, str) else output
        original_tokens = self._count_tokens(original_str)

        # Check if compression needed
        stats = self._analyze_output(output)
        if not self.should_compress(output, stats):
            return CompressionResult(
                compressed_output=original_str,
                original_tokens=original_tokens,
                compressed_tokens=original_tokens,
                compression_ratio=1.0,
                strategy_used="none",
            )

        logger.debug(f"Compressing tool output: {original_tokens} tokens, is_table={stats.is_table_data}")

        # Strategy selection
        compressed_output = output
        strategy = "unknown"
        preserved_headers: List[str] = []
        preserved_metrics: Dict[str, Any] = {}

        if isinstance(output, dict):
            # Extract metrics first (always preserved)
            preserved_metrics = self._extract_key_metrics(output)

            if stats.is_table_data and stats.row_count > 20:
                # Try table deduplication
                strategy = "table_deduplication"
                for key in ["preview", "values", "data", "results"]:
                    if key in output and isinstance(output[key], list):
                        compressed_rows, removed = self._deduplicate_table_rows(output[key])
                        if removed > 0:
                            compressed_output = output.copy()
                            compressed_output[key] = compressed_rows
                            compressed_output["_compression"] = {
                                "original_rows": stats.row_count,
                                "compressed_rows": len(compressed_rows),
                                "duplicates_removed": removed
                            }
                            break

            # Check if still too large
            compressed_str = json.dumps(compressed_output)
            if self._count_tokens(compressed_str) > self.max_output_tokens:
                # Fall back to smart truncation
                strategy = "smart_truncation"
                compressed_output, preserved_headers = self._smart_truncate(
                    output, 
                    int(self.max_output_tokens * 0.8)
                )

        elif isinstance(output, list):
            # Direct list - deduplicate
            strategy = "list_deduplication"
            if len(output) > 0 and isinstance(output[0], dict):
                compressed_output, _ = self._deduplicate_table_rows(output)
            else:
                compressed_output = output[:50]
                strategy = "list_truncation"

        elif isinstance(output, str):
            # String output - simple truncation
            strategy = "string_truncation"
            max_chars = self.max_output_tokens * 4  # Rough estimate
            if len(output) > max_chars:
                compressed_output = output[:max_chars] + "\n\n[... truncated ...]"

        # Final serialization
        compressed_str = json.dumps(compressed_output) if not isinstance(compressed_output, str) else compressed_output
        compressed_tokens = self._count_tokens(compressed_str)

        result = CompressionResult(
            compressed_output=compressed_str,
            original_tokens=original_tokens,
            compressed_tokens=compressed_tokens,
            compression_ratio=compressed_tokens / original_tokens if original_tokens > 0 else 1.0,
            strategy_used=strategy,
            preserved_headers=preserved_headers,
            preserved_metrics=preserved_metrics,
            was_truncated=compressed_tokens < original_tokens,
        )

        logger.info(
            f"Tool output compressed: {original_tokens} -> {compressed_tokens} tokens "
            f"({result.compression_ratio:.1%}), strategy={strategy}"
        )

        return result


# Global compressor instance
_compressor: Optional[ToolOutputCompressor] = None


def get_compressor() -> ToolOutputCompressor:
    """Get or create global compressor instance."""
    global _compressor
    if _compressor is None:
        _compressor = ToolOutputCompressor()
    return _compressor


def compress_tool_output(
    output: Any,
    tool_name: Optional[str] = None,
    max_length: Optional[int] = None,
) -> str:
    """
    Convenience function to compress tool output.
    Drop-in replacement for safe_tool_output() with intelligent compression.
    """
    compressor = get_compressor()
    if max_length:
        compressor.max_output_tokens = max_length // 4
    
    result = compressor.compress(output, tool_name)
    return result.compressed_output


# Telemetry tracking
_compression_stats: Dict[str, List[float]] = {}


def record_compression_telemetry(tool_name: str, ratio: float) -> None:
    """Record compression ratio for telemetry."""
    if tool_name not in _compression_stats:
        _compression_stats[tool_name] = []
    _compression_stats[tool_name].append(ratio)
    # Keep only last 100 per tool
    _compression_stats[tool_name] = _compression_stats[tool_name][-100:]


def get_compression_stats() -> Dict[str, Dict[str, float]]:
    """Get compression statistics per tool."""
    stats = {}
    for tool, ratios in _compression_stats.items():
        if ratios:
            stats[tool] = {
                "avg_ratio": sum(ratios) / len(ratios),
                "min_ratio": min(ratios),
                "max_ratio": max(ratios),
                "count": len(ratios),
            }
    return stats
