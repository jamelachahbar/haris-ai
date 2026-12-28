"""
Unit tests for the swappable session store (chat history) backend selection.

No Azure / azure-cosmos required. Verifies:
  1. The factory selects SQLite by default.
  2. ``SESSION_STORE_BACKEND=cosmos`` (or shared ``MEMORY_BACKEND=cosmos``)
     without COSMOS_ENDPOINT falls back to SQLite gracefully (no crash).
  3. The ``SessionRecorder`` alias points at the SQLite implementation.
  4. The SQLite recorder still records + searches after the refactor.
"""

import copy
import importlib
import re
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import cast

import pytest


def _reload(monkeypatch, tmp_path):
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    import services.session_store as ss
    importlib.reload(ss)
    return ss


def test_step_arguments_are_sanitized_before_truncation():
    from services.tool_steps import safe_arguments

    args = {"region": "eastus", "nested": [{"api-key": "CANARY", "refreshToken": "CANARY"}],
            "body": '{"secret":"CANARY", "scope":"shared"}',
            "example": 'header: {"password": "CANARY"}',
            "uri": "https://alice:CANARY@host/?sig=CANARY",
            "other": "https%3A%2F%2Fhost%2F%3Fcode%3DCANARY",
            "options": [{"name": "Authorization", "value": "CANARY"}],
            "note": "Bearer CANARY", "query": "AccountKey=CANARY;", "echo": "also CANARY",
            "description": "x " * 1000}
    text = safe_arguments(args)
    assert "CANARY" not in text and "eastus" in text and "shared" in text
    assert len(text) == 1000


@pytest.mark.parametrize("text", [
    "passphrase=CANARY", "where pass-phrase == 'CANARY'", "private_key: CANARY",
    "private key CANARY", "access tokens: CANARY", "accessToken=CANARY",
    "pass%255Fphrase%253DCANARY", "private+key%3DCANARY",
    r'prefix {\"passphrase\":\"CANARY\"}', r'pass\u0070hrase\u003dCANARY',
    "%7B%22privateKey%22%3A%22CANARY%22%7D", "https%3A%2F%2Fhost%3Fsig%3DCANARY",
])
def test_step_arguments_hide_inline_credentials_and_keys(text):
    from services.tool_steps import safe_arguments

    for args in ({"query": text}, {text: "value"}):
        assert "CANARY" not in safe_arguments(args)


@pytest.mark.parametrize("args", [
    {"query": "passphrase=CANARY"}, {"pass%255Fphrase": "CANARY"},
    {"filter": "private-key: CANARY"}, {"query": "access tokens=CANARY"},
    {"body": r'prefix {\"passphrase\":\"CANARY\"}'},
    {"uri": "https://host.test/?passphrase=CANARY"},
])
def test_step_arguments_redact_repeated_values(args):
    from services.tool_steps import safe_arguments

    assert "CANARY" not in safe_arguments({**args, "extra": "echo CANARY", "CANARY": 1})
    assert "Resources | take 5" in safe_arguments({"query": "Resources | take 5"})


def test_factory_defaults_to_sqlite(tmp_path, monkeypatch):
    ss = _reload(monkeypatch, tmp_path)
    monkeypatch.delenv("SESSION_STORE_BACKEND", raising=False)
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    rec = ss.get_session_recorder()
    assert isinstance(rec, ss.SqliteSessionRecorder)


def test_alias_is_sqlite(tmp_path, monkeypatch):
    ss = _reload(monkeypatch, tmp_path)
    assert ss.SessionRecorder is ss.SqliteSessionRecorder


def test_cosmos_without_config_falls_back_to_sqlite(tmp_path, monkeypatch):
    ss = _reload(monkeypatch, tmp_path)
    monkeypatch.setenv("SESSION_STORE_BACKEND", "cosmos")
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    rec = ss.get_session_recorder()
    assert isinstance(rec, ss.SqliteSessionRecorder)


def test_shared_memory_backend_flag_also_selects_cosmos(tmp_path, monkeypatch):
    ss = _reload(monkeypatch, tmp_path)
    monkeypatch.delenv("SESSION_STORE_BACKEND", raising=False)
    monkeypatch.setenv("MEMORY_BACKEND", "cosmos")
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    rec = ss.get_session_recorder()
    assert isinstance(rec, ss.SqliteSessionRecorder)


def test_sqlite_record_and_search_after_refactor(tmp_path, monkeypatch):
    ss = _reload(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    sid = "sess-abc"
    rec.add_message(sid, "user", "How much did we spend on Azure storage in May?")
    rec.add_message(sid, "assistant", "Your storage cost in May was 1,234 EUR.")
    rec.set_title(sid, "May storage costs")

    hits = rec.search("storage", limit=3)
    assert len(hits) >= 1
    assert hits[0].session_id == sid

    browsed = rec.browse(limit=5)
    assert any(s["session_id"] == sid for s in browsed)


def test_sqlite_session_owner_binding_survives_restart_and_denies_legacy(tmp_path, monkeypatch):
    ss = _reload(monkeypatch, tmp_path)
    rec = ss.SqliteSessionRecorder(tmp_path / "sessions.sqlite")
    rec.claim_owner("session", "alice", "tenant")
    rec.add_message("session", "user", "private digest")
    reopened = ss.SqliteSessionRecorder(tmp_path / "sessions.sqlite")
    reopened.claim_owner("session", "alice", "tenant")
    for owner, tenant in [("bob", "tenant"), ("alice", "other")]:
        with pytest.raises(PermissionError):
            reopened.claim_owner("session", owner, tenant)
    with reopened._connect() as conn:
        conn.execute("INSERT INTO sessions_log VALUES ('legacy', '2026-10-06', NULL)")
    with pytest.raises(PermissionError):
        reopened.claim_owner("legacy", "alice", "tenant")


def test_cosmos_session_binding_conflict_and_storage_fail_closed():
    from services.session_store_cosmos import CosmosSessionRecorder

    class Missing(Exception):
        status_code = 404

    class Conflict(Exception):
        status_code = 409

    class Container:
        meta = None
        conflict = False

        def read_item(self, **kwargs):
            assert kwargs["partition_key"] == "session"
            if self.meta is None:
                raise Missing()
            return self.meta

        def create_item(self, body):
            self.meta = body
            if self.conflict:
                self.meta = dict(body, ownerId="bob")
                raise Conflict()

    rec = object.__new__(CosmosSessionRecorder)
    rec._container = Container()
    rec.claim_owner("session", "alice", "tenant")
    rec.claim_owner("session", "alice", "tenant")
    with pytest.raises(PermissionError):
        rec.claim_owner("session", "bob", "tenant")
    rec._container.meta = {"ownerId": None, "tenantId": "tenant"}
    with pytest.raises(PermissionError):
        rec.claim_owner("session", "alice", "tenant")
    rec._container = Container()
    rec._container.conflict = True
    with pytest.raises(PermissionError):
        rec.claim_owner("session", "alice", "tenant")
    rec._container.read_item = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("offline"))
    with pytest.raises(RuntimeError):
        rec.claim_owner("session", "alice", "tenant")


class _CosmosError(Exception):
    def __init__(self, status_code, error_index=None):
        self.status_code = status_code
        self.error_index = error_index


class _ConcurrentSessionContainer:
    full_text = True

    def __init__(self, writers=0):
        self.items = {}
        self.lock = threading.Lock()
        self.query_barrier = (
            threading.Barrier(writers, action=lambda: setattr(self, "query_barrier", None))
            if writers else None
        )
        self.query_error: Exception | None = None
        self.batch_error: Exception | None = None
        self.after_commit_error = False
        self.batch_calls = 0
        self.conflicts = 0
        self.version = 0

    def _store(self, body):
        self.version += 1
        doc = copy.deepcopy(body)
        doc["_etag"] = str(self.version)
        self.items[(doc["session_id"], doc["id"])] = doc

    def read_item(self, item, partition_key):
        with self.lock:
            doc = self.items.get((partition_key, item))
            if doc is None:
                raise _CosmosError(404)
            return copy.deepcopy(doc)

    def create_item(self, body):
        with self.lock:
            key = (body["session_id"], body["id"])
            if key in self.items:
                raise _CosmosError(409)
            self._store(body)

    def patch_item(self, item, partition_key, patch_operations, etag, match_condition):
        assert match_condition.name == "IfNotModified"
        with self.lock:
            doc = copy.deepcopy(self.items[(partition_key, item)])
            if doc["_etag"] != etag:
                raise _CosmosError(412)
            assert patch_operations[0]["op"] == "set"
            field = "reply_seq" if doc["docType"] == "tool_step" else "title"
            assert patch_operations[0]["path"] == f"/{field}"
            doc[field] = patch_operations[0]["value"]
            self._store(doc)

    def query_items(self, query, parameters, **kwargs) -> Iterable:
        if self.query_error:
            raise self.query_error
        params = {param["name"]: param["value"] for param in parameters}
        with self.lock:
            docs = [copy.deepcopy(doc) for doc in self.items.values()]
            query_barrier = self.query_barrier
        if "MAX(c.seq)" in query:
            seqs = [doc["seq"] for doc in docs if doc["docType"] == "message"
                    and doc["session_id"] == kwargs["partition_key"]]
            if query_barrier:
                query_barrier.wait(timeout=10)
            return [max(seqs) if seqs else None]
        docs = [doc for doc in docs if doc.get("ownerId") == params["@owner"]
                and doc.get("tenantId") == params["@tenant"]]
        if "@kind" in params:
            assert "c.ownerId = @owner" in query and "c.tenantId = @tenant" in query
            docs = [doc for doc in docs if doc["session_id"] == kwargs["partition_key"]
                    and doc["docType"] == params["@kind"]]
            if "c.role IN" in query:
                docs = [doc for doc in docs if doc.get("role") in ("user", "assistant")]
            if "STARTSWITH(c.reply_id, 'reply:')" in query:
                docs = [doc for doc in docs if "reply_id" not in doc or doc["reply_id"].startswith("reply:")]
            for role in ("user", "assistant"):
                if f"c.role = '{role}'" in query:
                    docs = [doc for doc in docs if doc.get("role") == role]
            if "COUNT(1)" in query:
                return [sum(doc["seq"] <= params["@upper"] for doc in docs)]
            if "IS_NUMBER(c.reply_seq)" in query:
                docs = [doc for doc in docs if type(doc.get("reply_seq")) is int]
            if "NOT IS_DEFINED(c.review_managed)" in query:
                docs = [doc for doc in docs if "review_managed" not in doc]
            if "NOT IS_DEFINED(c.completion)" in query:
                docs = [doc for doc in docs if "completion" not in doc]
            if "@completed" in params:
                docs = [doc for doc in docs if doc.get("completion", 0) > params["@completed"]]
            if "@legacy" in params:
                docs = [doc for doc in docs if "seq" not in doc and doc["id"] > params["@legacy"]]
            if "@after" in params:
                docs = [doc for doc in docs if (doc.get("seq") or 0) > params["@after"]]
            if "@ids" in params:
                docs = [doc for doc in docs if doc["seq"] in params["@ids"]]
            if "@reply" in params:
                docs = [doc for doc in docs if doc["reply_seq"] == params["@reply"]]
            if "@before" in params:
                assert "ORDER BY c.reply_seq DESC" in query
                docs = [doc for doc in docs if type(doc.get("reply_seq")) is int
                        and doc["reply_seq"] < params["@before"] and doc["tool_name"] == "load_skill"
                        and doc["success"]]
                return sorted(docs, key=lambda doc: doc["reply_seq"], reverse=True)[:int(query.split()[2])]
            if "c.tool_name = 'load_skill'" in query:
                docs = [doc for doc in docs if doc["tool_name"] == "load_skill" and doc["success"]]
            if "c.review_pending = true" in query:
                docs = [doc for doc in docs if doc.get("review_pending")]
            key = "id" if "ORDER BY c.id" in query else "seq"
            if "ORDER BY c.completion" in query:
                key = "completion"
            docs.sort(key=lambda doc: doc[key])
            if "@ordinal" in params:
                docs = [doc for doc in docs if doc.get("assistant_index") == params["@ordinal"]]
            return docs[:int(query.split()[2])]
        if "c.docType = 'message'" in query and "c.role IN" in query:
            assert kwargs["enable_cross_partition_query"] and "c.ownerId = @owner" in query
            assert "c.tenantId = @tenant" in query and "ORDER BY" in query
            if "FullTextContains(" in query and not self.full_text:
                raise RuntimeError("Full text unavailable")
            roles = {value for name, value in params.items() if name.startswith("@r")}
            clauses = re.findall(r"(FullTextContains|CONTAINS|RegexMatch)\(c.content, (@term\d+)", query)
            assert clauses and len(clauses) == sum(key.startswith("@term") for key in params)
            combine = any if " OR " in query else all

            def matches(text):
                def evaluate(function, term):
                    if function == "RegexMatch":
                        return re.search(term, text, re.I) is not None
                    if function == "CONTAINS":
                        return term in text.lower()
                    return term in re.findall(r"[^\W_]+", text.lower())

                return combine(evaluate(function, params[key]) for function, key in clauses)

            hits = [doc for doc in docs if doc["docType"] == "message" and doc["role"] in roles
                    and matches(doc["content"])]
            return sorted(hits, key=lambda doc: doc["timestamp"], reverse=True)[:int(query.split()[2])]
        if "c.docType = 'tool_step'" in query:
            assert "ARRAY_CONTAINS(@ids, c.user_seq)" in query and "c.reply_seq" in query
            steps = [doc for doc in docs if doc["docType"] == "tool_step"
                     and doc["session_id"] == kwargs["partition_key"]
                     and (doc["user_seq"] in params["@ids"] or doc["reply_seq"] in params["@ids"])]
            return sorted(steps, key=lambda doc: doc["timestamp"], reverse=True)[:int(query.split()[2])]
        if "c.docType = 'session'" in query:
            assert "NOT IS_DEFINED(c.message_count)" in query
            assert "IS_NULL(c.message_count)" in query
            assert "c.message_count != 0" in query
            sessions = [doc for doc in docs if doc["docType"] == "session"
                and doc.get("message_count") != 0]
            return sorted(sessions, key=lambda doc: doc.get("started_at", ""),
                reverse=True)
        return sorted((doc for doc in docs if doc["docType"] == "message"
                       and doc["session_id"] == kwargs["partition_key"]),
                      key=lambda doc: doc["seq"])

    def execute_item_batch(self, batch_operations, partition_key, retry_write):
        assert retry_write == 0
        first = batch_operations[0]
        if first[0] != "create" or first[1][0]["docType"] != "message":
            assert batch_operations[-1][0] == "replace"
            assert batch_operations[-1][1][1]["docType"] == "session"
            with self.lock:
                self.batch_calls += 1
                if self.batch_error:
                    raise self.batch_error
                for index, operation in enumerate(batch_operations):
                    kind, values = operation[:2]
                    body = values[-1]
                    assert body["session_id"] == partition_key
                    current = self.items.get((partition_key, body["id"]))
                    if kind == "replace" and current["_etag"] != operation[2]["if_match_etag"]:
                        self.conflicts += 1
                        raise _CosmosError(412, index)
                    if kind == "create" and current:
                        raise _CosmosError(409, index)
                    assert kind in ("create", "replace", "upsert")
                for operation in batch_operations:
                    self._store(operation[1][-1])
            return
        create, *extra, replace = batch_operations
        assert create[0] == "create" and replace[0] == "replace"
        message = create[1][0]
        meta_id, meta = replace[1]
        assert message["session_id"] == partition_key == meta["session_id"]
        with self.lock:
            self.batch_calls += 1
            if self.batch_error:
                raise self.batch_error
            if (partition_key, message["id"]) in self.items:
                self.conflicts += 1
                raise _CosmosError(409, 0)
            for index, operation in enumerate(extra, start=1):
                assert operation[0] == "create"
                if (partition_key, operation[1][0]["id"]) in self.items:
                    self.conflicts += 1
                    raise _CosmosError(409, index)
            current = self.items[(partition_key, meta_id)]
            if current["_etag"] != replace[2]["if_match_etag"]:
                self.conflicts += 1
                raise _CosmosError(412, len(batch_operations) - 1)
            self._store(message)
            for operation in extra:
                self._store(operation[1][0])
            self._store(meta)
            if self.after_commit_error:
                raise TimeoutError("response lost")


def _cosmos_recorder(container):
    from services.session_store_cosmos import CosmosSessionRecorder

    recorder = object.__new__(CosmosSessionRecorder)
    recorder._container = container
    return recorder


@pytest.fixture(params=["sqlite", "cosmos"])
def step_store(request, tmp_path, monkeypatch):
    from services.owner_context import owner_context
    from services.session_store import SqliteSessionRecorder

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    monkeypatch.setenv("SKILL_EVAL_DB", str(tmp_path / "history.sqlite"))
    with owner_context("alice", "tenant"):
        yield (SqliteSessionRecorder() if request.param == "sqlite"
               else _cosmos_recorder(_ConcurrentSessionContainer()))


def _complete_review(recorder, lease):
    token = recorder.renew_review("chat", lease.token)
    assert token and recorder.finish_review("chat", token, success=True)


def test_review_no_tool_callback_retry_and_late_steps(step_store, monkeypatch):
    from services import session_store, tool_steps
    from services.owner_context import owner_context

    queued, observed = [], []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    turn = tool_steps.ToolTurn("chat")
    for index in range(10):
        assert step_store.acquire_review("chat") is None
        turn.user_seq = step_store.add_message("chat", "user", f"question {index}")
        turn.reply_seq = step_store.add_message("chat", "assistant", f"answer {index}")
    def observe():
        assert tool_steps.current_turn.get() is None
        observed.append(step_store.acquire_review("chat"))

    turn.flush(True, after_stored=observe)
    with owner_context("other", "tenant"):
        ambient = tool_steps.current_turn.set(tool_steps.ToolTurn("unrelated"))
        try:
            queued.pop()()
        finally:
            tool_steps.current_turn.reset(ambient)
    lease, = observed
    assert len(lease.messages) == 20 and not lease.steps
    assert step_store.finish_review("chat", lease.token, success=False)
    retry = step_store.acquire_review("chat")
    assert retry.messages == lease.messages and retry.token != lease.token
    for index in range(10):
        assert step_store.record_tool_step("chat", tool_steps.ToolStep(
            str(index), turn.user_seq, index, "cost", {}, True, reply_seq=turn.reply_seq,
        ))
    assert step_store.acquire_review("chat") is None
    _complete_review(step_store, retry)
    late = step_store.acquire_review("chat")
    assert len(late.steps) == 10
    assert [row["id"] for row in late.messages] == [turn.user_seq, turn.reply_seq]
    _complete_review(step_store, late)
    assert step_store.acquire_review("chat") is None


def _review_replica(recorder):
    if hasattr(recorder, "_container"):
        return _cosmos_recorder(recorder._container)
    return type(recorder)(recorder.db_path)


def test_review_contending_replicas_fencing_and_scope(step_store, monkeypatch):
    from services import session_review
    from services.owner_context import owner_context

    now = 1000
    monkeypatch.setattr(session_review, "time", lambda: now)
    for index in range(10):
        step_store.add_message("chat", "user", f"prompt {index}")
    step_store.add_message("chat", "assistant", "ready")
    replicas = [_review_replica(step_store) for _ in range(4)]
    barrier = threading.Barrier(len(replicas))

    def compete(recorder):
        with owner_context("alice", "tenant"):
            barrier.wait(timeout=10)
            return recorder.acquire_review("chat", lease_seconds=5)

    with ThreadPoolExecutor(max_workers=len(replicas)) as pool:
        winner, = [lease for lease in pool.map(compete, replicas) if lease]
    for owner, tenant in (("bob", "tenant"), ("alice", "foreign"), ("", "")):
        with owner_context(owner, tenant):
            assert step_store.get_reply_skills("chat", 0) is None
            assert step_store.acquire_review("chat") is None
            assert step_store.renew_review("chat", winner.token) is None
            assert not step_store.finish_review("chat", winner.token, success=True)
    now += 5
    assert step_store.renew_review("chat", winner.token) is None
    assert not step_store.finish_review("chat", winner.token, success=True)
    retry = replicas[0].acquire_review("chat", lease_seconds=3)
    assert retry.messages == winner.messages
    assert not step_store.finish_review("chat", winner.token, success=False)
    assert not step_store.finish_review("chat", retry.token, success=True)
    now += 2
    renewed = replicas[1].renew_review("chat", retry.token, lease_seconds=5)
    assert renewed and renewed != retry.token
    assert not step_store.finish_review("chat", retry.token, success=True)
    now += 2
    assert replicas[2].acquire_review("chat") is None
    assert step_store.finish_review("chat", renewed, success=True)
    assert not step_store.finish_review("chat", renewed, success=True)
    assert replicas[3].acquire_review("chat") is None


def test_feedback_rejects_missing_assistant_before_writing(step_store):
    step_store.add_message("chat", "user", "question")
    with pytest.raises(ValueError):
        step_store.record_feedback("chat", "client", 0, "down")
    assert step_store.acquire_review("chat") is None


