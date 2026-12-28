"""GitHub Actions OIDC: the only credential a workflow needs to talk to the Preflight hub.

A workflow with ``permissions: id-token: write`` asks GitHub for a short-lived JWT with
audience ``PREFLIGHT_OIDC_AUDIENCE`` (default ``haris-preflight``). Haris verifies the
signature against GitHub's published keys, the issuer, the audience and the expiry, and only
accepts repositories matching ``PREFLIGHT_ALLOWED_REPOS`` (comma-separated, ``owner/*``
allowed). The repository a report belongs to is always taken from the token, never from the
request body, so one repository can't write another's data. No secrets are stored anywhere.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient

ISSUER = "https://token.actions.githubusercontent.com"
JWKS_URI = f"{ISSUER}/.well-known/jwks"
DEFAULT_AUDIENCE = "haris-preflight"
PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
_PR_MERGE_REF = re.compile(r"refs/pull/([0-9]{1,10})/merge")

_jwks_client: PyJWKClient | None = None


class OidcError(PermissionError):
    """The token is missing, invalid, or from a repository that is not allowed."""


@dataclass(frozen=True)
class WorkflowIdentity:
    repository: str
    repository_owner: str
    ref: str
    sha: str
    workflow: str
    run_id: str
    event_name: str
    actor: str
    head_ref: str = ""  # GitHub sets head_ref and base_ref for pull_request events
    base_ref: str = ""

    @classmethod
    def from_claims(cls, claims: dict[str, Any]) -> WorkflowIdentity:
        return cls(repository=str(claims.get("repository", "")), repository_owner=str(claims.get("repository_owner", "")),
                   ref=str(claims.get("ref", "")), sha=str(claims.get("sha", "")),
                   workflow=str(claims.get("workflow", "")), run_id=str(claims.get("run_id", "")),
                   event_name=str(claims.get("event_name", "")), actor=str(claims.get("actor", "")),
                   head_ref=str(claims.get("head_ref") or ""), base_ref=str(claims.get("base_ref") or ""))

    @property
    def is_pull_request(self) -> bool:
        return self.event_name in PULL_REQUEST_EVENTS

    @property
    def pull_request_number(self) -> int | None:
        """The PR number from ``ref`` when it is ``refs/pull/<number>/merge``, else ``None``."""
        match = _PR_MERGE_REF.fullmatch(self.ref)
        return int(match.group(1)) if match else None


def audience() -> str:
    return os.getenv("PREFLIGHT_OIDC_AUDIENCE", DEFAULT_AUDIENCE).strip() or DEFAULT_AUDIENCE


def allowed_patterns() -> list[str]:
    return [p.strip().lower() for p in os.getenv("PREFLIGHT_ALLOWED_REPOS", "").split(",") if p.strip()]


def repository_allowed(repository: str) -> bool:
    repo = repository.lower()
    return any(fnmatch.fnmatchcase(repo, pattern) for pattern in allowed_patterns())


def delegated_reporters() -> list[str]:
    """Repositories (central FinOps repositories) allowed to report scans for other repositories."""
    return [p.strip().lower() for p in os.getenv("PREFLIGHT_DELEGATED_REPORTERS", "").split(",") if p.strip()]


def reporting_repository(identity: WorkflowIdentity, requested: str | None) -> str:
    """The repository a report is stored under.

    Normally the token's repository. An org scan running in a central repository listed in
    PREFLIGHT_DELEGATED_REPORTERS may report for another repository, which must itself be allowed.
    """
    if not requested or requested.lower() == identity.repository.lower():
        return identity.repository.lower()
    if identity.repository.lower() not in delegated_reporters():
        raise OidcError(f"{identity.repository} may only report for itself (PREFLIGHT_DELEGATED_REPORTERS)")
    if not repository_allowed(requested):
        raise OidcError(f"Repository {requested} is not allowed to report to this Haris")
    return requested.lower()


def get_jwks_client() -> PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = PyJWKClient(JWKS_URI, cache_keys=True, lifespan=3600)
    return _jwks_client


def reset_jwks_client() -> None:
    global _jwks_client
    _jwks_client = None


def verify(authorization: str | None, jwks_client: Any | None = None) -> WorkflowIdentity:
    """Verify an ``Authorization: Bearer <GitHub OIDC token>`` header."""
    if not allowed_patterns():
        raise OidcError("Preflight ingest is not enabled: set PREFLIGHT_ALLOWED_REPOS")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise OidcError("Missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    client = jwks_client or get_jwks_client()
    try:
        key = client.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=audience(), issuer=ISSUER,
                            options={"require": ["exp", "iat", "iss", "aud", "repository"]}, leeway=30)
    except jwt.PyJWTError as exc:
        raise OidcError(f"Invalid GitHub OIDC token: {type(exc).__name__}") from exc
    identity = WorkflowIdentity.from_claims(claims)
    if not identity.repository or not repository_allowed(identity.repository):
        raise OidcError(f"Repository {identity.repository or '(none)'} is not allowed to report to this Haris")
    return identity
