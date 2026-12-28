from typing import Any, Dict, Optional
from pydantic import BaseModel


class TokenUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    total_tokens: int
    session_input_tokens: Optional[int] = None
    session_output_tokens: Optional[int] = None
    session_total_tokens: Optional[int] = None
    session_exchanges: Optional[int] = None


class AskResponse(BaseModel):
    response: Dict[str, Any]
    token_usage: TokenUsage
    session_token_usage: Optional[TokenUsage] = None
    session_id: Optional[str] = None
