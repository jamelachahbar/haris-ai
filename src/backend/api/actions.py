from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from auth.dependencies import get_current_user
from api.feature_access import (
    hide_action_center_summary_fields,
    hide_action_center_ledger_records,
    hide_action_proposals_from_timeline,
    require_action_access,
    user_feature_enabled,
)
from services.actions.models import ActionProposal, ActionProposalCreate, ResourceTimelinePage
from services.actions.service import (
    ActionExecutionFailed,
    ActionLifecycleConflict,
    ActionNotFound,
    ActionService,
    ActionServiceError,
    ExecutionDisabled,
    InvalidActionPayload,
    InvalidActionTransition,
    PolicyDenied,
    ReplacementExists,
    RetryExists,
    get_action_service,
)

router = APIRouter(prefix="/api/actions", tags=["actions"], dependencies=[Depends(require_action_access)])
CurrentUser = Annotated[object, Depends(get_current_user)]
ActionServiceDep = Annotated[ActionService, Depends(get_action_service)]


class RejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class VerifyRequest(BaseModel):
    window_days: int = Field(default=7, ge=1, le=90)


class ReplacementRequest(BaseModel):
    proposed: dict = Field(
        ...,
        description=(
            "User-confirmed structured payload: {'tags': {name: value}} for "
            "set_tag or {'vm_size': '...'} for vm_resize."
        ),
    )


class DismissRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ActionNotFound):
        return HTTPException(status_code=404, detail="Action proposal not found")
    if isinstance(exc, PolicyDenied):
        return HTTPException(status_code=403, detail={"reasons": exc.reasons})
    if isinstance(exc, ReplacementExists):
        return HTTPException(
            status_code=409,
            detail={
                "code": "replacement_exists",
                "message": str(exc),
                "replacement_id": exc.replacement_id,
            },
        )
    if isinstance(exc, RetryExists):
        return HTTPException(
            status_code=409,
            detail={
                "code": "retry_exists",
                "message": str(exc),
                "retry_id": exc.retry_id,
            },
        )
    if isinstance(exc, ActionLifecycleConflict):
        return HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, (InvalidActionTransition, ExecutionDisabled)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, InvalidActionPayload):
        return HTTPException(
            status_code=422,
            detail={"code": "invalid_action_payload", "message": str(exc)},
        )
    if isinstance(exc, ActionExecutionFailed):
        failure = exc.failure
        return HTTPException(
            status_code=(
                503 if failure.code == "execution_identity_unavailable"
                else 403 if failure.stage == "identity" or failure.code == "user_lacks_write_on_scope"
                else 502
            ),
            detail={
                "message": failure.message,
                "code": failure.code,
                "stage": failure.stage,
                "operation_outcome": failure.operation_outcome,
                "retry_safe": failure.retry_safe,
                "provider_status_code": failure.provider_status_code,
                "provider_error_code": failure.provider_error_code,
                "provider_request_id": failure.provider_request_id,
                "target_scope": failure.target_scope,
                "missing_action": failure.missing_action,
                "execution_attempt_id": exc.execution_attempt_id,
            },
        )
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, ActionServiceError):
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


