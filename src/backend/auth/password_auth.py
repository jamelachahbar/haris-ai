"""
Password authentication logic.
Simple credential verification against environment variables.
Abstraction allows future integration with database or IDP.
"""

import logging
from typing import Optional

logger = logging.getLogger(__name__)


class PasswordAuthenticator:
    """
    Simple password-based authentication.
    
    Current implementation: single user from environment variables.
    Future: Can be extended to support database, LDAP, or OAuth/OIDC.
    """
    
    def __init__(self, username: str, password: str):
        """
        Initialize authenticator with credentials.
        
        Args:
            username: Expected username from environment
            password: Expected password from environment
        """
        self._username = username
        self._password = password
        
        if not username or not password:
            logger.warning("Auth credentials not properly configured!")
    
    async def verify_credentials(self, username: str, password: str) -> Optional[str]:
        """
        Verify username and password.
        
        Args:
            username: Username to verify
            password: Password to verify
            
        Returns:
            User ID if valid, None if invalid
        """
        # Constant-time comparison to prevent timing attacks
        username_match = self._constant_time_compare(username, self._username)
        password_match = self._constant_time_compare(password, self._password)
        
        if username_match and password_match:
            logger.info(f"Successful authentication for user '{username}'")
            return username  # Use username as user_id for now
        
        logger.warning(f"Failed authentication attempt for user '{username}'")
        return None
    
    @staticmethod
    def _constant_time_compare(a: str, b: str) -> bool:
        """
        Constant-time string comparison to prevent timing attacks.
        
        Args:
            a: First string
            b: Second string
            
        Returns:
            True if strings are equal
        """
        if len(a) != len(b):
            return False
        
        result = 0
        for x, y in zip(a, b):
            result |= ord(x) ^ ord(y)
        
        return result == 0
