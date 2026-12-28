"""Request-local delegated ARM credentials. No user token is globally cached."""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from azure.core.credentials import AccessToken

from auth.models import ExecutionCaller
from services.actions.executor import ActionExecutorError
from services.actions.models import ActionExecutionFailure, ExecutedAs

ARM_SCOPE = "https://management.azure.com/user_impersonation"
ASSERTION_SCOPE = "api://AzureADTokenExchange/.default"


def identity_error(code: str, message: str) -> ActionExecutorError:
    return ActionExecutorError(ActionExecutionFailure(
        code=code, message=message, stage="identity",
        operation_outcome="not_started", retry_safe=True,
    ))


def execution_identity_mode() -> str:
    mode = os.getenv("HARIS_EXECUTION_IDENTITY", "obo").strip().lower()
    if mode not in {"obo", "managed_identity"}:
        raise identity_error(
            "execution_identity_unavailable",
            "HARIS_EXECUTION_IDENTITY must be obo or managed_identity.",
        )
    return mode


class UserOboCredential:
    """Azure TokenCredential scoped to one validated user and one request."""

    def __init__(self, caller: ExecutionCaller):
        self._caller = caller
        self._token: AccessToken | None = None
        self._app: Any = None
        self._lock = threading.Lock()
        self.executed_as = ExecutedAs(oid=caller.oid, upn=caller.upn)

    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        if not scopes or any(scope not in {
            ARM_SCOPE, "https://management.azure.com/.default",
            "https://management.azure.com//.default",
        } for scope in scopes):
            raise identity_error(
                "execution_identity_unavailable", "OBO credential is ARM-only."
            )
        with self._lock:
            if self._token and not kwargs.get("claims") and self._token.expires_on > time.time() + 60:
                return self._token
            from core.config import ENTRA_API_CLIENT_ID, ENTRA_TENANT_ID
            client_id = os.getenv("AZURE_CLIENT_ID", "").strip()
            if (not ENTRA_API_CLIENT_ID or not ENTRA_TENANT_ID or not client_id
                    or self._caller.tenant_id.casefold() != ENTRA_TENANT_ID.casefold()):
                raise identity_error(
                    "execution_identity_unavailable",
                    "User execution requires the API application, tenant, and federated UAMI configuration.",
                )
            try:
                if self._app is None:
                    from msal import ConfidentialClientApplication
                    from utils.cached_clients import get_federated_assertion_credential
                    assertion_credential = get_federated_assertion_credential(client_id)

                    def assertion() -> str:
                        return assertion_credential.get_token(ASSERTION_SCOPE).token

                    self._app = ConfidentialClientApplication(
                        ENTRA_API_CLIENT_ID,
                        authority=f"https://login.microsoftonline.com/{ENTRA_TENANT_ID}",
                        client_credential={"client_assertion": assertion},
                        timeout=15,
                        enable_pii_log=False,
                    )
                result = self._app.acquire_token_on_behalf_of(
                    self._caller.bearer_token, scopes=[ARM_SCOPE],
                    claims_challenge=kwargs.get("claims"),
                )
            except Exception:
                # MSAL/provider exceptions can contain assertions or response bodies.
                raise identity_error(
                    "execution_identity_unavailable",
                    "Could not obtain a user ARM token. Check federated OBO configuration and sign in again.",
                ) from None
            if not isinstance(result, dict):
                raise identity_error(
                    "execution_identity_unavailable", "User ARM authentication returned no usable result."
                )
            if not result.get("access_token"):
                consent = (result.get("error") == "consent_required"
                           or "65001" in {str(code) for code in (result.get("error_codes") or [])}
                           or "AADSTS65001" in str(result.get("error_description", ""))
                           or result.get("suberror") == "consent_required")
                if consent:
                    raise identity_error(
                        "execution_consent_required",
                        "Microsoft consent is required. Complete consent, then retry this request.",
                    )
                if result.get("error") == "interaction_required":
                    raise identity_error(
                        "execution_interaction_required",
                        "Sign in with Microsoft again to satisfy your tenant interactive authentication requirements.",
                    )
                raise identity_error(
                    "execution_identity_unavailable",
                    "User ARM authentication failed. Check OBO configuration and sign in again.",
                )
            try:
                expires_in = int(result["expires_in"])
                if expires_in <= 0:
                    raise ValueError("Expired token")
            except (KeyError, TypeError, ValueError):
                raise identity_error(
                    "execution_identity_unavailable", "User ARM token has no valid expiry."
                ) from None
            self._token = AccessToken(result["access_token"], int(time.time()) + expires_in)
            return self._token


def user_credential(user: Any) -> UserOboCredential:
    caller = getattr(user, "_execution_caller", None)
    if not isinstance(caller, ExecutionCaller):
        raise identity_error(
            "execution_requires_entra_user", "Sign in with Microsoft to run this as you"
        )
    credential = UserOboCredential(caller)
    # Resolve configuration/consent before claiming an action.
    credential.get_token(ARM_SCOPE)
    return credential
