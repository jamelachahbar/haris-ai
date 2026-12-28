"""
Read-only REST endpoints for the Skills catalog.

Provides operational visibility into the skills loaded by SkillsProvider.
GET /api/skills/health  — health check (no auth required)
GET /api/skills/        — list all skills (authenticated)
"""

from fastapi import APIRouter, Depends

from auth.dependencies import get_current_user
from services.harness.prompts import get_skill_snapshot

router = APIRouter(prefix="/api/skills", tags=["skills"])


@router.get("/health")
def skills_health():
    """Health check — unauthenticated, used by monitoring."""
    count = len(get_skill_snapshot(include_tenant=False).entries)
    return {"status": "ok", "skills_loaded": count}


@router.get("/")
def list_skills(user=Depends(get_current_user)):
    """List the same approved snapshot used for agent assembly."""
    skill_list = get_skill_snapshot().entries
    return {
        "count": len(skill_list),
        "skills": skill_list,
    }
