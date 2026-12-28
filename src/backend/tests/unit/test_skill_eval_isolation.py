from __future__ import annotations

import sqlite3
import threading
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import Context
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.persistence_policy import PersistenceUnavailableError
from services.owner_context import owner_context
from services.skill_eval import SkillEvaluator
from services.skill_eval_store_cosmos import CosmosSkillEvalStore


def test_unsigned_sqlite_concurrent_replay_and_private_markers(tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "DOWNLOAD_TOKEN_SECRET", "")
    path = tmp_path / "unsigned.sqlite"
    store = SkillEvaluator(path)

    def deliver(version):
        with owner_context("private-owner", "private-tenant"):
            store.record_load("private-chat", "cost")
            store.record_rating("private-chat", "cost", 7, "up" if version % 2 else "down", version)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(deliver, [1, 2, 3, 2, 1, 4, 4, 3]))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT chats,up,down FROM skill_counters").fetchall() == [(1, 0, 1)]
        conn.execute("UPDATE skill_counters SET last_used='2000'")
        conn.execute("UPDATE skill_loads_v2 SET loaded_at='2000'")
    store = SkillEvaluator(path)
    deliver(5)
    deliver(4)
    with sqlite3.connect(path) as conn:
        counters = conn.execute("SELECT * FROM skill_counters").fetchall()
        markers = conn.execute("SELECT * FROM skill_markers").fetchall()
        assert len(markers) == 2 and len(counters) == 1
        assert "private-" not in str((counters, markers))
        assert counters[0][2:5] == (1, 1, 0)
        assert counters[0][5] > "2000"
        assert conn.execute("SELECT loaded_at FROM skill_loads_v2").fetchall() == [(counters[0][5],)]


class ConflictError(Exception):
    status_code = 409

    def __init__(self, status_code=409):
        self.status_code = status_code


class FakeContainer:
    def __init__(self):
        self.documents = []
        self.lock = threading.RLock()
        self.conflicts = []
        self.batches = 0
        self.history_pages = []

    def read_item(self, item, partition_key):
        with self.lock:
            for doc in self.documents:
                if (doc["ownerId"], doc["id"]) == (partition_key, item):
                    return dict(doc)
        raise ConflictError(404)

    def create_item(self, body):
        with self.lock:
            if any(item["id"] == body["id"] and item["ownerId"] == body["ownerId"]
                   for item in self.documents):
                raise ConflictError()
            self.documents.append(dict(body, _etag="1"))

    def upsert_item(self, body):
        self.documents = [doc for doc in self.documents
                          if (doc["ownerId"], doc["id"]) != (body["ownerId"], body["id"])]
        self.create_item(body)

    def patch_item(self, *, item, partition_key, patch_operations, filter_predicate):
        with self.lock:
            doc = self.read_item(item, partition_key)
            self.documents.remove(doc)
            doc["loaded_at"] = max(doc["loaded_at"], patch_operations[0]["value"])
            self.documents.append(doc)

    def execute_item_batch(self, *, batch_operations, partition_key, retry_write):
        assert retry_write == 0 and partition_key.startswith("skilleval-team-")
        with self.lock:
            self.batches += 1
            before = deepcopy(self.documents)
            try:
                for operation, args, *options in batch_operations:
                    if operation == "create":
                        assert args[0]["ownerId"] == partition_key
                        self.create_item(args[0])
                        continue
                    identity, body = args
                    doc = self.read_item(identity, partition_key)
                    if options[0].get("if_match_etag", doc["_etag"]) != doc["_etag"]:
                        raise ConflictError(412)
                    self.documents.remove(doc)
                    if operation == "replace":
                        assert options[0]["if_match_etag"] and body["ownerId"] == partition_key
                        doc.update(body)
                    else:
                        assert operation == "patch"
                        for patch in body:
                            field = patch["path"][1:]
                            if patch["op"] == "incr":
                                doc[field] += patch["value"]
                            else:
                                assert patch["op"] == "set" and options[0]["if_match_etag"]
                                doc[field] = patch["value"]
                    doc["_etag"] = str(int(doc["_etag"]) + 1)
                    self.documents.append(doc)
                if self.conflicts:
                    raise ConflictError(self.conflicts.pop())
            except Exception:
                self.documents = before
                raise

    def query_items(self, *, query, parameters, partition_key):
        assert "COUNT(DISTINCT" not in query.upper()
        assert "material" not in query and "SELECT *" not in query
        values = {item["name"]: item["value"] for item in parameters}
        if partition_key.startswith("skilleval-team-"):
            assert "c.type = @type" in query
            rows = [doc for doc in self.documents if doc["ownerId"] == partition_key
                    and doc["type"] == values["@type"]]
            if "@skill" in values:
                assert "TOP 10" in query and "ORDER BY c.checked_at DESC" in query and "c.id" not in query
                rows = [doc for doc in rows if doc["skill_name"] == values["@skill"]
                        and doc["version_hash"] == values["@version"] and doc.get("rules") == values["@rules"]
                        and doc["result"] in ("followed", "problem", "not_needed")]
                return sorted(rows, key=lambda doc: doc["checked_at"], reverse=True)[:10]
            assert "reason" not in query
            if values["@type"] == "skill_counter":
                return rows
            assert values["@type"] == "skill_check" and "GROUP BY" in query and "c.rules = @rules" in query
            rows = [doc for doc in rows if doc.get("rules") == values["@rules"]]
            counts = Counter((doc["skill_name"], doc["version_hash"], doc["result"]) for doc in rows)
            return [dict(skill_name=name, version_hash=version, result=result, total=total)
                    for (name, version, result), total in counts.items()]
        assert "c.tenantId = @tenant_id" in query
        tenant = values["@tenant_id"]
        documents = [item for item in self.documents
                     if item["ownerId"] == partition_key
                     and item["type"] == values["@type"]
                     and (item.get("tenantId") == tenant
                          or (partition_key == tenant == "default"
                              and not item.get("tenantId")))]
        if "@session_id" in values:
            documents = [item for item in documents if item["session_id"] == values["@session_id"]]
        if "@after" in values:
            assert "TOP @limit" in query and "ORDER BY c.id" in query and "c.id > @after" in query
            self.history_pages.append((partition_key, tenant, values["@limit"]))
            documents = [doc for doc in documents if doc["id"] > values["@after"]]
            return sorted(documents, key=lambda item: item["id"])[:values["@limit"]]
        return sorted(documents, key=lambda item: item["loaded_at"])


