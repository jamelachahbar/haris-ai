"""
FOCUS™ Cost Ingestion REST API
===============================

Offline / snapshot ingestion of FOCUS-format cost & usage data (see
docs/PRD-SkillFactory-CostPlatform.md §6.6, FR-CON-1/4). A FinOps engineer
exports their billing in FOCUS format from their cloud (or maps a non-FOCUS
export into FOCUS) and uploads it here — no live cloud connection required.

Endpoints:
- GET  /api/ingest/health                 — no-auth probe
- POST /api/ingest/canonical              — ingest FOCUS rows (JSON body)
- POST /api/ingest/canonical/file         — ingest an uploaded FOCUS file (CSV or Parquet)
- GET  /api/ingest/datasets               — list ingested dataset manifests
- GET  /api/ingest/datasets/{id}/summary  — spend summary for one dataset
- GET  /api/ingest/datasets/{id}/items    — sample cost rows for one dataset
- DELETE /api/ingest/datasets/{id}        — delete a dataset

All rows are validated against the FOCUS schema (services.focus_models) and
persisted to the durable cost store (services.cost_store). One malformed row
never sinks the whole upload — per-row issues are collected and returned.
"""

from __future__ import annotations

import asyncio
import io
import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from pydantic import BaseModel, Field

from auth.dependencies import get_current_user
from auth.models import UserSession
from services.cost_store import get_cost_store
from services.focus_models import DEFAULT_FOCUS_VERSION, FocusRecord

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ingest", tags=["ingest"])

# Reusable auth dependency (Annotated style) so every route shares one
# declaration and the UserSession type is visible to type checkers.
CurrentUserDep = Annotated[UserSession, Depends(get_current_user)]

# Guardrail: cap rows per request so a giant file can't exhaust memory. Larger
# files should be chunked client-side or routed through a batch pipeline later.
MAX_ROWS_PER_REQUEST = 200_000


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class CanonicalIngestRequest(BaseModel):
    rows: list[dict[str, Any]] = Field(description="FOCUS cost & usage rows")
    dataset_name: str | None = Field(None, description="Human label for this snapshot")
    focus_version: str | None = Field(None, description="FOCUS spec version of the data")


class IngestResult(BaseModel):
    success: bool
    dataset_id: str
    dataset_name: str | None = None
    rows_received: int
    rows_ingested: int
    rows_failed: int
    persisted: bool
    focus_version: str
    errors: list[dict[str, Any]] = Field(default_factory=list)
    message: str


# ---------------------------------------------------------------------------
# Core ingest logic (shared by JSON + file paths)
# ---------------------------------------------------------------------------


def _owner_ctx(user: UserSession) -> tuple[str, str]:
    """Set + return (owner_id, tenant_id) for the current request."""
    from services.owner_context import (
        current_owner_id,
        current_tenant_id,
        set_current_owner,
    )

    try:
        set_current_owner(getattr(user, "user_id", None))
    except Exception:
        pass
    return current_owner_id(), current_tenant_id()


