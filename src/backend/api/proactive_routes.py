"""Durable proactive job and tenant-scoped insight inbox API."""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from auth.dependencies import get_current_user
from api.feature_access import require_weekly_insights
from services.owner_context import resolve_tenant_id
from services.scheduler import JOB_NAMES, dispatch_job, retry_run
from services.scheduler.insights import get_insight_store
from services.scheduler.runner import dispatch_digest_refresh
from services.scheduler.run_store import (
    authorize_tenant,
    configured_cost_scope,
    get_job_run_store,
    scope_owner_id,
    refresh_owner_id,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["proactive-finops"], dependencies=[Depends(require_weekly_insights)])


def _identity(user) -> tuple[str, str]:
    tenant_id = resolve_tenant_id(user.tenant_id)
    authorize_tenant(tenant_id)
    return tenant_id, user.user_id


def _owner_for_user(user) -> str:
    tenant_id, _ = _identity(user)
    return scope_owner_id(tenant_id, configured_cost_scope())


def _refresh_owner_for_user(user) -> str:
    tenant_id, requested_by = _identity(user)
    return refresh_owner_id(tenant_id, configured_cost_scope(), requested_by)


def _read_user_run(store, run_id, user):
    return store.get(run_id, _refresh_owner_for_user(user)) or store.get(
        run_id, _owner_for_user(user),
    )


def _public_run(run: dict[str, Any]) -> dict[str, Any]:
    return {
        key: run.get(key)
        for key in (
            "run_id",
            "job_name",
            "period",
            "executor",
            "status",
            "stage",
            "attempt",
            "max_attempts",
            "available_at",
            "created_at",
            "updated_at",
            "correlation_id",
            "result",
            "error",
            "notification_status",
            "notification_error",
            "report_version",
            "source_insight_id",
            "scope",
            "action_owner_id",
            "evidence_window",
        )
    }