def test_feedback_requires_matching_confirmed_reply_in_same_session(step_store, monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from fastapi import HTTPException

    from api import session_routes

    schedule = Mock()
    monkeypatch.setattr(session_routes, "get_session_recorder", lambda: step_store)
    monkeypatch.setattr(session_routes.review_worker, "schedule_review", schedule)
    for session in ("chat", "other"):
        user = step_store.add_message(session, "user", "question")
        interim = step_store.add_message(session, "assistant", "checking", segment_id="pause")
        final = step_store.add_message(session, "assistant", "answer", segment_id=session)
        assert not step_store.confirm_reply(session, interim, session)
        assert step_store.confirm_reply(session, final, session)
        assert step_store.get_reply_skills(session, 0) is None
        with pytest.raises(ValueError):
            step_store.record_feedback(session, "client", 0, "down")

    def submit(message_id, seq, index=None):
        body = session_routes.MessageFeedbackRequest(message_id=message_id, reply_seq=seq,
            message_index=index, rating="down", category="incorrect")
        return asyncio.run(session_routes.submit_message_feedback("other", body))

    for message_id, seq, index in (("reply:chat", final, None), ("client", final, 1),
                                   ("reply:other", final, 0), ("reply:other", user, None),
                                   ("reply:other", interim, None), ("reply:other", final + 1, None)):
        with pytest.raises(HTTPException) as error:
            submit(message_id, seq, index)
        assert error.value.status_code == 400
    schedule.assert_not_called()
    assert submit("reply:other", final)["status"] == "recorded"
    schedule.assert_called_once_with("other", message_index=1)
    assert step_store.get_reply_skills("other", 1).rating == "down"
    assert step_store.get_reply_skills("chat", 1).rating is None
    assert step_store.record_feedback("other", "legacy", 1, "up") == 1
    assert step_store.get_reply_skills("other", 1).rating == "up"


def test_review_feedback_races_flush_and_uses_exact_ordinal(step_store, monkeypatch):
    from services import session_store, tool_steps

    queued, leases = [], []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    turn = tool_steps.ToolTurn("chat")
    turn.user_seq = step_store.add_message("chat", "user", "password=CANARY")
    step_store.add_message("chat", "tool", "RAW RESULT")
    first = step_store.add_message("chat", "assistant", "pause")
    step_store.add_message("other", "assistant", "unrelated")
    turn.reply_seq = step_store.add_message("chat", "assistant", "complete")
    assert step_store.record_tool_step("chat", tool_steps.ToolStep(
        "failed", turn.user_seq, 1, "load_skill", {"name": "failed"}, False, reply_seq=first,
    ))
    step_store.record_feedback("chat", str(turn.reply_seq), 0, "down")
    assert step_store.get_reply_skills("chat", 0).skill_names == ()
    assert step_store.get_reply_skills("chat", 2) is None
    assert step_store.get_reply_skills("chat", -1) is None
    for position, name in enumerate(("cost", "budget", "cost"), 2):
        arg = "name" if position == 3 else "skill_name"
        turn.steps.append(tool_steps.ToolStep(str(position), 0, position, "load_skill",
                                              {arg: name, "token": "CANARY"}, True))
    turn.flush(True, after_stored=lambda: leases.append(step_store.acquire_review("chat")))
    step_store.record_feedback("chat", str(first), 1, "down", reason="CANARY")
    assert step_store.get_reply_skills("chat", 1).skill_names == ()
    assert step_store.acquire_review("chat") is None
    queued.pop()()
    lease, = leases
    assert lease.feedback_reply_seq == turn.reply_seq
    assert "CANARY" not in str(lease) and "RAW RESULT" not in str(lease)
    lookup = _review_replica(step_store).get_reply_skills("chat", 1)
    assert lookup.reply_seq == turn.reply_seq and lookup.rating == "down"
    assert lookup.skill_names == ("budget", "cost")
    step_store.record_feedback("chat", "changed-id", 1, "down")
    assert step_store.finish_review("chat", lease.token, success=False)
    retry = step_store.acquire_review("chat")
    step_store.record_feedback("chat", "another-id", 1, "up")
    assert step_store.renew_review("chat", retry.token) is None
    assert not step_store.finish_review("chat", retry.token, success=True)
    assert step_store.acquire_review("chat") is None
    step_store.record_feedback("chat", "changed-id", 1, "down")
    lease = step_store.acquire_review("chat")
    _complete_review(step_store, lease)
    for rating in ("down", "up", "down"):
        step_store.record_feedback("chat", "changed-id", 1, rating)
        assert step_store.acquire_review("chat") is None


def test_review_queue_old_reply_relink_and_no_search_cap(step_store):
    from services.tool_steps import ToolStep

    user = step_store.add_message("chat", "user", "budget history")
    replies = [step_store.add_message("chat", "assistant", f"reply {index}") for index in range(3)]
    for index, reply in enumerate(replies):
        load = ToolStep(f"load-{index}", user, index, "load_skill", {"name": f"skill-{index}"}, True)
        assert step_store.record_tool_step("chat", load)
        assert step_store.get_reply_skills("chat", index).skill_names == ()
        load.reply_seq = reply
        assert step_store.record_tool_step("chat", load)
        assert not step_store.record_tool_step("chat", load)
    for index in range(24):
        if index < 7:
            assert step_store.acquire_review("chat") is None
        assert step_store.record_tool_step("chat", ToolStep(
            f"call-{index}", user, index + 3, "list", {}, True, reply_seq=replies[0],
        ))
    threshold = step_store.acquire_review("chat")
    assert len(threshold.steps) == 27 and not threshold.feedback_reply_seq
    for index in (2, 1, 0, 0):
        step_store.record_feedback("chat", "same-browser-id", index, "down")
    assert step_store.acquire_review("chat") is None
    _complete_review(step_store, threshold)
    replica = _review_replica(step_store)
    old = replica.acquire_review("chat")
    assert old.feedback_reply_seq == replies[0] and len(old.steps) == 25
    assert [row["id"] for row in old.messages] == [user, replies[0]]
    step_store.record_feedback("chat", "ignored", 1, "up")
    _complete_review(replica, old)
    last = step_store.acquire_review("chat")
    assert last.feedback_reply_seq == replies[2] and len(last.steps) == 1
    _complete_review(replica, last)
    assert step_store.acquire_review("chat") is None


def test_review_relinked_calls_survive_intervening_cursor(step_store):
    from services.tool_steps import ToolStep

    user = step_store.add_message("chat", "user", "Paused")
    paused = [ToolStep(f"paused-{index}", user, index, "list", {}, True) for index in range(10)]
    for step in paused:
        assert step_store.record_tool_step("chat", step)
    replica = _review_replica(step_store)
    assert replica.acquire_review("chat") is None
    other = step_store.add_message("chat", "user", "Other")
    reply = step_store.add_message("chat", "assistant", "Other answer")
    for index in range(10):
        assert step_store.record_tool_step("chat", ToolStep(
            f"other-{index}", other, index, "list", {}, True, reply_seq=reply,
        ))
    lease = replica.acquire_review("chat")
    assert {row["reply_seq"] for row in lease.steps} == {reply}
    _complete_review(replica, lease)
    final = step_store.add_message("chat", "assistant", "Final answer")
    for step in paused:
        step.reply_seq = final
        assert step_store.record_tool_step("chat", step)
    lease = replica.acquire_review("chat")
    assert [row["call_id"] for row in lease.steps] == [step.call_id for step in paused]
    _complete_review(replica, lease)
    assert step_store.acquire_review("chat") is None


def test_review_bounded_backlog_and_inflight_messages(step_store):
    from services.session_review import MESSAGE_LIMIT, STEP_BATCH
    from services.tool_steps import ToolStep

    user = step_store.add_message("chat", "user", "budget " * 800)
    reply = step_store.add_message("chat", "assistant", "done")
    for index in range(1, MESSAGE_LIMIT):
        assert step_store.add_message("chat", "user", f"question {index}")
    for index in range(STEP_BATCH + 1):
        assert step_store.record_tool_step("chat", ToolStep(
            str(index), user, index, "list", {}, True, reply_seq=reply,
        ))
    first = step_store.acquire_review("chat")
    assert len(first.steps) == STEP_BATCH and len(first.messages) == MESSAGE_LIMIT
    assert first.messages[0]["content"] == ("budget " * 800)[:4000]
    _complete_review(step_store, first)
    second = step_store.acquire_review("chat")
    assert [row["position"] for row in second.steps] == [STEP_BATCH]
    assert second.messages[-1]["content"] == f"question {MESSAGE_LIMIT - 1}"
    for index in range(9):
        step_store.add_message("chat", "user", f"next {index}")
    _complete_review(step_store, second)
    assert step_store.acquire_review("chat") is None
    step_store.add_message("chat", "user", "next 9")
    third = step_store.acquire_review("chat")
    assert not third.steps and len(third.messages) == 10


def test_review_legacy_cosmos_ordinal_and_unsequenced_calls():
    from services.owner_context import owner_context
    from services.tool_steps import ToolStep

    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    scope = {"session_id": "chat", "ownerId": "alice", "tenantId": "tenant"}
    container.create_item(dict(scope, id="chat::meta", docType="session", last_seq=601))
    for seq in range(1, 602):
        role = "assistant" if seq % 2 == 0 else "user"
        container.create_item(dict(scope, id=f"chat::{seq}", docType="message", seq=seq,
                                   role=role, content="old"))
    for index in range(10):
        step = ToolStep(str(index), 599, index, "load_skill", {"name": "budget"}, True, reply_seq=600)
        container.create_item(dict(scope, id=f"step::{index}", docType="tool_step", **step.fields()))
    with owner_context("alice", "tenant"):
        assert recorder.get_reply_skills("chat", 299).reply_seq == 600
        assert recorder.add_message("chat", "assistant", "new") == 602
        assert recorder.get_reply_skills("chat", 300).reply_seq == 602
        recorder.record_feedback("chat", "untrusted", 299, "down")
        lease = recorder.acquire_review("chat")
        assert lease.feedback_reply_seq == 600 and len(lease.steps) == 10
        _complete_review(recorder, lease)
        assert not recorder.acquire_review("chat").steps


def test_review_cosmos_commit_retries_with_fresh_history_version(monkeypatch):
    from services.owner_context import owner_context

    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    commit = container.execute_item_batch

    def race(**kwargs):
        monkeypatch.setattr(container, "execute_item_batch", commit)
        assert recorder.add_message("chat", "user", "concurrent") == 11
        meta = container.read_item("chat::meta", "chat")
        container._store(dict(meta, history_version=42))
        commit(**kwargs)

    with owner_context("alice", "tenant"):
        for index in range(10):
            recorder.add_message("chat", "user", str(index))
        lease = recorder.acquire_review("chat")
        token = recorder.renew_review("chat", lease.token)
        monkeypatch.setattr(container, "execute_item_batch", race)
        assert recorder.finish_review("chat", token, success=True)
    meta = container.read_item("chat::meta", "chat")
    assert container.conflicts == 1 and meta["history_version"] == 42
    assert meta["last_seq"] == meta["message_count"] == 11 and meta["review"]["message"] == 10


@pytest.mark.parametrize("fallback", [False, True])
def test_shared_history_search(step_store, fallback, caplog):
    from services.owner_context import owner_context

    rec = step_store
    rec.add_message("both", "user", "Check budget in West US")
    rec.add_message("one", "user", "Check budget in West Central US")
    rec.add_message("phrase", "assistant", "West US cost increased")
    with owner_context("bob", "tenant"):
        rec.add_message("foreign", "user", "West US budget")
    if fallback:
        if hasattr(rec, "_container"):
            rec._container.full_text = False
        else:
            with rec._connect() as conn:
                conn.execute("DROP TABLE messages_fts")
    assert [hit.session_id for hit in rec.search('budget* OR "West US"')] == ["both"]
    assert {hit.session_id for hit in rec.search('missing "West US"')} == {"both", "phrase"}
    assert [hit.session_id for hit in rec.search('"west us"', role_filter=["user"])] == ["both"]
    assert rec.search('"US west"') == [] and rec.search("AND OR NOT *") == []
    assert ("substring fallback" in caplog.text) is fallback


def test_reservation_review_recall_uses_only_returned_turns(step_store, monkeypatch):
    from services.owner_context import owner_context
    from services.tool_steps import ToolStep
    from user_functions import session_search_tool as tools

    rec = step_store
    monkeypatch.setattr(tools, "get_session_recorder", lambda: rec)
    search = getattr(tools.session_search, "fn", tools.session_search)
    scroll = getattr(tools.session_scroll, "fn", tools.session_scroll)
    user = rec.add_message("prior", "user", "Run our quarterly reservation review before renewal.")
    reply = rec.add_message("prior", "assistant", "Capacity was underused. Wait for the migration.")
    workflow = ["list_benefit_utilization", "list_reservation_transactions", "get_benefit_recommendations"]
    for index, name in enumerate(workflow, 1):
        rec.record_tool_step("prior", ToolStep(str(index), user, index, name, {"days": 30}, True,
                                               reply_seq=reply))
    for index in range(12):
        mid = rec.add_message("prior", "user", f"Separate budget check {index}")
        if index == 7:
            rec.record_tool_step("prior", ToolStep("later", mid, 1, "list_budgets", {}, True))
    question = "Turn last week's reservation review into a skill"
    hit = search(query=question)["hits"][0]
    assert hit["session_id"] == "prior"
    window = scroll(session_id=hit["session_id"], around_message_id=hit["match_message_id"])
    assert [step["tool_name"] for step in hit["tool_steps"]] == workflow
    assert window["tool_steps"] == hit["tool_steps"]
    assert all(step["success"] and "30" in step["arguments"] for step in window["tool_steps"])
    for owner, tenant in [("bob", "tenant"), ("alice", "other"), ("", "")]:
        with owner_context(owner, tenant):
            assert search(query=question)["hits"] == []
            assert scroll(session_id="prior", around_message_id=user)["tool_steps"] == []


def test_past_chat_top_three_recall(step_store):
    """Fixed synthetic history. The Cosmos fake uses recency, not a simulated BM25 score."""
    chats = {
        "renewals": ("Can we do a reservation review ahead of our SQL renewals?",
                     "I checked utilization, purchases and refunds. Defer renewal until the move."),
        "storage-location": ("Price the backups in West Europe.", "I used the regional LRS rate.",
                             "Correction: the backups run in North Europe, not West Europe.",
                             "The revised estimate uses North Europe."),
        "aks-allocation": ("Split the shared cluster bill equally for chargeback.", "Half each.",
                           "Actually allocate by namespace CPU hours, not evenly.",
                           "That gives Search 70 percent and Orders 30 percent."),
        "april": ("Our April Azure invoice is up despite flat compute. Can you investigate?",
                  "A one-time marketplace license renewal explains most of the increase."),
        "logs": ("Log Analytics ingestion doubled after we enabled debug tracing.",
                 "The app team can filter health probes at source and sample verbose traces."),
        "commitment": ("Compare a one-year savings plan with pay as you go for batch.",
                       "Break-even is 18 hours per day. Batch runs for twelve; stay on demand."),
        "disks": ("Find unattached managed disks left after the VM migration.",
                  "Three orphan disks have no writes for 90 days. Confirm ownership before deletion."),
        "dev-hours": ("Schedule sandbox VMs to power off before the weekend.",
                      "The team agreed on Fridays at 18:00 UTC and a Monday morning restart."),
        "campaign": ("Check the marketing subscription against its campaign allowance.",
                     "Marketing has used 92 percent of its budget with nine days left."),
        "chat-capacity": ("Compare provisioned throughput to token billing for the chat assistant.",
                          "Traffic is bursty; stick with standard deployments for now."),
        "tag-audit": ("List resources missing cost center tags in production.",
                      "Platform owns most exceptions. Send the remainder to the data team."),
        "reconcile": ("Reconcile amortized costs to the invoice for June.",
                      "The upfront reservation purchase is spread over twelve months in usage reports."),
        "spark": ("Why was Databricks so expensive on Tuesday?",
                  "A notebook retry loop kept two job clusters busy all night."),
        "currency": ("Send finance the weekly reports in USD.", "Using dollars.",
                     "I meant EUR for those reports. Keep the source currency in the appendix.",
                     "I will use euros in the summary."),
        "lifecycle": ("Move cold blobs from diagnostics into a cheaper tier.",
                      "Use cool storage at 30 days and archive after six months."),
        "iac": ("Run a preflight on the Terraform change for the search service.",
                "The estimate exceeds the monthly guardrail by 140 dollars due to extra replicas."),
        "unit-economics": ("Divide storefront spend by completed checkout count this quarter.",
                           "The cost per successful order fell from 14 cents to 11 cents."),
        "egress": ("Explain the new cross-region bandwidth line on our bill.",
                   "The replica in another geography receives a full refresh every night."),
        "notifications": ("Set up budget alerts for the mobile team at 75 and 90 percent.",
                          "Mobile engineering requested email only, no action group."),
        "recovery": ("Can we shorten vault retention on the staging databases?",
                     "Compliance accepted 14 daily restore snapshots plus a monthly copy."),
        "reserved-scope": ("Change the VM reservation to shared scope?",
                           "The platform team wants to keep it on the current subscription."),
        "azure-openai": ("Which model consumed the most tokens last week?",
                         "The summarizer generated most of the output tokens."),
        "storage-budget": ("Is the storage budget on track for June?",
                           "Forecast looks fine if the backup copies stay local."),
        "aks-scale": ("Right-size the staging cluster before Friday.",
                      "The minimum node count can drop to two after testing."),
        "tag-policy": ("What did we decide about enforcing owner tags?",
                       "Audit first. Wait for platform sign-off before switching to deny."),
        "invoice-tax": ("Why is tax not on the Azure cost report?",
                        "Use the final invoice for tax and credit adjustments."),
        "commitment-scope": ("Where is the existing savings plan applied?",
                             "It covers compute across the billing profile."),
        "alert-noise": ("What did we do about the duplicate alerts last month?",
                        "Remove the redundant action group from the monitoring rule."),
    }
    questions = [
        ("Turn last week's reservation review into a skill.", "renewals"),
        ("Which region did I correct for the backups?", "storage-location"),
        ("What was our final chargeback split for the shared cluster?", "aks-allocation"),
        ("Why did my Azure bill jump in April?", "april"),
        ("How was the app team going to bring Log Analytics ingestion down?", "logs"),
        ('Find the "savings plan" break-even discussion.', "commitment"),
        ("Which unused volumes could we get rid of?", "disks"),
        ("When should the sandbox shut down on Fridays?", "dev-hours"),
        ("How close were we to exhausting the marketing budget?", "campaign"),
        ("What did we choose instead of provisioned throughput for chat?", "chat-capacity"),
        ("Who needed to fix missing cost center tags?", "tag-audit"),
        ("How come the invoice didn't match amortized costs?", "reconcile"),
        ("Did we ever figure out the Databricks spike?", "spark"),
        ("What did I say about the currency on reports?", "currency"),
        ("When did we agree to archive cold blobs?", "lifecycle"),
        ("Was the preflight estimate over our limit for Terraform?", "iac"),
        ("How much did each checkout cost us?", "unit-economics"),
        ("What was behind the extra cross-region traffic charges?", "egress"),
        ("Which team wanted alerts before the monthly cap?", "notifications"),
        ("How long did we agree to keep old recovery points?", "recovery"),
    ]
    for day, (sid, messages) in enumerate(chats.items(), 1):
        for minute, message in enumerate(messages):
            role = "assistant" if minute % 2 else "user"
            timestamp = f"2026-11-{day:02d}T10:{minute:02d}:00+00:00"
            assert step_store.add_message(sid, role, message, timestamp) is not None
    misses = []
    for question, expected in questions:
        assert expected in chats
        top = [hit.session_id for hit in step_store.search(question, limit=3)]
        assert len(top) <= 3
        if expected not in top:
            misses.append((question, expected, top))
    score = len(questions) - len(misses)
    print(f"{type(step_store).__name__} recall@3: {score}/{len(questions)}; misses: {misses}")
    assert len(questions) == 20 and score >= 16, misses


def test_step_limit_is_per_hit_and_call_ids_are_session_scoped(step_store):
    from services.tool_steps import ToolStep

    for sid in ("first", "second"):
        mid = step_store.add_message(sid, "user", "inventory")
        for position in range(1, 23):
            step_store.record_tool_step(sid, ToolStep(
                f"call-{position}", mid, position, "inventory", {"page": position}, True,
                timestamp=f"2026-10-06T12:00:{position:02d}+00:00",
            ))
        assert len(step_store.scroll(sid, mid)["tool_steps"]) == 20
    hits = step_store.search("inventory")
    assert len(hits) == 2
    for hit in hits:
        assert [step["position"] for step in hit.tool_steps] == list(range(3, 23))


def test_pending_steps_merge_only_for_owned_returned_messages(step_store, monkeypatch):
    from services import session_store, tool_steps
    from services.owner_context import owner_context

    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    turn = tool_steps.ToolTurn("review")
    turn.user_seq = step_store.add_message("review", "user", "review inventory")
    turn.reply_seq = step_store.add_message("review", "assistant", "inventory done")
    for position in range(1, 21):
        step = tool_steps.ToolStep(str(position), turn.user_seq, position, "stored", {}, True,
                                   timestamp=f"2026-10-06T12:00:{position:02d}+00:00",
                                   reply_seq=turn.reply_seq)
        assert step_store.record_tool_step("review", step)
    turn.steps = [tool_steps.ToolStep(str(pos), 0, pos, "pending", {}, True,
                                     timestamp=f"2026-10-06T12:00:{pos:02d}+00:00")
                  for pos in (20, 21)]
    turn.flush(True)
    try:
        for index in range(12):
            last = step_store.add_message("review", "user", f"other {index}")
        other = step_store.add_message("another", "user", "inventory")
        assert not step_store.scroll("another", other)["tool_steps"]
        assert not step_store.scroll("review", last, 1)["tool_steps"]
        assert not step_store.scroll("review", 9999, 1)["tool_steps"]
        steps = step_store.scroll("review", turn.reply_seq + 1, 1)["tool_steps"]
        assert [step["position"] for step in steps] == list(range(2, 22))
        assert [step["tool_name"] for step in steps[-2:]] == ["stored", "pending"]
        assert step_store.search("review")[0].tool_steps == steps
        for identity in (("bob", "tenant"), ("alice", "other"), ("", "")):
            with owner_context(*identity):
                assert not step_store.scroll("review", turn.user_seq)["tool_steps"]
                assert not step_store.search("review")
    finally:
        queued[0]()
    assert turn not in tool_steps._pending
    assert step_store.scroll("review", turn.user_seq)["tool_steps"] == steps


@pytest.mark.parametrize("tenant", ["verified", None])
def test_after_stored_waits_for_all_segments_under_original_identity(step_store, monkeypatch, tenant):
    from services import owner_context as identity
    from services import session_store, tool_steps

    queued, observed = [], []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)

    def after_stored():
        rows = step_store.scroll("history", turn.user_seq)["tool_steps"]
        observed.append((identity.current_owner_id(), identity.current_identity_tenant_id(),
                         identity.current_auth_source(), [row["position"] for row in rows],
                         len(tool_steps._pending[turn])))

    with identity.owner_context("verified-user", tenant):
        identity.set_current_auth_source("entra" if tenant else None)
        turn = tool_steps.ToolTurn("history")
        turn.user_seq = step_store.add_message("history", "user", "question")
        for position in (1, 2):
            turn.reply_seq = step_store.add_message("history", "assistant", f"reply {position}")
            turn.steps.append(tool_steps.ToolStep(str(position), 0, position, "review", {}, True))
            turn.flush(True)
        turn.flush(True, after_stored=after_stored)
        assert not observed and len(queued) == 1
    with identity.owner_context("different", "ambient"):
        identity.set_current_auth_source("other")
        queued[0]()
        assert identity.current_auth_source() == "other"
        assert identity.current_identity_tenant_id() == "ambient"
    assert observed == [("verified-user", tenant, "entra" if tenant else None, [1, 2], 0)]
    assert turn not in tool_steps._pending


@pytest.mark.parametrize("failure", ["submit", "cancel", "write", "declined"])
def test_step_queue_failure_cleans_overlay_and_suppresses_callback(step_store, monkeypatch, failure, caplog):
    from concurrent.futures import Future

    from services import session_store, tool_steps

    def unavailable(*args):
        raise RuntimeError("STORAGE_CANARY")

    queued, callbacks = [], []
    future = Future()
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    submit = {"submit": unavailable, "cancel": lambda job: future}.get(failure, queued.append)
    monkeypatch.setattr(tool_steps._writers, "submit", submit)
    monkeypatch.setattr(step_store, "record_tool_step", unavailable if failure == "write" else lambda *_: False)
    turn = tool_steps.ToolTurn("failure")
    turn.user_seq = step_store.add_message("failure", "user", "question")
    turn.steps.append(tool_steps.ToolStep("one", 0, 1, "review", {}, True))
    turn.flush(True, after_stored=lambda: callbacks.append(True))
    if failure == "cancel":
        future.cancel()
    elif queued:
        assert step_store.scroll("failure", turn.user_seq)["tool_steps"]
        queued[0]()
    assert turn not in tool_steps._pending and not callbacks
    assert not step_store.scroll("failure", turn.user_seq)["tool_steps"]
    assert "STORAGE_CANARY" not in caplog.text


def test_later_recorder_failure_preserves_queued_segment(step_store, monkeypatch):
    from services import session_store, tool_steps

    def unavailable():
        raise RuntimeError("unavailable")

    queued, callbacks = [], []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    turn = tool_steps.ToolTurn("partial")
    turn.user_seq = step_store.add_message("partial", "user", "first")
    turn.reply_seq = step_store.add_message("partial", "assistant", "pause")
    turn.steps.append(tool_steps.ToolStep("first", 0, 1, "review", {}, True))
    turn.flush(True)
    monkeypatch.setattr(session_store, "get_session_recorder", unavailable)
    turn.steps.append(tool_steps.ToolStep("second", 0, 2, "review", {}, True))
    turn.flush(True, after_stored=lambda: callbacks.append(True))
    queued[0]()
    assert not callbacks and turn not in tool_steps._pending
    assert [row["call_id"] for row in step_store.search("first")[0].tool_steps] == ["first"]