@pytest.fixture
def cosmos_store():
    store = object.__new__(CosmosSkillEvalStore)
    store._container = FakeContainer()
    return store


def test_cosmos_atomic_counters_replay_and_bounded_failure(tmp_path, monkeypatch, cosmos_store):
    from core import config

    monkeypatch.setattr(config, "DOWNLOAD_TOKEN_SECRET", "synthetic-test-only")
    store = SkillEvaluator(tmp_path / "unused.db")
    store._store = cosmos_store
    container = cosmos_store._container
    container.conflicts = [412, 409]

    def deliver(version):
        with owner_context("private-owner", "private-tenant"):
            store.record_load("private-chat", "cost")
            store.record_rating("private-chat", "cost", 7, "up" if version % 2 else "down", version)

    deliver(1)
    assert container.batches == 4
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(deliver, [2, 2, 3, 4, 2, 4, 1, 3]))
    shared = [doc for doc in container.documents if doc["ownerId"].startswith("skilleval-team-")]
    assert len(shared) == 3 and "private-" not in str(shared)
    [counter] = [doc for doc in shared if doc["type"] == "skill_counter"]
    assert (counter["chats"], counter["up"], counter["down"]) == (1, 0, 1)
    [private] = [doc for doc in container.documents if doc["type"] == "skill_load"]
    assert private["loaded_at"] == counter["last_used"]
    with owner_context("private-owner", "private-tenant"):
        container.conflicts = [412] * 10
        before = deepcopy(container.documents)
        store.record_rating("private-chat", "cost", 7, "up", 5)
        assert len(container.conflicts) == 2 and container.documents == before
        container.conflicts = [503]
        store.record_rating("private-chat", "cost", 7, "up", 5)
        assert container.documents == before
        store.record_rating("private-chat", "cost", 7, "up", 5)
        after = container.read_item(counter["id"], counter["ownerId"])
        assert (after["up"], after["down"]) == (1, 0)
    assert not store.db_path.exists()


def history(store, owner, tenant, session="same-session"):
    with owner_context(owner, tenant):
        return store.get_loaded_skills(session)


