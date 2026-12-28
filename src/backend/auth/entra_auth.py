"""Entra ID bearer token validation.

Validates delegated user access tokens issued for the Haris API app registration
(see infra/modules/entra-auth.bicep) and maps their claims onto UserSession.

Signing keys come from the tenant's JWKS endpoint. PyJWKClient caches them, so the
client is module-level: a per-request client would refetch the key set on every
call and add a network round trip to every authenticated request.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt
from jwt import PyJWKClient

from core.config import (
    ENTRA_API_AUDIENCE,
    ENTRA_API_CLIENT_ID,
    ENTRA_REQUIRED_ROLE,
    ENTRA_TENANT_ID,
)

from .models import ExecutionCaller, UserSession

logger = logging.getLogger(__name__)


class EntraAuthError(Exception):
    """Token could not be validated. Maps to 401."""


class EntraAuthorizationError(Exception):
    """Token is valid but the caller lacks the required app role. Maps to 403."""


_jwks_client: Optional[PyJWKClient] = None


def _issuer() -> str:
    return f"https://login.microsoftonline.com/{ENTRA_TENANT_ID}/v2.0"


def _jwks_uri() -> str:
    return f"https://login.microsoftonline.com/{ENTRA_TENANT_ID}/discovery/v2.0/keys"


def get_jwks_client() -> PyJWKClient:
    """Return the shared JWKS client, creating it on first use."""
    global _jwks_client
    if _jwks_client is None:
        if not ENTRA_TENANT_ID:
            raise EntraAuthError("ENTRA_TENANT_ID is not configured")
        _jwks_client = PyJWKClient(_jwks_uri(), cache_keys=True)
    return _jwks_client


def reset_jwks_client() -> None:
    """Drop the cached client. Tests use this to swap in a stub."""
    global _jwks_client
    _jwks_client = None


def _valid_audiences() -> list[str]:
    """Both forms are legitimate depending on how the caller requested the token."""
    audiences = []
    if ENTRA_API_AUDIENCE:
        audiences.append(ENTRA_API_AUDIENCE)
    if ENTRA_API_CLIENT_ID and ENTRA_API_CLIENT_ID not in audiences:
        audiences.append(ENTRA_API_CLIENT_ID)
    return audiences


def decode_token(token: str) -> dict[str, Any]:
    """Verify signature, audience, issuer and expiry. Raises EntraAuthError."""
    audiences = _valid_audiences()
    if not audiences:
        raise EntraAuthError("ENTRA_API_CLIENT_ID is not configured")

    try:
        signing_key = get_jwks_client().get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audiences,
            issuer=_issuer(),
            options={"require": ["exp", "iss", "aud"]},
        )
    except EntraAuthError:
        raise
    except jwt.ExpiredSignatureError as exc:
        raise EntraAuthError("Token has expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise EntraAuthError("Token audience does not match this API") from exc
    except jwt.InvalidIssuerError as exc:
        raise EntraAuthError("Token issuer is not the configured tenant") from exc
    except jwt.PyJWTError as exc:
        raise EntraAuthError(f"Token validation failed: {exc}") from exc
    except Exception as exc:
        # A JWKS fetch failure lands here. Surfacing it as 401 rather than 500 keeps
        # the client behaviour sane, but it must be logged or the cause is invisible.
        logger.error("Unexpected error validating Entra token: %s", exc, exc_info=True)
        raise EntraAuthError("Token validation failed") from exc


def claims_to_session(claims: dict[str, Any]) -> UserSession:
    """Map validated claims onto UserSession, enforcing the required app role."""
    if ENTRA_REQUIRED_ROLE:
        roles = claims.get("roles") or []
        if ENTRA_REQUIRED_ROLE not in roles:
            raise EntraAuthorizationError(
                f"Caller does not hold the {ENTRA_REQUIRED_ROLE} app role"
            )

    # oid, not sub: sub is per-application, so it would change if the app
    # registration were ever recreated, orphaning every user's data.
    user_id = claims.get("oid")
    if not user_id:
        raise EntraAuthError("Token has no oid claim")

    username = (
        claims.get("preferred_username")
        or claims.get("upn")
        or claims.get("name")
        or user_id
    )

    exp = claims.get("exp")
    expires_at = (
        datetime.fromtimestamp(exp, tz=timezone.utc)
        if exp
        else datetime.now(timezone.utc) + timedelta(hours=1)
    )

    return UserSession(
        user_id=user_id,
        username=username,
        tenant_id=claims.get("tid"),
        expires_at=expires_at,
    )


def authenticate_bearer_token(token: str) -> UserSession:
    """Validate a bearer token and return the caller's session."""
    claims = decode_token(token)
    session = claims_to_session(claims)
    # Only delegated, validated API tokens may become an OBO user assertion.
    # PrivateAttr keeps this out of repr, JSON responses, and persisted sessions.
    if claims.get("scp") and claims.get("tid"):
        session._execution_caller = ExecutionCaller(
            oid=session.user_id,
            upn=claims.get("preferred_username") or claims.get("upn"),
            tenant_id=str(claims["tid"]),
            bearer_token=token,
        )
    return session