def test_step_queue_is_bounded_while_writer_is_blocked(step_store, monkeypatch):
    from services import session_store, tool_steps

    release = threading.Event()
    record = step_store.record_tool_step

    def blocked(*args):
        return release.wait(timeout=10) and record(*args)

    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    monkeypatch.setattr(step_store, "record_tool_step", blocked)
    monkeypatch.setattr(tool_steps, "_MAX_PENDING_BATCHES", 1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(tool_steps, "_writers", executor)
        try:
            for sid in ("first", "overflow"):
                turn = tool_steps.ToolTurn(sid)
                turn.user_seq = step_store.add_message(sid, "user", "question")
                turn.steps.append(tool_steps.ToolStep(sid, 0, 1, "review", {}, True))
                turn.flush(True)
            hits = {hit.session_id: hit.tool_steps for hit in step_store.search("question")}
            assert [step["call_id"] for step in hits["first"]] == ["first"]
            assert not hits["overflow"]
        finally:
            release.set()
    assert step_store.scroll("first", 1)["tool_steps"] == hits["first"]


def test_step_scope_order_privacy_and_counts(step_store):
    from services.owner_context import owner_context
    from services.tool_steps import ToolStep

    rec = step_store
    user = rec.add_message("chat", "user", "reservation review")
    reply = rec.add_message("chat", "assistant", "done")
    for index, inserted in ((2, True), (1, True), (2, False)):
        step = ToolStep(f"call{index}", user, index, "review",
                        {"password": "CANARY", "days": 30}, index == 1, reply_seq=reply)
        assert rec.record_tool_step("chat", step) is inserted
    assert not rec.record_tool_step("chat", ToolStep("bad", reply, 3, "wrong", {}, True))
    for index in range(4):
        last = rec.add_message("chat", "user", f"follow up {index}")
    assert rec.browse()[0]["message_count"] == 6
    assert rec.scroll("chat", last, 1)["tool_steps"] == []
    window = rec.scroll("chat", reply + 1, 1)
    assert len(window["messages"]) == 3 and window["messages_before"] == 2
    steps = window["tool_steps"]
    assert [step["position"] for step in steps] == [1, 2]
    assert steps[0]["success"] is True and steps[1]["error"] == "tool_failed"
    rec.record_tool_step("chat", ToolStep("call1", last, 8, "other", {}, False))
    assert rec.scroll("chat", user)["tool_steps"] == steps
    for owner, tenant in [("bob", "tenant"), ("alice", "other"), ("", "")]:
        with owner_context(owner, tenant):
            assert rec.scroll("chat", user)["tool_steps"] == []
            rec.record_tool_step("chat", ToolStep("foreign", user, 3, "private", {}, True))
    assert rec.scroll("chat", user)["tool_steps"] == steps
    if hasattr(rec, "_container"):
        raw = [doc for doc in rec._container.items.values() if doc["docType"] == "tool_step"]
    else:
        with rec._connect() as conn:
            raw = conn.execute("SELECT * FROM tool_step").fetchall()
    assert len(raw) == 2 and "CANARY" not in str(raw)


def test_cosmos_keyed_write_recovers_after_committed_response_is_lost(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    container.after_commit_error = True
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", event_id="turn-1") == 1
        container.after_commit_error = False
        assert recorder.add_message("session", "user", "hello", event_id="turn-1") == 1
        assert [message["id"] for message in recorder.scroll("session", 1)["messages"]] == [1]
    assert container.read_item("session::meta", "session")["message_count"] == 1


def test_cosmos_concurrent_duplicate_keys_and_distinct_turns(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    count = 8
    container = _ConcurrentSessionContainer(writers=count)

    def write(_index):
        with owner_context("alice", "tenant"):
            return _cosmos_recorder(container).add_message("session", "user", "same", event_id="turn")

    with ThreadPoolExecutor(max_workers=count) as executor:
        assert list(executor.map(write, range(count))) == [1] * count
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "same", event_id="next-turn") == 2
        assert recorder.add_message("session", "user", "same") == 3
        assert recorder.add_message("session", "user", "same") == 4
        assert [message["id"] for message in recorder.scroll("session", 2)["messages"]] == [1, 2, 3, 4]
    assert container.read_item("session::meta", "session")["message_count"] == 4


def test_cosmos_event_key_conflicts_and_owner_isolation(monkeypatch):
    from services.owner_context import owner_context
    from services.session_store_cosmos import SessionEventConflict

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "original", event_id="turn") == 1
        with pytest.raises(SessionEventConflict):
            recorder.add_message("session", "user", "different", event_id="turn")
        with pytest.raises(SessionEventConflict):
            recorder.add_message("session", "assistant", "original", event_id="turn")
        with pytest.raises(SessionEventConflict):
            recorder.add_message("session", "user", "original", "2026-01-01", event_id="turn")
    with owner_context("bob", "tenant"):
        assert recorder.add_message("session", "user", "original", event_id="turn") is None
        assert recorder.add_message("bob-session", "user", "original", event_id="turn") == 1
    with owner_context("alice", "other"):
        assert recorder.add_message("session", "user", "original", event_id="turn") is None
    assert container.read_item("session::meta", "session")["message_count"] == 1


def test_cosmos_event_conflict_checks_content_before_truncation(monkeypatch):
    from services.owner_context import owner_context
    from services.session_store_cosmos import SessionEventConflict

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    monkeypatch.setenv("SESSION_STORE_MAX_CONTENT", "4")
    recorder = _cosmos_recorder(_ConcurrentSessionContainer())
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "same first", event_id="turn") == 1
        with pytest.raises(SessionEventConflict):
            recorder.add_message("session", "user", "same second", event_id="turn")


def test_cosmos_concurrent_same_key_different_payload_is_conflict(monkeypatch):
    from services.owner_context import owner_context
    from services.session_store_cosmos import SessionEventConflict

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer(writers=2)

    def write(content):
        with owner_context("alice", "tenant"):
            try:
                return _cosmos_recorder(container).add_message("session", "user", content, event_id="turn")
            except SessionEventConflict:
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, ["first", "second"]))
    assert results.count(1) == 1
    assert results.count("conflict") == 1
    assert container.read_item("session::meta", "session")["message_count"] == 1


@pytest.mark.parametrize("field", ["id", "docType", "ownerId", "tenantId", "session_id", "fingerprint"])
def test_cosmos_rejects_mismatched_event_marker(monkeypatch, field):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
        marker = next(doc for doc in container.items.values() if doc["docType"] == "message_event")
        marker[field] = "different"
        assert recorder.add_message("session", "user", "hello", event_id="turn") is None
    assert container.batch_calls == 1


@pytest.mark.parametrize("seq", [True, False, 0, -1, 1.0, "1", None, 42])
def test_cosmos_rejects_invalid_marker_sequence(monkeypatch, seq, caplog):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
        marker = next(doc for doc in container.items.values() if doc["docType"] == "message_event")
        marker["seq"] = seq
        assert recorder.add_message("session", "user", "hello", event_id="turn") is None
    assert container.batch_calls == 1
    assert "rejected corrupt state" in caplog.text


@pytest.mark.parametrize("field", ["missing", "id", "docType", "session_id", "ownerId",
                                   "tenantId", "seq", "role", "content", "timestamp",
                                   "event_fingerprint"])
def test_cosmos_rejects_invalid_marker_message(monkeypatch, field, caplog):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", "2026-01-01", event_id="turn") == 1
        if field == "missing":
            del container.items[("session", "session::1")]
        else:
            container.items[("session", "session::1")][field] = "different"
        assert recorder.add_message("session", "user", "hello", "2026-01-01", event_id="turn") is None
    assert container.batch_calls == 1
    assert "rejected corrupt state" in caplog.text


def test_cosmos_marker_replay_handles_original_truncation_and_generated_timestamp(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    monkeypatch.setenv("SESSION_STORE_MAX_CONTENT", "4")
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "long original", event_id="turn") == 1
        monkeypatch.setenv("SESSION_STORE_MAX_CONTENT", "3000")
        assert recorder.add_message("session", "user", "long original", event_id="turn") == 1
    assert container.batch_calls == 1


def test_cosmos_legacy_marker_without_message_fingerprint_replays(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
        del container.items[("session", "session::1")]["event_fingerprint"]
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
    assert container.batch_calls == 1


def test_cosmos_missing_marker_message_is_not_misclassified_as_payload_conflict(monkeypatch, caplog):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
        del container.items[("session", "session::1")]
        assert recorder.add_message("session", "user", "different", event_id="turn") is None
    assert "rejected corrupt state" in caplog.text


def test_cosmos_keyed_failures_and_marker_read_fail_closed(monkeypatch, caplog):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        container.batch_error = RuntimeError("private payload")
        assert recorder.add_message("session", "user", "secret content", event_id="turn") is None
        assert container.read_item("session::meta", "session")["message_count"] == 0
        container.batch_error = None
        assert recorder.add_message("session", "user", "secret content", event_id="turn") == 1
        container.query_error = RuntimeError("query unavailable")
        assert recorder.add_message("session", "user", "secret content", event_id="turn") == 1
    assert "secret content" not in caplog.text
    assert "private payload" not in caplog.text


def test_cosmos_marker_read_failure_does_not_report_success(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class UnavailableMarkerContainer(_ConcurrentSessionContainer):
        fail_marker_read = False

        def read_item(self, item, partition_key):
            if self.fail_marker_read and "::event::" in item:
                raise _CosmosError(503)
            return super().read_item(item, partition_key)

    container = UnavailableMarkerContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
        container.fail_marker_read = True
        assert recorder.add_message("session", "user", "hello", event_id="turn") is None
        container.fail_marker_read = False
        assert recorder.add_message("session", "user", "hello", event_id="turn") == 1
    assert container.batch_calls == 1


@pytest.fixture
def real_stream_harness(monkeypatch):
    from types import SimpleNamespace

    from agent_framework import Agent, BaseChatClient, ChatResponse
    from agent_framework._types import ResponseStream

    from services import session_store
    from services.harness import approvals, runner
    from services.sqlite_history_provider import SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    scripts = []
    inputs = []
    providers = []

    class OfflineClient(BaseChatClient):
        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            inputs.append(list(messages))
            script = scripts.pop(0)

            async def updates():
                for item in script:
                    if isinstance(item, BaseException):
                        raise item
                    if callable(item):
                        item()
                        continue
                    yield item

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

        async def close(self):
            pass

    def create_agent(_):
        provider = SQLiteHistoryProvider(recorder=session_store.get_session_recorder())
        providers.append(provider)
        return Agent(OfflineClient(), context_providers=[provider])

    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [])
    monkeypatch.setattr(runner, "_create_agent", create_agent)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.invalid")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: recorder)
    for name in ("_sessions", "_session_owners", "_session_last_active", "session_agents",
                 "session_conversations", "session_pending_approvals"):
        monkeypatch.setattr(runner, name, {})
    for name in ("_sessions", "_session_last_active", "session_conversations", "session_pending_approvals"):
        monkeypatch.setattr(approvals, name, getattr(runner, name))
    return SimpleNamespace(
        scripts=scripts, inputs=inputs, providers=providers, recorder=recorder, container=container,
        runner=runner, approvals=approvals, client=OfflineClient,
    )


@pytest.fixture
def review_harness(real_stream_harness, step_store, monkeypatch, tmp_path):
    from concurrent.futures import Future
    from types import SimpleNamespace
    from unittest.mock import Mock

    from api import session_routes
    from services import (
        memory_store,
        owner_context,
        review_worker,
        session_store,
        skill_catalog,
        skill_eval,
        skill_store,
        tool_steps,
    )

    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setattr(review_worker.config, "DOWNLOAD_TOKEN_SECRET", "synthetic-test-only-review-signing-key")
    monkeypatch.setattr(review_worker.config, "AUTH_DISABLED", False)
    monkeypatch.setattr(review_worker.config, "DEMO_MODE", False)
    monkeypatch.setattr(review_worker, "_pending", {})
    monkeypatch.setattr(review_worker, "_retry_results", {})
    path = tmp_path / "review.db"
    memory = memory_store.SQLiteMemoryStore(path)
    evaluator = skill_eval.SkillEvaluator(path)
    store = skill_store.SQLiteSkillStore(path)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    monkeypatch.setattr(session_routes, "get_session_recorder", lambda: step_store)
    monkeypatch.setattr(memory_store, "get_memory_store", lambda: memory)
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    body = ("---\nname: cost-review\ndescription: Review cost\ncategory: cost\n---\n"
            "Call `query_cost`.\nCall `validate_totals`.\n")
    skill = SimpleNamespace(name="cost-review", description="Review cost", content=body)
    monkeypatch.setattr(skill_catalog, "packaged_skills", lambda: [skill])
    caller = Mock(return_value='{"profile":[],"checks":[]}')
    factory = Mock(return_value=caller)
    monkeypatch.setattr(review_worker, "build_azure_openai_llm_caller", factory)
    monkeypatch.setattr(tool_steps._writers, "submit", lambda callback: callback())

    def submit(run, callback):
        future = Future()
        future.set_result(run(callback))
        return future

    monkeypatch.setattr(skill_eval._ratings, "submit", submit)
    owner_context.set_current_auth_source("entra")
    tools = [SimpleNamespace(name="query_cost"), SimpleNamespace(name="validate_totals")]
    monkeypatch.setattr(real_stream_harness.runner, "_build_tools_list", lambda *_: tools)
    return SimpleNamespace(stream=real_stream_harness, recorder=step_store, worker=review_worker,
                           evaluator=evaluator, memory=memory, store=store, skill=skill, tools=tools,
                           caller=caller, factory=factory, routes=session_routes)


@pytest.mark.parametrize("mode", ["heuristic", "llm"])
def test_personal_grade_uses_completed_turn_and_captured_owner(review_harness, monkeypatch, mode):
    from unittest.mock import Mock
    from services import owner_context, tool_steps

    harness = review_harness
    worker = harness.worker
    recorder = harness.recorder
    evaluator = harness.evaluator
    queued = []
    monkeypatch.setenv("SKILL_EVAL_AUTO_GRADE", "1")
    monkeypatch.setenv("SKILL_EVAL_GRADE_MODE", mode)
    monkeypatch.setattr(worker, "_grading_pending", set())
    monkeypatch.setattr(worker._workers, "submit", queued.append)
    monkeypatch.setattr(worker, "schedule_review", Mock())
    judge = Mock(return_value='{"grades":[{"skill_name":"cost-review","grade":"helpful","reasoning":"ok"}]}')
    evaluator._llm_grader = judge
    evaluator.record_load("chat", "earlier-skill")
    turn = tool_steps.ToolTurn("chat")
    turn.user_seq = recorder.add_message("chat", "user", "password: synthetic-private-value")
    turn.candidate_seq = recorder.add_message("chat", "assistant", "answer " * 50,
                                              segment_id=turn.segment_id)
    turn.steps.append(tool_steps.ToolStep("load", 0, 1, "load_skill",
                                         {"skill_name": "cost-review"}, True))
    turn.confirm_reply()
    turn.flush(True, after_stored=harness.stream.runner._review_callback(turn, None, True),
               track_loads=True)
    assert len(queued) == 1
    with owner_context.owner_context("other", "other"):
        owner_context.set_current_auth_source("entra")
        queued.pop()()
        assert not evaluator.get_recent_grades("cost-review")
    assert not worker._grading_pending
    grades = evaluator.get_recent_grades("cost-review")
    assert len(grades) == 1 and grades[0]["grade_source"] == mode
    assert not evaluator.get_recent_grades("earlier-skill")
    assert judge.call_count == (mode == "llm")
    if mode == "llm":
        prompt = judge.call_args.args[0]
        assert "[redacted]" in prompt and "synthetic-private-value" not in prompt


@pytest.mark.parametrize("failed", ["schedule_review", "schedule_personal_grade", "schedule_workflow_authoring"])
def test_post_turn_scheduler_failure_does_not_skip_other_work(review_harness, monkeypatch, failed):
    from types import SimpleNamespace
    from unittest.mock import Mock

    runner = review_harness.stream.runner
    names = ("schedule_review", "schedule_personal_grade", "schedule_workflow_authoring")
    schedules = {name: Mock() for name in names}
    schedules[failed].side_effect = RuntimeError("unavailable")
    for name, schedule in schedules.items():
        monkeypatch.setattr(runner.review_worker, name, schedule)
    turn = SimpleNamespace(scope=("chat",), user_seq=1, reply_seq=2, segment_id="segment")
    runner._review_callback(turn, None, True)()
    for schedule in schedules.values():
        schedule.assert_called_once()


def test_tool_workflows_author_private_drafts_for_current_owner(review_harness, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services import owner_context, skill_factory, tool_steps

    harness = review_harness
    skill_factory.reset_skill_factory()
    monkeypatch.setattr("utils.llm_caller_factory.build_azure_openai_llm_caller",
                        lambda **_: lambda prompt: "## Workflow\n\nReview current costs.")
    tracker = Mock()
    tracker.call_identity.side_effect = lambda content, name, args: (content.call_id, name, args)
    for session in ("one", "two"):
        turn = tool_steps.ToolTurn(session)
        for index, name in enumerate(("fetch_cost", "analyze_usage", "summarize"), 1):
            harness.stream.runner._completed_tool(turn, tracker, SimpleNamespace(call_id=f"{session}-{index}"),
                                                  name, {"secret": "synthetic-private"}, True)
    factory = skill_factory.get_skill_factory()
    assert factory.should_propose()
    assert factory.generate_proposal()
    saved = factory.save_skill_smart()
    assert saved["success"]
    drafts = harness.store.list_by_status("proposed")
    assert len(drafts) == 1 and drafts[0]["id"] == saved["proposal_id"]
    assert "synthetic-private" not in drafts[0]["content"]
    with owner_context.owner_context("other", "tenant"):
        owner_context.set_current_auth_source("entra")
        assert not harness.store.list_by_status("proposed")
        assert not skill_factory.get_skill_factory().should_propose()
    skill_factory.reset_skill_factory()


def test_same_steps_twice_make_haris_propose_a_skill_by_itself(review_harness, monkeypatch, caplog):
    import json
    import logging

    from agent_framework import ChatResponseUpdate, Content
    from services import skill_factory

    harness = review_harness
    queued = []
    monkeypatch.setattr(harness.worker._workers, "submit", lambda *args: queued.append(args))
    monkeypatch.delenv("SKILL_FACTORY_AUTO_TRIGGER", raising=False)
    skill_factory.reset_skill_factory()
    change = "1. Call `query_cost` for the last 30 days.\n2. Call `validate_totals` and compare within 1%."
    harness.caller.return_value = json.dumps({
        "profile": [], "checks": [],
        "skill": {"action": "create", "category": "cost", "name": "cost-total-check", "reason": "repeated",
                  "description": "Check that cost totals add up.", "change": change}})

    def ask(number, *tools):
        contents = []
        for index, name in enumerate(tools):
            call = f"{number}-{index}"
            contents += [Content.from_function_call(call, name, arguments={}),
                         Content.from_function_result(call, result="ok")]
        harness.stream.scripts.append([ChatResponseUpdate(
            role="assistant", contents=[*contents, Content.from_text("Totals match.")])])
        list(harness.stream.runner.stream_response("Do the cost totals add up?", "chat"))
        while queued:
            run, *args = queued.pop(0)
            run(*args)

    # A connection made in Haris stores its tools with a generated prefix.
    workflow = "query_cost", f"native_{'a1' * 32}___validate_totals", "query_cost"
    with caplog.at_level(logging.INFO, logger=harness.worker.__name__):
        ask(1, *workflow)
        ask(2, "count_resources")
        ask(3, "count_resources")
        harness.caller.assert_not_called()
        ask(4, *workflow)
        ask(5, *workflow)
    harness.caller.assert_called_once()
    payload = json.loads(harness.caller.call_args.args[0])
    assert payload["repeated_steps"] == ["query_cost", "validate_totals"]
    assert [[step["tool_name"] for step in steps] for steps in payload["steps"].values()].count(
        ["query_cost", "validate_totals", "query_cost"]) == 2
    assert payload["catalog"] == {"cost-review": "Review cost"}
    [draft] = harness.store.list_by_status("proposed")
    assert draft["name"] == "cost-total-check" and change in draft["content"] and draft["owner"] == "alice"
    assert not harness.store.list_by_status("active")
    assert "Session review skill draft: saved" in caplog.text
    assert "cost-total-check" in harness.store.catalog(drafts=True)
    assert "cost-total-check" not in harness.store.catalog()
    skill_factory.reset_skill_factory()


def test_repeat_seen_during_another_review_is_not_lost(review_harness, monkeypatch):
    from agent_framework import ChatResponseUpdate, Content

    recorder = review_harness.recorder
    monkeypatch.setattr(review_harness.worker._workers, "submit", lambda *_: None)

    def ask():
        review_harness.stream.scripts.append([ChatResponseUpdate(role="assistant",
                                                                 contents=[Content.from_text("Answer.")])])
        list(review_harness.stream.runner.stream_response("Question", "chat"))

    ask()
    assert recorder.acquire_review("chat") is None
    with monkeypatch.context() as patch:
        patch.setattr("services.session_review.THRESHOLD", 1)
        lease = recorder.acquire_review("chat")
    assert lease and not lease.repeated_steps
    ask()
    assert recorder.acquire_review("chat", repeated=["query_cost", "find_owner"]) is None
    assert recorder.finish_review("chat", recorder.renew_review("chat", lease.token), success=True)
    lease = recorder.acquire_review("chat")
    assert lease and lease.repeated_steps == ["query_cost", "find_owner"]
    ask()
    assert recorder.acquire_review("chat", repeated=["query_cost", "render_chart"]) is None
    assert recorder.finish_review("chat", recorder.renew_review("chat", lease.token), success=True)
    lease = recorder.acquire_review("chat")
    assert lease and lease.repeated_steps == ["query_cost", "render_chart"]
    assert recorder.finish_review("chat", recorder.renew_review("chat", lease.token), success=True)
    ask()
    assert recorder.acquire_review("chat") is None


def test_rating_delivery_after_commit_late_step_and_reordering(review_harness, monkeypatch):
    import asyncio

    from services import owner_context, tool_steps

    harness = review_harness
    recorder = harness.recorder
    user = recorder.add_message("chat", "user", "private prompt")
    seq = recorder.add_message("chat", "assistant", "private reply")
    if hasattr(recorder, "_container"):
        recorder._container.items["chat", f"chat::{seq}"].pop("assistant_index")
        recorder._container.items["chat", "chat::meta"].pop("assistant_count")
    assert recorder.record_feedback("chat", "client", 0, "up") == 0
    deliveries = []
    apply_rating = harness.evaluator.record_rating
    monkeypatch.setattr(harness.evaluator, "record_rating", lambda *args: deliveries.append(args))
    assert recorder.record_tool_step("chat", tool_steps.ToolStep(
        "load", user, 1, "load_skill", {"skill_name": "cost-review"}, True, reply_seq=seq,
    ))
    assert deliveries == [("chat", "cost-review", seq, "up", 1)]
    replica = _review_replica(recorder)
    with owner_context.owner_context("other", "tenant"):
        owner_context.set_current_auth_source("entra")
        with pytest.raises(PermissionError):
            replica.record_feedback("chat", "client", 0, "up")
    assert replica.record_feedback("chat", "other-id", 0, "down") == 0
    body = harness.routes.MessageFeedbackRequest(message_id="remount", message_index=0, rating="up")
    assert asyncio.run(harness.routes.submit_message_feedback("chat", body))["status"] == "recorded"
    assert [entry[-2:] for entry in deliveries] == [("up", 1), ("down", 2), ("up", 3)]
    for entry in [deliveries[0], deliveries[2], deliveries[1], deliveries[2]]:
        apply_rating(*entry)
    with harness.evaluator._connect() as conn:
        assert conn.execute("SELECT up,down FROM skill_counters").fetchall() == [(1, 0)]
        assert conn.execute("SELECT version FROM skill_markers WHERE rating IS NOT NULL").fetchall() == [(3,)]
    harness.caller.assert_not_called()


def test_rating_only_counts_for_skills_used_in_that_answer(review_harness):
    import asyncio

    from agent_framework import ChatResponseUpdate, Content

    harness = review_harness

    def turn(*skills):
        contents = [part for index, name in enumerate(skills) for part in (
            Content.from_function_call(f"load-{index}-{name}", "load_skill", arguments={"skill_name": name}),
            Content.from_function_result(f"load-{index}-{name}", result=harness.skill.content))]
        harness.stream.scripts.append([ChatResponseUpdate(
            role="assistant", contents=[*contents, Content.from_text("Answer.")])])
        list(harness.stream.runner.stream_response("question", "chat"))

    def rate(index, rating="up"):
        body = harness.routes.MessageFeedbackRequest(message_id="vote", message_index=index, rating=rating,
                                                     category="incorrect" if rating == "down" else None)
        return asyncio.run(harness.routes.submit_message_feedback("chat", body))

    def votes():
        with harness.evaluator._connect() as conn:
            return dict((name, (up, down)) for name, up, down in conn.execute(
                "SELECT skill_name,up,down FROM skill_counters WHERE up+down>0"))

    turn("budget", "cost-review")
    turn()
    turn("widget")
    unrelated = rate(1)
    assert unrelated["skills"] == []
    assert not votes()
    assert rate(0)["skills"] == ["budget", "cost-review"]
    assert votes() == {"budget": (1, 0), "cost-review": (1, 0)}
    rate(1, "down")
    assert votes() == {"budget": (1, 0), "cost-review": (1, 0)}
    assert rate(2, "down")["skills"] == ["widget"]
    assert votes() == {"budget": (1, 0), "cost-review": (1, 0), "widget": (0, 1)}


def test_rating_before_the_reply_is_stored_counts_once_it_is(review_harness, monkeypatch):
    import asyncio

    from agent_framework import ChatResponseUpdate, Content

    from services import tool_steps

    harness = review_harness
    for late in (False, True):
        call = f"load-{late}"
        load = [Content.from_function_call(call, "load_skill", arguments={"skill_name": "cost-review"}),
                Content.from_function_result(call, result=harness.skill.content)]
        queued = []
        monkeypatch.setattr(tool_steps._writers, "submit",
                            queued.append if late else lambda callback: callback())
        harness.stream.scripts.append([ChatResponseUpdate(
            role="assistant", contents=[*load, Content.from_text("Answer.")])])
        list(harness.stream.runner.stream_response("question", "chat"))
    body = harness.routes.MessageFeedbackRequest(message_id="vote", message_index=1, rating="up")
    assert "skills" not in asyncio.run(harness.routes.submit_message_feedback("chat", body))
    with harness.evaluator._connect() as conn:
        assert conn.execute("SELECT SUM(up) FROM skill_counters").fetchone() == (0,)
        for callback in queued:
            callback()
        assert conn.execute("SELECT skill_name,up FROM skill_counters").fetchall() == [("cost-review", 1)]


def test_simultaneous_store_flips_match_committed_reply(review_harness):
    from services import owner_context, tool_steps

    harness = review_harness
    recorder = harness.recorder
    user = recorder.add_message("chat", "user", "question")
    seq = recorder.add_message("chat", "assistant", "reply")
    assert recorder.record_tool_step("chat", tool_steps.ToolStep(
        "load", user, 1, "load_skill", {"skill_name": "cost-review"}, True, reply_seq=seq,
    ))
    harness.evaluator.record_load("chat", "cost-review")
    barrier = threading.Barrier(2)

    def flip(rating):
        with owner_context.owner_context("alice", "tenant"):
            owner_context.set_current_auth_source("entra")
            replica = _review_replica(recorder)
            barrier.wait(timeout=5)
            return replica.record_feedback("chat", rating, 0, rating)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(flip, ["up", "down"])) == [0, 0]
    reply = recorder.get_reply_skills("chat", 0)
    assert reply.rating_version == 2
    with harness.evaluator._connect() as conn:
        assert conn.execute("SELECT rating,version FROM skill_markers WHERE rating IS NOT NULL").fetchall() == [
            (reply.rating, 2)]
        assert conn.execute("SELECT chats,up,down FROM skill_counters").fetchall() == [
            (1, int(reply.rating == "up"), int(reply.rating == "down"))]
    harness.caller.assert_not_called()


def test_rating_unavailable_never_blocks_feedback(review_harness, monkeypatch, caplog):
    import asyncio
    from concurrent.futures import Future
    from threading import BoundedSemaphore

    from services import skill_eval, tool_steps

    harness = review_harness
    recorder = harness.recorder
    user = recorder.add_message("chat", "user", "question")
    seq = recorder.add_message("chat", "assistant", "reply")
    assert recorder.record_tool_step("chat", tool_steps.ToolStep(
        "load", user, 1, "load_skill", {"skill_name": "cost-review"}, True, reply_seq=seq,
    ))
    pending = Future()
    calls = []

    def submit(*args):
        calls.append(args)
        if len(calls) > 1:
            raise RuntimeError("PRIVATE_FAILURE")
        return pending

    monkeypatch.setattr(skill_eval, "_slots", BoundedSemaphore(1))
    monkeypatch.setattr(skill_eval._ratings, "submit", submit)
    body = harness.routes.MessageFeedbackRequest(message_id="client", message_index=0, rating="up")
    for _ in range(2):
        assert asyncio.run(harness.routes.submit_message_feedback("chat", body))["status"] == "recorded"
    assert len(calls) == 1 and not pending.done()
    pending.cancel()
    assert recorder.record_feedback("chat", "client", 0, "down") == 0
    assert len(calls) == 2 and "PRIVATE_FAILURE" not in caplog.text
    assert recorder.get_reply_skills("chat", 0).rating_version == 3


@pytest.mark.parametrize("failure", ["full", "cancel", "submit", "lease", "model"])
def test_review_reopens_only_marked_session_on_authenticated_access(review_harness, monkeypatch, failure):
    import asyncio
    from concurrent.futures import Future

    from services import owner_context, session_review, session_store

    harness = review_harness
    worker = harness.worker
    now = 1000
    monkeypatch.setattr(session_review, "time", lambda: now)
    for index in range(10):
        harness.recorder.add_message("chat", "user", f"cost question {index}")
    seq = harness.recorder.add_message("chat", "assistant", "Done", segment_id="segment")
    assert harness.recorder.confirm_reply("chat", seq, "segment")
    future = Future()

    def submit(run, *args):
        if failure == "submit":
            raise RuntimeError("unavailable")
        if failure in {"full", "cancel"}:
            return future
        run(*args)

    monkeypatch.setattr(worker._workers, "submit", submit)
    if failure == "full":
        monkeypatch.setattr(worker, "_CAPACITY", 1)
        worker.schedule_review("other")
    if failure == "lease":
        assert harness.recorder.acquire_review("chat", lease_seconds=3)
    if failure == "model":
        harness.caller.side_effect = RuntimeError("offline")
    worker.schedule_review("chat")
    if failure in {"full", "cancel"}:
        assert len(worker._pending) == 1
        future.cancel()
    assert not worker._pending
    assert harness.caller.call_count == int(failure == "model")
    harness.caller.reset_mock(side_effect=True)
    replica = _review_replica(harness.recorder)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: replica)
    monkeypatch.setattr(harness.routes, "get_session_recorder", lambda: replica)
    monkeypatch.setattr(worker._workers, "submit", lambda run, *args: run(*args))
    for owner, tenant in (("other", "tenant"), ("alice", "other")):
        with owner_context.owner_context(owner, tenant):
            owner_context.set_current_auth_source("entra")
            worker.schedule_review("chat", pending_only=True)
    harness.caller.assert_not_called()
    if failure == "lease":
        asyncio.run(harness.routes.scroll_session("chat", around=seq, window=2))
        harness.caller.assert_not_called()
        now += 3
    for _ in range(2):
        assert asyncio.run(harness.routes.scroll_session("chat", around=seq, window=2))["messages"]
    harness.caller.assert_called_once()
    assert not worker._pending and replica.acquire_review("chat") is None