def test_authenticated_streams_copy_provenance_and_isolate_requests(cosmos_store, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import routes
    from auth import dependencies, entra_auth
    from auth.models import UserSession
    from core import config
    from services import agent_runner, review_worker, skill_eval, skill_store, tool_steps
    from services import owner_context as identity
    from services.harness import runner, sse

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant-a")
    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    user = UserSession(user_id="alice", username="alice", expires_at=datetime.now(UTC) + timedelta(hours=1))
    sessions = SimpleNamespace(get_session=AsyncMock(return_value=user))
    monkeypatch.setattr(dependencies, "get_session_store", lambda: sessions)

    def bearer(token):
        if token != "valid":
            raise entra_auth.EntraAuthError("invalid")
        return user.model_copy(update={"tenant_id": "tenant-a"})

    monkeypatch.setattr(entra_auth, "authenticate_bearer_token", bearer)
    monkeypatch.setattr(agent_runner, "require_session_owner", Mock())
    monkeypatch.setattr(review_worker, "schedule_review", Mock())
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: cosmos_store)
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)

    def stream(prompt, session_id):
        turn = tool_steps.ToolTurn(session_id)
        tracker = sse.ToolActivityTracker([])
        for index in range(2):
            source = identity.current_auth_source()
            with owner_context("other", identity.current_identity_tenant_id()):
                assert identity.current_auth_source() is None
                with pytest.raises(PermissionError):
                    skill_eval.load_scope(cosmos=True)
            call = str(index)
            args = {"skill_name": f"{source}-{index}"}
            tracker.start(call, "load_skill", args)
            result = SimpleNamespace(call_id=call, result="skill body")
            runner._completed_tool(turn, tracker, result, "load_skill", args, True)
            yield f"{source}:{skill_eval.load_scope(cosmos=True)[1]}\n"
        runner._flush_turn(turn, None, True, True)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_conversation_service] = lambda: SimpleNamespace(stream_conversation=stream)
    client = TestClient(app)
    client.cookies.set("session_id", "test-only")
    url = "/api/ask-stream?prompt=test&sessionId=shared-chat"
    password = [f"password:{skill_store.PASSWORD_TEAM}"] * 2
    assert client.get(url).text.splitlines() == password
    response = client.get(url, headers={"Authorization": "Bearer valid"})
    assert response.text.splitlines() == ["entra:tenant-a"] * 2
    assert client.get(url, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert client.get(url).text.splitlines() == password
    assert sessions.get_session.await_count == 2

    with ThreadPoolExecutor(max_workers=1) as worker:
        for write in queued:
            worker.submit(write).result()
    for source, tenant in [("password", None), ("entra", "tenant-a")]:
        with owner_context("alice", tenant):
            identity.set_current_auth_source(source)
            assert set(cosmos_store.get_loaded_skills("shared-chat")) == {f"{source}-0", f"{source}-1"}


@pytest.mark.parametrize("backend", ["sqlite", "cosmos"])
def test_loads_are_isolated_by_owner_and_tenant(tmp_path, cosmos_store, backend):
    store = SkillEvaluator(tmp_path / "eval.sqlite") if backend == "sqlite" else cosmos_store
    for owner, tenant, skill in [("alice", "tenant-a", "alpha"),
                                 ("alice", "tenant-b", "beta"),
                                 ("bob", "tenant-a", "gamma")]:
        with owner_context(owner, tenant):
            store.record_load("same-session", skill)
            store.record_load("same-session", skill)
            store.record_load("same-session", "shared")
    for owner, tenant, skill in [("alice", "tenant-a", "alpha"),
                                 ("alice", "tenant-b", "beta"),
                                 ("bob", "tenant-a", "gamma")]:
        assert set(history(store, owner, tenant)) == {skill, "shared"}


@pytest.fixture(params=["sqlite", "cosmos"])
def board(tmp_path, cosmos_store, request, monkeypatch):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from api import skill_eval_routes as routes
    from auth import dependencies
    from auth.models import UserSession
    from core import config
    from services import skill_catalog, skill_store
    from services.skill_factory import SkillFactory

    monkeypatch.setattr(config, "DOWNLOAD_TOKEN_SECRET", "synthetic-test-only" if request.param == "cosmos" else "")
    monkeypatch.setenv("SKILL_ADMINS", " ADMIN ")
    monkeypatch.setenv("SKILL_EVAL_DB", str(tmp_path / "board.sqlite"))
    monkeypatch.setenv("SKILL_EVAL_BACKEND", "sqlite")
    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    evaluator = SkillEvaluator()
    if request.param == "cosmos":
        evaluator._store = cosmos_store
    catalog = skill_store.SQLiteSkillStore()
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: catalog)
    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    skills = [skill_catalog.Skill(name=name, description="Review cost", content=content(name))
              for name in ("shared", "beta", "alpha")]
    monkeypatch.setattr(skill_catalog, "packaged_skills", lambda: skills)
    monkeypatch.setattr(routes, "get_skill_evaluator", lambda: evaluator)
    model = Mock(return_value="Validate the totals before reporting.")
    factory = SkillFactory(llm_caller=model)
    monkeypatch.setattr(routes, "get_skill_factory", lambda: factory)

    async def authenticate(request):
        if "user" not in request.headers:
            raise HTTPException(401)
        name = request.headers["user"]
        return UserSession(user_id=name, username=name + "-name", tenant_id=request.headers.get("tenant"),
                           expires_at=datetime.now(UTC) + timedelta(hours=1)), "entra"

    monkeypatch.setattr(dependencies, "_authenticate", authenticate)
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)

    def scores(filter_name="active", owner="alice", tenant="tenant-a"):
        response = client.get("/api/skill-eval/scoreboard", params={"filter": filter_name},
                              headers={"user": owner, "tenant": tenant})
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == len(data["scores"])
        assert data["can_manage"] == (owner == "admin") and data["admins_configured"]
        assert all(value not in response.text for value in ("alice", "tenant-a", "private-chat", "private-text"))
        return {row["skill_name"]: row for row in data["scores"]}

    return SimpleNamespace(evaluator=evaluator, catalog=catalog, scores=scores, client=client,
                           model=model, cosmos=request.param == "cosmos")


def content(name):
    return f"---\nname: {name}\ndescription: Review cost\ncategory: cost\n---\nRun query."


def approve(catalog, draft):
    catalog.promote(category=draft["category"], name=draft["name"], proposal_id=draft["id"], etag=draft["etag"])


def test_offline_roster_replay_cannot_run_under_request_identity(board, monkeypatch):
    from services import skill_eval

    monkeypatch.setattr(skill_eval, "LOAD_PAGE_SIZE", 1)
    evaluator = board.evaluator
    for session in ("chat", "other"):
        if board.cosmos:
            with owner_context("bob", "tenant-a"):
                evaluator._store.record_load(session, "alpha")
        else:
            evaluator._init_schema()
            with evaluator._connect() as conn:
                conn.execute("INSERT INTO skill_loads_v2 VALUES ('bob','tenant-a',?,'alpha','2022-01-01')",
                             (session,))
    assert board.scores()["alpha"]["chats"] == 0
    with owner_context("alice", "tenant-a"), pytest.raises(PermissionError):
        evaluator.backfill_verified_owner("bob", "tenant-a")
    for tenant in ("default", "", skill_eval.PASSWORD_TEAM):
        with pytest.raises(PermissionError):
            evaluator.backfill_verified_owner("bob", tenant)
    for _ in range(2):
        Context().run(evaluator.backfill_verified_owner, "bob", "tenant-a")
    assert board.scores()["alpha"]["chats"] == 2
    assert board.scores(tenant="other")["alpha"]["chats"] == 0


