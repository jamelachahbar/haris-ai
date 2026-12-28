"""
Authentication routes for login, logout, and session management.
"""

from fastapi import APIRouter, Response, Request, HTTPException, status, Depends
from auth.models import LoginRequest, UserInfo
from auth.dependencies import get_current_user, get_optional_user, get_session_store
from auth.password_auth import PasswordAuthenticator
from core.config import (
    AUTH_USERNAME,
    AUTH_PASSWORD,
    SESSION_TTL_SECONDS,
    COOKIE_SECURE,
    COOKIE_SAMESITE,
    COOKIE_DOMAIN
)
import logging

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["authentication"])

# Initialize authenticator
authenticator = PasswordAuthenticator(AUTH_USERNAME, AUTH_PASSWORD)


@router.post("/login")
async def login(
    request: LoginRequest,
    response: Response
):
    """
    Authenticate user and create session.
    
    Sets a secure HttpOnly session cookie on successful authentication.
    """
    from core import config

    # Without this, a password login would mint a session that every protected route rejects.
    if not config.PASSWORD_AUTH_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password sign-in is disabled. Sign in with Microsoft Entra ID.",
        )

    # Verify credentials
    user_id = await authenticator.verify_credentials(request.username, request.password)
    
    if not user_id:
        logger.warning(f"Failed login attempt for username: {request.username}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials"
        )
    
    # Create session
    store = get_session_store()
    session_id, session = await store.create_session(user_id, request.username)
    
    # Set secure cookie
    response.set_cookie(
        key="session_id",
        value=session_id,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        max_age=SESSION_TTL_SECONDS,
        domain=COOKIE_DOMAIN if COOKIE_DOMAIN else None,
        path="/"
    )
    
    logger.info(f"User '{request.username}' logged in successfully")
    logger.debug(f"Cookie settings: secure={COOKIE_SECURE}, samesite={COOKIE_SAMESITE}, domain={COOKIE_DOMAIN}")
    
    return {
        "success": True,
        "user": {
            "user_id": session.user_id,
            "username": session.username
        }
    }


@router.post("/logout")
async def logout(
    request: Request,
    response: Response
):
    """
    End user session and clear session cookie.
    """
    session_id = request.cookies.get("session_id")
    
    if session_id:
        store = get_session_store()
        await store.delete_session(session_id)
        logger.info(f"User logged out (session: {session_id[:8]}...)")
    
    # Clear cookie
    response.delete_cookie(
        key="session_id",
        path="/",
        domain=COOKIE_DOMAIN if COOKIE_DOMAIN else None
    )
    
    return {"success": True, "message": "Logged out successfully"}


@router.get("/me")
async def get_current_user_info(
    user = Depends(get_current_user)
) -> UserInfo:
    """
    Get current authenticated user information.
    Requires valid session cookie.
    """
    return UserInfo(
        user_id=user.user_id,
        username=user.username,
        authenticated=True
    )


@router.get("/capabilities")
async def get_feature_capabilities(response: Response, user=Depends(get_current_user)):
    from services.feature_policy import capabilities

    response.headers["Cache-Control"] = "no-store"
    return {"features": capabilities(user.user_id, user.tenant_id)}


@router.get("/check")
async def check_session(
    user = Depends(get_optional_user)
):
    """
    Check whether the caller is authenticated, without requiring it.
    Accepts either an Entra bearer token or a session cookie.

    The frontend runs this before every message send, so a cookie-only check here
    reports an Entra user as signed out and blocks them from chatting.
    """
    if not user:
        return {"authenticated": False}

    return {
        "authenticated": True,
        "user": {
            "user_id": user.user_id,
            "username": user.username
        }
    }