@router.post("/api/insights/{insight_id}/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_weekly_report(insight_id: str, response: Response, user=Depends(get_current_user)):
    """Generate one immutable, personal successor without re-sending weekly mail."""
    try:
        tenant_id, requested_by = _identity(user)
        run, enqueued = await asyncio.to_thread(
            dispatch_digest_refresh, insight_id,
            tenant_id=tenant_id, requested_by=requested_by,
            feature_tenant_id=user.tenant_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Weekly report refresh dispatch failed")
        raise HTTPException(status_code=503, detail="Updated report could not be queued.") from exc
    location = f"/api/jobs/runs/{run['run_id']}"
    response.headers["Location"] = location
    response.headers["Retry-After"] = "2"
    return {
        "run_id": run["run_id"], "status": run["status"], "stage": run["stage"],
        "correlation_id": run["correlation_id"], "status_url": location,
        "deduplicated": not enqueued,
    }


@router.post("/api/jobs/{name}/run", status_code=status.HTTP_202_ACCEPTED)
async def trigger_job(
    name: str,
    response: Response,
    retry_failed: bool = Query(default=False),
    user=Depends(get_current_user),
):
    """Validate and durably enqueue one proactive analysis job."""
    if name not in JOB_NAMES:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown job. Valid jobs: {', '.join(JOB_NAMES)}",
        )
    try:
        tenant_id, requested_by = _identity(user)
        run, enqueued = await asyncio.to_thread(
            dispatch_job,
            name,
            tenant_id=tenant_id,
            requested_by=requested_by,
            feature_tenant_id=user.tenant_id,
            retry_failed=retry_failed,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        logger.warning("Proactive dispatch rejected: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Durable proactive dispatch failed for %s", name)
        raise HTTPException(
            status_code=503,
            detail="The digest could not be queued in durable storage.",
        ) from exc
    location = f"/api/jobs/runs/{run['run_id']}"
    response.headers["Location"] = location
    response.headers["Retry-After"] = "2"
    return {
        "run_id": run["run_id"],
        "status": run["status"],
        "stage": run["stage"],
        "correlation_id": run["correlation_id"],
        "status_url": location,
        "deduplicated": not enqueued,
    }


@router.get("/api/jobs/runs/{run_id}")
async def get_job_run(run_id: str, user=Depends(get_current_user)):
    """Read one durable run, constrained to the caller's authorized tenant/scope."""
    try:
        run = await asyncio.to_thread(_read_user_run, get_job_run_store(), run_id, user)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed reading proactive run %s", run_id)
        raise HTTPException(status_code=503, detail="Job status storage is unavailable.") from exc
    if run is None:
        raise HTTPException(status_code=404, detail="Job run not found.")
    return _public_run(run)


@router.post("/api/jobs/runs/{run_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry_job_run(run_id: str, response: Response, user=Depends(get_current_user)):
    """Requeue a failed run without creating a duplicate period artifact."""
    try:
        store = get_job_run_store()
        run = await asyncio.to_thread(_read_user_run, store, run_id, user)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed reading proactive run %s for retry", run_id)
        raise HTTPException(
            status_code=503,
            detail="Job status storage is unavailable.",
        ) from exc
    if run is None:
        raise HTTPException(status_code=404, detail="Job run not found.")
    retryable_notification = (
        run["status"] == "completed" and run.get("notification_status") == "failed"
    )
    if run["status"] != "failed" and not retryable_notification:
        raise HTTPException(
            status_code=409,
            detail="Only failed runs or failed notifications can be retried.",
        )
    _, requested_by = _identity(user)
    try:
        retried, _ = await asyncio.to_thread(
            retry_run,
            run,
            requested_by=requested_by,
            feature_tenant_id=user.tenant_id,
            store=store,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed requeueing proactive run %s", run_id)
        raise HTTPException(
            status_code=503,
            detail="The digest retry could not be persisted.",
        ) from exc
    location = f"/api/jobs/runs/{retried['run_id']}"
    response.headers["Location"] = location
    response.headers["Retry-After"] = "2"
    return {
        "run_id": retried["run_id"],
        "status": retried["status"],
        "stage": retried["stage"],
        "correlation_id": retried["correlation_id"],
        "status_url": location,
        "deduplicated": True,
    }


@router.get("/api/insights/latest-weekly-digest")
async def latest_weekly_digest(user=Depends(get_current_user)):
    return {"digest": await _resolve_weekly_digest(user)}


@router.get("/api/insights/{insight_id}")
async def exact_weekly_digest(
    insight_id: str,
    reportVersion: Annotated[int | None, Query(ge=1)] = None,
    user=Depends(get_current_user),
):
    return {"insight": await _resolve_weekly_digest(user, insight_id, reportVersion)}


async def _resolve_weekly_digest(user, insight_id=None, report_version=None):
    from services.weekly_digest_access import read_weekly_digest, ReportVersionMismatch

    try:
        return await asyncio.to_thread(
            read_weekly_digest, resolve_tenant_id(user.tenant_id), user.user_id,
            insight_id, report_version, feature_tenant_id=user.tenant_id,
        )
    except (LookupError, PermissionError) as exc:
        raise HTTPException(status_code=404, detail="Weekly report not found.") from exc
    except ReportVersionMismatch as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Weekly report read failed")
        raise HTTPException(status_code=503, detail="Weekly report storage is unavailable.") from exc


@router.get("/api/insights")
async def list_insights(
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    user=Depends(get_current_user),
):
    """List newest insights for the caller's authorized tenant and cost scope."""
    try:
        owner_id = _owner_for_user(user)
        store = get_insight_store()
        items = await asyncio.to_thread(store.list, limit, owner_id)
        personal = await asyncio.to_thread(store.list, limit, _refresh_owner_for_user(user))
        items = sorted(
            items + personal, key=lambda item: item.get("created_at", ""), reverse=True,
        )[:limit]
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to read proactive insight inbox")
        raise HTTPException(status_code=503, detail="Insight inbox is unavailable.") from exc
    return {"count": len(items), "insights": items}