def _ingest_rows(
    rows: list[dict[str, Any]],
    *,
    dataset_name: str | None,
    focus_version: str | None,
    source: str,
    user: UserSession,
) -> IngestResult:
    """Validate FOCUS rows, persist them, and return a structured result."""
    if not rows:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No rows provided")
    if len(rows) > MAX_ROWS_PER_REQUEST:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Too many rows ({len(rows)}); max {MAX_ROWS_PER_REQUEST} per request",
        )

    owner_id, tenant_id = _owner_ctx(user)
    version = focus_version or DEFAULT_FOCUS_VERSION
    dataset_id = uuid.uuid4().hex

    docs: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, raw in enumerate(rows):
        try:
            record = FocusRecord.from_raw(raw, focus_version=version)
            docs.append(record.to_cosmos_doc(
                dataset_id=dataset_id, owner_id=owner_id, tenant_id=tenant_id,
            ))
        except Exception as exc:  # never let one bad row sink the upload
            errors.append({"row": idx, "error": str(exc)})

    manifest = {
        "name": dataset_name or f"FOCUS upload {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
        "source": source,
        "focus_version": version,
        "ownerId": owner_id,
        "tenantId": tenant_id,
        "rows_received": len(rows),
        "rows_ingested": len(docs),
        "rows_failed": len(errors),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    store = get_cost_store()
    written = store.ingest(docs, dataset_id=dataset_id, manifest=manifest)
    persisted = bool(getattr(store, "enabled", False)) and written > 0

    return IngestResult(
        success=True,
        dataset_id=dataset_id,
        dataset_name=manifest["name"],
        rows_received=len(rows),
        rows_ingested=written if persisted else len(docs),
        rows_failed=len(errors),
        persisted=persisted,
        focus_version=version,
        errors=errors[:50],  # cap echoed errors
        message=(
            f"Ingested {written} row(s) into dataset {dataset_id}."
            if persisted
            else "Validated rows, but durable store is disabled — data NOT persisted "
                 "(set COST_BACKEND=cosmos to persist)."
        ),
    )


def _parse_uploaded_file(filename: str, content: bytes) -> list[dict[str, Any]]:
    """Parse an uploaded CSV or Parquet FOCUS file into a list of row dicts.

    Parquet is preferred (FOCUS is column-oriented + Azure exports Parquet).
    Both readers are lazy-imported so the dependency is only needed when used.
    """
    name = (filename or "").lower()
    if name.endswith(".parquet") or name.endswith(".snappy.parquet"):
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="Parquet support requires pyarrow on the server",
            ) from exc
        table = pq.read_table(io.BytesIO(content))
        return table.to_pylist()

    if name.endswith(".csv"):
        import csv

        text = content.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        return list(reader)

    raise HTTPException(
        status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        detail="Unsupported file type; upload .parquet or .csv",
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/health")
async def ingest_health():
    """Unauthenticated probe — reports whether durable persistence is available."""
    store = get_cost_store()
    return {
        "status": "ok",
        "service": "ingest",
        "persistence_enabled": bool(getattr(store, "enabled", False)),
        "backend": getattr(store, "db_path", "(disabled)"),
    }


@router.post("/canonical")
async def ingest_canonical(
    request: CanonicalIngestRequest, user: CurrentUserDep
) -> IngestResult:
    """Ingest FOCUS rows supplied as a JSON body."""
    # Offload validation + (serial) Cosmos writes to a worker thread so the
    # single event loop stays responsive (e.g. an active chat stream keeps
    # flowing) while a large ingest runs. asyncio.to_thread copies the current
    # context, so the owner/tenant contextvars set inside _ingest_rows resolve
    # consistently within that thread.
    return await asyncio.to_thread(
        _ingest_rows,
        request.rows,
        dataset_name=request.dataset_name,
        focus_version=request.focus_version,
        source="json",
        user=user,
    )


@router.post("/canonical/file")
async def ingest_canonical_file(
    user: CurrentUserDep,
    file: Annotated[UploadFile, File()],
    dataset_name: Annotated[str | None, Form()] = None,
    focus_version: Annotated[str | None, Form()] = None,
) -> IngestResult:
    """Ingest an uploaded FOCUS dataset file (CSV or Parquet)."""
    content = await file.read()
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty file")
    # Parquet/CSV parsing is CPU-bound (pyarrow releases the GIL during native
    # work) — offload it off the event loop.
    rows = await asyncio.to_thread(_parse_uploaded_file, file.filename, content)
    return await asyncio.to_thread(
        _ingest_rows,
        rows,
        dataset_name=dataset_name or file.filename,
        focus_version=focus_version,
        source=f"file:{file.filename}",
        user=user,
    )


@router.get("/datasets")
async def list_datasets(user: CurrentUserDep):
    """List ingested dataset manifests."""
    store = get_cost_store()
    datasets = await asyncio.to_thread(store.list_datasets)
    return {"datasets": datasets}


@router.get("/datasets/{dataset_id}/summary")
async def dataset_summary(dataset_id: str, user: CurrentUserDep):
    """Spend summary for one dataset (totals + by-service-category breakdown)."""
    store = get_cost_store()
    # get_summary fans out to several synchronous Cosmos queries (totals,
    # trend, ~7 KPI aggregates) — offload so it doesn't stall the event loop.
    summary = await asyncio.to_thread(store.get_summary, dataset_id)
    if not summary:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found or empty")
    return summary


@router.get("/datasets/{dataset_id}/items")
async def dataset_items(
    dataset_id: str,
    user: CurrentUserDep,
    limit: Annotated[int, Query(ge=1, le=10_000)] = 100,
):
    """Sample cost-item rows for one dataset."""
    store = get_cost_store()
    items = await asyncio.to_thread(store.query_items, dataset_id, limit=limit)
    return {"dataset_id": dataset_id, "items": items}


@router.delete("/datasets/{dataset_id}")
async def delete_dataset(dataset_id: str, user: CurrentUserDep):
    """Delete a dataset and all its cost rows."""
    store = get_cost_store()
    deleted = await asyncio.to_thread(store.delete_dataset, dataset_id)
    return {"dataset_id": dataset_id, "deleted": deleted}


@router.get("/live-kpis")
async def live_kpis(
    user: CurrentUserDep,
    days_back: Annotated[int, Query(ge=1, le=365)] = 30,
):
    """FinOps KPIs computed from the user's LIVE Azure spend (FinOps Hub / ADX).

    Same KPI shape as the uploaded-dataset summary, computed off ``Costs_v1_0``
    (FOCUS-shaped) instead of an uploaded file — so the Cost panel can show a
    live scorecard alongside uploads. Reports ``available: false`` (not an
    error) when ADX isn't configured, so the UI can render a clean empty state.
    """
    from services.live_cost_kpis import get_live_kpis, live_kpis_available

    if not live_kpis_available():
        return {
            "available": False,
            "days_back": days_back,
            "kpis": [],
            "needs_more_data": [],
            "message": "Live FinOps Hub (ADX) is not configured (ADX_CLUSTER_URL / ADX_DATABASE).",
        }
    kpis = await asyncio.to_thread(get_live_kpis, days_back)
    try:
        from services.focus_kpis import NON_COMPUTABLE_KPIS
        needs_more = NON_COMPUTABLE_KPIS
    except Exception:
        needs_more = []
    return {
        "available": True,
        "days_back": days_back,
        "source": "finops-hub-adx",
        "kpis": kpis,
        "needs_more_data": needs_more,
        "message": "" if kpis else f"No live cost data returned for the last {days_back} day(s).",
    }
