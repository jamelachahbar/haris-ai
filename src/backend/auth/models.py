"""
Pydantic models for authentication.
"""

from pydantic import BaseModel, Field, PrivateAttr
from datetime import datetime
from typing import Optional
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ExecutionCaller:
    """Validated bearer context. Request-local only; never a session-store field."""

    oid: str
    upn: str | None
    tenant_id: str
    bearer_token: str = field(repr=False)


class LoginRequest(BaseModel):
    """Login request payload."""
    username: str = Field(..., min_length=1, description="Username")
    password: str = Field(..., min_length=1, description="Password")


class UserSession(BaseModel):
    """User session data stored in session store."""
    _execution_caller: ExecutionCaller | None = PrivateAttr(default=None)

    user_id: str = Field(..., description="User identifier")
    username: str = Field(..., description="Username")
    tenant_id: Optional[str] = Field(default=None, description="Entra tenant id, when signed in via Entra")
    created_at: datetime = Field(default_factory=datetime.utcnow, description="Session creation time")
    expires_at: datetime = Field(..., description="Session expiration time")
    
    class Config:
        json_encoders = {
            datetime: lambda v: v.isoformat()
        }


class UserInfo(BaseModel):
    """User information returned to client."""
    user_id: str
    username: str
    authenticated: bool = True
