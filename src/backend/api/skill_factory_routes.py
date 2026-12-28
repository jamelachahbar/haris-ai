"""Human review of tenant skill proposals."""

import os

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool

from auth.dependencies import get_current_user
from services.skill_factory import get_skill_factory
from services.skill_store import SkillOutcomeUnknown

router = APIRouter(prefix="/api/skill-factory", tags=["skill-factory"])


class ReviewedSkill(BaseModel):
    skill_name: str = Field(min_length=1, max_length=100)
    category: str = Field(min_length=1, max_length=128)
    etag: str = Field(min_length=1, max_length=512)


class PromoteRejectRequest(ReviewedSkill):
    proposal_id: str = Field(min_length=1, max_length=512)


class ShareRequest(PromoteRejectRequest, extra="forbid"):
    confirm_share: StrictBool = Field(description="Confirm the private draft will be visible to the tenant.")


class WithdrawRequest(PromoteRejectRequest, extra="forbid"):
    confirm_withdraw: StrictBool = Field(description="Confirm deletion of this private draft.")


class SaveSkillRequest(BaseModel):
    skill_name: str = Field(min_length=3, max_length=100)


class SmartAuthorRequest(BaseModel):
    skill_name: str | None = Field(default=None, max_length=100)


class LegacyRewriteRequest(ReviewedSkill):
    observed_active_etag: str | None = Field(default=None, max_length=512)
    proposal_id: str | None = Field(default=None, min_length=1, max_length=512)


def _permissions(user) -> dict[str, bool]:
    admins = {item.strip().lower() for item in os.getenv("SKILL_ADMINS", "").split(",") if item.strip()}
    identities = set()
    for field in ("user_id", "username"):
        value = user.get(field) if isinstance(user, dict) else getattr(user, field, None)
        if value:
            identities.add(str(value).lower())
    return {"can_manage": bool(admins & identities), "admins_configured": bool(admins)}


def _require_admin(user=Depends(get_current_user)):
    if not _permissions(user)["can_manage"]:
        raise HTTPException(403, "Skill administrator required")
    return user


def _call(operation, **kwargs):
    try:
        return operation(**kwargs)
    except SkillOutcomeUnknown as exc:
        raise HTTPException(503, {"code": "outcome_unknown", "message": str(exc)}) from None
    except PermissionError:
        raise HTTPException(403, "Verified tenant required") from None
    except Exception:
        raise HTTPException(503, "Skill persistence unavailable") from None


def _mutate(operation, request: BaseModel) -> dict:
    result = _call(operation, **request.model_dump())
    if not result.get("success"):
        if result.get("denied"):
            raise HTTPException(403, "Verified tenant required")
        if result.get("unavailable"):
            raise HTTPException(503, "Skill persistence unavailable")
        raise HTTPException(409 if result.get("conflict") else 400, result.get("error", "Invalid skill"))
    return result


def _summary_failure(summary: dict, result_key: str) -> dict:
    errors = summary["errors"]
    outcome = ("unknown" if any(item.get("outcome") == "unknown" for item in errors)
               else "partial" if summary[result_key] else "unavailable")
    fields = ("skill_name", "category", "proposal_id", "etag", "status")
    return {
        "outcome": outcome,
        result_key: [{key: item[key] for key in fields if key in item}
                     for item in summary[result_key]],
        "errors": [
            {**{key: item[key] for key in ("skill_name", "category") if key in item},
             "outcome": item.get("outcome") if item.get("outcome") in ("unknown", "unavailable") else "failed",
             "error": "Skill outcome unknown; check drafts before retrying"
             if item.get("outcome") == "unknown" else "Skill operation failed"}
            for item in errors
        ],
    }


@router.get("/health")
def skill_factory_health() -> dict:
    return {"status": "ok", "service": "skill-factory", "events_tracked": 0, "skills_generated": 0}


@router.get("/status")
def get_status(user=Depends(get_current_user)) -> dict:
    return _call(_call(get_skill_factory).get_status)


@router.post("/propose")
def propose_skill(user=Depends(get_current_user)) -> dict:
    factory = _call(get_skill_factory)
    proposal = _call(factory.generate_proposal)
    return {"has_proposal": proposal is not None, "proposal": proposal.to_dict() if proposal else None,
            "message": f"Detected reusable workflow: {proposal.skill_name}" if proposal else
                       "No qualifying patterns detected yet."}


def _save(factory, skill_name: str | None = None) -> dict:
    result = _call(factory.save_skill_smart, custom_name=skill_name)
    if not result.get("success"):
        if result.get("outcome") == "unknown":
            raise HTTPException(503, {"code": "outcome_unknown",
                                      "message": "Skill outcome unknown; check drafts before retrying"})
        raise HTTPException(503 if result.get("unavailable") else 400,
                            result.get("error", "Could not save proposal"))
    return result


@router.post("/save")
def save_skill(user=Depends(get_current_user)) -> dict:
    return _save(_call(get_skill_factory))


@router.post("/save-custom")
def save_skill_custom(request: SaveSkillRequest, user=Depends(get_current_user)) -> dict:
    return _save(_call(get_skill_factory), request.skill_name)


@router.post("/save-smart")
def save_skill_smart_route(request: SmartAuthorRequest | None = None, user=Depends(get_current_user)) -> dict:
    factory = _call(get_skill_factory)
    if factory.last_proposal is not None:
        return _save(factory, request.skill_name.strip() if request and request.skill_name else None)
    summary = _call(factory.auto_author_proposals)
    if summary["errors"]:
        raise HTTPException(503, _summary_failure(summary, "authored"))
    if summary["authored"]:
        return {**summary["authored"][0], "authored": summary["authored"],
                "considered": summary.get("considered", 0), "skipped": summary.get("skipped", [])}
    raise HTTPException(400, "No new qualifying patterns detected")


