"""
Session Search REST API
========================

Endpoints exposing the session_store retrieval primitives.

Endpoints:
- GET  /api/sessions/health                       - no-auth probe
- GET  /api/sessions/search?q=...&limit=3         - discovery shape (hits + bookends + window)
- GET  /api/sessions/browse?limit=10              - most recent sessions chronologically
- GET  /api/sessions/{session_id}/scroll?around=N - scroll shape (±N around anchor)

Mirrors Hermes's session_search tool semantics so PR #4 can wire the
agent-facing tool against the same backend without API drift.
"""

import asyncio
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator

from auth.dependencies import get_current_user
from services import review_worker
from services.session_store import SEARCH_DESCRIPTION, get_session_recorder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


class MessageFeedbackRequest(BaseModel):
    message_id: str = Field(min_length=1, max_length=128)
    message_index: int | None = Field(default=None, strict=True, ge=0, lt=2**53)
    reply_seq: int | None = Field(default=None, strict=True, gt=0, lt=2**53)
    rating: Literal["up", "down"]
    category: Literal["incorrect", "incomplete", "unclear", "irrelevant", "outdated", "unsafe", "other"] | None = None
    reason: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def require_target(self):
        if self.message_index is None and self.reply_seq is None:
            raise ValueError("Specify a reply sequence or assistant ordinal.")
        return self


@router.get("/health")
async def sessions_health():
    """No-auth health probe."""
    from core.config import store_backend_diagnostics

    rec = get_session_recorder()
    return {
        "service": "sessions",
        "status": "healthy",
        "db_path": str(rec.db_path),
        **store_backend_diagnostics(rec, "SESSION_STORE_BACKEND", "COSMOS_SESSIONS_CONTAINER"),
    }


@router.get("/search")
async def search_sessions(
    q: str = Query(
        ..., min_length=1,
        description=SEARCH_DESCRIPTION,
    ),
    limit: int = Query(3, ge=1, le=10, description="Max sessions to return"),
    role_filter: Optional[str] = Query(None, description="Comma-separated roles to include"),
    user=Depends(get_current_user),
):
    """Discovery shape — matching sessions with bookends + windows."""
    try:
        roles = None
        if role_filter:
            roles = [r.strip() for r in role_filter.split(",") if r.strip()]
        hits = await asyncio.to_thread(
            get_session_recorder().search, q, limit, roles
        )
        return {"query": q, "count": len(hits), "hits": [h.to_dict() for h in hits]}
    except Exception as exc:
        logger.exception("session search failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Session search failed: {exc}",
        )


@router.get("/browse")
async def browse_sessions(
    limit: int = Query(10, ge=1, le=50),
    user=Depends(get_current_user),
):
    """Most recent sessions chronologically. Used when 'what was I working on' has no specific keyword."""
    sessions = await asyncio.to_thread(get_session_recorder().browse, limit)
    return {"sessions": sessions}


@router.get("/{session_id}/scroll")
async def scroll_session(
    session_id: str,
    around: int = Query(..., description="Anchor message id"),
    window: int = Query(5, ge=1, le=20, description="±N messages around anchor"),
    user=Depends(get_current_user),
):
    """Scroll shape — ±window messages around an anchor message id."""
    try:
        result = await asyncio.to_thread(
            get_session_recorder().scroll, session_id, around, window
        )
        if result.get("messages"):
            review_worker.schedule_review(session_id, pending_only=True)
        return result
    except Exception as exc:
        logger.exception("session scroll failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Session scroll failed: {exc}",
        )


def _rating_credit(recorder, session_id: str, ordinal: object) -> dict:
    """Say which skills a saved rating counts for. Stays silent when that is not known."""
    from services import skill_eval
    from services.session_review import ReplySkills, interactive_session

    try:
        if type(ordinal) is not int or skill_eval._is_disabled() or not interactive_session(session_id):
            return {}
        reply = recorder.get_reply_skills(session_id, ordinal)
        if not isinstance(reply, ReplySkills) or not reply.evidence_ready:
            return {}
        return {"skills": list(reply.skill_names)}
    except Exception as exc:
        logger.warning("Rating credit unavailable: %s", type(exc).__name__)
        return {}


@router.post("/{session_id}/feedback")
async def submit_message_feedback(
    session_id: str,
    body: MessageFeedbackRequest,
    user=Depends(get_current_user),
):
    """Persist an authenticated user's rating for one assistant message."""
    if body.rating == "down" and not body.category:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Choose a reason for negative feedback.",
        )
    try:
        recorder = get_session_recorder()
        if recorder is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Feedback storage is unavailable.",
            )
        ordinal = await asyncio.to_thread(
            recorder.record_feedback,
            session_id,
            body.message_id,
            body.message_index,
            body.rating,
            body.category,
            body.reason.strip() if body.reason else None,
            **({"reply_seq": body.reply_seq} if body.reply_seq is not None else {}),
        )
        if body.rating == "down" and type(ordinal) is int:
            review_worker.schedule_review(session_id, message_index=ordinal)
        credit = await asyncio.to_thread(_rating_credit, recorder, session_id, ordinal)
        return {"status": "recorded", "session_id": session_id, "message_id": body.message_id, **credit}
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid assistant reply.") from exc
    except RuntimeError as exc:
        logger.warning("Message feedback persistence unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Feedback could not be saved right now.",
        ) from exc
    except Exception as exc:
        logger.warning("Message feedback failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Feedback could not be saved.",
        ) from exc