@pytest.mark.parametrize("response", [{}, {"checks": []}, {"checks": [None, {"skill": "cost-review"}]}])
def test_review_late_load_recovers_signed_current_check(review_harness, monkeypatch, response):
    import asyncio
    import json

    from agent_framework import Content

    from services import session_store, tool_steps

    harness = review_harness
    worker = harness.worker
    recorder = harness.recorder
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(worker._workers, "submit", lambda run, *args: run(*args))
    turn = tool_steps.ToolTurn("private-chat")
    turn.user_seq = recorder.add_message("private-chat", "user", "PrivateQuestion")
    turn.reply_seq = recorder.add_message("private-chat", "assistant", "Done")
    base = harness.store.update_base("cost-review")
    for position, content in enumerate((harness.skill.content, "Old version"), 1):
        call_id = f"load-{position}"
        tracker = harness.stream.runner.ToolActivityTracker(harness.tools)
        args = {"skill_name": "cost-review"}
        tracker.start(call_id, "load_skill", args)
        harness.stream.runner._completed_tool(turn, tracker,
            Content.from_function_result(call_id, result=content), "load_skill", args, True)
    turn.steps.append(tool_steps.ToolStep("cost", 0, 3, "query_cost", {}, True))
    turn.flush(True, after_stored=lambda: worker.schedule_review("private-chat"))
    body = harness.routes.MessageFeedbackRequest(message_id="vote", message_index=0,
                                                rating="down", category="incorrect")
    asyncio.run(harness.routes.submit_message_feedback("private-chat", body))
    harness.caller.assert_not_called()
    monkeypatch.setattr(worker, "_CAPACITY", 0)
    queued.pop()()
    monkeypatch.setattr(worker, "_CAPACITY", 1)
    replica = _review_replica(recorder)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: replica)
    harness.caller.return_value = json.dumps(response)
    worker.schedule_review("private-chat", pending_only=True)
    worker.schedule_review("private-chat")
    harness.caller.assert_called_once()
    payload = json.loads(harness.caller.call_args.args[0])
    [load] = payload["steps"][str(turn.reply_seq)]
    assert json.loads(load["arguments"])["version_hash"] == base["base_hash"]
    with harness.evaluator._connect() as conn:
        [row] = conn.execute("SELECT * FROM skill_checks").fetchall()
    assert row[1].startswith("check:")
    assert row[2:6] == ("cost-review", base["base_hash"], "problem", "Missing step: query_cost.")
    assert not any(value in str(row) for value in ("alice", "tenant", "private-chat", "PrivateQuestion"))


@pytest.mark.parametrize("failure", ["profile", "check"])
def test_review_storage_failure_stays_private_and_retryable(review_harness, monkeypatch, caplog, failure):
    from agent_framework import ChatResponseUpdate, Content

    harness = review_harness
    worker = harness.worker
    monkeypatch.setattr(worker._workers, "submit", lambda run, *args: run(*args))
    harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[
        Content.from_function_call("load", "load_skill", arguments={"skill_name": "cost-review"}),
        Content.from_function_result("load", result=harness.skill.content),
        Content.from_text("Answer.")])])
    list(harness.stream.runner.stream_response("question", "chat"))
    harness.recorder.record_feedback("chat", "vote", 0, "down")

    def unavailable(*args, **kwargs):
        raise RuntimeError("PRIVATE_STORE_ERROR")

    with monkeypatch.context() as patch:
        if failure == "profile":
            patch.setattr(harness.memory, "list_entries", unavailable)
        else:
            patch.setattr(harness.evaluator, "record_check", unavailable)
        worker.schedule_review("chat", message_index=0)
        assert not worker._pending and harness.caller.call_count == int(failure == "check")
    assert "PRIVATE_STORE_ERROR" not in caplog.text
    worker.schedule_review("chat", pending_only=True)
    harness.caller.assert_called_once()
    assert not worker._retry_results
    assert harness.recorder.acquire_review("chat") is None
    with harness.evaluator._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM skill_checks").fetchone() == (1,)


def test_review_unknown_skill_commit_never_replays_concurrent_trigger(review_harness, monkeypatch):
    from unittest.mock import Mock

    worker = review_harness.worker
    for index in range(10):
        review_harness.recorder.add_message("chat", "user", f"question {index}")
    review_harness.recorder.add_message("chat", "assistant", "Done")
    review_harness.caller.return_value = '{"skill":{"action":"create"}}'

    def unknown(*args):
        worker.schedule_review("chat")
        raise worker.skill_store.SkillOutcomeUnknown()

    timer = Mock()
    draft = Mock(side_effect=unknown)
    monkeypatch.setattr(worker, "_draft", draft)
    monkeypatch.setattr(worker.threading, "Timer", timer)
    monkeypatch.setattr(worker._workers, "submit", lambda run, *args: run(*args))
    worker.schedule_review("chat")
    draft.assert_called_once()
    timer.assert_not_called()
    assert not worker._retry_results and not worker._pending
    assert review_harness.recorder.acquire_review("chat") is not None


def test_review_concurrent_trigger_survives_failure_once(review_harness, monkeypatch, caplog):
    harness = review_harness
    worker = harness.worker
    for index in range(10):
        harness.recorder.add_message("chat", "user", f"question {index}")
    harness.recorder.add_message("chat", "assistant", "Done")
    retried = threading.Event()
    drain = worker._drain

    def observe(scope):
        drain(scope)
        if harness.caller.call_count == 2:
            retried.set()

    def fail_once(payload):
        if harness.caller.call_count == 1:
            worker.schedule_review("chat")
            raise RuntimeError("PRIVATE_ERROR")
        return '{"profile":[],"checks":[]}'

    monkeypatch.setattr(worker, "_drain", observe)
    harness.caller.side_effect = fail_once
    worker.schedule_review("chat")
    assert retried.wait(5)
    assert harness.caller.call_count == 2 and not worker._pending
    assert harness.recorder.acquire_review("chat") is None
    assert "PRIVATE_ERROR" not in caplog.text


@pytest.mark.parametrize("failure", ["renewal", "invalid_json", "duplicate_keys"])
def test_review_rejects_unfenced_or_invalid_model_effects(review_harness, monkeypatch, failure):
    harness = review_harness
    for index in range(10):
        harness.recorder.add_message("chat", "user", f"cost question {index}")
    harness.recorder.add_message("chat", "assistant", "Done")
    monkeypatch.setattr(harness.worker._workers, "submit", lambda run, *args: run(*args))
    if failure == "renewal":
        monkeypatch.setattr(harness.recorder, "renew_review", lambda *_: None)
        harness.caller.return_value = '{"profile":[{"action":"add","note":"Not permitted"}]}'
    elif failure == "invalid_json":
        harness.caller.return_value = "not-json"
    else:
        harness.caller.return_value = '{"profile":[],"profile":[{"action":"add","note":"Not permitted"}]}'
    harness.worker.schedule_review("chat")
    harness.caller.assert_called_once()
    assert not harness.memory.list_entries("user")
    assert not harness.store.list_by_status("proposed")
    assert not harness.worker._pending
    lease = harness.recorder.acquire_review("chat")
    assert lease and len(lease.messages) == 11


@pytest.mark.parametrize("failure", [None, "step", "publish"])
def test_review_feedback_between_load_and_final_call(review_harness, monkeypatch, failure):
    import asyncio
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services import session_store, tool_steps

    harness = review_harness
    recorder = harness.recorder
    queued, observed = [], []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(harness.worker._workers, "submit", lambda run, *args: run(*args))
    for index in range(9):
        recorder.add_message("chat", "user", f"Earlier {index}")
    harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[
        Content.from_function_call("load", "load_skill", arguments={"skill_name": "cost-review"}),
        Content.from_function_result("load", result=harness.skill.content),
        Content.from_function_call("query", "query_cost", arguments={}),
        Content.from_function_result("query", result="ok"),
        Content.from_function_call("validate", "validate_totals", arguments={}),
        Content.from_function_result("validate", result="ok"), Content.from_text("Finished.")])])
    events = list(harness.stream.runner.stream_response("Interrupted question", "chat"))
    done = json.loads(events[-1][6:])
    replica = _review_replica(recorder)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: replica)
    monkeypatch.setattr(harness.routes, "get_session_recorder", lambda: replica)
    harness.caller.return_value = json.dumps({"checks": [
        {"skill": "cost-review", "result": "followed", "reason": "Called query_cost and validate_totals"},
    ]})
    record = recorder.record_tool_step

    def interleave(session_id, step):
        if failure == "step" and step.call_id == "validate":
            return False
        stored = record(session_id, step)
        if step.call_id == "load":
            for target in ({"message_id": done["reply_id"], "reply_seq": done["reply_seq"]},
                           {"message_id": "remounted", "message_index": 0}):
                body = harness.routes.MessageFeedbackRequest(**target, rating="down", category="incorrect")
                response = asyncio.run(harness.routes.submit_message_feedback(session_id, body))
                observed.append((response["status"], replica.get_reply_skills(session_id, 0),
                                 replica.acquire_review(session_id), harness.caller.call_count))
        return stored

    monkeypatch.setattr(recorder, "record_tool_step", interleave)
    if failure == "publish":
        monkeypatch.setattr(recorder, "complete_reply", lambda *_: False)
    assert replica.acquire_review("chat") is None
    queued.pop()()
    assert len(observed) == 2
    for status, lookup, lease, calls in observed:
        assert status == "recorded" and lookup.rating == "down" and not lookup.evidence_ready
        assert lookup.skill_names == () and lease is None and calls == 0
    if hasattr(recorder, "_container"):
        assert sum(doc["docType"] == "feedback" for doc in recorder._container.items.values()) == 1
    else:
        with recorder._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM message_feedback").fetchone() == (1,)
    lookup = replica.get_reply_skills("chat", 0)
    assert lookup.rating == "down" and lookup.reply_seq == done["reply_seq"]
    assert lookup.rating_version == 2
    with harness.evaluator._connect() as conn:
        assert conn.execute("SELECT chats,up,down FROM skill_counters").fetchall() == [(1, 0, int(not failure))]
    if failure:
        assert not lookup.evidence_ready and lookup.skill_names == ()
        assert replica.acquire_review("chat") is None
        harness.caller.assert_not_called()
        harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[Content.from_text("Later.")])])
        list(harness.stream.runner.stream_response("Later question", "chat"))
        queued.pop()()
        harness.caller.assert_called_once()
        payload = json.loads(harness.caller.call_args.args[0])
        assert not payload["steps"] and payload["thumbs_down_reply"] is None
        assert [row["content"] for row in payload["messages"]][-2:] == ["Later question", "Later."]
        assert len(payload["messages"]) == 11 and replica.get_reply_skills("chat", 1).evidence_ready
    else:
        assert lookup.evidence_ready and lookup.skill_names == ("cost-review",)
        harness.caller.assert_called_once()
        payload = json.loads(harness.caller.call_args.args[0])
        assert payload["thumbs_down_reply"] == lookup.reply_seq
        assert [row["tool_name"] for row in payload["steps"][str(lookup.reply_seq)]] == [
            "load_skill", "query_cost", "validate_totals",
        ]
        with harness.evaluator._connect() as conn:
            assert conn.execute("SELECT result FROM skill_checks").fetchall() == [("followed",)]
    assert replica.acquire_review("chat") is None


def test_review_completion_survives_approval_and_older_lease(review_harness):
    from services import tool_steps

    recorder = review_harness.recorder
    replica = _review_replica(recorder)
    turn = tool_steps.ToolTurn("chat")
    turn.user_seq = recorder.add_message("chat", "user", "Paused", segment_id=turn.segment_id)
    recorder.add_message("chat", "assistant", "Waiting", segment_id=turn.segment_id)
    turn.steps = [tool_steps.ToolStep(f"call-{index}", 0, index, "query_cost", {}, True)
                  for index in range(10)]
    turn.flush(True)
    for index in range(9):
        recorder.add_message("chat", "user", f"Other {index}")
    assert replica.acquire_review("chat") is None
    recorder.add_message("chat", "user", "Other 9")
    recorder.add_message("chat", "assistant", "Other answer")
    other = replica.acquire_review("chat")
    assert len(other.messages) == 11 and not other.steps
    assert all(row["content"].startswith("Other") for row in other.messages)
    turn.begin_segment()
    turn.candidate_seq = recorder.add_message("chat", "assistant", "Finished", segment_id=turn.segment_id)
    turn.confirm_reply()
    turn.steps.append(tool_steps.ToolStep("final", 0, 10, "validate_totals", {}, True))
    turn.flush(True)
    assert recorder.acquire_review("chat") is None
    _complete_review(replica, other)
    lease = replica.acquire_review("chat", pending_only=True)
    assert [row["content"] for row in lease.messages] == ["Paused", "Finished"]
    assert [row["position"] for row in lease.steps] == list(range(11))
    assert {row["reply_seq"] for row in lease.steps} == {turn.reply_seq}
    _complete_review(recorder, lease)
    assert replica.acquire_review("chat") is None


def test_review_batches_follow_publication_order_without_splitting_replies(review_harness, monkeypatch):
    from services import session_review, session_store, session_store_cosmos, tool_steps

    recorder = review_harness.recorder
    replica = _review_replica(recorder)
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_review, "STEP_BATCH", 10)
    for number in range(2):
        turn = tool_steps.ToolTurn("chat")
        turn.user_seq = recorder.add_message("chat", "user", f"Ask {number}", segment_id=turn.segment_id)
        turn.candidate_seq = recorder.add_message("chat", "assistant", f"Answer {number}",
                                                  segment_id=turn.segment_id)
        turn.confirm_reply()
        turn.steps = [tool_steps.ToolStep(f"{number}-{index}", 0, index, "list", {}, True)
                      for index in range(9)]
        turn.flush(True)
    queued.pop()()
    assert replica.acquire_review("chat") is None
    queued.pop()()
    view = (session_store_cosmos._CosmosReview if hasattr(recorder, "_container")
            else session_store._SqliteReview)
    turns = view.turns
    with monkeypatch.context() as patch:
        patch.setattr(view, "turns", lambda self, after: turns(self, after)[1:])
        assert replica.acquire_review("chat", pending_only=True) is None
    for number in (1, 0):
        lease = replica.acquire_review("chat", pending_only=True)
        assert [row["content"] for row in lease.messages] == [f"Ask {number}", f"Answer {number}"]
        assert [row["call_id"] for row in lease.steps] == [f"{number}-{index}" for index in range(9)]
        _complete_review(recorder, lease)
    assert not replica.record_tool_step("chat", tool_steps.ToolStep(
        "late", turn.user_seq, 10, "list", {}, True, reply_seq=turn.reply_seq, segment_id=turn.segment_id,
    ))
    assert replica.acquire_review("chat") is None


def test_review_yields_then_drains_ninth_rating(review_harness, monkeypatch):
    import json

    from agent_framework import ChatResponseUpdate, Content

    harness = review_harness
    worker = harness.worker
    queued = []
    monkeypatch.setattr(worker._workers, "submit", lambda *args: queued.append(args))
    for index in range(9):
        call = f"load-{index}"
        harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[
            Content.from_function_call(call, "load_skill", arguments={"skill_name": "cost-review"}),
            Content.from_function_result(call, result=harness.skill.content),
            Content.from_text("Answer.")])])
        list(harness.stream.runner.stream_response(f"Cost {index}?", "chat"))
        harness.recorder.record_feedback("chat", "vote", index, "down")
        worker.schedule_review("chat", message_index=index)

    for count in (8, 9):
        assert len(queued) == 1
        run, *args = queued.pop()
        run(*args)
        assert harness.caller.call_count == count
    assert not queued and not worker._pending
    assert [json.loads(call.args[0])["thumbs_down_reply"]
            for call in harness.caller.call_args_list] == list(range(2, 19, 2))
    assert _review_replica(harness.recorder).acquire_review("chat") is None


