from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend
from services.actions.models import (
    ActionAuditEvent,
    ActionProposal,
    ActionStatus,
    model_dict,
    payload_issue,
)

DEFAULT_DATABASE = "haris"
DEFAULT_LEDGER_CONTAINER = "savings_ledger"
DEFAULT_AUDIT_CONTAINER = "actions_audit"
PARTITION_KEY_PATH = "/ownerId"
def _history_scope(owner_id: str, tenant_id: str | None) -> str:
    return hashlib.sha256(json.dumps(
        [owner_id, tenant_id], separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")).hexdigest()


def _history_cursor(owner_id: str, tenant_id: str | None, kind: str, after_id: str) -> str:
    payload = json.dumps(
        [1, _history_scope(owner_id, tenant_id), kind, after_id],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _history_position(owner_id: str, tenant_id: str | None, cursor: str | None) -> tuple[str, str]:
    if not isinstance(owner_id, str) or not owner_id.strip() or (
        tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip())
    ):
        raise ValueError("History requires an authenticated owner and valid tenant scope")
    if cursor is None:
        return "proposal", ""
    try:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 16384:
            raise ValueError
        payload = base64.b64decode(
            cursor.encode("ascii") + b"=" * (-len(cursor) % 4), altchars=b"-_", validate=True,
        )
        version, scope, kind, after_id = json.loads(payload)
        if type(version) is not int or version != 1 or scope != _history_scope(owner_id, tenant_id):
            raise ValueError
        if not isinstance(kind, str) or kind not in {"proposal", "ledger"}:
            raise ValueError
        if not isinstance(after_id, str) or len(after_id) > 1024:
            raise ValueError
        if cursor != _history_cursor(owner_id, tenant_id, kind, after_id):
            raise ValueError
        return kind, after_id
    except (binascii.Error, ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid history cursor for this owner and tenant") from exc


def _history_page(rows, owner_id: str, tenant_id: str | None, kind: str, page_size: int) -> dict[str, Any]:
    items = deepcopy(rows[:page_size])
    next_cursor = None
    if len(rows) > page_size:
        next_cursor = _history_cursor(owner_id, tenant_id, kind, items[-1]["id"])
    elif kind == "proposal":
        next_cursor = _history_cursor(owner_id, tenant_id, "ledger", "")
    return {"kind": kind, "items": items, "next_cursor": next_cursor}


def _dismissal_matches(document: dict[str, Any], mode: str) -> bool:
    if document.get("dismissed_at") is not None:
        return False
    failure = document.get("execution_failure") or {}
    if mode == "reconciliation_ack":
        return (
            document.get("status") in {
                ActionStatus.FAILED.value, ActionStatus.RECONCILIATION_REQUIRED.value
            }
            and (
                document.get("execution_failure") is None
                or failure.get("operation_outcome") == "unknown"
            )
        )
    if mode == "definitive_rejection":
        return (
            document.get("status") == ActionStatus.FAILED.value
            and failure.get("operation_outcome") == "rejected"
            and document.get("execution_result") is None
            and document.get("executed_at") is None
        )
    if mode == "rejected_proposal":
        return (
            document.get("status") == ActionStatus.REJECTED.value
            and not any(
                document.get(field) is not None
                for field in (
                    "execution_attempt_id",
                    "dry_run_result",
                    "execution_result",
                    "execution_failure",
                    "executed_at",
                )
            )
        )
    if mode == "invalid_payload":
        failure_outcome = failure.get("operation_outcome")
        return (
            document.get("status")
            in {
                ActionStatus.PROPOSED.value,
                ActionStatus.APPROVED.value,
                ActionStatus.REJECTED.value,
                ActionStatus.FAILED.value,
            }
            and payload_issue(document.get("type"), document.get("proposed") or {})
            is not None
            and not any(
                document.get(field) is not None
                for field in (
                    "execution_attempt_id",
                    "dry_run_result",
                    "execution_result",
                    "executed_at",
                )
            )
            and (
                document.get("execution_failure") is None
                or failure_outcome == "not_started"
            )
        )
    return False


def _has_execution_claim(document: dict[str, Any]) -> bool:
    return any(document.get(field) is not None for field in (
        "execution_attempt_id", "dry_run_result", "execution_result", "executed_at",
    ))


def _withdrawal_conflict(document: dict[str, Any], actor_id: str) -> str | None:
    if document.get("reservation_handoff_completed_at") is not None:
        return "reservation_handoff_completed"
    if _has_execution_claim(document) or document.get("status") not in {
        ActionStatus.PROPOSED.value, ActionStatus.APPROVED.value,
    }:
        return "approval_withdrawal_not_pre_execution"
    approvals = document.get("approvals") or []
    if not any(item.get("user_id") == actor_id for item in approvals):
        return "actor_approval_not_found"
    return None


def _handoff_conflict(document: dict[str, Any]) -> str | None:
    action_type = getattr(document.get("type"), "value", document.get("type"))
    if action_type != "buy_reservation":
        return "reservation_handoff_requires_buy_reservation"
    if document.get("reservation_handoff_completed_at") is not None:
        return "reservation_handoff_already_completed"
    if _has_execution_claim(document) or document.get("status") in {
        ActionStatus.EXECUTING.value, ActionStatus.EXECUTED.value,
        ActionStatus.VERIFIED.value, ActionStatus.FAILED.value,
        ActionStatus.RECONCILIATION_REQUIRED.value,
    }:
        return "reservation_handoff_execution_state"
    if document.get("status") != ActionStatus.APPROVED.value:
        return "reservation_handoff_requires_approved"
    return None


class InMemoryActionStore:
    """Thread-safe, owner-scoped store for tests and explicitly local use."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proposals: dict[tuple[str, str], dict[str, Any]] = {}
        self._ledger: dict[tuple[str, str], dict[str, Any]] = {}
        self._audit: list[dict[str, Any]] = []

    def save_proposal(self, proposal: ActionProposal) -> None:
        document = model_dict(proposal)
        with self._lock:
            self._proposals[(proposal.owner_id, proposal.id)] = document

    def get_proposal(self, action_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._proposals.get((owner_id, action_id))
            return dict(item) if item else None

    def create_proposal_if_absent(self, proposal: ActionProposal) -> bool:
        with self._lock:
            key = (proposal.owner_id, proposal.id)
            if key in self._proposals:
                return False
            self._proposals[key] = model_dict(proposal)
            return True

    def claim_execution(self, proposal: ActionProposal) -> bool:
        with self._lock:
            key = (proposal.owner_id, proposal.id)
            current = self._proposals.get(key)
            if (
                current is None
                or current["status"] != ActionStatus.APPROVED.value
                or current.get("dismissed_at") is not None
            ):
                return False
            self._proposals[key] = model_dict(proposal)
            return True

    def withdraw_approval(
        self, proposal: ActionProposal, *, actor_id: str, actor_name: str, withdrawn_at: str,
    ) -> tuple[str, dict[str, Any] | None]:
        with self._lock:
            key = (proposal.owner_id, proposal.id)
            current = self._proposals.get(key)
            if current is None:
                return "not_found", None
            conflict = _withdrawal_conflict(current, actor_id)
            if conflict:
                return conflict, deepcopy(current)
            withdrawn = next(
                item for item in current.get("approvals", []) if item.get("user_id") == actor_id
            )
            current["approvals"] = [
                item for item in current.get("approvals", []) if item.get("user_id") != actor_id
            ]
            required = int(current.get("approvals_required") or 1)
            next_status = (ActionStatus.APPROVED.value if len(current["approvals"]) >= required
                           else ActionStatus.PROPOSED.value)
            current.setdefault("approval_withdrawals", []).append({
                "user_id": actor_id, "username": actor_name,
                "approved_at": withdrawn.get("approved_at"), "withdrawn_at": withdrawn_at,
                "approval_count_after": len(current["approvals"]),
                "approvals_required": required, "resulting_status": next_status,
            })
            current["status"] = next_status
            current["updated_at"] = withdrawn_at
            return "ok", deepcopy(current)

    def complete_reservation_handoff(
        self, proposal: ActionProposal, *, actor_id: str, actor_name: str, completed_at: str,
    ) -> tuple[str, dict[str, Any] | None]:
        with self._lock:
            current = self._proposals.get((proposal.owner_id, proposal.id))
            if current is None:
                return "not_found", None
            conflict = _handoff_conflict(current)
            if conflict:
                return conflict, deepcopy(current)
            current["lifecycle_kind"] = "external_recommendation"
            current["reservation_handoff_completed_at"] = completed_at
            current["reservation_handoff_completed_by"] = actor_id
            current["reservation_handoff_completed_by_name"] = actor_name
            current["status"] = ActionStatus.HANDOFF_COMPLETED.value
            current["updated_at"] = completed_at
            return "ok", deepcopy(current)


    def dismiss_proposal(
        self,
        action_id: str,
        owner_id: str,
        *,
        mode: str,
        dismissed_at: str,
        dismissed_by: str,
        reason: str | None,
    ) -> bool:
        with self._lock:
            document = self._proposals.get((owner_id, action_id))
            if document is None or not _dismissal_matches(document, mode):
                return False
            document["dismissed_at"] = dismissed_at
            document["dismissed_by"] = dismissed_by
            document["dismissal_reason"] = reason
            return True

    def find_proposal_for_approval(
        self, action_id: str, tenant_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            for item in self._proposals.values():
                if item["id"] == action_id and item.get("tenant_id") == tenant_id:
                    return dict(item)
        return None

    def list_proposals_for_approval(
        self, tenant_id: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._lock:
            result = [
                dict(item)
                for item in self._proposals.values()
                if item.get("tenant_id") == tenant_id
                and item.get("status") == ActionStatus.PROPOSED.value
                and item.get("docType", "proposal") == "proposal"
            ]
        result.sort(key=lambda item: item["created_at"], reverse=True)
        return result[:limit]

    def list_proposals(
        self, owner_id: str, *, limit: int = 100, status: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            result = [
                dict(item)
                for (owner, _), item in self._proposals.items()
                if owner == owner_id and (status is None or item["status"] == status)
            ]
        result.sort(key=lambda item: item["created_at"], reverse=True)
        return result[:limit]

    def save_ledger(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._ledger[(entry["owner_id"], entry["id"])] = dict(entry)

    def list_history_page(
        self, owner_id: str, tenant_id: str | None, *, page_size: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not 1 <= page_size <= 200:
            raise ValueError("page_size must be between 1 and 200")
        kind, after_id = _history_position(owner_id, tenant_id, cursor)
        with self._lock:
            source = self._proposals if kind == "proposal" else self._ledger
            rows = [
                item for (owner, _), item in source.items()
                if owner == owner_id and item["id"] > after_id
                and (item.get("tenant_id") == tenant_id or (
                    kind == "ledger" and item.get("tenant_id") is None
                ))
            ]
            rows.sort(key=lambda item: item["id"])
            return _history_page(rows[:page_size + 1], owner_id, tenant_id, kind, page_size)

    def list_ledger(self, owner_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            result = [
                dict(item)
                for (owner, _), item in self._ledger.items()
                if owner == owner_id
            ]
        result.sort(key=lambda item: item["verified_at"], reverse=True)
        return result[:limit]

    def append_audit(self, event: ActionAuditEvent, *, if_absent: bool = False) -> None:
        document = model_dict(event)
        with self._lock:
            if any(item["id"] == event.id for item in self._audit):
                if if_absent:
                    return
                raise ValueError(f"Audit event already exists: {event.id}")
            self._audit.append(document)

    def list_audit(self, owner_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(item) for item in self._audit if item["owner_id"] == owner_id]
        return list(reversed(items[-limit:]))


class JsonActionStore(InMemoryActionStore):
    """Local JSON persistence; audit events are append-only JSON Lines."""

    supports_live_execution = False

    def __init__(self, path: str | Path | None = None) -> None:
        super().__init__()
        home = Path(os.environ.get("HARIS_HOME") or Path.home() / ".haris")
        self.path = Path(path or os.environ.get("HARIS_ACTIONS_FILE") or home / "actions.json")
        self.audit_path = self.path.with_name(f"{self.path.stem}.audit.jsonl")
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as data_file:
                content = json.load(data_file)
            if not isinstance(content, dict):
                raise ValueError(f"Invalid actions store JSON: {self.path}")
            for item in content.get("proposals", []):
                self._proposals[(item["owner_id"], item["id"])] = item
            for item in content.get("ledger", []):
                self._ledger[(item["owner_id"], item["id"])] = item
        if self.audit_path.exists():
            with self.audit_path.open("r", encoding="utf-8") as audit_file:
                self._audit = [json.loads(line) for line in audit_file if line.strip()]

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(f"{self.path.suffix}.tmp")
        data = {
            "proposals": list(self._proposals.values()),
            "ledger": list(self._ledger.values()),
        }
        with tmp_path.open("w", encoding="utf-8") as data_file:
            json.dump(data, data_file, indent=2, sort_keys=True, default=str)
            data_file.flush()
            os.fsync(data_file.fileno())
        os.replace(tmp_path, self.path)

    def save_proposal(self, proposal: ActionProposal) -> None:
        with self._lock:
            super().save_proposal(proposal)
            self._persist()

    def claim_execution(self, proposal: ActionProposal) -> bool:
        with self._lock:
            claimed = super().claim_execution(proposal)
            if claimed:
                self._persist()
            return claimed

    def withdraw_approval(self, proposal, **kwargs):
        with self._lock:
            result = super().withdraw_approval(proposal, **kwargs)
            if result[0] == "ok":
                self._persist()
            return result

    def complete_reservation_handoff(self, proposal, **kwargs):
        with self._lock:
            result = super().complete_reservation_handoff(proposal, **kwargs)
            if result[0] == "ok":
                self._persist()
            return result


    def dismiss_proposal(self, action_id, owner_id, **kwargs) -> bool:
        with self._lock:
            dismissed = super().dismiss_proposal(action_id, owner_id, **kwargs)
            if dismissed:
                self._persist()
            return dismissed

    def create_proposal_if_absent(self, proposal: ActionProposal) -> bool:
        with self._lock:
            created = super().create_proposal_if_absent(proposal)
            if created:
                self._persist()
            return created

    def save_ledger(self, entry: dict[str, Any]) -> None:
        with self._lock:
            super().save_ledger(entry)
            self._persist()

    def append_audit(self, event: ActionAuditEvent, *, if_absent: bool = False) -> None:
        document = model_dict(event)
        with self._lock:
            if any(item["id"] == event.id for item in self._audit):
                if if_absent:
                    return
                raise ValueError(f"Audit event already exists: {event.id}")
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as audit_file:
                audit_file.write(json.dumps(document, sort_keys=True, default=str) + "\n")
                audit_file.flush()
                os.fsync(audit_file.fileno())
            self._audit.append(document)


class CosmosActionStore:
    """Cosmos-backed owner-partitioned proposals, ledger, and append-only audit."""

    supports_live_execution = True

    def __init__(
        self,
        endpoint: str | None = None,
        database: str | None = None,
        ledger_container: str | None = None,
        audit_container: str | None = None,
        credential=None,
        *,
        containers: tuple[Any, Any] | None = None,
    ) -> None:
        if containers:
            self._ledger_container, self._audit_container = containers
            return
        endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos actions store")
        from utils.cached_clients import get_cosmos_container

        database_id = (database or os.environ.get("COSMOS_DATABASE") or DEFAULT_DATABASE).strip()
        ledger_id = (
            ledger_container
            or os.environ.get("COSMOS_SAVINGS_LEDGER_CONTAINER")
            or DEFAULT_LEDGER_CONTAINER
        ).strip()
        audit_id = (
            audit_container
            or os.environ.get("COSMOS_ACTION_AUDIT_CONTAINER")
            or DEFAULT_AUDIT_CONTAINER
        ).strip()
        self._ledger_container = get_cosmos_container(
            endpoint, database_id, ledger_id, PARTITION_KEY_PATH, credential=credential
        )
        self._audit_container = get_cosmos_container(
            endpoint, database_id, audit_id, PARTITION_KEY_PATH, credential=credential
        )

    @staticmethod
    def _document(doc: dict[str, Any], doc_type: str) -> dict[str, Any]:
        return {**doc, "ownerId": doc["owner_id"], "docType": doc_type}

    def save_proposal(self, proposal: ActionProposal) -> None:
        self._ledger_container.upsert_item(
            body=self._document(model_dict(proposal), "proposal")
        )

    def create_proposal_if_absent(self, proposal: ActionProposal) -> bool:
        try:
            self._ledger_container.create_item(
                body=self._document(model_dict(proposal), "proposal")
            )
            return True
        except Exception as exc:
            if getattr(exc, "status_code", None) == 409:
                return False
            raise

    def get_proposal(self, action_id: str, owner_id: str) -> dict[str, Any] | None:
        try:
            document = self._ledger_container.read_item(
                item=action_id, partition_key=owner_id
            )
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        if document.get("docType") != "proposal":
            return None
        document.pop("ownerId", None)
        document.pop("docType", None)
        return document

    def claim_execution(self, proposal: ActionProposal) -> bool:
        operations = [
            {"op": "set", "path": "/status", "value": ActionStatus.EXECUTING.value},
            {"op": "set", "path": "/updated_at", "value": proposal.updated_at.isoformat()},
            {"op": "set", "path": "/execution_attempt_id", "value": proposal.execution_attempt_id},
            {"op": "set", "path": "/execution_error", "value": None},
            {"op": "set", "path": "/execution_failure", "value": None},
        ]
        try:
            self._ledger_container.patch_item(
                item=proposal.id,
                partition_key=proposal.owner_id,
                patch_operations=operations,
                filter_predicate=(
                    "from c where c.status = 'approved' and c.docType = 'proposal' "
                    "and (not IS_DEFINED(c.dismissed_at) or IS_NULL(c.dismissed_at))"
                ),
            )
            return True
        except Exception as exc:
            if getattr(exc, "status_code", None) in {404, 409, 412}:
                return False
            raise

    @staticmethod
    def _clean_proposal_document(document: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(document)
        cleaned.pop("ownerId", None)
        cleaned.pop("docType", None)
        for field in ("_rid", "_self", "_etag", "_attachments", "_ts"):
            cleaned.pop(field, None)
        return cleaned

    @staticmethod
    def _etag_kwargs(document: dict[str, Any]) -> dict[str, Any]:
        etag = document.get("_etag")
        if not etag:
            return {}
        from azure.core import MatchConditions
        return {"etag": etag, "match_condition": MatchConditions.IfNotModified}

    def withdraw_approval(
        self, proposal: ActionProposal, *, actor_id: str, actor_name: str, withdrawn_at: str,
    ) -> tuple[str, dict[str, Any] | None]:
        for _ in range(4):
            try:
                current = self._ledger_container.read_item(
                    item=proposal.id, partition_key=proposal.owner_id,
                )
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    return "not_found", None
                raise
            if current.get("docType") != "proposal":
                return "not_found", None
            conflict = _withdrawal_conflict(current, actor_id)
            if conflict:
                return conflict, self._clean_proposal_document(current)
            withdrawn = next(
                item for item in current.get("approvals", []) if item.get("user_id") == actor_id
            )
            approvals = [item for item in current.get("approvals", [])
                         if item.get("user_id") != actor_id]
            required = int(current.get("approvals_required") or 1)
            next_status = (ActionStatus.APPROVED.value if len(approvals) >= required
                           else ActionStatus.PROPOSED.value)
            withdrawals = list(current.get("approval_withdrawals") or [])
            withdrawals.append({
                "user_id": actor_id, "username": actor_name,
                "approved_at": withdrawn.get("approved_at"), "withdrawn_at": withdrawn_at,
                "approval_count_after": len(approvals),
                "approvals_required": required, "resulting_status": next_status,
            })
            try:
                updated = self._ledger_container.patch_item(
                    item=proposal.id, partition_key=proposal.owner_id,
                    patch_operations=[
                        {"op": "set", "path": "/approvals", "value": approvals},
                        {"op": "set", "path": "/approval_withdrawals", "value": withdrawals},
                        {"op": "set", "path": "/status", "value": next_status},
                        {"op": "set", "path": "/updated_at", "value": withdrawn_at},
                    ],
                    filter_predicate=(
                        "from c where c.docType = 'proposal' "
                        "and c.status in ('proposed', 'approved') "
                        "and (not IS_DEFINED(c.execution_attempt_id) or IS_NULL(c.execution_attempt_id)) "
                        "and (not IS_DEFINED(c.reservation_handoff_completed_at) "
                        "or IS_NULL(c.reservation_handoff_completed_at))"
                    ),
                    **self._etag_kwargs(current),
                )
                if not isinstance(updated, dict):
                    updated = self._ledger_container.read_item(
                        item=proposal.id, partition_key=proposal.owner_id,
                    )
                return "ok", self._clean_proposal_document(updated)
            except Exception as exc:
                if getattr(exc, "status_code", None) not in {404, 409, 412}:
                    raise
        return "concurrent_lifecycle_update", self.get_proposal(proposal.id, proposal.owner_id)

    def complete_reservation_handoff(
        self, proposal: ActionProposal, *, actor_id: str, actor_name: str, completed_at: str,
    ) -> tuple[str, dict[str, Any] | None]:
        for _ in range(4):
            try:
                current = self._ledger_container.read_item(
                    item=proposal.id, partition_key=proposal.owner_id,
                )
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    return "not_found", None
                raise
            if current.get("docType") != "proposal":
                return "not_found", None
            conflict = _handoff_conflict(current)
            if conflict:
                return conflict, self._clean_proposal_document(current)
            try:
                updated = self._ledger_container.patch_item(
                    item=proposal.id, partition_key=proposal.owner_id,
                    patch_operations=[
                        {"op": "set", "path": "/lifecycle_kind", "value": "external_recommendation"},
                        {"op": "set", "path": "/reservation_handoff_completed_at", "value": completed_at},
                        {"op": "set", "path": "/reservation_handoff_completed_by", "value": actor_id},
                        {"op": "set", "path": "/reservation_handoff_completed_by_name", "value": actor_name},
                        {"op": "set", "path": "/status", "value": ActionStatus.HANDOFF_COMPLETED.value},
                        {"op": "set", "path": "/updated_at", "value": completed_at},
                    ],
                    filter_predicate=(
                        "from c where c.docType = 'proposal' and c.type = 'buy_reservation' "
                        "and c.status = 'approved' "
                        "and (not IS_DEFINED(c.execution_attempt_id) or IS_NULL(c.execution_attempt_id)) "
                        "and (not IS_DEFINED(c.reservation_handoff_completed_at) "
                        "or IS_NULL(c.reservation_handoff_completed_at))"
                    ),
                    **self._etag_kwargs(current),
                )
                if not isinstance(updated, dict):
                    updated = self._ledger_container.read_item(
                        item=proposal.id, partition_key=proposal.owner_id,
                    )
                return "ok", self._clean_proposal_document(updated)
            except Exception as exc:
                if getattr(exc, "status_code", None) not in {404, 409, 412}:
                    raise
        return "concurrent_lifecycle_update", self.get_proposal(proposal.id, proposal.owner_id)


    def dismiss_proposal(
        self,
        action_id: str,
        owner_id: str,
        *,
        mode: str,
        dismissed_at: str,
        dismissed_by: str,
        reason: str | None,
    ) -> bool:
        no_value = lambda field: f"(not IS_DEFINED(c.{field}) or IS_NULL(c.{field}))"
        if mode == "reconciliation_ack":
            guard = (
                "c.status in ('failed', 'reconciliation_required') "
                f"and ({no_value('execution_failure')} "
                "or c.execution_failure.operation_outcome = 'unknown')"
            )
        elif mode == "definitive_rejection":
            guard = (
                "c.status = 'failed' "
                "and c.execution_failure.operation_outcome = 'rejected' "
                f"and {no_value('execution_result')} and {no_value('executed_at')}"
            )
        elif mode == "rejected_proposal":
            guard = "c.status = 'rejected' and " + " and ".join(
                no_value(field)
                for field in (
                    "execution_attempt_id",
                    "dry_run_result",
                    "execution_result",
                    "execution_failure",
                    "executed_at",
                )
            )
        elif mode == "invalid_payload":
            guard = (
                "c.status in ('proposed', 'approved', 'rejected', 'failed') "
                f"and {no_value('execution_attempt_id')} "
                f"and {no_value('dry_run_result')} "
                f"and {no_value('execution_result')} "
                f"and {no_value('executed_at')} "
                "and ("
                f"{no_value('execution_failure')} "
                "or c.execution_failure.operation_outcome = 'not_started')"
            )
        else:
            return False
        predicate = (
            "from c where c.docType = 'proposal' "
            "and (not IS_DEFINED(c.dismissed_at) or IS_NULL(c.dismissed_at)) "
            f"and {guard}"
        )
        try:
            self._ledger_container.patch_item(
                item=action_id,
                partition_key=owner_id,
                patch_operations=[
                    {"op": "set", "path": "/dismissed_at", "value": dismissed_at},
                    {"op": "set", "path": "/dismissed_by", "value": dismissed_by},
                    {"op": "set", "path": "/dismissal_reason", "value": reason},
                ],
                filter_predicate=predicate,
            )
            return True
        except Exception as exc:
            if getattr(exc, "status_code", None) in {404, 409, 412}:
                return False
            raise

    def find_proposal_for_approval(
        self, action_id: str, tenant_id: str
    ) -> dict[str, Any] | None:
        rows = list(
            self._ledger_container.query_items(
                query=(
                    "SELECT * FROM c WHERE c.id = @id AND c.docType = @type "
                    "AND c.tenant_id = @tenant"
                ),
                parameters=[
                    {"name": "@id", "value": action_id},
                    {"name": "@type", "value": "proposal"},
                    {"name": "@tenant", "value": tenant_id},
                ],
                enable_cross_partition_query=True,
            )
        )
        if not rows:
            return None
        rows[0].pop("ownerId", None)
        rows[0].pop("docType", None)
        return rows[0]

    def list_proposals_for_approval(
        self, tenant_id: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        rows = list(
            self._ledger_container.query_items(
                query=(
                    "SELECT TOP @limit * FROM c WHERE c.tenant_id = @tenant "
                    "AND c.docType = @type AND c.status = @status"
                ),
                parameters=[
                    {"name": "@limit", "value": limit},
                    {"name": "@tenant", "value": tenant_id},
                    {"name": "@type", "value": "proposal"},
                    {"name": "@status", "value": ActionStatus.PROPOSED.value},
                ],
                enable_cross_partition_query=True,
            )
        )
        for row in rows:
            row.pop("ownerId", None)
            row.pop("docType", None)
        return rows

    def list_proposals(
        self, owner_id: str, *, limit: int = 100, status: str | None = None
    ) -> list[dict[str, Any]]:
        rows = list(
            self._ledger_container.query_items(
                query="SELECT * FROM c WHERE c.ownerId = @owner AND c.docType = @type",
                parameters=[
                    {"name": "@owner", "value": owner_id},
                    {"name": "@type", "value": "proposal"},
                ],
                partition_key=owner_id,
            )
        )
        for row in rows:
            row.pop("ownerId", None)
            row.pop("docType", None)
        if status is not None:
            rows = [row for row in rows if row["status"] == status]
        rows.sort(key=lambda item: item["created_at"], reverse=True)
        return rows[:limit]

    def save_ledger(self, entry: dict[str, Any]) -> None:
        self._ledger_container.upsert_item(body=self._document(entry, "ledger"))

    def list_history_page(
        self, owner_id: str, tenant_id: str | None, *, page_size: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not 1 <= page_size <= 200:
            raise ValueError("page_size must be between 1 and 200")
        kind, after_id = _history_position(owner_id, tenant_id, cursor)
        tenant_filter = "c.tenant_id = @tenant"
        if tenant_id is None:
            tenant_filter = "(NOT IS_DEFINED(c.tenant_id) OR IS_NULL(c.tenant_id))"
        elif kind == "ledger":
            tenant_filter = "(c.tenant_id = @tenant OR NOT IS_DEFINED(c.tenant_id) OR IS_NULL(c.tenant_id))"
        parameters = [
            {"name": "@owner", "value": owner_id},
            {"name": "@type", "value": kind},
            {"name": "@after", "value": after_id},
        ]
        if tenant_id is not None:
            parameters.append({"name": "@tenant", "value": tenant_id})
        rows = list(self._ledger_container.query_items(
            query=(
                f"SELECT TOP {page_size + 1} * FROM c WHERE c.ownerId = @owner "
                "AND c.docType = @type AND c.id > @after "
                f"AND {tenant_filter} ORDER BY c.id ASC"
            ),
            parameters=parameters,
            partition_key=owner_id,
            max_item_count=page_size + 1,
        ))
        for row in rows:
            row.pop("ownerId", None)
            row.pop("docType", None)
            for field in ("_rid", "_self", "_etag", "_attachments", "_ts"):
                row.pop(field, None)
        return _history_page(rows, owner_id, tenant_id, kind, page_size)

    def list_ledger(self, owner_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = list(
            self._ledger_container.query_items(
                query="SELECT * FROM c WHERE c.ownerId = @owner AND c.docType = @type",
                parameters=[
                    {"name": "@owner", "value": owner_id},
                    {"name": "@type", "value": "ledger"},
                ],
                partition_key=owner_id,
            )
        )
        for row in rows:
            row.pop("ownerId", None)
            row.pop("docType", None)
        rows.sort(key=lambda item: item["verified_at"], reverse=True)
        return rows[:limit]

    def append_audit(self, event: ActionAuditEvent, *, if_absent: bool = False) -> None:
        from azure.cosmos.exceptions import CosmosHttpResponseError

        try:
            self._audit_container.create_item(
                body=self._document(model_dict(event), "audit")
            )
        except CosmosHttpResponseError as exc:
            if not (if_absent and exc.status_code == 409):
                raise

    def list_audit(self, owner_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = list(
            self._audit_container.query_items(
                query="SELECT * FROM c WHERE c.ownerId = @owner",
                parameters=[{"name": "@owner", "value": owner_id}],
                partition_key=owner_id,
            )
        )
        for row in rows:
            row.pop("ownerId", None)
            row.pop("docType", None)
        rows.sort(key=lambda item: item["timestamp"], reverse=True)
        return rows[:limit]


_store: Any = None
_store_lock = threading.Lock()


def get_action_store():
    global _store
    backend = select_backend("ACTIONS_BACKEND", fallback=None, default="cosmos" if os.getenv("COSMOS_ENDPOINT", "").strip() else "json")
    require_cosmos_store(_store, "ACTIONS_BACKEND")
    if _store is None:
        with _store_lock:
            if _store is None:
                default_backend = (
                    "cosmos" if os.environ.get("COSMOS_ENDPOINT", "").strip() else "json"
                )
                backend = select_backend("ACTIONS_BACKEND", fallback=None, default=default_backend)
                if backend in {"cosmos", "cosmosdb", "azure-cosmos"}:
                    try:
                        _store = CosmosActionStore()
                    except Exception:
                        initialization_failed("ACTIONS_BACKEND")
                        raise
                elif backend == "memory":
                    _store = InMemoryActionStore()
                elif backend == "json":
                    _store = JsonActionStore()
                else:
                    raise ValueError(
                        "ACTIONS_BACKEND must be one of: cosmos, memory, json"
                    )
    return require_cosmos_store(_store, "ACTIONS_BACKEND")


def reset_action_store() -> None:
    """Reset the store singleton for tests and local configuration changes."""
    global _store
    with _store_lock:
        _store = None
