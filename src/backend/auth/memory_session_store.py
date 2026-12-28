"""
In-memory session store implementation.
Suitable for development and single-instance deployments.
For production with multiple instances, use Redis-based store.
"""

import secrets
from datetime import datetime, timedelta
from typing import Optional, Dict
from .session_store import SessionStore
from .models import UserSession
import logging

logger = logging.getLogger(__name__)


class MemorySessionStore(SessionStore):
    """
    In-memory session storage.
    
    Note: Sessions are lost on restart and not shared across instances.
    For production deployments, implement RedisSessionStore instead.
    """
    
    def __init__(self, session_ttl_hours: int = 2):
        """
        Initialize memory session store.
        
        Args:
            session_ttl_hours: Session time-to-live in hours (default: 2)
        """
        self._sessions: Dict[str, UserSession] = {}
        self._session_ttl = timedelta(hours=session_ttl_hours)
        logger.info(f"Initialized MemorySessionStore with TTL={session_ttl_hours}h")
    
    async def create_session(self, user_id: str, username: str) -> tuple[str, UserSession]:
        """Create a new session with a random session ID."""
        session_id = secrets.token_urlsafe(32)
        
        now = datetime.utcnow()
        session = UserSession(
            user_id=user_id,
            username=username,
            created_at=now,
            expires_at=now + self._session_ttl
        )
        
        self._sessions[session_id] = session
        logger.info(f"Created session for user '{username}' (expires: {session.expires_at})")
        
        return session_id, session
    
    async def get_session(self, session_id: str) -> Optional[UserSession]:
        """Retrieve a session, returning None if expired or not found."""
        session = self._sessions.get(session_id)
        
        if not session:
            return None
        
        # Check expiration
        if session.expires_at < datetime.utcnow():
            logger.info(f"Session {session_id[:8]}... expired, removing")
            del self._sessions[session_id]
            return None
        
        return session
    
    async def delete_session(self, session_id: str) -> bool:
        """Delete a session."""
        if session_id in self._sessions:
            session = self._sessions[session_id]
            del self._sessions[session_id]
            logger.info(f"Deleted session for user '{session.username}'")
            return True
        return False
    
    async def cleanup_expired_sessions(self) -> int:
        """Remove all expired sessions."""
        now = datetime.utcnow()
        expired_ids = [
            sid for sid, session in self._sessions.items()
            if session.expires_at < now
        ]
        
        for sid in expired_ids:
            del self._sessions[sid]
        
        if expired_ids:
            logger.info(f"Cleaned up {len(expired_ids)} expired sessions")
        
        return len(expired_ids)
    
    def get_session_count(self) -> int:
        """Get current number of active sessions (for debugging)."""
        return len(self._sessions)
