"""
Memory Store REST API
=====================

Endpoints exposing the durable agent + user memory (memory_store.py).

Endpoints:
- GET  /api/memory/health                  - no-auth probe
- GET  /api/memory/stats                   - per-scope size + counts
- GET  /api/memory/{scope}                 - list entries (scope = 'user' or 'agent')
- POST /api/memory/{scope}                 - add a new entry
- PUT  /api/memory/{scope}                 - replace an entry (by fuzzy old_text)
- DELETE /api/memory/{scope}               - remove an entry (by fuzzy old_text)
- POST /api/memory/{scope}/reset           - wipe scope (admin)

Mirrors the verbs the agent itself uses (add/replace/remove) so the UI and
the agent share semantics — a manual edit from the UI behaves identically
to the agent calling its own `memory` tool.
"""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path as PathParam, status
from pydantic import BaseModel, Field

from auth.dependencies import get_current_user
from services.memory_store import (
    SCOPE_AGENT,
    SCOPE_USER,
    VALID_SCOPES,
    get_memory_store,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/memory", tags=["memory"])


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class AddEntryRequest(BaseModel):
    content: str = Field(..., min_length=1, description="Entry text. Will be trimmed.")


class ReplaceEntryRequest(BaseModel):
    old_text: str = Field(..., min_length=1,
                          description="Short unique substring identifying the entry to replace")
    new_content: str = Field(..., min_length=1,
                             description="Full replacement content")


class RemoveEntryRequest(BaseModel):
    old_text: str = Field(..., min_length=1,
                          description="Short unique substring identifying the entry to remove")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _validate_scope(scope: str) -> str:
    if scope not in VALID_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"scope must be one of {sorted(VALID_SCOPES)}",
        )
    return scope


@router.get("/health")
async def memory_health():
    """No-auth health probe."""
    from core.config import store_backend_diagnostics

    store = get_memory_store()
    return {
        "service": "memory",
        "status": "healthy",
        "db_path": str(store.db_path),
        **store_backend_diagnostics(store, "MEMORY_BACKEND", "COSMOS_MEMORY_CONTAINER"),
    }


@router.get("/stats")
async def get_stats(user=Depends(get_current_user)):
    """Per-scope sizes + counts for the UI status indicator."""
    return await asyncio.to_thread(get_memory_store().stats)


@router.get("/{scope}")
async def list_entries(
    scope: str = PathParam(..., description="'user' or 'agent'"),
    user=Depends(get_current_user),
):
    scope = _validate_scope(scope)
    entries = await asyncio.to_thread(get_memory_store().list_entries, scope)
    return {"scope": scope, "count": len(entries), "entries": [e.to_dict() for e in entries]}


@router.post("/{scope}", status_code=status.HTTP_201_CREATED)
async def add_entry(
    body: AddEntryRequest,
    scope: str = PathParam(..., description="'user' or 'agent'"),
    user=Depends(get_current_user),
):
    scope = _validate_scope(scope)
    # Agent notes are authored by the agent itself as it works. The user-facing
    # API only allows manually adding *user* notes; agent notes can be reviewed
    # or pruned (PUT/DELETE) but not created by hand.
    if scope == SCOPE_AGENT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent notes are recorded by the agent and cannot be added manually.",
        )
    entry = await asyncio.to_thread(get_memory_store().add, scope, body.content)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Entry was empty or memory store is disabled",
        )
    return {"status": "added", "entry": entry.to_dict()}


@router.put("/{scope}")
async def replace_entry(
    body: ReplaceEntryRequest,
    scope: str = PathParam(..., description="'user' or 'agent'"),
    user=Depends(get_current_user),
):
    scope = _validate_scope(scope)
    entry = await asyncio.to_thread(
        get_memory_store().replace, scope, body.old_text, body.new_content
    )
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No entry in scope '{scope}' matched old_text",
        )
    return {"status": "replaced", "entry": entry.to_dict()}


@router.delete("/{scope}")
async def remove_entry(
    body: RemoveEntryRequest,
    scope: str = PathParam(..., description="'user' or 'agent'"),
    user=Depends(get_current_user),
):
    scope = _validate_scope(scope)
    deleted = await asyncio.to_thread(get_memory_store().remove, scope, body.old_text)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No entry in scope '{scope}' matched old_text",
        )
    return {"status": "removed"}


@router.post("/{scope}/reset")
async def reset_scope(
    scope: str = PathParam(..., description="'user' or 'agent'"),
    user=Depends(get_current_user),
):
    """Wipe a scope. Destructive — UI should confirm twice."""
    scope = _validate_scope(scope)
    n = await asyncio.to_thread(get_memory_store().reset, scope)
    return {"status": "reset", "scope": scope, "deleted": n}