def test_replicas_race_first_key_and_usage(board, monkeypatch):
    from services.skill_eval import team_partition

    barrier = threading.Barrier(2)
    if board.cosmos:
        container = board.evaluator._store._container
        create = container.create_item

        def race(body):
            if body["type"] == "metric_key":
                barrier.wait(timeout=10)
            create(body)

        monkeypatch.setattr(container, "create_item", race)

    def record(_index):
        replica = SkillEvaluator()
        replica._store = board.evaluator._store
        with owner_context("alice", "tenant-a"):
            if not board.cosmos:
                barrier.wait(timeout=10)
            key = replica._key(team_partition(cosmos=board.cosmos))
            replica.record_load("chat", "alpha")
            return key

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(set(pool.map(record, range(2)))) == 1
    assert board.scores()["alpha"]["chats"] == 1


def test_password_board_and_delayed_rating_are_disjoint(board, monkeypatch):
    from auth import dependencies
    from auth.models import UserSession
    from core import config
    from services import owner_context as identity
    from services import skill_eval, skill_store
    from services.session_review import ReplySkills

    evaluator = board.evaluator
    monkeypatch.setattr(config, "DOWNLOAD_TOKEN_SECRET", "")
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant-a")
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    if board.cosmos:
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.setattr(board.catalog, "list_by_status", lambda status: [])
    queued = []

    def submit(run, task):
        future = Future()
        queued.append(lambda: future.set_result(run(task)))
        return future

    monkeypatch.setattr(skill_eval._ratings, "submit", submit)
    recorder = Mock()
    recorder.get_reply_skills.return_value = ReplySkills(2, ("alpha",), "up", rating_version=1)
    with owner_context("alice", None):
        if board.cosmos:
            evaluator.record_load("chat", "ignored")
            with pytest.raises(PermissionError):
                evaluator.get_scoreboard()
            assert not evaluator._store._container.documents
        identity.set_current_auth_source("password")
        evaluator.record_load("chat", "alpha")
        skill_eval.schedule_rating(recorder, "chat", 0)
        assert evaluator.get_loaded_skills("chat") == ["alpha"]
    with owner_context("alice", "tenant-a"):
        identity.set_current_auth_source("entra")
        assert not evaluator.get_loaded_skills("chat")
        evaluator.record_load("chat", "beta")
        run, = queued
        run()
        assert identity.current_auth_source() == "entra"
    scores = board.scores()
    assert scores["beta"]["chats"] == 1 and scores["alpha"]["chats"] == scores["alpha"]["up"] == 0
    url = "/api/skill-eval/scoreboard"
    assert board.client.get(url, headers={"user": "alice", "tenant": skill_store.PASSWORD_TEAM}).status_code == 403
    assert board.client.get(url, headers={"user": "alice"}).status_code == 403

    async def password(request):
        return UserSession(user_id="alice", username="alice", expires_at=datetime.now(UTC) + timedelta(hours=1)), "password"

    monkeypatch.setattr(dependencies, "_authenticate", password)
    monkeypatch.setenv("DEFAULT_TENANT_ID", "another-tenant")
    scores = board.scores()
    assert scores["alpha"]["chats"] == scores["alpha"]["up"] == 1
    assert scores["beta"]["chats"] == 0


def test_keys_survive_rotation_restart_and_separate_teams(board, monkeypatch):
    from core import config
    from services.skill_eval import team_partition

    monkeypatch.setattr(config, "DOWNLOAD_TOKEN_SECRET", "")
    evaluator = board.evaluator
    with owner_context("alice", "tenant-a"):
        evaluator.record_load("private-chat", "alpha")
        evaluator.record_rating("private-chat", "alpha", 2, "up", 1)
        team = team_partition(cosmos=board.cosmos)
        key = evaluator._key(team)
    with owner_context("alice", "tenant-b"):
        assert evaluator._key(team_partition(cosmos=board.cosmos)) != key
    monkeypatch.setattr(config, "DOWNLOAD_TOKEN_SECRET", "rotated")
    replica = SkillEvaluator()
    replica._store = evaluator._store
    with owner_context("alice", "tenant-a"):
        assert replica._key(team) == key
        replica.record_load("private-chat", "alpha")
        replica.record_rating("private-chat", "alpha", 2, "down", 2)
    row = board.scores()["alpha"]
    assert (row["chats"], row["up"], row["down"]) == (1, 0, 1)
    assert key.hex() not in str(row)
    if board.cosmos:
        docs = evaluator._store._container.documents
        assert len([doc for doc in docs if doc["type"] == "metric_key"]) == 2
        assert all("material" not in doc for doc in docs if doc["type"] != "metric_key")


