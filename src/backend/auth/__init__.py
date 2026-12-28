"""
Authentication module for session-based authentication.
Provides session cookie authentication with abstraction layer for future extensibility.
"""

from .session_store import SessionStore
from .memory_session_store import MemorySessionStore
from .dependencies import get_current_user, get_optional_user
from .models import LoginRequest, UserSession

__all__ = [
    "SessionStore",
    "MemorySessionStore",
    "get_current_user",
    "get_optional_user",
    "LoginRequest",
    "UserSession",
]