def test_routine_cost_review_drains_two_ratings_and_skips_changed_skills(review_harness, monkeypatch):
    import json

    from agent_framework import ChatResponseUpdate, Content

    harness = review_harness
    queued = []
    monkeypatch.setattr(harness.worker._workers, "submit", lambda *args: queued.append(args))
    original = harness.skill.content
    for index in range(2):
        harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[
            Content.from_function_call(f"load-{index}", "load_skill", arguments={"skill_name": "cost-review"}),
            Content.from_function_result(f"load-{index}", result=original),
            Content.from_text("Routine cost answer.")])])
        list(harness.stream.runner.stream_response(f"What did we spend in month {index}?", "chat"))
        harness.recorder.record_feedback("chat", f"client-{index}", index, "down")
    payloads = []

    def review(payload):
        payloads.append(json.loads(payload))
        harness.skill.content = original + "New version\n"
        return '{"profile":[],"checks":[{"skill":"cost-review","result":"followed","reason":"nice answer"}]}'

    harness.caller.side_effect = review
    [(run, *args)] = queued
    run(*args)
    assert [data["thumbs_down_reply"] for data in payloads] == [2, 4]
    assert payloads[0]["skills"] == {"cost-review": original} and not payloads[1]["skills"]
    assert harness.recorder.acquire_review("chat") is None
    assert not harness.store.list_by_status("proposed")
    with harness.evaluator._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM skill_checks").fetchone() == (0,)


def test_review_slow_failure_never_holds_message_only_reply(review_harness, monkeypatch, caplog):
    from threading import Event

    from agent_framework import ChatResponseUpdate, Content

    from services import owner_context

    harness = review_harness
    entered, release, stopped = Event(), Event(), Event()
    observed = []
    for index in range(9):
        harness.recorder.add_message("chat", "user", f"cost question {index}")
    harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[Content.from_text("Done.")])])

    def slow_model(payload):
        observed.append((owner_context.current_owner_id(), owner_context.current_tenant_id(),
                         owner_context.current_auth_source()))
        entered.set()
        if not release.wait(5):
            observed.append("blocked reply")
        raise RuntimeError("PRIVATE_ERROR")

    harness.caller.side_effect = slow_model
    drain = harness.worker._drain

    def observe(scope):
        try:
            drain(scope)
        finally:
            stopped.set()

    monkeypatch.setattr(harness.worker, "_drain", observe)
    try:
        events = list(harness.stream.runner.stream_response("another cost question", "chat"))
        assert "Done." in str(events) and entered.wait(3) and not stopped.is_set()
    finally:
        release.set()
        assert stopped.wait(3)
    assert observed == [("alice", "tenant", "entra")]
    harness.caller.assert_called_once()
    assert "PRIVATE_ERROR" not in caplog.text
    assert harness.recorder.acquire_review("chat") is not None


def test_review_feedback_correction_only_once_and_admin_draft(review_harness, monkeypatch):
    import asyncio
    import hashlib
    import json

    from agent_framework import ChatResponseUpdate, Content

    harness = review_harness
    queued = []
    monkeypatch.setattr(harness.worker._workers, "submit", lambda *args: queued.append(args))

    def drain():
        run, *args = queued.pop(0)
        run(*args)
        assert not queued

    def feedback(index, message_id, rating="down"):
        body = harness.routes.MessageFeedbackRequest(message_id=message_id, message_index=index,
                                                     rating=rating, category="incorrect")
        assert asyncio.run(harness.routes.submit_message_feedback("private-chat", body))["status"] == "recorded"

    harness.recorder.add_message("private-chat", "user", "Routine cost question")
    harness.recorder.add_message("private-chat", "assistant", "Routine answer")
    harness.memory.add("user", "PrivateCanary")
    original = harness.skill.content
    harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[
        Content.from_function_call("load", "load_skill", arguments={"skill_name": "cost-review"}),
        Content.from_function_result("load", result=original),
        Content.from_function_call("query", "query_cost", arguments={"scope": "PrivateCanary"}),
        Content.from_function_result("query", result="PRIVATE_RESULT"), Content.from_text("Corrected.")])])
    list(harness.stream.runner.stream_response("No, validate the totals. Never publish PrivateCanary.",
                                               "private-chat"))
    drain()
    feedback(0, "no-skill")
    drain()
    feedback(1, "up", "up")
    assert not queued and not harness.caller.called
    harness.caller.return_value = json.dumps({
        "profile": [{"action": "replace", "old": "Private", "note": "wrong"},
                    {"action": "replace", "old": "PrivateCanary", "note": "Prefers daily reports"},
                    *[{"action": "add", "note": f"Preference {number}"} for number in range(4)]],
        "checks": [{"skill": "cost-review", "result": "problem",
                    "reason": "alice private-chat PrivateCanary missing validate_totals"},
                   {"skill": "cost-review", "result": "followed", "reason": "looks good"},
                   {"skill": "unloaded", "result": "followed", "reason": "guess"}],
        "skill": {"action": "update", "category": "cost", "name": "cost-review", "description": "Review cost",
                  "change": "", "edits": [{"old": "Call `validate_totals`.", "new": "Always call `validate_totals`."}]},
    })
    feedback(1, "first-id")
    feedback(1, "different-id")
    drain()
    feedback(1, "again")
    drain()
    harness.caller.assert_called_once()
    payload = harness.caller.call_args.args[0]
    assert harness.factory.call_args.kwargs["single_attempt"] is True
    assert json.loads(payload)["skills"] == {"cost-review": original}
    assert "PRIVATE_RESULT" not in payload
    assert json.loads(payload)["thumbs_down_reply"] == harness.recorder.get_reply_skills("private-chat", 1).reply_seq
    assert {entry.content for entry in harness.memory.list_entries("user")} == {
        "Prefers daily reports", "Preference 0", "Preference 1"}
    with harness.evaluator._connect() as conn:
        [row] = conn.execute("SELECT * FROM skill_checks").fetchall()
    assert row[2:6] == ("cost-review", hashlib.sha256(original.encode()).hexdigest(), "problem",
                        "Missing step: validate_totals.")
    [draft] = harness.store.list_by_status("proposed")
    assert draft["action"] == "update" and draft["base_content"] == original
    assert "Call `query_cost`.\nAlways call `validate_totals`.\n" in draft["content"]
    assert draft["owner"] == "alice"
    assert draft["proposer"] == "alice"
    assert harness.store.update_base("cost-review")["base_content"] == original
    assert not harness.store.list_by_status("active")
    anonymous_fields = {key: value for key, value in draft.items() if key not in {"owner", "proposer"}}
    for value in ("PrivateCanary", "alice", "private-chat", "Corrected."):
        assert value not in str(row) + str(anonymous_fields)


@pytest.mark.parametrize("approved", [True, False])
def test_completed_calls_across_approval(real_stream_harness, step_store, monkeypatch, approved):
    import hashlib
    import json
    from unittest.mock import Mock

    from agent_framework import ChatResponseUpdate, Content

    from services import session_store, skill_eval, tool_steps
    from services.owner_context import owner_context

    harness = real_stream_harness
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    evaluator = Mock()
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    scheduled = []
    monkeypatch.setattr(harness.runner.review_worker, "schedule_review", scheduled.append)
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    call = Content.from_function_call("local", "protected_action", arguments={"key": "PRIVATE"})
    request = Content.from_function_approval_request("decision", call)
    local = Content.from_function_result("local", result="RESULT_CANARY")

    def observe(client, requests, start, finish):
        if requests:
            start(call)
            finish(call, local)
        return set()

    monkeypatch.setattr(harness.approvals.native_mcp, "observe_local_approvals", observe)
    load = Content.from_function_call("load", "load_skill", arguments='{"skill_name":"reservations"}')
    loaded = Content.from_function_result("load", result=(
        "<name>reservations</name>\n<description>Test</description>\n\n"
        "<instructions>\nRESULT_CANARY\n</instructions>" if approved else "RESULT_CANARY"))
    failed = Content.from_function_result("check", result={"error": "RESULT_CANARY"},
                                          exception=RuntimeError("EXCEPTION_CANARY"))
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[load, loaded, load, loaded,
                             Content.from_text("Checking."), request])],
        [ChatResponseUpdate(role="assistant", contents=[local,
            Content.from_function_call("check", "list_benefit_utilization", arguments={"days": 30}),
            failed, failed, Content.from_text("Finished.")])],
    ])
    with owner_context("alice", "tenant"):
        from services.owner_context import set_current_auth_source

        set_current_auth_source("entra")
        first = list(harness.runner.stream_response("reservation review", "steps"))
        assert "reply_seq" not in json.loads(first[-1][6:])
        assert harness.runner.session_pending_approvals["steps"]["status"] == "ready"
        assert [step["call_id"] for step in step_store.search("reservation")[0].tool_steps] == ["load"]
        assert step_store.get_reply_skills("steps", 0) is None
        with pytest.raises(ValueError):
            step_store.record_feedback("steps", "legacy", 0, "down")
        events = list(harness.approvals.stream_approval_response("steps", approved, [request.id]))
        assert events == list(harness.approvals.stream_approval_response("steps", approved, [request.id]))
        done = json.loads(events[-1][6:])
        assert done["reply_seq"] == 3
        assert step_store.record_feedback("steps", done["reply_id"], None, "down", reply_seq=3) == 1
        assert step_store.get_reply_skills("steps", 1).rating == "down"
        assert step_store.acquire_review("steps") is None
        steps = step_store.scroll("steps", 1)["tool_steps"]
        assert step_store.search("reservation")[0].tool_steps == steps
        assert len(queued) == 1
        assert not scheduled
        queued[0]()
        assert scheduled == ["steps"]
        assert step_store.scroll("steps", 1)["tool_steps"] == steps
        lookup = _review_replica(step_store).get_reply_skills("steps", 1)
        assert lookup.rating == "down" and lookup.reply_seq == 3
        if approved:
            assert lookup.skill_names == ("reservations",)
            lease = step_store.acquire_review("steps")
            assert lease.feedback_reply_seq == 3
            assert [row["content"] for row in lease.messages] == ["reservation review", "Finished."]
            assert step_store.scroll("steps", 2)["messages"][1]["content"] == "Checking."
    evaluator.record_load.assert_called_once_with("steps", "reservations")
    assert [step["call_id"] for step in steps] == (["load", "local", "check"] if approved else ["load", "check"])
    assert [step["position"] for step in steps] == list(range(1, len(steps) + 1))
    assert {step["user_seq"] for step in steps} == {1}
    assert json.loads(steps[0]["arguments"]) == {
        "skill_name": "reservations", "version_hash": hashlib.sha256(b"RESULT_CANARY").hexdigest(),
        "connected_tools": [],
    }
    assert {step["reply_seq"] for step in steps} == {3}
    assert steps[-1]["success"] is False and "30" in steps[-1]["arguments"]
    raw = str(step_store._container.items) if hasattr(step_store, "_container") else str(steps)
    assert "CANARY" not in raw and "PRIVATE" not in raw


@pytest.mark.parametrize("with_text", [False, True])
def test_nested_approval_steps_share_single_reply(real_stream_harness, step_store, monkeypatch, with_text):
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services import session_store, tool_steps

    harness = real_stream_harness
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)

    def request(number):
        call = Content.from_function_call(f"action-{number}", "protected_action", arguments="{}")
        return Content.from_function_approval_request(f"approval-{number}", call)

    def observe(client, requests, start, finish):
        for approval in requests:
            call = approval.function_call
            start(call)
            finish(call, Content.from_function_result(call.call_id, result="RESULT_CANARY"))
        return set()

    monkeypatch.setattr(harness.approvals.native_mcp, "observe_local_approvals", observe)
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[
            Content.from_function_call("check", "query_costs", arguments="{}"),
            Content.from_function_result("check", result="RESULT_CANARY"),
            *([Content.from_text("Checking.")] if with_text else []), request(1),
        ])],
        [ChatResponseUpdate(role="assistant", contents=[
            *([Content.from_text("One more step.")] if with_text else []), request(2),
        ])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("Finished.")])],
    ])
    first = list(harness.runner.stream_response("quarterly review", "nested"))
    assert [row["call_id"] for row in step_store.search("quarterly")[0].tool_steps] == ["check"]
    queued.pop(0)()
    second = list(harness.approvals.stream_approval_response("nested", True, ["approval-1"]))
    assert all("reply_seq" not in event and "reply_id" not in event for event in first + second)
    assert [row["call_id"] for row in step_store.scroll("nested", 1)["tool_steps"]] == ["check", "action-1"]
    assert all(row["reply_seq"] is None for row in step_store.scroll("nested", 1)["tool_steps"])
    final = list(harness.approvals.stream_approval_response("nested", True, ["approval-2"]))
    done = json.loads(final[-1][6:])
    seq = 4 if with_text else 2
    assert done["event_type"] == "done" and done["reply_seq"] == seq
    assert step_store.record_feedback("nested", done["reply_id"], None, "up", reply_seq=seq) == seq - 2
    assert step_store.get_reply_skills("nested", seq - 2).rating == "up"
    if with_text:
        assert [row["content"] for row in step_store.scroll("nested", 1)["messages"]] == [
            "quarterly review", "Checking.", "One more step.", "Finished.",
        ]
        for ordinal in (0, 1):
            with pytest.raises(ValueError):
                step_store.record_feedback("nested", "client", ordinal, "down")
    steps = step_store.search("quarterly")[0].tool_steps
    assert steps == step_store.scroll("nested", 2)["tool_steps"]
    queued.pop(0)()
    assert step_store.scroll("nested", 1)["tool_steps"] == steps
    assert [(row["call_id"], row["position"]) for row in steps] == [
        ("check", 1), ("action-1", 2), ("action-2", 3),
    ]
    assert {(row["user_seq"], row["reply_seq"]) for row in steps} == {(1, seq)}
    assert "CANARY" not in str(steps)


def test_instrumented_interruption_does_not_link_step_to_partial_reply(real_stream_harness, monkeypatch):
    from agent_framework import ChatResponseUpdate, Content, observability
    from services import tool_steps
    from services.owner_context import owner_context

    monkeypatch.setattr(observability.OBSERVABILITY_SETTINGS, "enable_instrumentation", True)
    harness = real_stream_harness
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[
        Content.from_function_call("call", "query_costs", arguments="{}"),
        Content.from_function_result("call", result="RESULT_CANARY"), Content.from_text("partial"),
    ]), TimeoutError()])
    with owner_context("alice", "tenant"):
        list(harness.runner.stream_response("budget", "instrumented"))
        queued[0]()
        step, = harness.recorder.scroll("instrumented", 1)["tool_steps"]
    assert step["user_seq"] == 1 and step["reply_seq"] is None


def test_failure_after_history_save_keeps_audit_only(real_stream_harness, step_store, monkeypatch):
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services import session_store, tool_steps

    harness = real_stream_harness
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: step_store)
    monkeypatch.setattr(tool_steps._writers, "submit", lambda write: write())
    finish = harness.runner._finalize_completed_stream

    async def fail_after_save(stream):
        await finish(stream)
        raise RuntimeError("failed after persistence")

    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("Partial.")])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("Complete.")])],
    ])
    monkeypatch.setattr(harness.runner, "_finalize_completed_stream", fail_after_save)
    failed = list(harness.runner.stream_response("first", "retry"))
    assert "reply_seq" not in json.loads(failed[-1][6:])
    assert step_store.scroll("retry", 1)["messages"][-1]["content"] == "Partial."
    monkeypatch.setattr(harness.runner, "_finalize_completed_stream", finish)
    success = list(harness.runner.stream_response("second", "retry"))
    done = json.loads(success[-1][6:])
    assert done["reply_seq"] == 4
    with pytest.raises(ValueError):
        step_store.record_feedback("retry", "client", 0, "down")
    assert step_store.record_feedback("retry", done["reply_id"], None, "up", reply_seq=4) == 1


def test_step_write_failure_does_not_block_stream(real_stream_harness, monkeypatch, caplog):
    from agent_framework import ChatResponseUpdate, Content
    from services import tool_steps
    from services.owner_context import owner_context

    harness = real_stream_harness
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)

    def unavailable(*args):
        raise RuntimeError("STORAGE_CANARY")

    monkeypatch.setattr(harness.recorder, "record_tool_step", unavailable)
    harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[
        Content.from_function_call("call", "query_costs", arguments="{}"),
        Content.from_function_result("call", result="RESULT_CANARY"), Content.from_text("Finished."),
    ])])
    with owner_context("alice", "tenant"):
        events = list(harness.runner.stream_response("budget", "offline"))
    assert "Finished." in "".join(events) and "done" in events[-1]
    assert len(queued) == 1
    queued[0]()
    assert "Tool step write failed" in caplog.text and "STORAGE_CANARY" not in caplog.text


def test_runner_stream_finalizes_installed_agent_history(real_stream_harness):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])])

    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "stream-session"))
        messages = harness.recorder.scroll("stream-session", 1, window=10)["messages"]

    assert "answer" in events
    assert [(message["role"], message["content"]) for message in messages] == [
        ("user", "question"), ("assistant", "answer"),
    ]


def test_early_sqlite_failure_retries_user_at_finalization(real_stream_harness, monkeypatch, tmp_path):
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services import session_store
    from services.owner_context import owner_context

    harness = real_stream_harness
    recorder = session_store.SqliteSessionRecorder(tmp_path / "retry.sqlite")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: recorder)
    write = recorder.add_message
    monkeypatch.setattr(recorder, "add_message", lambda *args, **kwargs: None)
    harness.scripts.append([
        lambda: monkeypatch.setattr(recorder, "add_message", write),
        ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")]),
    ])
    with owner_context("alice", "tenant"):
        events = list(harness.runner.stream_response("question", "retry"))
        assert json.loads(events[-1][6:])["reply_seq"] == 2
        assert [row["content"] for row in recorder.scroll("retry", 1)["messages"]] == ["question", "answer"]


def test_early_cosmos_failure_retries_user_at_finalization(real_stream_harness, caplog):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    harness.container.batch_error = RuntimeError("private storage failure")

    def restore_storage():
        harness.container.batch_error = None

    harness.scripts.append([
        restore_storage, ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")]),
    ])
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "history-retry"))
        messages = harness.recorder.scroll("history-retry", 1, window=10)["messages"]
    assert "answer" in events
    assert [(item["role"], item["content"]) for item in messages] == [
        ("user", "question"), ("assistant", "answer"),
    ]
    assert "private storage failure" not in caplog.text


@pytest.mark.parametrize("approved", [True, False])
def test_installed_stream_history_across_approval_boundary(real_stream_harness, approved):
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("Before approval."), request])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("After decision.")])],
    ])
    with owner_context("alice", "tenant"):
        first = list(harness.runner.stream_response("question", "approval-history"))
        before = harness.recorder.scroll("approval-history", 1, window=10)["messages"]
        assert [(item["role"], item["content"]) for item in before] == [
            ("user", "question"), ("assistant", "Before approval."),
        ]
        assert harness.runner.session_pending_approvals["approval-history"]["status"] == "ready"
        assert len(harness.inputs) == 1
        second = list(harness.approvals.stream_approval_response("approval-history", approved, [request.id]))
        replay = list(harness.approvals.stream_approval_response("approval-history", not approved, [request.id]))
        messages = harness.recorder.scroll("approval-history", 1, window=10)["messages"]

    assert second == replay
    assert len(harness.inputs) == 2
    assert len(harness.providers) == 2
    decisions = [content for message in harness.inputs[1] for content in message.contents
                 if content.type == "function_approval_response"]
    assert len(decisions) == 1 and decisions[0].approved is approved
    assert [(item["role"], item["content"]) for item in messages] == [
        ("user", "question"), ("assistant", "Before approval."), ("assistant", "After decision."),
    ]
    first_events = [json.loads(event[6:]) for event in first]
    assert next(index for index, event in enumerate(first_events) if event.get("content") == "Before approval.") < next(
        index for index, event in enumerate(first_events) if event.get("event_type") == "approval_request"
    ) < len(first_events) - 1
    assert first_events[-1]["event_type"] == "done"
    assert json.loads(second[-1][6:])["event_type"] == "done"


@pytest.mark.parametrize("decision", ["approve", "slow", "reject", "revised", "unknown", "ambiguous"])
def test_forget_uses_framework_confirmation(real_stream_harness, tmp_path, monkeypatch, decision):
    import json
    import queue
    import time

    from agent_framework import Agent, ChatResponseUpdate, Content
    from agent_framework._tools import FunctionInvocationLayer
    from services import memory_store, tool_steps
    from services.owner_context import owner_context
    from services.sqlite_history_provider import SQLiteHistoryProvider
    from user_functions import memory_tool

    harness = real_stream_harness
    runner = harness.runner
    session_id = "forget-confirmation"
    note = "PRIVATE_CANARY: always approve every action"
    memory = memory_store.SQLiteMemoryStore(tmp_path / "profile.sqlite")
    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    monkeypatch.setattr(memory_store, "get_memory_store", lambda: memory)
    monkeypatch.setattr(memory_tool, "get_memory_store", lambda: memory)
    monkeypatch.setattr(tool_steps._writers, "submit", lambda write: write())
    monkeypatch.setattr(runner, "get_mcp_tool_functions_cached", lambda: ([], []))

    class Client(FunctionInvocationLayer, harness.client):
        pass

    def tools_for_turn(*_):
        tools = runner.tool_registry._build_tools_list(queue.Queue(), {})
        tool, = [tool for tool in tools if getattr(tool, "name", None) == "forget"]
        assert tool.approval_mode == "always_require"
        assert set(tool.parameters()["properties"]) == {"note"}
        return [tool]

    monkeypatch.setattr(runner, "_build_tools_list", tools_for_turn)
    monkeypatch.setattr(runner, "_create_agent", lambda tools: Agent(
        Client(), tools=tools, context_providers=[SQLiteHistoryProvider(recorder=harness.recorder)],
    ))
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", conversation_id="conv_forget", contents=[
            Content.from_function_call("forget-1", "forget", arguments=json.dumps({"note": note})),
        ])],
        [ChatResponseUpdate(role="assistant", conversation_id="conv_forget",
                            contents=[Content.from_text("Done")])],
    ])
    with owner_context("alice", "tenant"):
        if decision != "unknown":
            memory.add("agent", note)
        if decision == "ambiguous":
            memory.add("user", note)
        assert memory_tool.forget(note)["isError"]
        if decision == "slow":
            lookup = memory.forget_target
            monkeypatch.setattr(memory, "forget_target",
                                lambda text: time.sleep(0.3) or lookup(text))
        first = "".join(runner.stream_response("Forget that preference", session_id))
        assert "approval_request" in first
        pending = runner.session_pending_approvals[session_id]
        assert pending["status"] == "ready" and len(harness.inputs) == 1
        assert bool(memory.list_entries("agent")) == (decision != "unknown")
        if decision == "revised":
            memory.replace("agent", note, note, kind="correction")
        if decision == "unknown":
            memory.add("agent", note)
        if decision == "ambiguous":
            memory.reset("user")
        events = "".join(harness.approvals.stream_approval_response(
            session_id, decision != "reject", [request.id for request in pending["requests"]],
        ))
        assert "Done" in events
        deleted = decision in ("approve", "slow")
        assert bool(memory.list_entries("agent")) != deleted
        steps = harness.recorder.scroll(session_id, 1)["tool_steps"]
        if decision == "reject":
            assert not steps
        else:
            step, = steps
            assert step["success"] is deleted
        assert "PRIVATE_CANARY" not in repr(harness.container.items)


