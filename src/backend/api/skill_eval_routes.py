"""Authenticated team leaderboard and administrator improvement proposals."""

import os
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.skill_factory_routes import _call, _mutate, _permissions, _require_admin
from auth.dependencies import get_current_user
from services import skill_eval
from services.skill_eval import SkillScore, get_skill_evaluator
from services.skill_factory import get_skill_factory

router = APIRouter(prefix="/api/skill-eval", tags=["skill-eval"])


@router.get("/health")
def skill_eval_health() -> dict[str, str]:
    """Return sanitized evaluator state without initializing persistence."""
    if os.environ.get("SKILL_EVAL_DISABLE", "").strip().lower() in {"1", "true", "yes"}:
        status = "disabled"
    else:
        evaluator = skill_eval._evaluator
        if evaluator is None:
            status = "unknown"
        elif getattr(evaluator, "_unavailable", False):
            status = "unavailable"
        elif (getattr(evaluator, "_initialized", False)
              or getattr(evaluator, "_store", None) is not None):
            status = "initialized"
        else:
            status = "unknown"
    return {"service": "skill-eval", "status": status}


class ScoreboardResponse(BaseModel):
    count: int
    scores: list[SkillScore]
    can_manage: bool
    admins_configured: bool


class PersonalScoreboardResponse(BaseModel):
    count: int
    scores: list[dict]
    can_manage: bool
    admins_configured: bool


class ImprovementRequest(BaseModel, extra="forbid"):
    skill_name: str = Field(max_length=64, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    change: str = Field(min_length=1, max_length=4000)
    reason: str = Field(min_length=1, max_length=1000)


class ManualGradeRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=512)
    skill_name: str = Field(max_length=128)
    grade: str
    reasoning: str | None = Field(default=None, max_length=4000)


def _session_is_owned(session_id: str) -> bool:
    from services.session_store import get_session_recorder

    return get_session_recorder().owns_existing_session(session_id)


@router.get("/scoreboard", response_model=ScoreboardResponse | PersonalScoreboardResponse)
def get_scoreboard(
    user: Annotated[object, Depends(get_current_user)],
    filter: Literal["active", "needs_attention", "too_broad", "unused", "never_used"] = "active",
    view: Literal["team", "personal"] = "team",
    status_filter: str | None = None,
    min_usage: int | None = None,
) -> ScoreboardResponse | PersonalScoreboardResponse:
    if view == "personal" or status_filter is not None or min_usage is not None:
        scores = _call(lambda: get_skill_evaluator().get_personal_scoreboard(include_catalog=True, strict=True))
        scores = [score for score in scores if score.usage_count >= (min_usage or 0)
                  and (status_filter is None or score.status == status_filter)]
        return PersonalScoreboardResponse.model_validate({
            "count": len(scores), "scores": [score.to_dict() for score in scores], **_permissions(user),
        })
    scores = _call(lambda: get_skill_evaluator().get_scoreboard())
    if filter != "active":
        scores = [score for score in scores if getattr(score, filter)]
    return ScoreboardResponse.model_validate({
        "count": len(scores), "scores": [score.to_dict() for score in scores], **_permissions(user),
    })


@router.get("/skill/{skill_name}")
def get_skill_detail(skill_name: str, user: Annotated[object, Depends(get_current_user)]) -> dict:
    if not skill_name.strip() or skill_name != skill_name.strip() or len(skill_name) > 128:
        raise HTTPException(400, "Invalid skill name")
    evaluator = _call(get_skill_evaluator)
    scores = _call(lambda: evaluator.get_personal_scoreboard(skill_names=[skill_name], strict=True))
    grades = _call(lambda: evaluator.get_recent_grades(skill_name, strict=True))
    return {"skill": scores[0].to_dict(), "recent_grades": [
        {"session_id": row["session_id"], "grade": row["grade"],
         "reasoning": row.get("reasoning"), "graded_at": row["graded_at"],
         "source": row.get("grade_source")} for row in grades
    ]}


class SkillCheck(BaseModel):
    result: Literal["followed", "problem", "not_needed"]
    kind: Literal["missing_step", "failed_step", "incorrect_step"] | None
    step: str | None
    step_available: bool | None
    checked_on: str


class SkillChecksResponse(BaseModel):
    skill_name: str
    checks: list[SkillCheck]


@router.get("/skill/{skill_name}/checks", response_model=SkillChecksResponse)
def get_skill_checks(skill_name: str, user: Annotated[object, Depends(get_current_user)]) -> SkillChecksResponse:
    """Latest automatic checks of one skill for the whole team, without owners, chats or times."""
    checks = _call(lambda: get_skill_evaluator().get_recent_checks(skill_name))
    if checks is None:
        raise HTTPException(404, "Skill not found")
    return SkillChecksResponse.model_validate({"skill_name": skill_name, "checks": checks})


@router.get("/loaded/{session_id}")
def get_loaded_for_session(session_id: str, user: Annotated[object, Depends(get_current_user)]) -> dict:
    _call(lambda: skill_eval.load_scope(cosmos=False))
    owned = _call(lambda: _session_is_owned(session_id))
    if not owned:
        raise HTTPException(404, "Session not found")
    skills = _call(lambda: get_skill_evaluator().get_loaded_skills(session_id, strict=True))
    return {"session_id": session_id, "count": len(skills), "skills": skills}


@router.post("/grade")
def submit_manual_grade(request: ManualGradeRequest, user: Annotated[object, Depends(get_current_user)]) -> dict:
    if not request.skill_name.strip() or request.skill_name != request.skill_name.strip() or request.grade not in skill_eval.VALID_GRADES:
        raise HTTPException(400, "Invalid skill name or grade")
    _call(lambda: skill_eval.evaluation_identity())
    if not _call(lambda: _session_is_owned(request.session_id)):
        raise HTTPException(404, "Session not found")
    evaluator = _call(get_skill_evaluator)
    loaded = _call(lambda: evaluator.get_loaded_skills(request.session_id, strict=True))
    if request.skill_name not in loaded:
        raise HTTPException(400, "Skill was not loaded in this session")
    if not _call(lambda: evaluator.record_grade(
        request.session_id, request.skill_name, request.grade, request.reasoning or "", "manual"
    )):
        raise HTTPException(503, "Skill evaluation unavailable")
    return {"status": "recorded", "session_id": request.session_id, "skill_name": request.skill_name}


@router.post("/improve")
def improve(request: ImprovementRequest, user: Annotated[object, Depends(_require_admin)]) -> dict:
    return _mutate(_call(get_skill_factory).propose_skill_update, request)
