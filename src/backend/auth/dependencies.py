"""
FastAPI dependencies for authentication.
"""

from fastapi import Request, HTTPException, status
from typing import Optional
from .models import UserSession
from services.owner_context import set_current_auth_source, set_current_owner
import logging

logger = logging.getLogger(__name__)

# Global session store - will be initialized in main.py
_session_store = None


def set_session_store(store):
    """Set the global session store instance."""
    global _session_store
    _session_store = store
    logger.info(f"Session store configured: {type(store).__name__}")


def get_session_store():
    """Get the global session store instance."""
    if _session_store is None:
        raise RuntimeError("Session store not initialized. Call set_session_store() first.")
    return _session_store


async def get_current_user(request: Request) -> UserSession:
    """
    FastAPI dependency to get the current authenticated user.
    Raises 401 if not authenticated or session expired, 403 if the caller is
    authenticated but lacks the required Entra app role.

    Accepts an Entra bearer token, a session cookie, or either, depending on
    AUTH_MODE. Also binds the caller to the request context so Cosmos reads and
    writes land in that user's partition.

    Usage:
        @app.get("/protected")
        async def protected_route(user: UserSession = Depends(get_current_user)):
            return {"user": user.username}
    """
    set_current_auth_source(None)
    set_current_owner(None, None)
    user, source = await _authenticate(request)
    if source == "password" and user.tenant_id is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password session")

    # Activates per-user partitioning across every Cosmos-backed store. Without
    # this call every request falls back to the "default" partition.
    set_current_owner(user.user_id, user.tenant_id)
    set_current_auth_source(source)

    return user


def _demo_user() -> UserSession:
    """Synthetic local user used when AUTH_DISABLED=true (harness/demo mode only)."""
    from datetime import datetime, timedelta

    return UserSession(
        user_id="local-demo-user",
        username="demo",
        tenant_id=None,
        created_at=datetime.utcnow(),
        expires_at=datetime.utcnow() + timedelta(days=365),
    )


async def _authenticate(request: Request) -> tuple[UserSession, str]:
    """Resolve the caller from whichever credential AUTH_MODE permits."""
    from core.config import AUTH_DISABLED, ENTRA_AUTH_ENABLED, PASSWORD_AUTH_ENABLED

    if AUTH_DISABLED:
        return _demo_user(), "demo"

    bearer = _bearer_token(request)

    if bearer and ENTRA_AUTH_ENABLED:
        from .entra_auth import (
            EntraAuthError,
            EntraAuthorizationError,
            authenticate_bearer_token,
        )

        try:
            return authenticate_bearer_token(bearer), "entra"
        except EntraAuthorizationError as exc:
            logger.warning("Entra token rejected by role check: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except EntraAuthError as exc:
            logger.warning("Entra token validation failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
            ) from exc

    if bearer and not ENTRA_AUTH_ENABLED:
        logger.warning(
            "Bearer token presented but Entra auth is not enabled (AUTH_MODE/ENTRA_* config)."
        )

    if PASSWORD_AUTH_ENABLED:
        return await _authenticate_session_cookie(request), "password"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
    )


def _bearer_token(request: Request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


async def _authenticate_session_cookie(request: Request) -> UserSession:
    session_id = request.cookies.get("session_id")

    if not session_id:
        logger.warning(f"No session cookie found. Cookies received: {list(request.cookies.keys())}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )

    store = get_session_store()
    session = await store.get_session(session_id)

    if not session:
        logger.debug(f"Invalid or expired session: {session_id[:8]}...")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or invalid"
        )

    return session


async def get_optional_user(request: Request) -> Optional[UserSession]:
    """
    FastAPI dependency to get the current user if authenticated.
    Returns None if not authenticated (does not raise exception).
    
    Usage:
        @app.get("/maybe-protected")
        async def maybe_protected(user: Optional[UserSession] = Depends(get_optional_user)):
            if user:
                return {"user": user.username}
            return {"user": "anonymous"}
    """
    try:
        return await get_current_user(request)
    except HTTPException:
        return None