def test_loads_ignore_empty_inputs_and_count_distinct_chats(board):
    store = board.evaluator
    with owner_context("alice", "tenant-a"):
        store.record_load("", "ignored")
        store.record_load("session-1", "")
        store.record_load("session-1", "alpha")
        store.record_load("session-1", "alpha")
        store.record_load("session-2", "alpha")
        store.record_load("session-2", "beta")
        store.record_load("session-2", "inactive")
        store.record_rating("session-2", "alpha", 2, "up", 1)
        assert store.get_loaded_skills("") == []
    with owner_context("bob", "tenant-a"):
        assert store.get_loaded_skills("session-2") == []
        store.record_load("session-2", "beta")
        store.record_rating("session-2", "beta", 2, "down", 1)
    assert set(history(store, "alice", "tenant-a", "session-2")) == {"alpha", "beta", "inactive"}
    scores = board.scores()
    assert scores == board.scores(owner="bob")
    assert [(name, row["chats"]) for name, row in scores.items()] == [("alpha", 2), ("beta", 2), ("shared", 0)]
    assert scores["alpha"]["last_used"] and scores["alpha"]["up"] == 1
    assert scores["alpha"]["positive_pct"] is None and not scores["alpha"]["needs_attention"]
    assert scores["beta"]["down"] == 1 and not scores["beta"]["needs_attention"]
    assert list(board.scores("never_used")) == ["shared"]
    assert all(row["never_used"] and not row["up"] and not row["down"]
               for row in board.scores(tenant="other").values())


def test_team_can_read_what_went_wrong_without_chats_or_owners(board):
    store = board.evaluator

    def read(name="alpha", user="bob", tenant="tenant-a"):
        return board.client.get(f"/api/skill-eval/skill/{name}/checks", headers={"user": user, "tenant": tenant})

    with owner_context("alice", "tenant-a"):
        version = board.catalog.update_base("alpha")["base_hash"]
        for index, (result, reason) in enumerate([
            ("problem", "Missing step: query_cost."), ("problem", "Failed step: query_cost."),
            ("problem", "Incorrect step: query_cost."), ("not_needed", "Skill did not fit the task."),
            ("followed", "Recorded tool steps succeeded. Tool not connected: query_adx."),
            ("problem", "alice said private things"), ("unclear", "Insufficient tool evidence."),
        ]):
            store.record_check(f"private-chat-{index}", "alpha", version, result, reason)
        store.record_check("private-chat-old", "alpha", "b" * 64, "problem", "Missing step: old_tool.")
    response = read()
    assert response.status_code == 200 and response.json()["skill_name"] == "alpha"
    checks = response.json()["checks"]
    assert sorted((row["result"], row["kind"] or "", row["step"] or "", row["step_available"] is not False)
                  for row in checks) == sorted([
        ("problem", "missing_step", "query_cost", True), ("problem", "failed_step", "query_cost", True),
        ("problem", "incorrect_step", "query_cost", True), ("not_needed", "", "", True),
        ("followed", "", "query_adx", False), ("problem", "", "", True)])
    assert all(set(row) == {"result", "kind", "step", "step_available", "checked_on"}
               and len(row["checked_on"]) == 10 for row in checks)
    assert not any(value in response.text for value in ("private", "alice", "old_tool", version))
    assert read("beta").json()["checks"] == [] and read(tenant="other").json()["checks"] == []
    assert read("unknown").status_code == 404
    assert board.client.get("/api/skill-eval/skill/alpha/checks").status_code == 401
    assert board.scores()["alpha"]["description"] == "Review cost"


def test_recent_checks_are_newest_first_and_limited(board, monkeypatch):
    from services import skill_eval

    with owner_context("alice", "tenant-a"):
        version = board.catalog.update_base("alpha")["base_hash"]
        for day in range(1, 13):
            clock = Mock(wraps=datetime)
            clock.now.return_value = datetime(2026, 12, day, tzinfo=UTC)
            with monkeypatch.context() as patch:
                patch.setattr(skill_eval, "datetime", clock)
                board.evaluator.record_check(f"chat-{day}", "alpha", version, "followed", "Verified")
        assert [row["checked_on"][-2:] for row in board.evaluator.get_recent_checks("alpha")] == [
            f"{day:02}" for day in range(12, 2, -1)]


def test_checks_made_with_older_rules_no_longer_count(board, monkeypatch):
    from services import skill_eval

    store = board.evaluator
    with owner_context("alice", "tenant-a"):
        version = board.catalog.update_base("alpha")["base_hash"]
        with monkeypatch.context() as patch:
            patch.setattr(skill_eval, "CHECK_RULES", skill_eval.CHECK_RULES - 1)
            for index in range(3):
                store.record_check(f"private-chat-{index}", "alpha", version, "problem", "Missing step: query.")
        store.record_check("private-chat-0", "alpha", version, "followed", "Verified")
    row = board.scores()["alpha"]
    assert row["ai_checks"] == {"problem": 0, "followed": 1, "not_needed": 0}
    assert not row["needs_attention"]


def test_existing_sqlite_checks_are_kept_but_treated_as_older_rules(tmp_path):
    import sqlite3

    from services.skill_eval import SkillEvaluator

    path = tmp_path / "eval.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE skill_checks (team TEXT NOT NULL, id TEXT NOT NULL, skill_name TEXT NOT NULL, "
                     "version_hash TEXT NOT NULL, result TEXT NOT NULL, reason TEXT NOT NULL, "
                     "checked_at TEXT NOT NULL, PRIMARY KEY (team, id))")
        conn.execute("INSERT INTO skill_checks VALUES ('team','one','alpha','hash','problem','Missing step','now')")
    for _ in range(2):
        SkillEvaluator(path)._init_schema()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id,rules FROM skill_checks").fetchall() == [("one", 1)]