@router.post("/proposals", status_code=status.HTTP_201_CREATED)
async def create_proposal(
    body: ActionProposalCreate,
    user: CurrentUser,
    service: ActionServiceDep,
) -> ActionProposal:
    try:
        return await asyncio.to_thread(service.create_proposal, body, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/proposals")
async def list_proposals(
    user: CurrentUser,
    service: ActionServiceDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    proposal_status: Annotated[str | None, Query(alias="status")] = None,
) -> dict:
    items = await asyncio.to_thread(
        service.list_proposals, user, limit=limit, status=proposal_status
    )
    return {"count": len(items), "proposals": items}


@router.get("/approval-queue")
async def list_approval_queue(
    user: CurrentUser,
    service: ActionServiceDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict:
    try:
        items = await asyncio.to_thread(
            service.list_approval_proposals, user, limit=limit
        )
        return {"count": len(items), "proposals": items}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/proposals/{action_id}")
async def get_proposal(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> ActionProposal:
    try:
        return await asyncio.to_thread(service.get_proposal, action_id, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/proposals/{action_id}/preflight")
async def preflight_proposal(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> dict:
    try:
        return await asyncio.to_thread(service.preflight, action_id, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/approve")
async def approve_proposal(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> ActionProposal:
    try:
        return await asyncio.to_thread(service.approve, action_id, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.delete("/proposals/{action_id}/approvals/me")
async def withdraw_own_approval(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> ActionProposal:
    try:
        return await asyncio.to_thread(service.withdraw_approval, action_id, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/reservation-handoff/complete")
async def complete_reservation_handoff(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> ActionProposal:
    try:
        return await asyncio.to_thread(
            service.complete_reservation_handoff, action_id, user,
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/reject")
async def reject_proposal(
    action_id: str,
    body: RejectRequest,
    user: CurrentUser,
    service: ActionServiceDep,
) -> ActionProposal:
    try:
        return await asyncio.to_thread(
            service.reject, action_id, user, body.reason
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/replacement", status_code=status.HTTP_201_CREATED)
async def create_replacement_proposal(
    action_id: str,
    body: ReplacementRequest,
    user: CurrentUser,
    service: ActionServiceDep,
) -> ActionProposal:
    """Create a NEW proposal for a stored payload that can never execute.

    The source is left unchanged; the replacement needs fresh approval.
    """
    try:
        return await asyncio.to_thread(
            service.create_replacement, action_id, user, body.proposed
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/dismiss")
async def dismiss_proposal(
    action_id: str,
    user: CurrentUser,
    service: ActionServiceDep,
    body: DismissRequest | None = None,
) -> ActionProposal:
    try:
        return await asyncio.to_thread(
            service.dismiss, action_id, user, body.reason if body else None
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/retry", status_code=status.HTTP_201_CREATED)
async def retry_proposal(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> ActionProposal:
    try:
        return await asyncio.to_thread(service.retry_proposal, action_id, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/execute")
async def execute_proposal(
    action_id: str, user: CurrentUser, service: ActionServiceDep
) -> ActionProposal:
    try:
        return await asyncio.to_thread(service.execute, action_id, user)
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/proposals/{action_id}/verify")
async def verify_proposal(
    action_id: str,
    user: CurrentUser,
    service: ActionServiceDep,
    body: VerifyRequest | None = None,
) -> ActionProposal:
    try:
        return await asyncio.to_thread(
            service.verify,
            action_id,
            user,
            window_days=body.window_days if body else 7,
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/ledger")
async def list_ledger(
    user: CurrentUser,
    service: ActionServiceDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict:
    entries = await asyncio.to_thread(service.list_ledger, user, limit=limit)
    if not user_feature_enabled("action_center", user):
        entries = hide_action_center_ledger_records(entries)
    return {"count": len(entries), "entries": entries}


@router.get("/ledger/summary")
async def get_ledger_summary(user: CurrentUser, service: ActionServiceDep) -> dict:
    summary = await asyncio.to_thread(service.ledger_summary, user)
    return summary if user_feature_enabled("action_center", user) else hide_action_center_summary_fields(summary)


@router.get("/ledger/resource-timeline", response_model=ResourceTimelinePage)
async def get_resource_timeline(
    user: CurrentUser,
    service: ActionServiceDep,
    page_size: Annotated[int, Query(ge=1, le=200)] = 100,
    cursor: Annotated[str | None, Query(min_length=1, max_length=16384)] = None,
) -> ResourceTimelinePage:
    try:
        page = await asyncio.to_thread(
            service.resource_timeline, user, page_size=page_size, cursor=cursor,
        )
        return page if user_feature_enabled("action_center", user) else hide_action_proposals_from_timeline(page)
    except Exception as exc:
        raise _http_error(exc) from exc
