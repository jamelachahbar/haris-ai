"""
Abstract session store interface.
Provides abstraction layer to switch between in-memory, Redis, or database storage.
"""

from abc import ABC, abstractmethod
from typing import Optional
from .models import UserSession


class SessionStore(ABC):
    """
    Abstract base class for session storage.
    
    This interface allows switching between different storage backends:
    - In-memory (development)
    - Redis (production, horizontal scaling)
    - Database (persistent sessions)
    """
    
    @abstractmethod
    async def create_session(self, user_id: str, username: str) -> tuple[str, UserSession]:
        """
        Create a new session.
        
        Args:
            user_id: User identifier
            username: Username
            
        Returns:
            Tuple of (session_id, session_data)
        """
        pass
    
    @abstractmethod
    async def get_session(self, session_id: str) -> Optional[UserSession]:
        """
        Retrieve a session by ID.
        
        Args:
            session_id: Session identifier
            
        Returns:
            UserSession if found and not expired, None otherwise
        """
        pass
    
    @abstractmethod
    async def delete_session(self, session_id: str) -> bool:
        """
        Delete a session.
        
        Args:
            session_id: Session identifier
            
        Returns:
            True if session was deleted, False if not found
        """
        pass
    
    @abstractmethod
    async def cleanup_expired_sessions(self) -> int:
        """
        Remove expired sessions.
        
        Returns:
            Number of sessions cleaned up
        """
        pass
