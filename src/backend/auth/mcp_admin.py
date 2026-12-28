"""Delegated MCP setup readiness; Azure authorizes each actual metadata write."""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException

from auth.dependencies import get_current_user
from auth.models import ExecutionCaller, UserSession
from core import config


def admin_status(user: UserSession) -> tuple[bool, str]:
    caller = getattr(user, "_execution_caller", None)
    if not isinstance(caller, ExecutionCaller):
        return False, "authorization_required"
    try:
        UUID(caller.oid)
        if not caller.bearer_token or UUID(caller.tenant_id) != UUID(config.ENTRA_TENANT_ID):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return False, "authorization_required"
    return True, "setup_available"


def require_mcp_admin(
    user: Annotated[UserSession, Depends(get_current_user)],
) -> UserSession:
    allowed, reason = admin_status(user)
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    from services.mcp_admin import McpAdminError, project_resource_id

    try:
        project_resource_id()
    except McpAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    return user
