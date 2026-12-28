"""
Cosmos DB backend for the conversation history store (session_store).

Drop-in alternative to the default SQLite ``SqliteSessionRecorder``. Selected
via ``SESSION_STORE_BACKEND=cosmos`` or the shared ``MEMORY_BACKEND=cosmos``.
Implements the same public surface — ``add_message`` / ``set_title`` /
``search`` / ``scroll`` / ``browse`` — and returns the same shapes, so the REST
routes (``/api/sessions/*``), the agent's session_search tools, and the frontend
``SessionsPanel`` need NO changes.

Why Cosmos: chat history currently lives in the ephemeral /tmp SQLite DB → it's
lost on container restart/redeploy and isn't shared across replicas. This makes
it durable and replica-shared.

Search note: SQLite uses FTS5 (ranked). Cosmos search() prefers native full-text
(BM25) ranking via ``FullTextScore`` (ORDER BY RANK) when the container's
full-text policy/index is provisioned, and falls back to a CONTAINS substring +
recency match otherwise — so it degrades gracefully and needs no caller changes.
The bookend + window assembly and result *shape* are identical either way.

Reuses the SAME Cosmos account/database as the memory store; only the container
differs (``COSMOS_SESSIONS_CONTAINER``, default ``sessions``). AAD-only auth.

Document shapes (all co-located in the ``/session_id`` partition):
  session meta  { id: '<sid>::meta', docType: 'session', session_id,
                  started_at, title }
  message       { id: '<sid>::<seq>', docType: 'message', session_id,
                  seq: <int>, role, content, timestamp }
    tool_step     { id: 'step::<digest>', docType: 'tool_step', session_id,
                                    ownerId, tenantId, call_id, user_seq, reply_seq, position, ... }

``seq`` is a per-session 1-based integer used as the message id, so the existing
integer-based ``scroll(around=...)`` / ``match_message_id`` API still works.

Cosmos limits items and transactional batches to 2 MB. Writes whose serialized
batch exceeds 1,900,000 bytes fail with a warning and return ``None``. Keyed
writes use an atomic marker to recognize retries after a lost response.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from services.session_review import (
    MESSAGE_LIMIT,
    REPLY_LIMIT,
    STEP_BATCH,
    TURN_LIMIT,
    ReviewRecorder,
    feedback_target,
    interactive_session,
    loaded_skill,
)
from services.session_store import (
    Message,
    SearchHit,
    _default_window,
    _is_disabled,
    _iso_to_epoch,
    _max_content_chars,
    _max_window,
    empty_window,
    search_candidates,
    search_terms,
)
from services.tool_steps import STEP_FIELDS, STEP_LIMIT, ToolStep, ordered_steps, pending_steps

logger = logging.getLogger(__name__)

DEFAULT_DATABASE = "haris"
DEFAULT_CONTAINER = "sessions"
PARTITION_KEY_PATH = "/session_id"

_DOC_SESSION = "session"
_DOC_MESSAGE = "message"
_DOC_FEEDBACK = "feedback"
_DOC_EVENT = "message_event"
_MAX_BATCH_BYTES = 1_900_000


class SessionEventConflict(ValueError):
    pass


class SessionEventStateError(ValueError):
    pass


class _CosmosReview:
    done: int | None = None
    valid_until: float | None = None

    def __init__(self, container, meta: dict):
        self.container = container
        self.meta = meta
        self.sid = meta["session_id"]
        self.state = deepcopy(meta.get("review", {}))
        self.operations: list[tuple] = []

    def _rows(self, kind: str, limit: int, fields: str, predicate: str, *,
              order: str = "c.docType, c.seq ASC", **values) -> list[dict]:
        params = dict(kind=kind, owner=self.meta["ownerId"], tenant=self.meta["tenantId"], **values)
        return list(self.container.query_items(
            query=(f"SELECT TOP {limit} {fields} FROM c WHERE c.docType = @kind "
                   "AND c.ownerId = @owner AND c.tenantId = @tenant "
                   f"AND {predicate} ORDER BY {order}"),
            parameters=[{"name": f"@{key}", "value": value} for key, value in params.items()],
            partition_key=self.sid,
        ))

    def messages(self, after: int, *, ids: set[int] | None = None) -> list[dict]:
        predicate = ("c.role IN ('user', 'assistant') AND c.seq > @after "
                 "AND (NOT IS_DEFINED(c.reply_id) OR STARTSWITH(c.reply_id, 'reply:'))")
        fields = "c.seq, c.role, LEFT(c.content, 4000) AS content"
        if ids:
            return self._rows(_DOC_MESSAGE, len(ids), fields,
                              predicate + " AND ARRAY_CONTAINS(@ids, c.seq)", after=after, ids=list(ids))
        return self._rows(_DOC_MESSAGE, MESSAGE_LIMIT + 1, fields, predicate +
                  " AND NOT IS_DEFINED(c.review_managed) AND NOT IS_DEFINED(c.completion)", after=after)

    def users_due(self, after: int, needed: int) -> bool:
        rows = self._rows(_DOC_MESSAGE, needed, "c.seq",
                          "c.role = 'user' AND NOT IS_DEFINED(c.review_managed) AND c.seq > @after", after=after)
        return len(rows) == needed

    def turns(self, after: int) -> list[dict]:
        return self._rows(_DOC_MESSAGE, TURN_LIMIT + 1, "c.seq, c.user_seq, c.completion, c.step_count",
                          "c.role = 'assistant' AND c.completion > @completed", order="c.completion", completed=after)

    def steps(self, after: int | str, *, reply: int | None = None, loads: bool = False) -> list[dict]:
        fields = "c.id, c.seq, " + ", ".join(f"c.{key}" for key in STEP_FIELDS)
        if reply is not None:
            predicate = "c.reply_seq = @reply"
            if loads:
                predicate += " AND c.tool_name = 'load_skill' AND c.success = true"
            return self._rows("tool_step", REPLY_LIMIT + 1, fields, predicate, order="c.id", reply=reply)
        rows = []
        if not self.meta.get("sequenced_steps") and (not after or isinstance(after, str)):
            rows = self._rows("tool_step", STEP_BATCH + 1, fields,
                              "IS_NUMBER(c.reply_seq) AND NOT IS_DEFINED(c.seq) AND c.id > @legacy",
                              order="c.id", legacy=after or "")
            for row in rows:
                row["seq"] = row["id"]
            after = 0
        if len(rows) <= STEP_BATCH:
            rows.extend(self._rows("tool_step", STEP_BATCH + 1 - len(rows), fields,
                                   "IS_NUMBER(c.reply_seq) AND c.seq > @after", after=after))
        return rows

    def assistant_count(self, upper: int) -> int:
        rows = self.container.query_items(
            query=("SELECT VALUE COUNT(1) FROM c WHERE c.docType = @kind "
                   "AND c.ownerId = @owner AND c.tenantId = @tenant "
                   "AND c.role = 'assistant' AND c.seq <= @upper"),
            parameters=[{"name": "@kind", "value": _DOC_MESSAGE},
                        {"name": "@owner", "value": self.meta["ownerId"]},
                        {"name": "@tenant", "value": self.meta["tenantId"]},
                        {"name": "@upper", "value": upper}], partition_key=self.sid,
        )
        count = next(iter(rows), None)
        if type(count) is not int or not 0 <= count <= upper:
            raise SessionEventStateError("Invalid assistant count")
        return count

    def _legacy_reply(self, index: int) -> dict | None:
        """Seek by indexed assistant rank, then read at most one page of old IDs."""
        lower = skipped = 0
        upper = self.meta.get("last_seq") or (2**53 - 1)
        if index >= upper:
            return None
        while index - skipped >= REPLY_LIMIT:
            if upper - lower <= REPLY_LIMIT:
                return None
            middle = (lower + upper) // 2
            count = self.assistant_count(middle)
            if count <= index:
                lower, skipped = middle, count
            else:
                upper = middle
        rows = self._rows(_DOC_MESSAGE, index - skipped + 1, self._reply_fields,
                          "c.role = 'assistant' AND c.seq > @after", after=lower)
        return rows[-1] if len(rows) == index - skipped + 1 else None

    _reply_fields = "c.seq, c.rating, c.rating_version, c.reply_id, c.completion, c.user_seq, c.step_count"

    def reply(self, index: int | None) -> dict | None:
        if index is None:
            rows = self._rows(_DOC_MESSAGE, 1, self._reply_fields,
                              "c.role = 'assistant' AND c.review_pending = true")
        elif "assistant_count" not in self.meta or index < self.meta.get("legacy_assistants", 0):
            return self._legacy_reply(index)
        else:
            rows = self._rows(_DOC_MESSAGE, 1, self._reply_fields,
                              "c.role = 'assistant' AND c.assistant_index = @ordinal", ordinal=index)
        return rows[0] if rows else None

    def reply_by_seq(self, seq: int) -> dict | None:
        doc = self.item(f"{self.sid}::{seq}", _DOC_MESSAGE)
        if (not doc or doc.get("seq") != seq or doc.get("role") != "assistant"
                or not isinstance(doc.get("content"), str) or not doc["content"].strip()):
            return None
        ordinal = doc.get("assistant_index")
        if ordinal is None:
            ordinal = self.assistant_count(seq - 1)
        if type(ordinal) is not int or not 0 <= ordinal < seq:
            return None
        return {"ordinal": ordinal, "reply_id": doc.get("reply_id"),
            "completion": doc.get("completion"), "has_skill": doc.get("has_skill"),
            "rating": doc.get("rating"), "user_seq": doc.get("user_seq"), "step_count": doc.get("step_count")}

    def confirm(self, seq: int, reply_id: str) -> None:
        self.update_reply(seq, reply_id=reply_id, completion=0)

    def publish(self, seq: int, user: int, completion: int, count: int, has_skill: bool) -> None:
        self.update_reply(seq, user_seq=user, completion=completion, step_count=count, has_skill=has_skill)

    def item(self, item_id: str, kind: str) -> dict | None:
        try:
            doc: dict = self.container.read_item(item=item_id, partition_key=self.sid)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        if (doc.get("docType") != kind or doc.get("id") != item_id
                or any(doc.get(key) != self.meta[key] for key in ("session_id", "ownerId", "tenantId"))):
            raise PermissionError("Session not found.")
        return doc

    def replace(self, doc: dict) -> None:
        self.operations.append(("replace", (doc["id"], doc), {"if_match_etag": doc["_etag"]}))

    def update_reply(self, seq: int, **changes) -> None:
        doc = self.item(f"{self.sid}::{seq}", _DOC_MESSAGE)
        if not doc or doc.get("seq") != seq or doc.get("role") != "assistant":
            raise ValueError("Missing review reply")
        if "rating" in changes:
            doc["rating_version"] = doc.get("rating_version", 0) + 1
        doc.update(changes)
        doc["review_pending"] = bool(doc.get("completion") != 0 and doc.get("rating") == "down" and doc.get("has_skill")
                                     and not doc.get("review_done"))
        self.replace(doc)

    def commit(self) -> bool:
        from services import session_review

        if self.done:
            self.update_reply(self.done, review_done=True)
        if self.state != self.meta.get("review", {}):
            self.meta["review"] = self.state
        elif not self.operations:
            return True
        self.replace(self.meta)
        if self.valid_until is not None and session_review.time() >= self.valid_until:
            return False
        self.container.execute_item_batch(batch_operations=self.operations, partition_key=self.sid,
                                          retry_write=0)
        return True


class CosmosSessionRecorder(ReviewRecorder):
    """Durable conversation history backed by Azure Cosmos DB."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        database: Optional[str] = None,
        container: Optional[str] = None,
        credential=None,
    ) -> None:
        self._endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not self._endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos session backend")
        self._database_id = (database or os.environ.get("COSMOS_DATABASE") or DEFAULT_DATABASE).strip()
        self._container_id = (
            container or os.environ.get("COSMOS_SESSIONS_CONTAINER") or DEFAULT_CONTAINER
        ).strip()

        from utils.cached_clients import get_cosmos_client, get_cosmos_container

        # Shared singleton CosmosClient (reused across the memory/MCP/session
        # stores) — see get_cosmos_client. Same account, different container.
        self._client = get_cosmos_client(self._endpoint, credential=credential)
        # get_cosmos_container skips control-plane create calls in Azure (Bicep
        # provisions the container) and only creates-if-missing locally.
        self._container = get_cosmos_container(
            self._endpoint,
            self._database_id,
            self._container_id,
            PARTITION_KEY_PATH,
            credential=credential,
        )

    @property
    def db_path(self) -> str:
        host = self._endpoint.split("://", 1)[-1].rstrip("/")
        return f"cosmos://{host}/{self._database_id}/{self._container_id}"

    # ---- Recording ----

    def _meta_id(self, session_id: str) -> str:
        return f"{session_id}::meta"

    def _review_transaction(self, session_id: str, operation: Callable):
        from services.owner_context import current_owner_id, current_tenant_id

        for _ in range(32):
            try:
                meta = self._container.read_item(item=self._meta_id(session_id), partition_key=session_id)
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    return None
                raise
            if (meta.get("docType") != _DOC_SESSION or meta.get("session_id") != session_id
                    or meta.get("id") != self._meta_id(session_id) or meta.get("ownerId") != current_owner_id()
                    or meta.get("tenantId") != current_tenant_id()):
                return None
            view = _CosmosReview(self._container, meta)
            result = operation(view)
            try:
                return result if view.commit() else None
            except Exception as exc:
                if getattr(exc, "status_code", None) not in (409, 412):
                    raise
        raise RuntimeError("Session review concurrency retries exhausted")

    def _read_meta(self, session_id: str) -> Optional[dict]:
        try:
            return self._container.read_item(item=self._meta_id(session_id), partition_key=session_id)
        except Exception:
            return None

    def _owned_meta(self, session_id: str) -> Optional[dict]:
        from services.owner_context import current_owner_id, current_tenant_id
        meta = self._read_meta(session_id)
        if (meta is not None and meta.get("ownerId") == current_owner_id()
                and meta.get("tenantId") == current_tenant_id()):
            return meta
        return None

    def owns_existing_session(self, session_id: str) -> bool:
        from services.owner_context import current_owner_id, current_tenant_id

        try:
            meta = self._container.read_item(item=self._meta_id(session_id), partition_key=session_id)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return False
            raise
        return (meta.get("ownerId") == current_owner_id()
                and meta.get("tenantId") == current_tenant_id())

    def claim_owner(self, session_id: str, owner_id: str, tenant_id: str) -> None:
        try:
            meta = self._container.read_item(item=self._meta_id(session_id), partition_key=session_id)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            now = datetime.now(timezone.utc).isoformat()
            meta = {
                "id": self._meta_id(session_id), "docType": _DOC_SESSION,
                "session_id": session_id, "ownerId": owner_id, "tenantId": tenant_id,
                "started_at": now, "title": None, "message_count": 0,
                "assistant_count": 0, "sequenced_steps": True,
                "last_ts": now, "last_preview": None,
            }
            try:
                self._container.create_item(body=meta)
            except Exception as conflict:
                if getattr(conflict, "status_code", None) != 409:
                    raise
                meta = self._container.read_item(item=self._meta_id(session_id), partition_key=session_id)
        if meta.get("ownerId") != owner_id or meta.get("tenantId") != tenant_id:
            raise PermissionError("Session not found.")

    def _next_seq(self, session_id: str) -> int:
        rows = list(
            self._container.query_items(
                query="SELECT VALUE MAX(c.seq) FROM c WHERE c.docType = @t",
                parameters=[{"name": "@t", "value": _DOC_MESSAGE}],
                partition_key=session_id,
            )
        )
        current = rows[0] if rows and rows[0] is not None else 0
        if type(current) is not int or current < 0:
            raise SessionEventStateError("Invalid session sequence query result")
        return current + 1

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        timestamp: Optional[str] = None,
        *,
        event_id: str | None = None,
        segment_id: str | None = None,
    ) -> Optional[int]:
        if _is_disabled() or not session_id or not role:
            return None
        content = (content or "").strip()
        if not content:
            return None
        original_content = content
        max_chars = _max_content_chars()
        if len(content) > max_chars:
            content = content[:max_chars] + "\n…[truncated by session_store]"

        ts = timestamp or datetime.now(timezone.utc).isoformat()
        try:
            from services.owner_context import current_owner_id, current_tenant_id
            owner_id, tenant_id = current_owner_id(), current_tenant_id()
            self.claim_owner(session_id, owner_id, tenant_id)
            marker_id = None
            fingerprint = None
            if event_id:
                marker_id = f"{session_id}::event::{hashlib.sha256(event_id.encode('utf-8')).hexdigest()}"
                fingerprint = hashlib.sha256(json.dumps(
                    [owner_id, tenant_id, session_id, role, original_content, timestamp],
                    ensure_ascii=True, separators=(",", ":"),
                ).encode("utf-8")).hexdigest()

            def committed_seq() -> int | None:
                if marker_id is None:
                    return None
                try:
                    marker = self._container.read_item(item=marker_id, partition_key=session_id)
                except Exception as exc:
                    if getattr(exc, "status_code", None) == 404:
                        return None
                    raise
                if (marker.get("id") != marker_id or marker.get("docType") != _DOC_EVENT
                        or marker.get("session_id") != session_id
                        or marker.get("ownerId") != owner_id or marker.get("tenantId") != tenant_id
                        or type(marker.get("seq")) is not int or marker["seq"] < 1
                        or not isinstance(marker.get("fingerprint"), str)
                        or not re.fullmatch(r"[0-9a-f]{64}", marker["fingerprint"])):
                    raise SessionEventStateError("Invalid session event marker")
                seq = marker["seq"]
                try:
                    message = self._container.read_item(
                        item=f"{session_id}::{seq}", partition_key=session_id
                    )
                except Exception as exc:
                    if getattr(exc, "status_code", None) == 404:
                        raise SessionEventStateError("Session event message is missing") from exc
                    raise
                if (message.get("id") != f"{session_id}::{seq}"
                        or message.get("docType") != _DOC_MESSAGE
                        or message.get("session_id") != session_id
                        or message.get("ownerId") != owner_id or message.get("tenantId") != tenant_id
                        or type(message.get("seq")) is not int or message["seq"] != seq
                        or not isinstance(message.get("role"), str)
                        or not isinstance(message.get("content"), str)
                        or not isinstance(message.get("timestamp"), str) or not message["timestamp"]
                        or message.get("event_fingerprint", marker["fingerprint"]) != marker["fingerprint"]):
                    raise SessionEventStateError("Invalid session event message")
                if marker["fingerprint"] != fingerprint:
                    raise SessionEventConflict("Session event key conflicts with an existing message")
                stored_content = message["content"]
                suffix = "\n…[truncated by session_store]"
                content_matches = stored_content == original_content or (
                    stored_content.endswith(suffix)
                    and original_content.startswith(stored_content[:-len(suffix)])
                    and len(original_content) > len(stored_content[:-len(suffix)])
                )
                if (message["role"] != role or not content_matches
                        or (timestamp and message["timestamp"] != timestamp)):
                    raise SessionEventStateError("Invalid session event message")
                return seq

            existing_seq = committed_seq()
            if existing_seq is not None:
                return existing_seq
            seq = self._next_seq(session_id)
            status = None
            index = None
            for attempt in range(256):
                meta = self._container.read_item(
                    item=self._meta_id(session_id), partition_key=session_id
                )
                if meta.get("ownerId") != owner_id or meta.get("tenantId") != tenant_id:
                    raise PermissionError("Session not found.")
                etag = meta["_etag"]
                last_seq = meta.get("last_seq", 0)
                if type(last_seq) is not int or last_seq < 0:
                    raise SessionEventStateError("Invalid session sequence metadata")
                seq = max(seq, last_seq + 1)
                if meta.get("message_count") == 0 and seq > 1:
                    meta.pop("message_count")
                if (type(meta.get("message_count")) is int
                        and meta["message_count"] > seq - 1):
                    raise SessionEventStateError("Session sequence metadata is incomplete")
                if meta.get("message_count") is not None:
                    first_message = meta["message_count"] == 0
                    meta["message_count"] += 1
                    if first_message:
                        meta["started_at"] = ts
                    if first_message or seq > meta.get("last_seq", 0):
                        meta["last_ts"] = ts
                        meta["last_preview"] = content[:200]
                meta["last_seq"] = seq
                message = {
                    "id": f"{session_id}::{seq}",
                    "docType": _DOC_MESSAGE,
                    "session_id": session_id,
                    "ownerId": owner_id,
                    "tenantId": tenant_id,
                    "seq": seq,
                    "role": role,
                    "content": content,
                    "timestamp": ts,
                }
                if role == "user" and segment_id:
                    message["review_managed"] = True
                if role == "assistant":
                    if segment_id:
                        message["reply_id"] = f"pending:{segment_id}"
                        message["completion"] = 0
                    elif interactive_session(session_id):
                        meta.setdefault("review", {})["pending"] = True
                    if "assistant_count" not in meta:
                        count = _CosmosReview(self._container, meta).assistant_count(seq - 1)
                        meta["assistant_count"] = meta["legacy_assistants"] = count
                    message["assistant_index"] = meta["assistant_count"]
                    meta["assistant_count"] += 1
                if fingerprint is not None:
                    message["event_fingerprint"] = fingerprint
                marker = ({"id": marker_id, "docType": _DOC_EVENT, "session_id": session_id,
                           "ownerId": owner_id, "tenantId": tenant_id,
                           "fingerprint": fingerprint, "seq": seq} if marker_id else None)
                resources = [
                    {"operationType": "Create", "resourceBody": message},
                    *([{"operationType": "Create", "resourceBody": marker}] if marker else []),
                    {"operationType": "Replace", "id": self._meta_id(session_id),
                     "resourceBody": meta, "ifMatch": etag},
                ]
                batch_bytes = len(json.dumps(resources, ensure_ascii=True).encode("utf-8"))
                if batch_bytes > _MAX_BATCH_BYTES:
                    logger.warning("Cosmos session batch exceeds safe size limit (%d > %d bytes)",
                                   batch_bytes, _MAX_BATCH_BYTES)
                    return None
                try:
                    self._container.execute_item_batch(
                        batch_operations=[
                            ("create", (message,)),
                            *([("create", (marker,))] if marker else []),
                            ("replace", (self._meta_id(session_id), meta),
                             {"if_match_etag": etag}),
                        ],
                        partition_key=session_id,
                        retry_write=0,
                    )
                    return seq
                except Exception as exc:
                    existing_seq = committed_seq()
                    if existing_seq is not None:
                        return existing_seq
                    status = getattr(exc, "status_code", None)
                    index = getattr(exc, "error_index", None)
                    if status == 409 and index == 0:
                        seq = max(seq + 1, self._next_seq(session_id))
                    elif status != 412 or index != (2 if marker else 1):
                        raise
            logger.warning("Cosmos session message concurrency retries exhausted after 256 attempts "
                           "(last status %s, operation %s)", status, index)
            return None
        except SessionEventConflict:
            raise
        except SessionEventStateError as exc:
            logger.warning("cosmos session.add_message rejected corrupt state: %s", type(exc).__name__)
            return None
        except Exception as exc:
            logger.warning("cosmos session.add_message failed: %s", type(exc).__name__)
            return None

    def record_tool_step(self, session_id: str, step: ToolStep) -> bool:
        from services.owner_context import (
            current_owner_id,
            current_tenant_id,
            has_current_owner_context,
        )

        if _is_disabled() or not has_current_owner_context():
            return False

        rated_ordinal: int | None = None

        def store(view: _CosmosReview) -> bool:
            nonlocal rated_ordinal
            rated_ordinal = None
            owner, tenant = current_owner_id(), current_tenant_id()
            if step.reply_seq is not None and step.reply_seq <= step.user_seq:
                return False
            user = view.item(f"{session_id}::{step.user_seq}", _DOC_MESSAGE)
            if not user or user.get("seq") != step.user_seq or user.get("role") != "user":
                return False
            needs_confirmation = False
            message = None
            if step.reply_seq is not None:
                message = view.item(f"{session_id}::{step.reply_seq}", _DOC_MESSAGE)
                if not message or message.get("seq") != step.reply_seq or message.get("role") != "assistant":
                    return False
                if message.get("completion") or (
                    message.get("reply_id") and message["reply_id"] != f"reply:{step.segment_id}"
                ):
                    return False
                needs_confirmation = not message.get("reply_id")
            identity = json.dumps([session_id, owner, tenant, step.call_id]).encode()
            body = {
                "id": "step::" + hashlib.sha256(identity).hexdigest(), "docType": "tool_step",
                "session_id": session_id, "ownerId": owner, "tenantId": tenant, **step.fields(),
            }
            previous = view.item(body["id"], "tool_step")
            sequence = None
            if step.reply_seq and not step.segment_id:
                sequence = view.meta.get("last_step", 0) + 1
            if previous is None:
                body["seq"] = sequence
                view.operations.append(("create", (body,)))
            else:
                expected = {**body, "reply_seq": None}
                if step.reply_seq is None or any(previous.get(key) != value for key, value in expected.items()):
                    return False
                previous["reply_seq"] = step.reply_seq
                previous["seq"] = sequence
                view.replace(previous)
            if sequence is not None:
                view.meta["last_step"] = sequence
            elif not user.get("review_managed"):
                user["review_managed"] = True
                view.replace(user)
            if step.reply_seq and step.segment_id:
                if needs_confirmation:
                    view.confirm(step.reply_seq, f"reply:{step.segment_id}")
                return True
            if step.reply_seq and interactive_session(session_id):
                view.state["pending"] = True
            if step.reply_seq and loaded_skill(body):
                view.update_reply(step.reply_seq, has_skill=True)
                if message and message.get("rating"):
                    rated_ordinal = message.get("assistant_index")
            return True

        try:
            stored = bool(self._review_transaction(session_id, store))
            if stored and rated_ordinal is not None:
                self._rating_stored(session_id, rated_ordinal)
            return stored
        except Exception as exc:
            if getattr(exc, "status_code", None) != 409:
                logger.warning("Could not record Cosmos tool step: %s", type(exc).__name__)
            return False

    def _tool_steps(self, session_id: str, messages: list[Message]) -> list[dict]:
        from services.owner_context import (
            current_owner_id,
            current_tenant_id,
            has_current_owner_context,
        )

        if not messages or not has_current_owner_context():
            return []
        ids = {message.id for message in messages}
        owner, tenant = current_owner_id(), current_tenant_id()
        pending = pending_steps(self, session_id, messages)
        try:
            rows = self._container.query_items(
                query=(f"SELECT TOP {STEP_LIMIT} * FROM c WHERE c.docType = 'tool_step' "
                       "AND c.ownerId = @owner AND c.tenantId = @tenant "
                       "AND (ARRAY_CONTAINS(@ids, c.user_seq) OR ARRAY_CONTAINS(@ids, c.reply_seq)) "
                       "ORDER BY c.docType, c.timestamp DESC"),
                parameters=[{"name": "@owner", "value": owner}, {"name": "@tenant", "value": tenant},
                            {"name": "@ids", "value": list(ids)}],
                partition_key=session_id,
            )
            return ordered_steps([row for row in rows if row.get("docType") == "tool_step"
                                  and row.get("session_id") == session_id
                                  and row.get("ownerId") == owner and row.get("tenantId") == tenant
                                  and (row.get("user_seq") in ids or row.get("reply_seq") in ids)], pending)
        except Exception as exc:
            logger.warning("Could not read Cosmos tool steps: %s", type(exc).__name__)
            return ordered_steps([], pending)

    def record_feedback(
        self,
        session_id: str,
        message_id: str,
        message_index: int | None,
        rating: str,
        category: Optional[str] = None,
        reason: Optional[str] = None,
        *,
        reply_seq: int | None = None,
    ) -> int:
        """Upsert owner-scoped feedback in the session's Cosmos partition."""
        if _is_disabled():
            raise RuntimeError("Feedback storage is disabled.")
        if not session_id or rating not in {"up", "down"}:
            raise ValueError("Invalid message feedback.")
        from services.owner_context import (
            current_owner_id,
            current_tenant_id,
            has_current_owner_context,
        )

        if not has_current_owner_context():
            raise PermissionError("Session not found.")
        now = datetime.now(timezone.utc).isoformat()

        def store(view: _CosmosReview) -> tuple[int, bool]:
            seq, ordinal, has_skill = feedback_target(view, message_id, message_index, reply_seq)
            body = {
                "id": f"{session_id}::feedback::{seq}",
                "docType": _DOC_FEEDBACK,
                "session_id": session_id,
                "message_id": f"reply:{seq}",
                "message_index": ordinal,
                "ownerId": current_owner_id(),
                "tenantId": current_tenant_id(),
                "rating": rating,
                "category": category,
                "reason": reason,
                "created_at": now,
                "updated_at": now,
            }
            view.operations.append(("upsert", (body,)))
            view.update_reply(seq, rating=rating, has_skill=has_skill, assistant_index=ordinal)
            lease = view.state.get("lease", {})
            if rating == "up" and lease.get("reply") == seq:
                lease["cancelled"] = True
            elif rating == "down" and interactive_session(session_id):
                view.state["pending"] = True
            return ordinal, has_skill

        result: tuple[int, bool] | None = self._review_transaction(session_id, store)
        if result is None:
            raise PermissionError("Session not found.")
        ordinal, has_skill = result
        if has_skill:
            self._rating_stored(session_id, ordinal)
        return ordinal

    def set_title(self, session_id: str, title: str) -> None:
        if _is_disabled() or not session_id or not title:
            return
        try:
            from azure.core import MatchConditions
            from services.owner_context import current_owner_id, current_tenant_id

            owner_id, tenant_id = current_owner_id(), current_tenant_id()
            self.claim_owner(session_id, owner_id, tenant_id)
            for attempt in range(32):
                meta = self._container.read_item(
                    item=self._meta_id(session_id), partition_key=session_id
                )
                if meta.get("ownerId") != owner_id or meta.get("tenantId") != tenant_id:
                    raise PermissionError("Session not found.")
                try:
                    self._container.patch_item(
                        item=self._meta_id(session_id),
                        partition_key=session_id,
                        patch_operations=[{"op": "set", "path": "/title", "value": title.strip()[:200]}],
                        etag=meta["_etag"],
                        match_condition=MatchConditions.IfNotModified,
                    )
                    return
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 412:
                        raise
            raise RuntimeError("Cosmos session title concurrency retries exhausted")
        except Exception as exc:
            logger.warning("cosmos session.set_title failed: %s", type(exc).__name__)

    # ---- Internal: message access + assembly (shared Python logic) ----

    def _session_messages(self, session_id: str) -> List[Message]:
        """All messages for a session, ordered by seq ascending."""
        from services.owner_context import current_owner_id, current_tenant_id
        if self._owned_meta(session_id) is None:
            return []
        try:
            docs = self._container.query_items(
                # docType leads the ORDER BY so the (docType, seq) composite index
                # is used (Cosmos skips it if the filtered field isn't first).
                query=("SELECT * FROM c WHERE c.docType = @t AND c.ownerId = @owner "
                       "AND c.tenantId = @tenant ORDER BY c.docType, c.seq ASC"),
                parameters=[{"name": "@t", "value": _DOC_MESSAGE},
                            {"name": "@owner", "value": current_owner_id()},
                            {"name": "@tenant", "value": current_tenant_id()}],
                partition_key=session_id,
            )
            return [
                Message(
                    id=int(d["seq"]),
                    session_id=d["session_id"],
                    role=d.get("role", ""),
                    content=d.get("content", ""),
                    timestamp=d.get("timestamp", ""),
                )
                for d in docs
            ]
        except Exception as exc:
            logger.warning("cosmos session._session_messages failed: %s", exc)
            return []

    @staticmethod
    def _bookend(messages: List[Message], end: str, n: int, roles: set) -> List[Message]:
        filtered = [m for m in messages if m.role in roles]
        if end == "start":
            return filtered[:n]
        return filtered[-n:]

    @staticmethod
    def _window(messages: List[Message], anchor_id: int, window: int) -> Tuple[List[Message], int, int]:
        """±window messages around the message whose seq == anchor_id."""
        idx = next((i for i, m in enumerate(messages) if m.id == anchor_id), None)
        if idx is None:
            return [], 0, 0
        start = max(0, idx - window)
        end = min(len(messages), idx + window + 1)
        before_count = idx  # total messages before anchor
        after_count = len(messages) - idx - 1
        out: List[Message] = []
        for i in range(start, end):
            m = messages[i]
            mm = Message(
                id=m.id, session_id=m.session_id, role=m.role,
                content=m.content, timestamp=m.timestamp,
                is_anchor=(i == idx),
            )
            out.append(mm)
        return out, before_count, after_count

    @staticmethod
    def _make_snippet(content: str, needle: str, radius: int = 60) -> str:
        low = content.lower()
        pos = low.find(needle.lower()) if needle else -1
        if pos < 0:
            return content[: radius * 2].strip()
        start = max(0, pos - radius)
        end = min(len(content), pos + len(needle) + radius)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(content) else ""
        match = content[pos : pos + len(needle)]
        return f"{prefix}{content[start:pos]}[{match}]{content[pos + len(needle):end]}{suffix}".strip()

    def _search_candidates(self, terms: list[str], roles: set, limit: int) -> List[dict]:
        from services.owner_context import current_owner_id, current_tenant_id

        role_params = [{"name": f"@r{i}", "value": r} for i, r in enumerate(roles)]
        role_in = ", ".join(p["name"] for p in role_params)

        def fetch(joiner: str, full_text: bool) -> list[dict]:
            predicates, words = [], []
            params = [*role_params, {"name": "@owner", "value": current_owner_id()},
                      {"name": "@tenant", "value": current_tenant_id()}]
            for index, term in enumerate(terms):
                key = f"@term{index}"
                if " " in term:
                    term = r"(?:^|[\W_])" + term.replace(" ", r"[\W_]+") + r"(?:$|[\W_])"
                    predicates.append(f"RegexMatch(c.content, {key}, 'i')")
                elif full_text:
                    predicates.append(f"FullTextContains(c.content, {key})")
                    words.append(key)
                else:
                    predicates.append(f"CONTAINS(c.content, {key}, true)")
                params.append({"name": key, "value": term})
            order = (f"RANK FullTextScore(c.content, {', '.join(words)})" if words
                     else "c.docType, c.timestamp DESC")
            return list(self._container.query_items(
                query=(f"SELECT TOP {max(50, int(limit) * 5)} c.session_id, c.seq, c.timestamp, c.content "
                       "FROM c WHERE c.docType = 'message' AND c.ownerId = @owner "
                       f"AND c.tenantId = @tenant AND c.role IN ({role_in}) "
                       f"AND ({joiner.join(predicates)}) ORDER BY {order}"),
                parameters=params, enable_cross_partition_query=True,
            ))

        return search_candidates(terms, fetch)

    # ---- Discovery shape ----

    def search(
        self,
        query: str,
        limit: int = 3,
        role_filter: Optional[Iterable[str]] = None,
    ) -> List[SearchHit]:
        if _is_disabled() or not query.strip():
            return []
        roles = set(role_filter) if role_filter else {"user", "assistant"}
        terms = search_terms(query)
        if not terms:
            return []
        window = _default_window()

        # Candidate match: native BM25 full-text ranking when available, with a
        # graceful fallback to substring + recency (see _search_candidates).
        hits = self._search_candidates(terms, roles, limit)

        out: List[SearchHit] = []
        seen: set = set()
        for hit in hits:
            sid = hit["session_id"]
            if sid in seen:
                continue
            seen.add(sid)
            if len(out) >= limit:
                break
            mid = int(hit["seq"])
            meta = self._owned_meta(sid)
            if meta is None:
                continue
            messages = self._session_messages(sid)
            anchor = next((m for m in messages if m.id == mid), None)
            if anchor is None:
                continue
            needle = next((term for term in terms if term in anchor.content.lower()), "")
            snippet = self._make_snippet(anchor.content, needle)
            window_msgs, before, after = self._window(messages, mid, window)
            start = self._bookend(messages, "start", 3, roles)
            end = self._bookend(messages, "end", 3, roles)
            out.append(
                SearchHit(
                    session_id=sid,
                    title=(meta or {}).get("title"),
                    when=hit.get("timestamp", ""),
                    snippet=snippet,
                    bookend_start=start,
                    messages=window_msgs,
                    bookend_end=end,
                    tool_steps=self._tool_steps(sid, start + window_msgs + end),
                    match_message_id=mid,
                    messages_before=before,
                    messages_after=after,
                )
            )
        return out

    # ---- Scroll shape ----

    def scroll(
        self,
        session_id: str,
        around_message_id: int,
        window: Optional[int] = None,
    ) -> Dict[str, object]:
        if _is_disabled() or not session_id:
            return empty_window(session_id)
        w = self._clamp_window(window)
        try:
            messages = self._session_messages(session_id)
            msgs, before, after = self._window(messages, int(around_message_id), w)
            return {
                "session_id": session_id,
                "tool_steps": self._tool_steps(session_id, msgs),
                "messages": [m.to_dict() for m in msgs],
                "messages_before": before,
                "messages_after": after,
                "anchor_id": around_message_id,
            }
        except Exception as exc:
            logger.warning("cosmos session.scroll failed: %s", exc)
            return empty_window(session_id)

    # ---- Browse shape ----

    def browse(self, limit: int = 10) -> List[Dict[str, object]]:
        if _is_disabled() or limit <= 0:
            return []
        try:
            return self._browse(limit)
        except Exception as exc:
            logger.warning("cosmos session.browse failed: %s", exc)
            return []

    def _browse(self, limit: int) -> List[Dict[str, object]]:
        from services.owner_context import current_owner_id, current_tenant_id
        out: List[Dict[str, object]] = []
        metas = self._container.query_items(
            query=(
                "SELECT c.session_id, c.started_at, c.title, c.message_count, "
                "c.last_seq, c.last_preview FROM c "
                "WHERE c.docType = 'session' AND c.ownerId = @owner AND c.tenantId = @tenant "
                "AND (NOT IS_DEFINED(c.message_count) OR IS_NULL(c.message_count) "
                "OR c.message_count != 0) "
                "ORDER BY c.docType, c.started_at DESC"
            ),
            parameters=[
                {"name": "@owner", "value": current_owner_id()},
                {"name": "@tenant", "value": current_tenant_id()},
            ],
            enable_cross_partition_query=True,
            max_item_count=min(limit, 100),
        )
        for meta in metas:
            if meta.get("message_count") == 0:
                continue
            sid = meta["session_id"]
            if self._owned_meta(sid) is None:
                continue
            if meta.get("message_count") is not None and meta.get("last_seq") is not None:
                preview = meta.get("last_preview") or ""
                message_count = meta["message_count"]
            else:
                messages = self._session_messages(sid)
                if not messages:
                    continue
                preview = messages[-1].content or ""
                message_count = len(messages)
            out.append(
                {
                    "session_id": sid,
                    "started_at": meta.get("started_at"),
                    "last_active": _iso_to_epoch(meta.get("started_at")),
                    "source": "session_store",
                    "title": meta.get("title"),
                    "preview": preview[:200],
                    "message_count": message_count,
                }
            )
            if len(out) >= limit:
                break
        return out

    # ---- Helpers ----

    @staticmethod
    def _clamp_window(w: Optional[int]) -> int:
        if w is None:
            w = _default_window()
        return max(1, min(int(w), _max_window()))


__all__ = ["CosmosSessionRecorder"]