def test_thresholds_current_checks_and_replacement(board):
    store = board.evaluator
    with owner_context("alice", "tenant-a"):
        version = board.catalog.update_base("alpha")["base_hash"]
        for index, result in enumerate(["problem"] * 3 + ["not_needed"] * 4 + ["unclear"] * 5):
            store.record_check(f"private-chat-{index}", "alpha", version, result, "Missing step: query.")
        store.record_check("private-chat-2", "alpha", version, "followed", "Verified")
        for index in range(5):
            store.record_rating("private-chat", "beta", index + 1, "up" if index < 2 else "down", 1)
    assert list(board.scores("needs_attention")) == ["beta"]
    assert board.scores()["beta"]["positive_pct"] == 40
    assert board.scores("too_broad")["alpha"]["ai_checks"] == {"problem": 2, "followed": 1, "not_needed": 4}
    with owner_context("alice", "tenant-a"):
        store.record_rating("private-chat", "beta", 6, "up", 1)
        store.record_check("private-chat-7", "alpha", version, "problem", "Missing step: query.")
    assert list(board.scores("needs_attention")) == ["alpha"]
    assert not board.scores("too_broad")
    assert not board.scores("needs_attention", tenant="other")
    with owner_context("admin", "tenant-a"):
        approve(board.catalog, board.catalog.propose_update(name="alpha", content=content("alpha") + " Updated.",
                                                           reason="Improve checks"))
    row = board.scores()["alpha"]
    assert row["approved_updates"] == 1 and row["builtin"]
    assert not row["needs_attention"] and not any(row["ai_checks"].values())


def test_unused_age_and_builtin_overrides(board, monkeypatch):
    from services import skill_store

    old = (datetime.now(UTC) - timedelta(days=180)).isoformat()
    with owner_context("admin", "tenant-a"):
        with monkeypatch.context() as patch:
            patch.setattr(skill_store, "_now", lambda: old)
            for name in ("old", "recent"):
                approve(board.catalog, board.catalog.propose(name=name, category="cost", content=content(name),
                                                            reason="Add skill"))
            approve(board.catalog, board.catalog.propose_update(name="shared", content=content("shared") + " New.",
                                                               reason="Extend builtin"))
        approve(board.catalog, board.catalog.propose_update(name="old", content=content("old") + " More.",
                                                           reason="Updated"))
        approve(board.catalog, board.catalog.propose(name="new", category="cost", content=content("new"),
                                                    reason="Add skill"))
        board.evaluator.record_load("private-chat", "recent")
    assert list(board.scores("unused")) == ["old"]
    rows = board.scores("never_used")
    assert rows["old"]["created_at"] == old and rows["old"]["age_days"] == 180
    assert not rows["new"]["unused"] and rows["shared"]["builtin"] and not rows["shared"]["unused"]
    assert "old" not in board.scores(tenant="other")


@pytest.mark.parametrize("method", ["update_base", "propose_private"])
@pytest.mark.parametrize("failure,expected", [(PermissionError, 403), (PersistenceUnavailableError, 503)])
def test_improvement_service_errors_are_sanitized(board, monkeypatch, method, failure, expected):
    monkeypatch.setattr(board.catalog, method, Mock(side_effect=failure("private-detail")))
    response = board.client.post(
        "/api/skill-eval/improve",
        json={"skill_name": "alpha", "change": "Validate totals", "reason": "Missing validation"},
        headers={"user": "admin", "tenant": "tenant-a"},
    )
    assert response.status_code == expected
    assert "private-detail" not in response.text


def test_authenticated_board_and_admin_improvement_only(board, monkeypatch):
    url = "/api/skill-eval/improve"
    request = {"skill_name": "alpha", "change": "Validate totals", "reason": "Missing validation"}
    headers = {"user": "alice", "tenant": "tenant-a"}
    assert board.client.get("/api/skill-eval/scoreboard").status_code == 401
    assert board.client.post(url, json=request).status_code == 401
    assert board.client.post(url, json=request, headers=headers).status_code == 403
    assert board.scores(owner="admin")["alpha"]["builtin"]
    headers["user"] = "admin"
    assert board.client.post(url, json={**request, "action": "promote"}, headers=headers).status_code == 422
    board.model.assert_not_called()
    result = board.client.post(url, json=request, headers=headers)
    assert result.status_code == 200 and result.json()["status"] == "proposed"
    board.model.assert_called_once()
    with owner_context("alice", "tenant-a"):
        assert not board.catalog.list_by_status("proposed")
    with owner_context("admin", "tenant-a"):
        [draft] = board.catalog.list_by_status("proposed")
        assert draft["action"] == "update" and draft["id"] == result.json()["proposal_id"]
        assert board.catalog.update_base("alpha")["base_content"] == content("alpha")
        assert not board.catalog.list_by_status("active")
        shared = board.catalog.share(name=draft["name"], category=draft["category"],
                                     proposal_id=draft["id"], etag=draft["etag"], confirm_share=True)
    with owner_context("alice", "tenant-a"):
        assert board.catalog.list_by_status("proposed")[0]["id"] == shared["id"]
    with owner_context("admin", "other"):
        assert not board.catalog.list_by_status("proposed")
    monkeypatch.setenv("SKILL_ADMINS", "")
    assert not board.client.get("/api/skill-eval/scoreboard", headers=headers).json()["admins_configured"]
    assert board.client.post(url, json=request, headers=headers).status_code == 403