@router.get("/proposals")
def list_proposals(user=Depends(get_current_user)) -> dict:
    factory = _call(get_skill_factory)
    with factory._workflow_lock:
        proposals = [proposal.to_dict() for proposal in factory.proposal_queue]
    return {"count": len(proposals), "proposals": proposals}


@router.get("/generated")
def list_generated(user=Depends(get_current_user)) -> dict:
    factory = _call(get_skill_factory)
    with factory._workflow_lock:
        generated = list(factory.generated_skills)
    return {"count": len(generated), "skills": generated}


@router.post("/clear")
def clear_session(user=Depends(get_current_user)) -> dict:
    _call(_call(get_skill_factory).clear_session)
    return {"success": True, "message": "Skill factory session cleared. Watching fresh."}


@router.get("/rewrites")
def list_rewrites(user=Depends(get_current_user)) -> dict:
    rows = _call(_call(get_skill_factory).list_proposed_rewrites)
    return {"count": len(rows), "rewrites": rows}


@router.post("/rewrite-underperforming")
def rewrite_underperforming(max_rewrites: int = Query(default=5, ge=1, le=5),
                            user=Depends(get_current_user)) -> dict:
    summary = _call(_call(get_skill_factory).rewrite_underperforming_skills, max_rewrites=max_rewrites)
    if summary["errors"]:
        raise HTTPException(503, _summary_failure(summary, "rewritten"))
    return summary


def _reviewed_rewrite(factory, request: LegacyRewriteRequest) -> dict:
    if not request.proposal_id:
        raise HTTPException(409, "Review the proposal and provide its proposal_id")
    rows = _call(factory.list_proposed_skills)
    matches = [row for row in rows if row["skill_name"] == request.skill_name
               and row["category"] == request.category and row["etag"] == request.etag
               and row["proposal_id"] == request.proposal_id
               and row.get("action") == "update"]
    if len(matches) != 1:
        raise HTTPException(409, "Reviewed rewrite is missing or ambiguous")
    return matches[0]


@router.post("/promote-rewrite")
def promote_rewrite(request: LegacyRewriteRequest, user=Depends(_require_admin)) -> dict:
    factory = _call(get_skill_factory)
    row = _reviewed_rewrite(factory, request)
    if row.get("private_draft"):
        raise HTTPException(409, "Share this private draft before promotion")
    if not request.observed_active_etag or request.observed_active_etag != row.get("base_etag"):
        raise HTTPException(409, "Review the current skill revision before promotion")
    return _mutate(factory.promote_skill, PromoteRejectRequest(
        skill_name=request.skill_name, category=request.category, etag=request.etag,
        proposal_id=row["proposal_id"]))


@router.post("/reject-rewrite")
def reject_rewrite(request: LegacyRewriteRequest, user=Depends(get_current_user)) -> dict:
    factory = _call(get_skill_factory)
    row = _reviewed_rewrite(factory, request)
    if row.get("private_draft"):
        return _mutate(factory.withdraw_private_draft, WithdrawRequest(
            skill_name=request.skill_name, category=request.category, etag=request.etag,
            proposal_id=row["proposal_id"], confirm_withdraw=True))
    if not _permissions(user)["can_manage"]:
        raise HTTPException(403, "Skill administrator required")
    return _mutate(factory.reject_proposed_skill, PromoteRejectRequest(
        skill_name=request.skill_name, category=request.category, etag=request.etag,
        proposal_id=row["proposal_id"]))


@router.get("/proposed")
def list_proposed_route(user=Depends(get_current_user)) -> dict:
    factory = _call(get_skill_factory)
    proposed = _call(factory.list_proposed_skills)
    return {"count": len(proposed), "proposed": proposed, "active": _call(factory.list_active_skills),
            **_permissions(user)}


@router.get("/proposed/count")
def count_proposed_route(user=Depends(get_current_user)) -> dict:
    """Drafts this user can act on: their own private ones and, for an administrator, those shared for review."""
    can_manage = _permissions(user)["can_manage"]
    proposed = _call(_call(get_skill_factory).list_proposed_skills)
    return {"count": sum(can_manage or bool(row.get("private_draft")) for row in proposed)}


@router.post("/share")
def share_route(request: ShareRequest, user=Depends(get_current_user)) -> dict:
    if not request.confirm_share:
        raise HTTPException(422, "Confirm sharing this private draft with your tenant")
    return _mutate(_call(get_skill_factory).share_private_draft, request)


@router.post("/withdraw")
def withdraw_route(request: WithdrawRequest, user=Depends(get_current_user)) -> dict:
    if not request.confirm_withdraw:
        raise HTTPException(422, "Confirm withdrawal of this private draft")
    return _mutate(_call(get_skill_factory).withdraw_private_draft, request)


@router.post("/promote")
def promote_route(request: PromoteRejectRequest, user=Depends(_require_admin)) -> dict:
    return _mutate(_call(get_skill_factory).promote_skill, request)


@router.post("/reject")
def reject_route(request: PromoteRejectRequest, user=Depends(_require_admin)) -> dict:
    return _mutate(_call(get_skill_factory).reject_proposed_skill, request)


@router.post("/retire")
def retire_route(request: ReviewedSkill, user=Depends(_require_admin)) -> dict:
    return _mutate(_call(get_skill_factory).retire_skill, request)