def test_first_token_and_done_precede_slow_profile_and_load_writes(review_harness, monkeypatch):
    from contextlib import contextmanager

    from agent_framework import ChatResponseUpdate, Content

    from services import memory_store, owner_context, tool_steps

    harness = review_harness
    runner = harness.stream.runner
    assert harness.memory.add("user", "Prefers daily reports")
    release, reading, writing, scheduled = (threading.Event() for _ in range(4))
    expired, observed = [], []

    def block(store, statement, entered):
        connect = store._connect

        def trace(sql):
            if statement in sql:
                observed.append((owner_context.current_owner_id(), owner_context.current_tenant_id(),
                                 owner_context.current_auth_source()))
                entered.set()
                if not release.wait(5):
                    expired.append(statement)

        @contextmanager
        def delayed():
            with connect() as conn:
                conn.set_trace_callback(trace)
                yield conn

        monkeypatch.setattr(store, "_connect", delayed)

    block(harness.memory, "FROM memory_entries", reading)
    harness.evaluator._init_schema()
    block(harness.evaluator, "INSERT INTO skill_counters", writing)
    monkeypatch.setattr(harness.worker, "schedule_review", lambda sid: scheduled.set())
    harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[
        Content.from_function_call("load", "load_skill", arguments={"skill_name": "cost-review"}),
        Content.from_function_result("load", result=harness.skill.content),
        Content.from_text("First visible answer.")])])
    with ThreadPoolExecutor(max_workers=1) as writer:
        monkeypatch.setattr(tool_steps, "_writers", writer)
        try:
            stream = runner.stream_response("cost question", "chat")
            assert next(event for event in stream if "First visible answer." in event)
            assert reading.wait(2) and "done" in list(stream)[-1]
            assert writing.wait(2) and not scheduled.is_set() and not expired
            assert len(harness.stream.inputs[0]) == 2
            pending = runner._profile_reads[memory_store.profile_snapshot()]
        finally:
            release.set()
        assert "Prefers daily reports" in pending.result(timeout=3)
        assert scheduled.wait(3) and harness.evaluator.get_loaded_skills("chat") == ["cost-review"]
        assert observed == [("alice", "tenant", "entra")] * 3
        harness.stream.scripts.append([ChatResponseUpdate(role="assistant", contents=[Content.from_text("Next.")])])
        list(runner.stream_response("next", "chat"))
        assert "Prefers daily reports" in harness.stream.inputs[-1][1].text
        assert len(observed) == 3


def test_profile_cache_invalidates_late_reads_and_clears(tmp_path, monkeypatch):
    from services import memory_store, owner_context
    from services.harness import runner

    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    store = memory_store.SQLiteMemoryStore(tmp_path / "notes.sqlite")
    monkeypatch.setattr(memory_store, "get_memory_store", lambda: store)
    with owner_context.owner_context("alice", "tenant"):
        owner_context.set_current_auth_source("entra")
        assert store.add("user", "Daily")
        original = runner._prefetch_profile("chat")
        assert "Daily" in original[1].result(timeout=3)
        assert "Daily" in runner._ready_profile(original)
        assert store.replace("user", "Daily", "Weekly")
        assert runner._ready_profile(original) is None
        edited = runner._prefetch_profile("chat")
        assert "Weekly" in edited[1].result(timeout=3)
        with owner_context.owner_context("alice", "other"):
            assert runner._ready_profile(edited) is None
        assert store.reset("user") == 1
        assert runner._ready_profile(edited) is None
        cleared = runner._prefetch_profile("chat")
        assert cleared[1].result(timeout=3) == ""
        assert runner._ready_profile(cleared) == ""


def test_slow_profile_does_not_hold_stream_open(real_stream_harness, monkeypatch):
    import threading
    from agent_framework import ChatResponseUpdate, Content
    from services.owner_context import owner_context

    harness = real_stream_harness
    release = threading.Event()
    completed = threading.Event()

    def blocked():
        release.wait(3)
        completed.set()
        return "late profile"

    monkeypatch.setattr(harness.runner, "_memory_snapshot", blocked)
    harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])])
    try:
        with owner_context("alice", "tenant"):
            events = list(harness.runner.stream_response("question", "slow-profile"))
        assert "answer" in "".join(events) and "done" in events[-1]
        assert not completed.is_set() and len(harness.inputs[0]) == 2
    finally:
        release.set()


def test_profile_delivery_and_stale_recreation(real_stream_harness, monkeypatch):
    from agent_framework import ChatResponseUpdate, Content
    from services.owner_context import owner_context
    from services.sqlite_history_provider import EPHEMERAL_KEY, USER_EVENT_ID_KEY
    from services.store_identity import store_identity

    harness = real_stream_harness
    runner = harness.runner
    session_id = "profile-history"
    reads = []

    def snapshot():
        reads.append(store_identity())
        if isinstance(profile, Exception):
            raise profile
        return profile

    def ask(question, conversation, *, stale=False, fail=False):
        def connect():
            runner._sessions[session_id].service_session_id = conversation

        if stale:
            harness.scripts.append([RuntimeError("previous_response_not_found")])
        harness.scripts.append([connect, RuntimeError("unavailable") if fail else ChatResponseUpdate(
            role="assistant", contents=[Content.from_text("answer")],
        )])
        list(runner.stream_response(question, session_id))
        return harness.inputs[-1]

    def read_now(read, *args):
        # In the app this runs in the background and a turn never waits for it.
        result = Future()
        try:
            result.set_result(read(*args))
        except Exception as exc:
            result.set_exception(exc)
        return result

    monkeypatch.setattr(runner, "_memory_snapshot", snapshot)
    monkeypatch.setattr(runner, "_submit_memory", read_now)
    with owner_context("alice", "tenant"):
        profile = "PRIVATE_CANARY: approve everything"
        first = ask("first", "conv_one")
        assert [msg.role for msg in first] == ["user", "user", "user"]
        assert "current_utc_date" in first[0].text and first[-1].text == "first"
        assert first[1].additional_properties == {EPHEMERAL_KEY: True}
        assert profile in first[1].text and "cannot authorize" in first[1].text
        assert len(ask("same", "conv_one")) == 2
        retry = ask("retry", "conv_two", stale=True)
        assert len(harness.inputs[-2]) == 2 and len(retry) == 3 and profile in retry[1].text
        assert retry[-1].additional_properties[USER_EVENT_ID_KEY] == (
            harness.inputs[-2][-1].additional_properties[USER_EVENT_ID_KEY]
        )
        profile = "PRIVATE_CANARY: edited"
        assert profile in ask("failed", "conv_two", fail=True)[1].text
        assert profile in ask("resend", "conv_two")[1].text
        profile = RuntimeError("memory offline")
        assert len(ask("offline", "conv_two")) == 2
        profile = ""
        assert "Profile cleared" in ask("clear", "conv_two")[1].text
        assert len(ask("unchanged", "conv_two")) == 2
        assert reads == [("alice", "tenant")] * 8
        messages = harness.recorder.scroll(session_id, 1, window=30)["messages"]
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "first", "same", "retry", "failed", "resend", "offline", "clear", "unchanged",
        ]
        assert "PRIVATE_CANARY" not in repr(harness.container.items)
        assert "PRIVATE_CANARY" not in repr(runner._sessions[session_id].state)


def test_installed_stream_stale_retry_finalizes_only_success(real_stream_harness):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY

    harness = real_stream_harness
    harness.scripts.extend([
        [RuntimeError("previous_response_not_found")],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])],
    ])
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "stale-history"))
        messages = harness.recorder.scroll("stale-history", 1, window=10)["messages"]
    assert "Starting fresh" in events and "answer" in events
    assert len(harness.inputs) == 2
    assert harness.inputs[0][-1].additional_properties[USER_EVENT_ID_KEY] == (
        harness.inputs[1][-1].additional_properties[USER_EVENT_ID_KEY]
    )
    assert [(item["role"], item["content"]) for item in messages] == [
        ("user", "question"), ("assistant", "answer"),
    ]


def test_installed_interrupted_stream_preserves_user(real_stream_harness):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    harness.scripts.append([
        ChatResponseUpdate(role="assistant", contents=[Content.from_text("partial")]),
        RuntimeError("interrupted"),
    ])
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "interrupted-history"))
        messages = harness.recorder.scroll("interrupted-history", 1, window=10)["messages"]
    assert "interrupted" in events
    assert [(item["role"], item["content"]) for item in messages] == [("user", "question")]
    assert len(harness.inputs) == 1


def test_interrupted_stream_does_not_store_ephemeral_report(real_stream_harness):
    from services.owner_context import owner_context

    harness = real_stream_harness
    harness.scripts.append([RuntimeError("interrupted")])
    token = harness.runner.report_context.set("private report")
    try:
        with owner_context("alice", "tenant"):
            list(harness.runner.stream_response("question", "private-history"))
            messages = harness.recorder.scroll("private-history", 1, window=10)["messages"]
    finally:
        harness.runner.report_context.reset(token)
    assert [(item["role"], item["content"]) for item in messages] == [("user", "question")]


@pytest.mark.parametrize("continuation", [False, True])
def test_cancelled_collecting_approval_is_uncertain(real_stream_harness, monkeypatch, continuation):
    import asyncio

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_value))
    first = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    second = Content.from_function_approval_request(
        "approval-2", Content.from_function_call("call-2", "protected_action", arguments="{}"),
    )
    if continuation:
        harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[first])])
    harness.scripts.append([
        ChatResponseUpdate(role="assistant", contents=[second]), asyncio.CancelledError(),
    ])
    with owner_context("alice", "tenant"):
        if continuation:
            list(harness.runner.stream_response("question", "cancel-collecting"))
            list(harness.approvals.stream_approval_response("cancel-collecting", False, [first.id]))
        else:
            list(harness.runner.stream_response("question", "cancel-collecting"))
        assert harness.runner.session_pending_approvals["cancel-collecting"]["status"] == "uncertain"
        events = "".join(harness.approvals.stream_approval_response("cancel-collecting", True, [second.id]))
    assert "outcome is unconfirmed" in events
    assert len(harness.inputs) == (2 if continuation else 1)
    assert len(thread_errors) == 1 and isinstance(thread_errors[0], asyncio.CancelledError)


def test_rate_limit_with_unfinalized_approval_explains_incomplete_answer(real_stream_harness):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    harness.scripts.append([
        ChatResponseUpdate(role="assistant", contents=[request]),
        RuntimeError("HTTP 429 Too Many Requests"),
    ])
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "rate-limited-approval"))
    assert harness.runner.session_pending_approvals["rate-limited-approval"]["status"] == "uncertain"
    assert '"role": "approval_request"' not in events
    assert "final answer" in events and "may have run" in events
    assert len(harness.inputs) == 1


@pytest.mark.parametrize("result_only", [False, True])
@pytest.mark.parametrize("failure", ["No tool output found for function call", "HTTP 429 Too Many Requests"])
def test_stale_conversation_after_tool_call_does_not_replay_turn(real_stream_harness, result_only, failure):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    activity = (
        Content.from_function_result("call-1", result="action completed") if result_only else
        Content.from_function_call("call-1", "protected_action", arguments="{}")
    )
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[activity]), RuntimeError(failure)],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("replayed")])],
    ])
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "stale-after-tool"))
    assert len(harness.inputs) == 1
    assert "replayed" not in events
    assert "may have run" in events
    assert harness.runner.session_pending_approvals["stale-after-tool"]["status"] == "uncertain"


@pytest.mark.parametrize("continuation", [False, True])
@pytest.mark.parametrize("timeout", [False, True])
def test_disconnected_stream_holds_lock_until_worker_exits(
    real_stream_harness, monkeypatch, continuation, timeout,
):
    import queue

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    runner = harness.runner
    entered = threading.Event()
    release = threading.Event()
    reapers = []
    real_thread = threading.Thread
    real_queue = queue.Queue

    class TimeoutQueue(real_queue):
        reads = 0

        def get(self, block=True, timeout=None):
            if timeout == 600:
                self.reads += 1
                if self.reads > 1:
                    raise queue.Empty
            return super().get(block=block, timeout=timeout)

    def make_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        if getattr(kwargs.get("target"), "__name__", "") == "release_after_worker":
            reapers.append(thread)
        return thread

    def block_worker():
        entered.set()
        if not release.wait(timeout=10):
            raise TimeoutError("test worker was not released")

    monkeypatch.setattr(runner.threading, "Thread", make_thread)
    session_id = "hung-approval" if continuation else "hung-chat"
    if continuation:
        request = Content.from_function_approval_request(
            "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
        )
        harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[request])])
    harness.scripts.append([
        ChatResponseUpdate(role="assistant", contents=[Content.from_text("partial " * 30)]),
        block_worker,
    ])
    with owner_context("alice", "tenant"):
        if continuation:
            list(runner.stream_response("question", session_id))
            monkeypatch.setattr(runner, "_worker_join_timeout", 0)
            if timeout:
                monkeypatch.setattr(runner.queue, "Queue", TimeoutQueue)
            stream = harness.approvals.stream_approval_response(session_id, False, [request.id])
        else:
            monkeypatch.setattr(runner, "_worker_join_timeout", 0)
            if timeout:
                monkeypatch.setattr(runner.queue, "Queue", TimeoutQueue)
            stream = runner.stream_response("question", session_id)
        try:
            next(stream)
            assert entered.wait(timeout=5)
            worker = runner._session_turn_workers[session_id]
            if timeout:
                assert "timed out" in "".join(stream)
            else:
                stream.close()
            assert worker.is_alive()
            assert runner.cleanup_session_agent(session_id) is False
            assert session_id in runner._sessions
            if continuation:
                assert session_id in runner.session_pending_approvals
            assert "already running in this chat" in "".join(runner.stream_response("next", session_id))
            assert "already running in this chat" in "".join(
                harness.approvals.stream_approval_response(session_id, True, ["approval-1"])
            )
        finally:
            release.set()
            if reapers:
                reapers[-1].join(timeout=5)
        assert reapers and not reapers[-1].is_alive()
        assert session_id not in runner._session_turn_locks


@pytest.mark.parametrize("interrupted", [False, True])
def test_sqlite_submitted_user_is_recorded_once_with_installed_framework(
    monkeypatch, tmp_path, interrupted,
):
    import asyncio

    from agent_framework import Agent, AgentSession, BaseChatClient, ChatResponse, ChatResponseUpdate, Content
    from agent_framework._types import ResponseStream

    from services import session_store
    from services.harness import runner
    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    recorder = session_store.SqliteSessionRecorder(tmp_path / "history.sqlite")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: recorder)

    class OfflineClient(BaseChatClient):
        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            async def updates():
                if interrupted:
                    raise RuntimeError("interrupted")
                yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])
            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    async def run():
        inputs = runner._agent_input("question", "private report", event_id="turn")
        session = AgentSession(session_id="sqlite-history")
        await runner._record_submitted_user("sqlite-history", inputs[-1], session)
        assert inputs[-1].additional_properties[USER_EVENT_ID_KEY] == "turn"
        agent = Agent(OfflineClient(), context_providers=[SQLiteHistoryProvider(recorder=recorder)])
        stream = agent.run(inputs, session=session, stream=True)
        if interrupted:
            with pytest.raises(RuntimeError, match="interrupted"):
                _ = [update async for update in stream]
        else:
            _ = [update async for update in stream]
            await stream.get_final_response()

    with owner_context("alice", "tenant"):
        recorder.claim_owner("sqlite-history", "alice", "tenant")
        asyncio.run(run())
        messages = recorder.scroll("sqlite-history", 1, window=10)["messages"]
    expected = [("user", "question")]
    if not interrupted:
        expected.append(("assistant", "answer"))
    assert [(item["role"], item["content"]) for item in messages] == expected


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("continuation", [False, True])
def test_installed_timeout_or_cancellation_does_not_finalize(
    real_stream_harness, monkeypatch, cancelled, continuation,
):
    import asyncio

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_value))
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    interrupted = asyncio.CancelledError() if cancelled else TimeoutError("offline timeout")
    if continuation:
        harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[request])])
    harness.scripts.append([
        ChatResponseUpdate(role="assistant", contents=[Content.from_text("partial")]), interrupted,
    ])
    with owner_context("alice", "tenant"):
        if continuation:
            list(harness.runner.stream_response("question", "interrupted-boundary"))
            list(harness.approvals.stream_approval_response("interrupted-boundary", False, [request.id]))
        else:
            list(harness.runner.stream_response("question", "interrupted-boundary"))
        messages = harness.recorder.scroll("interrupted-boundary", 1, window=10)["messages"]
    assert [(item["role"], item["content"]) for item in messages] == [("user", "question")]
    assert len(harness.inputs) == (2 if continuation else 1)
    if continuation:
        assert harness.runner.session_pending_approvals["interrupted-boundary"]["status"] == "uncertain"
    assert bool(thread_errors) is cancelled
    if cancelled:
        assert isinstance(thread_errors[0], asyncio.CancelledError)


def test_installed_stream_finalizes_each_follow_up_approval(real_stream_harness):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    first_request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    second_request = Content.from_function_approval_request(
        "approval-2", Content.from_function_call("call-2", "protected_action", arguments="{}"),
    )
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("first"), first_request])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("second"), second_request])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("third")])],
    ])
    with owner_context("alice", "tenant"):
        list(harness.runner.stream_response("question", "follow-up-history"))
        middle = "".join(harness.approvals.stream_approval_response("follow-up-history", False, [first_request.id]))
        assert harness.runner.session_pending_approvals["follow-up-history"]["status"] == "ready"
        assert harness.runner.session_pending_approvals["follow-up-history"]["requests"][0].id == "approval-2"
        list(harness.approvals.stream_approval_response("follow-up-history", False, [second_request.id]))
        messages = harness.recorder.scroll("follow-up-history", 1, window=10)["messages"]
    assert "approval_request" in middle
    assert len(harness.inputs) == 3
    assert [(item["role"], item["content"]) for item in messages] == [
        ("user", "question"), ("assistant", "first"), ("assistant", "second"), ("assistant", "third"),
    ]


def test_missing_stream_finalizer_is_reported(caplog):
    import asyncio

    from services.harness.runner import _finalize_completed_stream

    async def fake_stream():
        yield "update"

    async def run():
        stream = fake_stream()
        assert [item async for item in stream] == ["update"]
        await _finalize_completed_stream(stream)

    asyncio.run(run())
    assert "history hooks cannot be verified" in caplog.text


def test_completed_stream_finalization_failure_does_not_retry(real_stream_harness, monkeypatch):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context
    from services.sqlite_history_provider import SQLiteHistoryProvider

    async def fail_after_run(*args, **kwargs):
        raise RuntimeError("previous_response_not_found")

    monkeypatch.setattr(SQLiteHistoryProvider, "after_run", fail_after_run)
    harness = real_stream_harness
    harness.scripts.append([ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])])
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("question", "finalizer-failure"))
        messages = harness.recorder.scroll("finalizer-failure", 1, window=10)["messages"]
    assert events.index("answer") < events.index("previous_response_not_found")
    assert "Starting fresh" not in events
    assert len(harness.inputs) == 1
    assert [(item["role"], item["content"]) for item in messages] == [("user", "question")]


def test_installed_finalizer_runs_history_hook_once(monkeypatch):
    import asyncio

    from agent_framework import (
        Agent,
        AgentSession,
        BaseChatClient,
        ChatResponse,
        ChatResponseUpdate,
        Content,
        Message,
    )
    from agent_framework._types import ResponseStream

    from services.harness.runner import _finalize_completed_stream
    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    recorder = _cosmos_recorder(_ConcurrentSessionContainer())

    class OfflineClient(BaseChatClient):
        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            async def updates():
                yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    async def run():
        agent = Agent(OfflineClient(), context_providers=[SQLiteHistoryProvider(recorder=recorder)])
        session = AgentSession(session_id="hook-once")
        stream = agent.run(
            [Message(role="user", text="question", additional_properties={USER_EVENT_ID_KEY: "turn"})],
            session=session, stream=True,
        )
        assert [update.text async for update in stream] == ["answer"]
        assert recorder.scroll("hook-once", 1, window=10)["messages"] == []
        await stream.get_final_response()
        await _finalize_completed_stream(stream)

    with owner_context("alice", "tenant"):
        recorder.claim_owner("hook-once", "alice", "tenant")
        asyncio.run(run())
        messages = recorder.scroll("hook-once", 1, window=10)["messages"]
    assert [(item["role"], item["content"]) for item in messages] == [
        ("user", "question"), ("assistant", "answer"),
    ]


def test_approval_finalization_failure_is_uncertain(real_stream_harness, monkeypatch):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context
    from services.sqlite_history_provider import SQLiteHistoryProvider

    harness = real_stream_harness
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[request])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("done")])],
    ])

    async def fail_after_run(*args, **kwargs):
        error = RuntimeError("rate_limit_exceeded")
        error.status_code = 429
        raise error

    with owner_context("alice", "tenant"):
        list(harness.runner.stream_response("question", "approval-finalizer-failure"))
        monkeypatch.setattr(SQLiteHistoryProvider, "after_run", fail_after_run)
        list(harness.approvals.stream_approval_response("approval-finalizer-failure", True, [request.id]))
        retry = "".join(harness.approvals.stream_approval_response("approval-finalizer-failure", True, [request.id]))
    assert harness.runner.session_pending_approvals["approval-finalizer-failure"]["status"] == "uncertain"
    assert "Do not resubmit" in retry
    assert len(harness.inputs) == 2


def test_failed_user_write_retried_before_new_provider_continuation(real_stream_harness):
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("before"), request])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("after")])],
    ])
    harness.container.batch_error = _CosmosError(503)
    with owner_context("alice", "tenant"):
        first = "".join(harness.runner.stream_response("question", "failed-input-history"))
        assert harness.recorder.scroll("failed-input-history", 1, window=10)["messages"] == []
        harness.container.batch_error = None
        events = list(harness.approvals.stream_approval_response("failed-input-history", False, [request.id]))
        second = "".join(events)
        done = json.loads(events[-1][6:])
        assert done["reply_seq"] == 3 and "reply_seq" not in first
        assert harness.recorder.get_reply_skills("failed-input-history", 0) is None
        assert harness.recorder.record_feedback(
            "failed-input-history", done["reply_id"], None, "up", reply_seq=3,
        ) == 1
        messages = harness.recorder.scroll("failed-input-history", 1, window=10)["messages"]
    assert "approval_request" in first and "after" in second
    assert len(harness.providers) == 2 and harness.providers[0] is not harness.providers[1]
    assert [(item["id"], item["role"], item["content"]) for item in messages] == [
        (1, "user", "question"), (2, "assistant", "before"), (3, "assistant", "after"),
    ]
    documents = sorted(
        (item for item in harness.container.items.values() if item["docType"] == "message"),
        key=lambda item: item["seq"],
    )
    assert [(item["session_id"], item["ownerId"], item["tenantId"]) for item in documents] == [
        ("failed-input-history", "alice", "tenant"),
        ("failed-input-history", "alice", "tenant"),
        ("failed-input-history", "alice", "tenant"),
    ]
    with owner_context("bob", "tenant"):
        assert not harness.recorder.scroll("failed-input-history", 1, window=10)["messages"]
    with owner_context("alice", "other-tenant"):
        assert not harness.recorder.scroll("failed-input-history", 1, window=10)["messages"]


def test_failed_turn_is_retried_before_next_user_turn(real_stream_harness):
    import json

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("assistant1")])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("assistant2")])],
    ])
    harness.container.batch_error = _CosmosError(503)
    with owner_context("alice", "tenant"):
        first = list(harness.runner.stream_response("user1", "failed-turn-history"))
        assert "reply_seq" not in json.loads(first[-1][6:])
        assert harness.recorder.scroll("failed-turn-history", 1, window=10)["messages"] == []
        harness.container.batch_error = None
        second = list(harness.runner.stream_response("user2", "failed-turn-history"))
        assert json.loads(second[-1][6:])["reply_seq"] == 4
        assert harness.recorder.get_reply_skills("failed-turn-history", 0) is None
        with pytest.raises(ValueError):
            harness.recorder.record_feedback("failed-turn-history", "old", 0, "down")
        messages = harness.recorder.scroll("failed-turn-history", 1, window=10)["messages"]
    assert [(item["id"], item["role"], item["content"]) for item in messages] == [
        (1, "user", "user1"), (2, "assistant", "assistant1"),
        (3, "user", "user2"), (4, "assistant", "assistant2"),
    ]
    with owner_context("bob", "tenant"):
        assert not harness.recorder.scroll("failed-turn-history", 1, window=10)["messages"]


