"""Backward-compatible facade for the canonical FOCUS KPI catalog."""

from services.metrics.kpi_catalog import NON_COMPUTABLE_KPIS, compute_kpis

__all__ = ["compute_kpis", "NON_COMPUTABLE_KPIS"]
