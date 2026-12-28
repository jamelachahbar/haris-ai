"""Canonical deterministic metrics for FOCUS-shaped cost data."""

from typing import Any

__all__ = ["compute_focus_metrics"]


def __getattr__(name: str) -> Any:
    if name == "compute_focus_metrics":
        from services.metrics.focus_metrics import compute_focus_metrics

        return compute_focus_metrics
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