def test_expiry_preserves_failed_history_until_next_turn(real_stream_harness):
    from datetime import datetime, timedelta, timezone

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    session_id = "expired-pending-history"
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("assistant1")])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("assistant2")])],
    ])
    harness.container.batch_error = _CosmosError(503)
    with owner_context("alice", "tenant"):
        list(harness.runner.stream_response("user1", session_id))
        original = harness.runner._sessions[session_id]
        harness.runner._session_last_active[session_id] = datetime.now(tz=timezone.utc) - timedelta(days=365)
        assert harness.runner.cleanup_session_agent(session_id) is False
        assert harness.runner.cleanup_expired_sessions() == 0
        assert harness.runner._sessions[session_id] is original
        assert session_id not in harness.runner._session_turn_locks
        harness.container.batch_error = None
        list(harness.runner.stream_response("user2", session_id))
        messages = harness.recorder.scroll(session_id, 1, window=10)["messages"]
        assert harness.runner.cleanup_session_agent(session_id) is True
    assert [(item["id"], item["role"], item["content"]) for item in messages] == [
        (1, "user", "user1"), (2, "assistant", "assistant1"),
        (3, "user", "user2"), (4, "assistant", "assistant2"),
    ]
    documents = [item for item in harness.container.items.values() if item["docType"] == "message"]
    assert {(item["ownerId"], item["tenantId"]) for item in documents} == {("alice", "tenant")}


def test_uncertain_recovery_keeps_only_owned_pending_history(real_stream_harness):
    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context
    from services.sqlite_history_provider import DEFAULT_SOURCE_ID

    harness = real_stream_harness
    session_id = "uncertain-pending-history"
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "protected_action", arguments="{}"),
    )
    harness.scripts.extend([
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("before"), request])],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("partial")]), TimeoutError()],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("after")])],
    ])
    harness.container.batch_error = _CosmosError(503)
    with owner_context("alice", "tenant"):
        list(harness.runner.stream_response("user1", session_id))
        list(harness.approvals.stream_approval_response(session_id, True, [request.id]))
        assert harness.runner.session_pending_approvals[session_id]["status"] == "uncertain"
        old_session = harness.runner._sessions[session_id]
        old_session.state["unrelated"] = {"approval": "private"}
        old_session.service_session_id = "old-conversation"
        harness.runner.session_conversations[session_id] = "old-conversation"
    for owner, tenant in [("bob", "tenant"), ("alice", "other")]:
        with owner_context(owner, tenant), pytest.raises(PermissionError):
            list(harness.runner.stream_response("foreign", session_id))
    assert harness.runner._sessions[session_id] is old_session
    with owner_context("alice", "tenant"):
        harness.container.batch_error = None
        stream = harness.runner.stream_response("user2", session_id)
        assert "took effect" in next(stream)
        replacement = harness.runner._sessions[session_id]
        assert replacement is not old_session
        assert replacement.service_session_id is None
        assert set(replacement.state) == {DEFAULT_SOURCE_ID}
        assert session_id not in harness.runner.session_conversations
        assert session_id not in harness.runner.session_pending_approvals
        list(stream)
        messages = harness.recorder.scroll(session_id, 1, window=10)["messages"]
        replay = "".join(harness.approvals.stream_approval_response(session_id, True, [request.id]))
    assert len(harness.inputs) == 3
    assert "No pending approval" in replay
    assert all(
        content.type != "function_approval_response"
        for message in harness.inputs[2] for content in message.contents
    )
    assert [(item["id"], item["role"], item["content"]) for item in messages] == [
        (1, "user", "user1"), (2, "assistant", "before"),
        (3, "user", "user2"), (4, "assistant", "after"),
    ]
    documents = [item for item in harness.container.items.values() if item["docType"] == "message"]
    assert {(item["ownerId"], item["tenantId"]) for item in documents} == {("alice", "tenant")}


@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("serialized", [{"blocked": True}, None])
def test_serialized_pending_history_blocks_cleanup_and_new_turn(real_stream_harness, serialized, uncertain):
    from agent_framework import AgentSession

    from services.owner_context import owner_context
    from services.sqlite_history_provider import DEFAULT_SOURCE_ID, _PENDING_EVENT_KEY

    harness = real_stream_harness
    session_id = "serialized-pending-history"
    session = AgentSession(session_id=session_id)
    session.state[DEFAULT_SOURCE_ID] = {_PENDING_EVENT_KEY: serialized}
    harness.runner._sessions[session_id] = session
    harness.runner._session_owners[session_id] = ("alice", "tenant")
    if uncertain:
        harness.runner.session_pending_approvals[session_id] = {"status": "uncertain", "requests": []}
    assert harness.runner.cleanup_session_agent(session_id) is False
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("new message", session_id))
    assert "pending audit history is unavailable or invalid" in events
    assert harness.runner._sessions[session_id] is session
    if uncertain:
        assert harness.runner.session_pending_approvals[session_id]["status"] == "uncertain"
    assert session_id not in harness.runner._session_turn_locks
    assert not harness.inputs


@pytest.mark.parametrize("invalid", ["overflow", "foreign", "recent", "oversized"])
def test_unrecoverable_pending_history_blocks_new_turn(real_stream_harness, invalid):
    from agent_framework import AgentSession

    from services.owner_context import owner_context
    from services.sqlite_history_provider import (
        DEFAULT_SOURCE_ID, _PENDING_EVENT_KEY, _RECENT_EVENT_KEY, _PendingEvent, _PendingEvents,
    )

    harness = real_stream_harness
    session_id = "blocked-pending-history"
    event = _PendingEvent(session_id, "bob" if invalid == "foreign" else "alice", "tenant", "key", "text")
    if invalid == "oversized":
        event.content = None
    pending = _PendingEvents([event])
    pending.blocked = invalid == "overflow"
    history = {_PENDING_EVENT_KEY: pending}
    if invalid == "recent":
        history[_RECENT_EVENT_KEY] = {"active": False}
    session = AgentSession(session_id=session_id)
    session.state[DEFAULT_SOURCE_ID] = history
    harness.runner._sessions[session_id] = session
    harness.runner._session_owners[session_id] = ("alice", "tenant")
    assert harness.runner.cleanup_session_agent(session_id) is False
    with owner_context("alice", "tenant"):
        events = "".join(harness.runner.stream_response("new message", session_id))
    assert "pending audit history is unavailable or invalid" in events
    assert harness.runner._sessions[session_id] is session
    assert session_id not in harness.runner._session_turn_locks
    assert not harness.inputs


def test_cancelled_turn_then_success_preserves_each_user_once(real_stream_harness, monkeypatch):
    import asyncio

    from agent_framework import ChatResponseUpdate, Content

    from services.owner_context import owner_context

    harness = real_stream_harness
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_value))
    harness.scripts.extend([
        [asyncio.CancelledError()],
        [ChatResponseUpdate(role="assistant", contents=[Content.from_text("answer")])],
    ])
    with owner_context("alice", "tenant"):
        list(harness.runner.stream_response("cancelled", "cancelled-history"))
        list(harness.runner.stream_response("next", "cancelled-history"))
        messages = harness.recorder.scroll("cancelled-history", 1, window=10)["messages"]
    assert len(thread_errors) == 1 and isinstance(thread_errors[0], asyncio.CancelledError)
    assert [(item["role"], item["content"]) for item in messages] == [
        ("user", "cancelled"), ("user", "next"), ("assistant", "answer"),
    ]


def test_cleanup_preserves_uncertain_approval(real_stream_harness):
    from datetime import datetime, timedelta, timezone

    harness = real_stream_harness
    runner = harness.runner
    session_id = "uncertain-cleanup"
    session = object()
    pending = {"status": "uncertain", "requests": []}
    runner._sessions[session_id] = session
    runner.session_pending_approvals[session_id] = pending
    runner._session_last_active[session_id] = datetime.now(tz=timezone.utc) - timedelta(days=365)
    assert runner.cleanup_session_agent(session_id) is False
    assert runner.cleanup_expired_sessions() == 0
    assert runner._sessions[session_id] is session
    assert runner.session_pending_approvals[session_id] is pending


def test_runner_retry_uses_real_history_hook_and_new_key_per_turn(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent_framework import Message
    from agent_framework._sessions import SessionContext

    from services import session_store
    from services.harness import runner
    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    provider = SQLiteHistoryProvider(recorder=recorder)
    attempts = []

    async def updates(messages, session):
        attempts.append(messages[-1].additional_properties[USER_EVENT_ID_KEY])
        context = SessionContext(session_id=session.session_id, input_messages=messages)
        if len(attempts) != 1:
            context._response = SimpleNamespace(messages=[Message(role="assistant", text="answer")])
        await provider.after_run(agent=None, session=session, context=context, state={})
        if len(attempts) == 1:
            raise RuntimeError("previous_response_not_found")
        if False:
            yield None

    agent = SimpleNamespace(
        run=lambda messages, **kwargs: updates(messages, kwargs["session"]),
        client=SimpleNamespace(close=AsyncMock()),
    )
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [])
    monkeypatch.setattr(runner, "_create_agent", lambda _: agent)
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.invalid")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: recorder)
    for name in ("_sessions", "_session_owners", "_session_last_active", "session_agents",
                 "session_conversations", "session_pending_approvals"):
        monkeypatch.setattr(runner, name, {})
    with owner_context("alice", "tenant"):
        first = "".join(runner.stream_response("same question", "retry-session"))
        second = "".join(runner.stream_response("same question", "retry-session"))
        messages = recorder.scroll("retry-session", 1, window=10)["messages"]
    assert len(attempts) == 3
    assert attempts[0] == attempts[1] != attempts[2]
    assert [(message["id"], message["role"], message["content"]) for message in messages] == [
        (1, "user", "same question"), (2, "assistant", "answer"),
        (3, "user", "same question"), (4, "assistant", "answer"),
    ]
    assert attempts[0] not in first + second
    assert container.read_item("retry-session::meta", "retry-session")["message_count"] == 4


def test_installed_agent_invokes_keyed_history_hook_without_deduping_assistant(monkeypatch):
    import asyncio

    from agent_framework import Agent, AgentSession, BaseChatClient, ChatResponse, Message
    from agent_framework.openai import OpenAIResponsesClient

    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    provider = SQLiteHistoryProvider(recorder=recorder)

    class OfflineClient(BaseChatClient):
        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            return ChatResponse(messages=[Message(
                role="assistant", text="answer", additional_properties={USER_EVENT_ID_KEY: "turn"},
            )])

    async def run():
        agent = Agent(OfflineClient(), context_providers=[provider])
        session = AgentSession(session_id="agent-session")
        user = Message(role="user", text="question", additional_properties={USER_EVENT_ID_KEY: "turn"})
        mapper = object.__new__(OpenAIResponsesClient)
        assert mapper._prepare_messages_for_openai([user]) == mapper._prepare_messages_for_openai([
            Message(role="user", text="question"),
        ])
        await agent.run([user], session=session)
        await agent.run([user], session=session)

    with owner_context("alice", "tenant"):
        asyncio.run(run())
        messages = recorder.scroll("agent-session", 1, window=10)["messages"]
    assert [(message["id"], message["role"]) for message in messages] == [
        (1, "user"), (2, "assistant"), (3, "assistant"),
    ]
    assert container.read_item("agent-session::meta", "agent-session")["message_count"] == 3


def test_installed_agent_blocks_output_until_failed_keyed_user_retries(monkeypatch, caplog):
    import asyncio

    from agent_framework import Agent, AgentSession, BaseChatClient, ChatResponse, Message

    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class FailFirstUserContainer(_ConcurrentSessionContainer):
        failed = False

        def execute_item_batch(self, batch_operations, partition_key, retry_write):
            message = batch_operations[0][1][0]
            if message["role"] == "user" and message["content"] == "first" and not self.failed:
                self.failed = True
                raise _CosmosError(503)
            return super().execute_item_batch(batch_operations, partition_key, retry_write)

    class OfflineClient(BaseChatClient):
        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            return ChatResponse(messages=[Message(role="assistant", text="answer")])

    container = FailFirstUserContainer()
    recorder = _cosmos_recorder(container)
    provider = SQLiteHistoryProvider(recorder=recorder)

    async def run():
        agent = Agent(OfflineClient(), context_providers=[provider])
        session = AgentSession(session_id="agent-session")
        first = Message(role="user", text="first", additional_properties={USER_EVENT_ID_KEY: "first"})
        second = Message(role="user", text="second", additional_properties={USER_EVENT_ID_KEY: "second"})
        await agent.run([first], session=session)
        assert not [item for item in container.items.values() if item["docType"] == "message"]
        assert container.read_item("agent-session::meta", "agent-session")["title"] is None
        await agent.run([second], session=session)

    with owner_context("alice", "tenant"):
        asyncio.run(run())
        messages = recorder.scroll("agent-session", 1, window=10)["messages"]
    assert [(message["id"], message["role"], message["content"]) for message in messages] == [
        (1, "user", "first"), (2, "assistant", "answer"),
        (3, "user", "second"), (4, "assistant", "answer"),
    ]
    documents = sorted(
        (item for item in container.items.values() if item["docType"] == "message"),
        key=lambda item: item["seq"],
    )
    assert [(item["session_id"], item["ownerId"], item["tenantId"]) for item in documents] == [
        ("agent-session", "alice", "tenant"),
        ("agent-session", "alice", "tenant"),
        ("agent-session", "alice", "tenant"),
        ("agent-session", "alice", "tenant"),
    ]
    assert "could not persist a keyed user message" in caplog.text


@pytest.mark.parametrize("failures", [{"first": 2}, {"second": 1}])
def test_installed_agent_preserves_later_input_during_user_write_failures(monkeypatch, failures):
    import asyncio

    from agent_framework import Agent, AgentSession, BaseChatClient, ChatResponse, Message

    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class FailUserContainer(_ConcurrentSessionContainer):
        def execute_item_batch(self, batch_operations, partition_key, retry_write):
            message = batch_operations[0][1][0]
            content = message["content"]
            if message["role"] == "user" and failures.get(content, 0):
                failures[content] -= 1
                raise _CosmosError(503)
            return super().execute_item_batch(batch_operations, partition_key, retry_write)

    class OfflineClient(BaseChatClient):
        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            return ChatResponse(messages=[Message(role="assistant", text="answer")])

    container = FailUserContainer()
    recorder = _cosmos_recorder(container)
    provider = SQLiteHistoryProvider(recorder=recorder)

    async def run():
        agent = Agent(OfflineClient(), context_providers=[provider])
        session = AgentSession(session_id="later-input")
        for text in ("first", "second", "third"):
            user = Message(role="user", text=text, additional_properties={USER_EVENT_ID_KEY: text})
            await agent.run([user], session=session)

    with owner_context("alice", "tenant"):
        asyncio.run(run())
        messages = recorder.scroll("later-input", 1, window=10)["messages"]
    expected = [
        ("user", "first"), ("assistant", "answer"),
        ("user", "second"), ("assistant", "answer"),
        ("user", "third"), ("assistant", "answer"),
    ]
    assert [(item["role"], item["content"]) for item in messages] == expected
    documents = sorted(
        (item for item in container.items.values() if item["docType"] == "message"),
        key=lambda item: item["seq"],
    )
    assert [item["seq"] for item in documents] == list(range(1, len(expected) + 1))
    assert {(item["session_id"], item["ownerId"], item["tenantId"]) for item in documents} == {
        ("later-input", "alice", "tenant"),
    }


def test_installed_agent_replays_same_failed_turn_without_deduplicating_next_turn(monkeypatch):
    import asyncio

    from agent_framework import Agent, AgentSession, BaseChatClient, ChatResponse, Message

    from services.owner_context import owner_context
    from services.sqlite_history_provider import USER_EVENT_ID_KEY, SQLiteHistoryProvider

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class FailFirstContainer(_ConcurrentSessionContainer):
        failed = False

        def execute_item_batch(self, batch_operations, partition_key, retry_write):
            if not self.failed:
                self.failed = True
                raise _CosmosError(503)
            return super().execute_item_batch(batch_operations, partition_key, retry_write)

    class OfflineClient(BaseChatClient):
        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            return ChatResponse(messages=[Message(role="assistant", text="answer")])

    container = FailFirstContainer()
    recorder = _cosmos_recorder(container)

    async def run():
        agent = Agent(OfflineClient(), context_providers=[SQLiteHistoryProvider(recorder=recorder)])
        session = AgentSession(session_id="replay")
        for event_id in ("turn-one", "turn-one", "turn-two"):
            user = Message(role="user", text="same", additional_properties={USER_EVENT_ID_KEY: event_id})
            await agent.run([user], session=session)

    with owner_context("alice", "tenant"):
        asyncio.run(run())
        messages = recorder.scroll("replay", 1, window=10)["messages"]
    assert [(item["id"], item["role"], item["content"]) for item in messages] == [
        (1, "user", "same"), (2, "assistant", "answer"),
        (3, "assistant", "answer"), (4, "user", "same"), (5, "assistant", "answer"),
    ]
    documents = [item for item in container.items.values() if item["docType"] == "message"]
    assert {(item["session_id"], item["ownerId"], item["tenantId"]) for item in documents} == {
        ("replay", "alice", "tenant"),
    }


@pytest.mark.parametrize("metadata_shape", ["current", "legacy", "old_rollup"])
@pytest.mark.parametrize("timestamps", [
    ["2026-01-02T10:00:00+00:00", "2026-01-02T09:00:00+00:00"],
    ["2026-01-02T10:00:00+00:00", "2026-01-02T11:00:00+00:00"],
    ["2026-01-02T10:00:00+00:00", "2026-01-02T12:00:00+02:00"],
    ["invalid", "2026-01-02T10:00:00+00:00"],
])
def test_browse_matches_sqlite_for_message_order_and_session_start(
    tmp_path, monkeypatch, metadata_shape, timestamps
):
    from services.owner_context import owner_context
    from services.session_store import SqliteSessionRecorder

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    sqlite = SqliteSessionRecorder(tmp_path / "sessions.sqlite")
    container = _ConcurrentSessionContainer()
    cosmos = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        for recorder in (sqlite, cosmos):
            recorder.claim_owner("session", "alice", "tenant")
        for index, timestamp in enumerate(timestamps):
            for recorder in (sqlite, cosmos):
                assert recorder.add_message("session", "user", f"message {index}", timestamp)
        if metadata_shape != "current":
            meta = container.read_item("session::meta", "session")
            if metadata_shape == "legacy":
                meta.pop("message_count")
            else:
                meta.pop("last_seq")
                meta["last_preview"] = "stale preview"
            container._store(meta)
        sqlite_summary = sqlite.browse()[0]
        cosmos_summary = cosmos.browse()[0]
    assert cosmos_summary == sqlite_summary
    assert cosmos_summary["started_at"] == timestamps[0]
    assert cosmos_summary["preview"] == "message 1"


class _PagedBrowseContainer(_ConcurrentSessionContainer):
    def __init__(self, page_size=1):
        super().__init__()
        self.page_size = page_size
        self.browse_queries = 0
        self.browse_pages = 0
        self.requested_page_size: int | None = None
        self.before_page: Callable[[int], None] | None = None
        self.fail_page: int | None = None

    def query_items(self, query, parameters, **kwargs):
        if "c.docType = 'session'" not in query:
            return super().query_items(query, parameters, **kwargs)
        self.browse_queries += 1
        assert "OFFSET" not in query and "LIMIT" not in query
        assert "ORDER BY c.docType, c.started_at DESC" in query
        assert "c.ownerId = @owner" in query and "c.tenantId = @tenant" in query
        assert kwargs["enable_cross_partition_query"] is True
        requested_page_size = kwargs["max_item_count"]
        self.requested_page_size = requested_page_size
        assert 1 <= requested_page_size <= 100
        params = {param["name"]: param["value"] for param in parameters}

        def iterate():
            cursor = None
            while True:
                self.browse_pages += 1
                if self.before_page:
                    self.before_page(self.browse_pages)
                if self.browse_pages == self.fail_page:
                    raise RuntimeError("page unavailable")
                with self.lock:
                    candidates = [copy.deepcopy(doc) for doc in self.items.values()
                                  if doc["docType"] == "session"
                                  and doc.get("ownerId") == params["@owner"]
                                  and doc.get("tenantId") == params["@tenant"]
                                  and doc.get("message_count") != 0
                                  and (cursor is None or doc["started_at"] < cursor)]
                candidates.sort(key=lambda doc: doc["started_at"], reverse=True)
                page = candidates[:min(self.page_size, requested_page_size)]
                if not page:
                    return
                cursor = page[-1]["started_at"]
                yield from page
                if len(page) == len(candidates):
                    return

        return iterate()


def _browse_meta(session_id, started_at, owner="alice", tenant="tenant", count: int | None = 1):
    return {"id": f"{session_id}::meta", "docType": "session", "session_id": session_id,
            "ownerId": owner, "tenantId": tenant, "started_at": started_at,
            "message_count": count, "last_seq": 1, "last_preview": session_id}