def test_unwritable_local_storage_returns_503(board, monkeypatch, tmp_path):
    from pathlib import Path

    from api import skill_eval_routes

    home = tmp_path / "unwritable"
    monkeypatch.setenv("HARIS_HOME", str(home))
    monkeypatch.delenv("SKILL_EVAL_DB", raising=False)
    monkeypatch.setenv("SKILL_EVAL_BACKEND", "sqlite")
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", SkillEvaluator)
    original = Path.mkdir

    def mkdir(path, *args, **kwargs):
        if path == home:
            raise PermissionError("private-storage-location")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    response = board.client.get("/api/skill-eval/scoreboard", headers={"user": "alice", "tenant": "tenant-a"})
    assert response.status_code == 503
    assert "private-storage-location" not in response.text


def test_catalog_failure_is_not_an_empty_board(board, monkeypatch):
    from services.harness.prompts import get_skill_snapshot

    monkeypatch.setattr(board.catalog, "list_by_status", Mock(side_effect=RuntimeError("private-text")))
    response = board.client.get("/api/skill-eval/scoreboard", headers={"user": "alice", "tenant": "tenant-a"})
    assert response.status_code == 503 and "private-text" not in response.text
    with owner_context("alice", "tenant-a"):
        assert len(get_skill_snapshot().versions) == 3