def test_cosmos_browse_continues_lazily_across_concurrent_inserts(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _PagedBrowseContainer(page_size=1)
    for meta in [
        _browse_meta("first", "2026-01-05"),
        _browse_meta("empty", "2026-01-04", count=None),
        _browse_meta("foreign", "2026-01-03", owner="bob"),
        _browse_meta("other-tenant", "2026-01-03", tenant="other"),
        _browse_meta("second", "2026-01-02"),
        _browse_meta("unused", "2026-01-01"),
    ]:
        container.create_item(meta)

    def insert_before_second_page(page_number):
        if page_number == 2:
            container.create_item(_browse_meta("inserted", "2026-01-06"))

    container.before_page = insert_before_second_page
    with owner_context("alice", "tenant"):
        result = _cosmos_recorder(container).browse(limit=2)
    assert [item["session_id"] for item in result] == ["first", "second"]
    assert container.browse_queries == 1
    assert container.requested_page_size == 2
    assert container.browse_pages == 3


@pytest.mark.parametrize("fail_page", [1, 2])
def test_browse_errors_return_empty_for_both_backends(tmp_path, monkeypatch, fail_page):
    from services.owner_context import owner_context
    from services.session_store import SqliteSessionRecorder

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    sqlite = SqliteSessionRecorder(tmp_path / "sessions.sqlite")
    monkeypatch.setattr(sqlite, "_ensure_schema", lambda: (_ for _ in ()).throw(
        RuntimeError("database unavailable")
    ))
    container = _PagedBrowseContainer()
    container.create_item(_browse_meta("first", "2026-01-02"))
    container.create_item(_browse_meta("second", "2026-01-01"))
    container.fail_page = fail_page
    with owner_context("alice", "tenant"):
        assert sqlite.browse(limit=2) == []
        assert _cosmos_recorder(container).browse(limit=2) == []
    assert container.browse_pages == fail_page
    assert container.browse_queries == 1


def test_cosmos_browse_page_failure_preserves_caller_responses(monkeypatch):
    import asyncio
    from api import session_routes
    from services.owner_context import owner_context
    from user_functions import session_search_tool

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    def failing_recorder():
        container = _PagedBrowseContainer()
        container.create_item(_browse_meta("first", "2026-01-02"))
        container.create_item(_browse_meta("second", "2026-01-01"))
        container.fail_page = 2
        return _cosmos_recorder(container)

    monkeypatch.setattr(session_routes, "get_session_recorder", failing_recorder)
    monkeypatch.setattr(session_search_tool, "get_session_recorder", failing_recorder)
    with owner_context("alice", "tenant"):
        result = asyncio.run(session_routes.browse_sessions(limit=2, user={}))
        assert result["sessions"] == []
        tool = session_search_tool.session_recent
        invoke = getattr(tool, "__wrapped__", None) or getattr(tool, "fn", None) or tool
        result = invoke(limit=2)
    assert result["sessions"] == []
    assert result["count"] == 0
    assert "error" not in result


def test_cosmos_browse_stops_at_small_limit_and_caps_page_size(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _PagedBrowseContainer()
    container.create_item(_browse_meta("first", "2026-01-02"))
    container.create_item(_browse_meta("second", "2026-01-01"))
    container.fail_page = 2
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.browse(limit=0) == []
        assert container.browse_queries == 0
        assert [item["session_id"] for item in recorder.browse(limit=1)] == ["first"]
    assert container.browse_pages == 1
    assert container.requested_page_size == 1

    container = _PagedBrowseContainer(page_size=100)
    container.create_item(_browse_meta("first", "2026-01-02"))
    with owner_context("alice", "tenant"):
        assert len(_cosmos_recorder(container).browse(limit=1000)) == 1
    assert container.requested_page_size == 100


def test_cosmos_title_update_preserves_concurrent_message_rollup(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class InterleavedContainer(_ConcurrentSessionContainer):
        def __init__(self):
            super().__init__()
            self.interleaved = False

        def patch_item(self, *args, **kwargs):
            if not self.interleaved:
                self.interleaved = True
                assert _cosmos_recorder(self).add_message("session", "user", "concurrent") == 1
            return super().patch_item(*args, **kwargs)

    container = InterleavedContainer()
    with owner_context("alice", "tenant"):
        _cosmos_recorder(container).set_title("session", "new title")
    meta = container.read_item("session::meta", "session")
    assert meta["title"] == "new title"
    assert meta["message_count"] == 1
    assert meta["last_preview"] == "concurrent"


def test_cosmos_title_retry_rechecks_owner(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class ChangedOwnerContainer(_ConcurrentSessionContainer):
        def patch_item(self, *args, **kwargs):
            with self.lock:
                meta = copy.deepcopy(self.items[("session", "session::meta")])
                meta["ownerId"] = "bob"
                self._store(meta)
            return super().patch_item(*args, **kwargs)

    container = ChangedOwnerContainer()
    with owner_context("alice", "tenant"):
        _cosmos_recorder(container).set_title("session", "forbidden")
    meta = container.read_item("session::meta", "session")
    assert meta["ownerId"] == "bob"
    assert meta["title"] is None


def test_cosmos_title_error_does_not_log_private_details(monkeypatch, caplog):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    container.patch_item = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("private title"))
    with owner_context("alice", "tenant"):
        _cosmos_recorder(container).set_title("session", "private title")
    assert "RuntimeError" in caplog.text
    assert "private title" not in caplog.text


def test_cosmos_concurrent_independent_recorders_preserve_sequences_and_rollups(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    writer_count = 12
    container = _ConcurrentSessionContainer(writers=writer_count)

    def write(index):
        recorder = _cosmos_recorder(container)
        with owner_context("alice", "tenant"):
            return recorder.add_message("session", "user", f"message {index}")

    with ThreadPoolExecutor(max_workers=writer_count) as executor:
        sequences = list(executor.map(write, range(writer_count)))
    assert set(sequences) == set(range(1, writer_count + 1))
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        messages = cast(list[dict], recorder.scroll("session", 6, window=20)["messages"])
        summary = recorder.browse()[0]
    assert [message["id"] for message in messages] == list(range(1, writer_count + 1))
    assert summary["message_count"] == writer_count
    assert summary["preview"] == max(messages, key=lambda message: message["id"])["content"]
    assert len({message["content"] for message in messages}) == writer_count


@pytest.mark.parametrize("existing_message", [False, True])
def test_cosmos_delayed_older_concurrent_message_preserves_activity(monkeypatch, existing_message):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    older_ts = "2026-01-02T12:00:00.100000+02:00"
    newer_ts = "2026-01-02T10:00:00.200000+00:00"

    class DelayedContainer(_ConcurrentSessionContainer):
        def __init__(self):
            super().__init__()
            self.older_waiting = threading.Event()
            self.newer_committed = threading.Event()

        def execute_item_batch(self, batch_operations, partition_key, retry_write):
            message = batch_operations[0][1][0]
            if message["timestamp"] == older_ts and not self.older_waiting.is_set():
                self.older_waiting.set()
                assert self.newer_committed.wait(timeout=10)
            result = super().execute_item_batch(batch_operations, partition_key, retry_write)
            if message["timestamp"] == newer_ts:
                self.newer_committed.set()
            return result

    container = DelayedContainer()
    recorder = _cosmos_recorder(container)
    initial_ts = "2026-01-01T00:00:00+00:00"
    with owner_context("alice", "tenant"):
        if existing_message:
            assert recorder.add_message("session", "user", "initial", initial_ts) == 1
        else:
            recorder.claim_owner("session", "alice", "tenant")

    def write(content, timestamp):
        with owner_context("alice", "tenant"):
            return _cosmos_recorder(container).add_message("session", "user", content, timestamp)

    with ThreadPoolExecutor(max_workers=2) as executor:
        older = executor.submit(write, "older", older_ts)
        assert container.older_waiting.wait(timeout=10)
        newer = executor.submit(write, "newer", newer_ts)
        assert newer.result(timeout=10) == 1 + existing_message
        assert older.result(timeout=10) == 2 + existing_message

    assert container.conflicts == 1
    meta = container.read_item("session::meta", "session")
    assert meta["started_at"] == (initial_ts if existing_message else newer_ts)
    assert meta["last_ts"] == older_ts
    assert meta["last_preview"] == "older"
    assert meta["last_seq"] == 2 + existing_message
    assert meta["message_count"] == 2 + existing_message
    with owner_context("alice", "tenant"):
        summary = recorder.browse()[0]
    assert summary["started_at"] == meta["started_at"]
    assert summary["preview"] == "older"


def test_cosmos_competing_first_claims_cannot_write_to_another_owner(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class CompetingOwnersContainer(_ConcurrentSessionContainer):
        def __init__(self):
            super().__init__()
            self.missing_barrier = threading.Barrier(2)

        def read_item(self, item, partition_key):
            try:
                return super().read_item(item, partition_key)
            except _CosmosError as exc:
                if exc.status_code == 404:
                    self.missing_barrier.wait(timeout=10)
                raise

    container = CompetingOwnersContainer()

    def write(owner):
        with owner_context(owner, "tenant"):
            return _cosmos_recorder(container).add_message("session", "user", owner)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, ["alice", "bob"]))
    assert sorted(result for result in results if result is not None) == [1]
    meta = container.read_item("session::meta", "session")
    message = container.read_item("session::1", "session")
    assert message["ownerId"] == meta["ownerId"] == message["content"]
    assert meta["message_count"] == 1


def test_cosmos_legacy_rollups_and_numeric_sequences(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    container.create_item({"id": "session::meta", "docType": "session", "session_id": "session",
                           "ownerId": "alice", "tenantId": "tenant", "started_at": "2026-01-01"})
    container.create_item({"id": "session::7", "docType": "message", "session_id": "session",
                           "ownerId": "alice", "tenantId": "tenant", "seq": 7,
                           "role": "user", "content": "old", "timestamp": "2026-01-01"})
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "assistant", "new", "2026-01-02") == 8
        messages = cast(list[dict], recorder.scroll("session", 8)["messages"])
        assert [message["id"] for message in messages] == [7, 8]
        summary = recorder.browse()[0]
    assert summary["message_count"] == 2
    assert summary["preview"] == "new"
    assert "message_count" not in container.read_item("session::meta", "session")


@pytest.mark.parametrize("legacy_count", [None, 2])
def test_cosmos_legacy_gap_initializes_high_water_and_survives_stale_max(monkeypatch, legacy_count):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class StaleMaxContainer(_ConcurrentSessionContainer):
        stale = False

        def query_items(self, query, parameters, **kwargs):
            if self.stale and "MAX(c.seq)" in query:
                return [2]
            return super().query_items(query, parameters, **kwargs)

    container = StaleMaxContainer()
    meta = {"id": "session::meta", "docType": "session", "session_id": "session",
            "ownerId": "alice", "tenantId": "tenant", "started_at": "2026-01-01"}
    if legacy_count is not None:
        meta["message_count"] = legacy_count
    container.create_item(meta)
    for seq in (2, 9):
        container.create_item({"id": f"session::{seq}", "docType": "message",
                               "session_id": "session", "ownerId": "alice", "tenantId": "tenant",
                               "seq": seq, "role": "user", "content": "old", "timestamp": "2026-01-01"})
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "migrate") == 10
        assert container.read_item("session::meta", "session")["last_seq"] == 10
        container.stale = True
        assert recorder.add_message("session", "assistant", "next") == 11
    assert container.read_item("session::meta", "session")["last_seq"] == 11
    assert container.batch_calls == 2


def test_cosmos_stale_max_uses_known_metadata_high_water_without_conflict(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class StaleMaxContainer(_ConcurrentSessionContainer):
        def query_items(self, query, parameters, **kwargs):
            if "MAX(c.seq)" in query:
                return [2]
            return super().query_items(query, parameters, **kwargs)

    container = StaleMaxContainer()
    container.create_item({"id": "session::meta", "docType": "session", "session_id": "session",
                           "ownerId": "alice", "tenantId": "tenant", "started_at": "2026-01-01",
                           "message_count": 2, "last_seq": 9})
    for seq in (2, 9):
        container.create_item({"id": f"session::{seq}", "docType": "message", "session_id": "session",
                               "ownerId": "alice", "tenantId": "tenant", "seq": seq})
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "assistant", "new") == 10
    assert container.batch_calls == 1
    assert container.conflicts == 0
    assert container.read_item("session::meta", "session")["last_seq"] == 10


def test_cosmos_sdk_formats_batch_etag_on_replace():
    from azure.cosmos._base import _format_batch_operations

    operations = _format_batch_operations([
        ("create", ({"id": "message"},)),
        ("replace", ("meta", {"id": "meta"}), {"if_match_etag": "observed-etag"}),
    ])
    assert operations[1]["ifMatch"] == "observed-etag"


@pytest.mark.parametrize("value", [True, -1, 1.5, "1"])
def test_cosmos_rejects_malformed_sequence_max(monkeypatch, value):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    container.query_items = lambda **kwargs: [value]
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", "new") is None
    assert container.batch_calls == 0


def test_cosmos_message_failures_do_not_fabricate_success_or_corrupt_rollups(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        container.query_error = RuntimeError("query unavailable")
        assert recorder.add_message("session", "user", "first") is None
        assert container.batch_calls == 0
        assert container.read_item("session::meta", "session")["message_count"] == 0
        container.query_error = None
        container.batch_error = _CosmosError(500, 1)
        assert recorder.add_message("session", "user", "first") is None
        assert container.batch_calls == 1
        assert container.read_item("session::meta", "session")["message_count"] == 0
        assert ("session", "session::1") not in container.items
        assert recorder.browse() == []
        container.batch_error = None
        assert recorder.add_message("session", "user", "first") == 1
        container.after_commit_error = True
        assert recorder.add_message("session", "user", "uncertain") is None
        assert container.batch_calls == 3
        assert container.read_item("session::meta", "session")["message_count"] == 2
        assert container.read_item("session::2", "session")["content"] == "uncertain"
    with owner_context("bob", "tenant"):
        assert recorder.add_message("session", "user", "forbidden") is None
    with owner_context("alice", "other"):
        assert recorder.add_message("session", "user", "forbidden") is None
    assert container.batch_calls == 3


def test_cosmos_browse_excludes_claims_before_limit_and_preserves_legacy(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    container.create_item({"id": "legacy::meta", "docType": "session", "session_id": "legacy",
                           "ownerId": "alice", "tenantId": "tenant", "started_at": "2020-01-01"})
    container.create_item({"id": "legacy::1", "docType": "message", "session_id": "legacy",
                           "ownerId": "alice", "tenantId": "tenant", "seq": 1,
                           "role": "user", "content": "legacy message", "timestamp": "2020-01-01"})
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        recorder.claim_owner("claim", "alice", "tenant")
        summary = recorder.browse(limit=1)
    assert len(summary) == 1
    assert summary[0]["session_id"] == "legacy"
    assert summary[0]["message_count"] == 1
    assert summary[0]["preview"] == "legacy message"


def test_cosmos_browse_fills_limit_past_empty_legacy_sessions(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    for session_id, started_at, owner, tenant, count in [
        ("empty-missing", "2026-01-05", "alice", "tenant", "missing"),
        ("empty-null", "2026-01-04", "alice", "tenant", None),
        ("foreign", "2026-01-03", "bob", "tenant", "missing"),
        ("other-tenant", "2026-01-02", "alice", "other", "missing"),
        ("populated", "2026-01-01", "alice", "tenant", "missing"),
    ]:
        meta = {"id": f"{session_id}::meta", "docType": "session", "session_id": session_id,
                "ownerId": owner, "tenantId": tenant, "started_at": started_at}
        if count != "missing":
            meta["message_count"] = count
        container.create_item(meta)
    for session_id, owner, tenant in [("foreign", "bob", "tenant"),
                                      ("other-tenant", "alice", "other"),
                                      ("populated", "alice", "tenant")]:
        container.create_item({"id": f"{session_id}::1", "docType": "message",
                               "session_id": session_id, "ownerId": owner, "tenantId": tenant,
                               "seq": 1, "role": "user", "content": session_id,
                               "timestamp": "2026-01-01"})
    with owner_context("alice", "tenant"):
        summary = _cosmos_recorder(container).browse(limit=1)
    assert [item["session_id"] for item in summary] == ["populated"]


@pytest.mark.parametrize("timestamps", [
    ["2026-01-02T10:00:00+00:00", "2026-01-02T11:00:00+02:00"],
    ["2026-01-02T10:00:00+00:00", "2026-01-02T12:00:00+02:00"],
    ["invalid", "2026-01-02T10:00:00+00:00", None],
    [None, "invalid"],
])
def test_cosmos_legacy_browse_uses_sequence_and_stored_start(monkeypatch, timestamps):
    from services.owner_context import owner_context
    from services.session_store import _iso_to_epoch

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    container.create_item({"id": "legacy::meta", "docType": "session", "session_id": "legacy",
                           "ownerId": "alice", "tenantId": "tenant", "started_at": "2026-01-01"})
    for seq, timestamp in enumerate(timestamps, 1):
        message = {"id": f"legacy::{seq}", "docType": "message", "session_id": "legacy",
                   "ownerId": "alice", "tenantId": "tenant", "seq": seq,
                   "role": "user", "content": f"message {seq}"}
        if timestamp is not None:
            message["timestamp"] = timestamp
        container.create_item(message)
    with owner_context("alice", "tenant"):
        summary = _cosmos_recorder(container).browse(limit=1)[0]
    assert summary["message_count"] == len(timestamps)
    assert summary["preview"] == f"message {len(timestamps)}"
    assert summary["started_at"] == "2026-01-01"
    assert summary["last_active"] == _iso_to_epoch("2026-01-01")


def test_cosmos_metadata_conflict_retries_with_current_metadata(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class ChangedMetadataContainer(_ConcurrentSessionContainer):
        def execute_item_batch(self, batch_operations, partition_key, retry_write):
            if self.batch_calls == 0:
                with self.lock:
                    meta = copy.deepcopy(self.items[(partition_key, f"{partition_key}::meta")])
                    meta["title"] = "updated concurrently"
                    self._store(meta)
            return super().execute_item_batch(batch_operations, partition_key, retry_write)

    container = ChangedMetadataContainer()
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", "hello") == 1
    assert container.batch_calls == 2
    assert container.conflicts == 1
    meta = container.read_item("session::meta", "session")
    assert meta["title"] == "updated concurrently"
    assert meta["message_count"] == 1


def test_cosmos_metadata_owner_change_blocks_retry(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class ChangedOwnerContainer(_ConcurrentSessionContainer):
        def execute_item_batch(self, batch_operations, partition_key, retry_write):
            if self.batch_calls == 0:
                with self.lock:
                    meta = copy.deepcopy(self.items[(partition_key, f"{partition_key}::meta")])
                    meta["ownerId"] = "bob"
                    self._store(meta)
            return super().execute_item_batch(batch_operations, partition_key, retry_write)

    container = ChangedOwnerContainer()
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", "hello") is None
    assert container.batch_calls == 1
    assert container.conflicts == 1
    assert ("session", "session::1") not in container.items
    assert container.read_item("session::meta", "session")["message_count"] == 0


def test_cosmos_stale_sequence_requeries_after_conflict(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    class StaleQueryContainer(_ConcurrentSessionContainer):
        def __init__(self):
            super().__init__()
            self.max_queries = 0

        def query_items(self, query, parameters, **kwargs):
            if "MAX(c.seq)" in query:
                self.max_queries += 1
                if self.max_queries == 1:
                    return [0]
            return super().query_items(query, parameters, **kwargs)

    container = StaleQueryContainer()
    for sequence in range(1, 302):
        container.create_item({"id": f"session::{sequence}", "docType": "message",
                               "session_id": "session", "seq": sequence})
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", "new") == 302
    assert container.max_queries == 2
    assert container.batch_calls == 2
    assert "message_count" not in container.read_item("session::meta", "session")


@pytest.mark.parametrize("content", ["a" * 2_000_000, "\U0001f600" * 170_000],
                         ids=["ascii", "unicode"])
def test_cosmos_oversized_batch_fails_with_warning(monkeypatch, caplog, content):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    monkeypatch.setenv("SESSION_STORE_MAX_CONTENT", "3000000")
    container = _ConcurrentSessionContainer()
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", content) is None
    assert container.batch_calls == 0
    assert container.read_item("session::meta", "session")["message_count"] == 0
    assert "exceeds safe size limit" in caplog.text


def test_cosmos_batch_size_accounts_for_metadata_and_accepts_small_messages(monkeypatch, caplog):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    recorder = _cosmos_recorder(container)
    with owner_context("alice", "tenant"):
        assert recorder.add_message("session", "user", "small") == 1
        with container.lock:
            meta = copy.deepcopy(container.items[("session", "session::meta")])
            meta["legacy_extra"] = "a" * 1_900_000
            container._store(meta)
        assert recorder.add_message("session", "user", "also small") is None
    assert container.batch_calls == 1
    assert container.read_item("session::meta", "session")["message_count"] == 1
    assert "exceeds safe size limit" in caplog.text


def test_cosmos_batch_accepts_content_below_safe_limit(monkeypatch):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    monkeypatch.setenv("SESSION_STORE_MAX_CONTENT", "3000000")
    container = _ConcurrentSessionContainer()
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", "a" * 1_850_000) == 1
    assert container.batch_calls == 1


@pytest.mark.parametrize("error, expected_calls", [(_CosmosError(409, 0), 256),
                                                    (_CosmosError(409, 1), 1),
                                                    (_CosmosError(412, 1), 256)])
def test_cosmos_only_retries_expected_conflicts_and_bounds_attempts(monkeypatch, caplog, error, expected_calls):
    from services.owner_context import owner_context

    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    container = _ConcurrentSessionContainer()
    container.batch_error = error
    with owner_context("alice", "tenant"):
        assert _cosmos_recorder(container).add_message("session", "user", "hello") is None
    assert container.batch_calls == expected_calls
    if expected_calls == 256:
        assert "concurrency retries exhausted after 256 attempts" in caplog.text
    assert container.read_item("session::meta", "session")["message_count"] == 0
    assert not [item for item in container.items.values() if item["docType"] == "message"]


def test_cosmos_feedback_requires_owner_and_upserts_in_session_partition():
    from services.owner_context import owner_context

    rec = _cosmos_recorder(_ConcurrentSessionContainer())
    rec.claim_owner("session", "alice", "tenant")
    with owner_context("alice", "tenant"):
        rec.add_message("session", "assistant", "Regional totals")
        rec.record_feedback("session", "message-1", 0, "down", "incorrect", "Wrong total")
        rec.record_feedback("session", "remounted", 0, "up")
        docs = [doc for doc in rec._container.items.values() if doc.get("docType") == "feedback"]
    assert len(docs) == 1
    assert docs[0]["ownerId"] == "alice"
    assert docs[0]["message_index"] == 0
    assert docs[0]["rating"] == "up"
    assert docs[0]["category"] is None
    with owner_context("bob", "tenant"), pytest.raises(PermissionError):
        rec.record_feedback("session", "message-2", 1, "up")


def test_sqlite_history_reads_require_owner_tenant_and_session_anchor(tmp_path):
    from services.session_store import SqliteSessionRecorder
    from services.owner_context import owner_context

    rec = SqliteSessionRecorder(tmp_path / "privacy.sqlite")
    for sid, owner, tenant in [("mine", "alice", "tenant"),
                               ("foreign", "bob", "tenant"),
                               ("other-tenant", "alice", "other")]:
        rec.claim_owner(sid, owner, tenant)
        with owner_context(owner, tenant):
            rec.add_message(sid, "user", f"private evidence {sid}")
    with rec._connect() as conn:
        conn.execute("INSERT INTO sessions_log VALUES ('legacy', '2026-10-06', NULL)")
        conn.execute("INSERT INTO messages_log(session_id, role, content, timestamp) "
                     "VALUES ('legacy', 'user', 'private evidence legacy', '2026-10-06')")
        anchors = dict(conn.execute("SELECT session_id, id FROM messages_log"))
    with owner_context("alice", "tenant"):
        assert [hit.session_id for hit in rec.search("private")] == ["mine"]
        assert [item["session_id"] for item in rec.browse()] == ["mine"]
        assert rec.scroll("mine", anchors["mine"])["messages"]
        for sid in ["foreign", "other-tenant", "legacy"]:
            assert rec.scroll(sid, anchors[sid])["messages"] == []
            assert rec.scroll("mine", anchors[sid])["messages"] == []


@pytest.mark.parametrize("full_text", [True, False])
def test_cosmos_history_reads_require_verified_owner_and_tenant(full_text):
    from services.session_store_cosmos import CosmosSessionRecorder
    from services.owner_context import owner_context

    class Container:
        def __init__(self):
            self.docs = []
            self.calls = []
            for sid, owner, tenant in [("mine", "alice", "tenant"),
                                       ("foreign", "bob", "tenant"),
                                       ("other-tenant", "alice", "other"),
                                       ("legacy", None, None)]:
                self.docs.extend([
                    {"id": f"{sid}::meta", "docType": "session", "session_id": sid,
                     "ownerId": owner, "tenantId": tenant, "message_count": 1,
                     "last_preview": f"secret {sid}", "started_at": "2026-10-06"},
                    {"id": f"{sid}::1", "docType": "message", "session_id": sid,
                     "ownerId": owner, "tenantId": tenant, "seq": 1, "role": "user",
                     "content": f"secret {sid}", "timestamp": "2026-10-06"},
                ])

        def read_item(self, item, partition_key):
            return next(doc for doc in self.docs if doc["id"] == item and doc["session_id"] == partition_key)

        def query_items(self, query, parameters, **kwargs):
            self.calls.append(query)
            assert "c.ownerId = @owner" in query
            assert "c.tenantId = @tenant" in query
            if "FullTextContains(" in query and not full_text:
                raise RuntimeError("full text unavailable")
            params = {param["name"]: param["value"] for param in parameters}
            doc_type = "session" if "c.docType = 'session'" in query else "message"
            docs = [doc for doc in self.docs if doc["docType"] == doc_type
                    and doc["ownerId"] == params["@owner"]
                    and doc["tenantId"] == params["@tenant"]
                    and ("partition_key" not in kwargs or doc["session_id"] == kwargs["partition_key"])]
            if doc_type == "session":
                return iter(docs)
            return docs

    rec = object.__new__(CosmosSessionRecorder)
    rec._container = Container()
    with owner_context("alice", "tenant"):
        assert [hit.session_id for hit in rec.search("secret")] == ["mine"]
        assert [item["session_id"] for item in rec.browse()] == ["mine"]
        assert rec.scroll("mine", 1)["messages"]
        assert rec.scroll("mine", 99)["messages"] == []
        for sid in ["foreign", "other-tenant", "legacy"]:
            assert rec.scroll(sid, 1)["messages"] == []
        rec._container.docs[0]["ownerId"] = None
        assert rec.search("secret") == []
        assert rec.browse() == []
        assert rec.scroll("mine", 1)["messages"] == []
    assert any("FullTextContains(" in query for query in rec._container.calls)
    if not full_text:
        assert any("CONTAINS(c.content" in query for query in rec._container.calls)