def test_fresh_board_and_sanitized_failure(board, monkeypatch):
    assert len(board.scores("never_used")) == 3

    def fail(*args):
        raise RuntimeError("private-text")

    store = board.evaluator
    if board.cosmos:
        monkeypatch.setattr(store._store, "get_metrics", fail)
    else:
        monkeypatch.setattr(store, "_init_schema", fail)
    response = board.client.get("/api/skill-eval/scoreboard", headers={"user": "alice", "tenant": "tenant-a"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Skill persistence unavailable"}


def test_sqlite_preserves_scoped_and_unowned_history(tmp_path):
    path = tmp_path / "eval.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE skill_loads (session_id TEXT, skill_name TEXT, loaded_at TEXT,
                                      PRIMARY KEY (session_id, skill_name));
            CREATE TABLE skill_loads_v2 (owner_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
                session_id TEXT NOT NULL, skill_name TEXT NOT NULL, loaded_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, tenant_id, session_id, skill_name));
            INSERT INTO skill_loads VALUES ('same-session', 'legacy', '2020-01-01');
            INSERT INTO skill_loads_v2 VALUES ('alice', 'tenant-a', 'same-session', 'historic', '2021-01-01');
            INSERT INTO skill_loads_v2 VALUES ('alice', 'tenant-b', 'same-session', 'other', '2022-01-01');
        """)
    evaluator = SkillEvaluator(path)
    assert history(evaluator, "alice", "tenant-a") == ["historic"]
    assert history(evaluator, "alice", "tenant-b") == ["other"]
    assert history(evaluator, "default", "default") == ["legacy"]
    assert history(evaluator, "default", "tenant-a") == []


def test_sqlite_upgrade_scoped_loads_replay_and_collisions(tmp_path, monkeypatch):
    from services import owner_context as identity
    from services import skill_eval

    path = tmp_path / "upgrade.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE skill_eval_key (slot INTEGER PRIMARY KEY CHECK(slot=1), secret BLOB NOT NULL);
            INSERT INTO skill_eval_key VALUES (1, randomblob(32));
            CREATE TABLE skill_loads (session_id TEXT, skill_name TEXT, loaded_at TEXT);
            INSERT INTO skill_loads VALUES ('chat', 'alpha', '2020-01-01'), ('chat', 'alpha', '2022-01-01');
        """)
    evaluator = SkillEvaluator(path)
    evaluator._init_schema()
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            INSERT INTO skill_loads_v2 VALUES ('alice', 'tenant-a', 'chat', 'alpha', '2021-01-01');
            INSERT INTO skill_loads_v2 VALUES ('alice', 'tenant-a', 'other', 'alpha', '2022-01-01');
            INSERT INTO skill_loads_v2 VALUES ('bob', 'tenant-a', 'chat', 'alpha', '2023-01-01');
            INSERT INTO skill_loads_v2 VALUES ('alice', 'tenant-b', 'chat', 'alpha', '2024-01-01');
        """)
    monkeypatch.setattr(skill_eval, "LOAD_PAGE_SIZE", 1)
    monkeypatch.setattr(skill_eval, "_scores", lambda counters, checks: counters)
    with owner_context("alice", "tenant-a"):
        identity.set_current_auth_source("entra")
        assert evaluator.get_scoreboard()[0]["chats"] == 1
        assert evaluator.get_scoreboard()[0]["chats"] == 2
        evaluator.record_load("chat", "alpha")
        assert SkillEvaluator(path).get_scoreboard()[0]["chats"] == 2
    with owner_context("default", "default"):
        row, = evaluator.get_scoreboard()
        assert row["chats"] == 1 and row["last_used"].startswith("2022-01-01")


def test_cosmos_preserves_history_and_deduplicates(cosmos_store):
    container = cosmos_store._container
    container.documents.extend([
        {"id": "old", "type": "skill_load", "ownerId": "alice", "tenantId": "tenant-a",
         "session_id": "same-session", "skill_name": "historic", "loaded_at": "2021-01-01"},
        {"id": "old-default", "type": "skill_load", "ownerId": "default",
         "session_id": "same-session", "skill_name": "legacy", "loaded_at": "2020-01-01"},
        {"id": "unknown", "type": "skill_load", "ownerId": "alice",
         "session_id": "same-session", "skill_name": "unknown", "loaded_at": "2020-01-01"},
        {"id": "second", "type": "skill_load", "ownerId": "alice", "tenantId": "tenant-a",
         "session_id": "second-session", "skill_name": "historic", "loaded_at": "2022-01-01"},
    ])
    with owner_context("alice", "tenant-a"):
        cosmos_store.record_load("same-session", "historic")
    assert history(cosmos_store, "alice", "tenant-a") == ["historic"]
    assert history(cosmos_store, "alice", "tenant-b") == []
    assert history(cosmos_store, "default", "default") == ["legacy"]
    assert history(cosmos_store, "default", "tenant-a") == []


def test_cosmos_online_backfill_is_scoped_bounded_and_replayable(cosmos_store, tmp_path, monkeypatch):
    from services import owner_context as identity
    from services import skill_eval

    evaluator = SkillEvaluator(tmp_path / "unused.db")
    evaluator._store = cosmos_store
    container = cosmos_store._container
    base = dict(type="skill_load", ownerId="alice", tenantId="tenant-a", session_id="chat",
                skill_name="alpha", loaded_at="2020-01-01")
    container.documents.extend([
        dict(base, id="legacy"), dict(base, id="new", loaded_at="2022-01-01", status="loaded"),
        dict(base, id="other", session_id="chat-2"), dict(base, id="bad", status="failed", skill_name="beta"),
        dict(base, id="wrong-owner", ownerId="bob", skill_name="beta"),
        dict(base, id="wrong-tenant", tenantId="tenant-b", skill_name="beta"),
        dict(base, id="unknown", tenantId=None, skill_name="beta"),
    ])
    monkeypatch.setattr(skill_eval, "LOAD_PAGE_SIZE", 2)
    monkeypatch.setattr(skill_eval, "_scores", lambda counters, checks: counters)
    with owner_context("alice", "tenant-a"):
        identity.set_current_auth_source("entra")
        assert evaluator.get_scoreboard()[0]["chats"] == 1
        counter, = evaluator.get_scoreboard()
        assert counter["chats"] == 2 and counter["last_used"].startswith("2022-01-01")
        assert evaluator.get_loaded_skills("chat") == ["alpha"]
        evaluator.record_load("chat", "alpha")
        evaluator.record_rating("chat", "alpha", 1, "up", 1)
        evaluator.record_rating("chat", "alpha", 1, "down", 2)
        evaluator._load_cursors.clear()
        for _ in range(3):
            counter, = evaluator.get_scoreboard()
            assert (counter["chats"], counter["up"], counter["down"]) == (2, 0, 1)
    assert container.history_pages == [("alice", "tenant-a", 2)] * 5


def test_cosmos_ids_cannot_collide_across_tenant_boundaries(cosmos_store):
    with owner_context("alice", "tenant-a"):
        cosmos_store.record_load("part\x1fsession", "skill")
    with owner_context("alice", "tenant-a\x1fpart"):
        cosmos_store.record_load("session", "skill")
    assert len(cosmos_store._container.documents) == 2


def test_configured_sqlite_path_and_cosmos_fallback(tmp_path, monkeypatch):
    path = tmp_path / "configured.sqlite"
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    monkeypatch.setenv("SKILL_EVAL_BACKEND", "cosmos")
    monkeypatch.setenv("SKILL_EVAL_DB", str(path))
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    evaluator = SkillEvaluator()
    with owner_context("alice", "tenant-a"):
        evaluator.record_load("session", "skill")
        assert evaluator.get_loaded_skills("session") == ["skill"]
    assert evaluator.db_path == path
    assert path.exists()


def test_strict_cosmos_failure_does_not_fall_back_to_sqlite(tmp_path, monkeypatch):
    path = tmp_path / "forbidden.sqlite"
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    monkeypatch.setenv("SKILL_EVAL_BACKEND", "cosmos")
    monkeypatch.setenv("SKILL_EVAL_DB", str(path))
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    evaluator = SkillEvaluator()
    evaluator.record_load("session", "skill")
    assert evaluator.get_loaded_skills("session") == []
    with pytest.raises(PersistenceUnavailableError):
        evaluator.get_scoreboard()
    assert not path.exists()
    with pytest.raises(PersistenceUnavailableError):
        SkillEvaluator(path)


def test_load_failures_remain_fail_soft(tmp_path, monkeypatch):
    evaluator = SkillEvaluator(tmp_path / "eval.sqlite")

    def fail():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(evaluator, "_init_schema", fail)
    evaluator.record_load("session", "skill")
    assert evaluator.get_loaded_skills("session") == []
    with pytest.raises(PersistenceUnavailableError):
        evaluator.get_scoreboard()
