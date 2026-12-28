from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import skill_eval_routes


@pytest.mark.parametrize(
    ("disabled", "evaluator", "expected"),
    [
        ("1", None, "disabled"),
        ("true", SimpleNamespace(_unavailable=False, _initialized=True, _store=None), "disabled"),
        ("", None, "unknown"),
        ("", SimpleNamespace(_unavailable=True, _initialized=False, _store=None), "unavailable"),
        ("", SimpleNamespace(_unavailable=False, _initialized=False, _store=None), "unknown"),
        ("", SimpleNamespace(_unavailable=False, _initialized=True, _store=None), "initialized"),
        ("", SimpleNamespace(_unavailable=False, _initialized=False, _store=object()), "initialized"),
    ],
)
def test_health_is_anonymous_sanitized_and_does_not_initialize(
    monkeypatch, disabled, evaluator, expected
):
    from services import skill_eval

    monkeypatch.setenv("SKILL_EVAL_DISABLE", disabled)
    monkeypatch.setattr(skill_eval, "_evaluator", evaluator)
    monkeypatch.setattr(
        skill_eval_routes, "get_skill_evaluator", lambda: pytest.fail("must not initialize")
    )
    monkeypatch.setattr(
        skill_eval, "get_skill_evaluator", lambda: pytest.fail("must not initialize")
    )
    if evaluator is not None:
        evaluator.db_path = "cosmos://private-account/private-database/private-container"

    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    with TestClient(app) as client:
        response = client.get("/api/skill-eval/health")

    assert response.status_code == 200
    assert response.json() == {"service": "skill-eval", "status": expected}
    assert "private" not in response.text


def test_improve_returns_forbidden_when_factory_identity_is_missing(monkeypatch):
    from auth.dependencies import get_current_user

    def deny():
        raise PermissionError("missing identity")

    monkeypatch.setenv("SKILL_ADMINS", "admin")
    monkeypatch.setattr(skill_eval_routes, "get_skill_factory", deny)
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    app.dependency_overrides[get_current_user] = lambda: {"username": "admin"}
    with TestClient(app) as client:
        response = client.post(
            "/api/skill-eval/improve",
            json={"skill_name": "sample", "change": "clarify", "reason": "accuracy"},
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "Verified tenant required"


def test_loaded_skills_requires_session_ownership_and_reports_storage_errors(tmp_path, monkeypatch):
    from auth.dependencies import get_current_user
    from services.owner_context import owner_context, set_current_owner, set_current_auth_source
    from services.session_store import SqliteSessionRecorder
    from services.skill_eval import SkillEvaluator

    recorder = SqliteSessionRecorder(db_path=tmp_path / "sessions.sqlite")
    recorder.claim_owner("owned", "author", "alpha")
    evaluator = SkillEvaluator(db_path=tmp_path / "evaluation.sqlite")
    with owner_context("author", "alpha"):
        evaluator.record_load("owned", "cost-review")
    identity = {"owner": "author", "tenant": "alpha"}

    async def current_user():
        set_current_owner(identity["owner"], identity["tenant"])
        set_current_auth_source("entra")
        return SimpleNamespace(user_id=identity["owner"], tenant_id=identity["tenant"])

    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: recorder)
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: evaluator)
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    app.dependency_overrides[get_current_user] = current_user
    with TestClient(app) as client:
        response = client.get("/api/skill-eval/loaded/owned")
        assert response.status_code == 200
        assert response.json() == {"session_id": "owned", "count": 1, "skills": ["cost-review"]}
        for owner, tenant in (("other", "alpha"), ("author", "beta")):
            identity.update(owner=owner, tenant=tenant)
            assert client.get("/api/skill-eval/loaded/owned").status_code == 404
        identity.update(owner="author", tenant="alpha")
        assert client.get("/api/skill-eval/loaded/unknown").status_code == 404
        with monkeypatch.context() as patch:
            patch.setattr(evaluator, "_connect", lambda: (_ for _ in ()).throw(RuntimeError("private query")))
            failure = client.get("/api/skill-eval/loaded/owned")
            assert failure.status_code == 503 and "private query" not in failure.text
        monkeypatch.setattr(recorder, "_connect", lambda: (_ for _ in ()).throw(RuntimeError("private storage")))
        failure = client.get("/api/skill-eval/loaded/owned")
        assert failure.status_code == 503 and "private storage" not in failure.text


def test_cosmos_session_ownership_is_read_only_and_fails_closed():
    from services.owner_context import owner_context
    from services.session_store_cosmos import CosmosSessionRecorder

    class NotFound(Exception):
        status_code = 404

    class Container:
        def read_item(self, *, item, partition_key):
            assert item == f"{partition_key}::meta"
            if partition_key == "missing":
                raise NotFound()
            if partition_key == "broken":
                raise RuntimeError("unavailable")
            return {"ownerId": "author", "tenantId": "alpha"}

        def create_item(self, **kwargs):
            pytest.fail("ownership check must not create a session")

    recorder = CosmosSessionRecorder.__new__(CosmosSessionRecorder)
    recorder._container = Container()
    with owner_context("author", "alpha"):
        assert recorder.owns_existing_session("owned")
        assert not recorder.owns_existing_session("missing")
        with pytest.raises(RuntimeError, match="unavailable"):
            recorder.owns_existing_session("broken")
    for owner, tenant in (("other", "alpha"), ("author", "beta")):
        with owner_context(owner, tenant):
            assert not recorder.owns_existing_session("owned")


def test_loaded_skills_separates_password_and_entra_sessions(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from auth import dependencies, entra_auth
    from auth.models import UserSession
    from core import config
    from services.owner_context import owner_context, set_current_auth_source
    from services.session_store import SqliteSessionRecorder
    from services.skill_eval import SkillEvaluator

    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    expires = datetime.now(UTC) + timedelta(hours=1)
    password = UserSession(user_id="same-owner", username="password", expires_at=expires)
    entra = UserSession(user_id="same-owner", username="entra", tenant_id="alpha", expires_at=expires)

    class AuthStore:
        async def get_session(self, session_id):
            return password if session_id == "valid-cookie" else None

    monkeypatch.setattr(dependencies, "get_session_store", lambda: AuthStore())
    monkeypatch.setattr(entra_auth, "authenticate_bearer_token", lambda token: entra)
    recorder = SqliteSessionRecorder(db_path=tmp_path / "sessions.sqlite")
    recorder.claim_owner("password-chat", "same-owner", "default")
    recorder.claim_owner("entra-chat", "same-owner", "alpha")
    evaluator = SkillEvaluator(db_path=tmp_path / "evaluation.sqlite")
    with owner_context("same-owner", None):
        set_current_auth_source("password")
        evaluator.record_load("password-chat", "password-skill")
    with owner_context("same-owner", "alpha"):
        set_current_auth_source("entra")
        evaluator.record_load("entra-chat", "entra-skill")
    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: recorder)
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: evaluator)
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    with TestClient(app, cookies={"session_id": "valid-cookie"}) as client:
        bearer = {"Authorization": "Bearer valid"}
        assert client.get("/api/skill-eval/loaded/password-chat").json()["skills"] == ["password-skill"]
        assert client.get("/api/skill-eval/loaded/entra-chat", headers=bearer).json()["skills"] == ["entra-skill"]
        assert client.get("/api/skill-eval/loaded/password-chat", headers=bearer).status_code == 404
        assert client.get("/api/skill-eval/loaded/entra-chat").status_code == 404


def test_loaded_skills_reads_legacy_password_scope_without_crossing_tenants(tmp_path):
    from services.owner_context import owner_context, set_current_auth_source
    from services.skill_eval import SkillEvaluator

    evaluator = SkillEvaluator(db_path=tmp_path / "evaluation.sqlite")
    evaluator._init_schema()
    with evaluator._connect() as conn:
        conn.executemany(
            "INSERT INTO skill_loads_v2 VALUES (?, ?, ?, ?, ?)",
            [
                ("author", "__haris_local_password__", "chat", "legacy", "2026-01-01"),
                ("author", "__haris_local_password__", "chat", "both", "2026-01-01"),
                ("author", "haris:password:v1", "chat", "both", "2026-01-02"),
                ("author", "haris:password:v1", "chat", "current", "2026-01-03"),
                ("other", "__haris_local_password__", "chat", "other-owner", "2026-01-01"),
                ("author", "alpha", "chat", "entra", "2026-01-01"),
            ],
        )
    with owner_context("author", None):
        set_current_auth_source("password")
        assert evaluator.get_loaded_skills("chat", strict=True) == ["legacy", "both", "current"]
    with owner_context("author", "alpha"):
        set_current_auth_source("entra")
        assert evaluator.get_loaded_skills("chat", strict=True) == ["entra"]
    with owner_context("author", "__haris_local_password__"):
        set_current_auth_source("entra")
        with pytest.raises(PermissionError):
            evaluator.get_loaded_skills("chat", strict=True)


def test_cosmos_loaded_skills_reads_legacy_password_scope_without_crossing_tenants():
    from services.owner_context import owner_context, set_current_auth_source
    from services.skill_eval_store_cosmos import CosmosSkillEvalStore

    class Container:
        def __init__(self):
            self.scopes = []

        def query_items(self, *, query, parameters, partition_key):
            params = {item["name"]: item["value"] for item in parameters}
            self.scopes.append((partition_key, params["@tenant_id"]))
            data = {
                "__haris_local_password__": [
                    {"skill_name": "legacy", "loaded_at": "2026-01-01"},
                    {"skill_name": "both", "loaded_at": "2026-01-01"},
                ],
                "haris:password:v1": [
                    {"skill_name": "both", "loaded_at": "2026-01-02"},
                    {"skill_name": "current", "loaded_at": "2026-01-03"},
                ],
                "alpha": [{"skill_name": "entra", "loaded_at": "2026-01-01"}],
            }
            return data.get(params["@tenant_id"], [])

    store = CosmosSkillEvalStore.__new__(CosmosSkillEvalStore)
    store._container = Container()
    with owner_context("author", None):
        set_current_auth_source("password")
        assert store.get_loaded_skills("chat") == ["legacy", "both", "current"]
    assert set(store._container.scopes) == {
        ("author", "__haris_local_password__"), ("author", "haris:password:v1")
    }
    store._container.scopes.clear()
    with owner_context("author", "alpha"):
        set_current_auth_source("entra")
        assert store.get_loaded_skills("chat") == ["entra"]
    assert store._container.scopes == [("author", "alpha")]


def test_manual_grade_is_private_and_requires_owned_loaded_skill(tmp_path, monkeypatch):
    from auth.dependencies import get_current_user
    from services.owner_context import owner_context, set_current_owner, set_current_auth_source
    from services.session_store import SqliteSessionRecorder
    from services.skill_eval import SkillEvaluator

    recorder = SqliteSessionRecorder(db_path=tmp_path / "sessions.sqlite")
    recorder.claim_owner("owned", "author", "alpha")
    evaluator = SkillEvaluator(db_path=tmp_path / "evaluation.sqlite")
    with owner_context("author", "alpha"):
        evaluator.record_load("owned", "cost-review")
    identity = {"owner": "author", "tenant": "alpha"}

    async def current_user():
        set_current_owner(identity["owner"], identity["tenant"])
        set_current_auth_source("entra")
        return SimpleNamespace(user_id=identity["owner"], tenant_id=identity["tenant"])

    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: recorder)
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: evaluator)
    monkeypatch.setattr("services.harness.prompts.get_skill_snapshot",
                        lambda **kwargs: SimpleNamespace(versions={"cost-review": object()}))
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    app.dependency_overrides[get_current_user] = current_user
    grade = {"session_id": "owned", "skill_name": "cost-review", "grade": "helpful",
             "reasoning": "Private review"}
    with TestClient(app) as client:
        assert client.post("/api/skill-eval/grade", json=grade).status_code == 200
        grade.update(grade="partial", reasoning="Updated")
        assert client.post("/api/skill-eval/grade", json=grade).status_code == 200
        detail = client.get("/api/skill-eval/skill/cost-review")
        assert detail.status_code == 200
        assert detail.json()["skill"]["usage_count"] == 1
        assert detail.json()["skill"]["partial_count"] == 1
        assert detail.json()["recent_grades"][0]["reasoning"] == "Updated"
        personal = client.get("/api/skill-eval/scoreboard?view=personal")
        assert personal.status_code == 200
        assert personal.json()["scores"][0]["quality_graded"] == 1
        assert personal.json()["scores"][0]["helpful_rate"] == 0.5
        assert client.post("/api/skill-eval/grade", json={**grade, "grade": "unknown"}).status_code == 400
        assert client.post("/api/skill-eval/grade", json={**grade, "skill_name": "unloaded"}).status_code == 400
        for owner, tenant in (("other", "alpha"), ("author", "beta")):
            identity.update(owner=owner, tenant=tenant)
            assert client.post("/api/skill-eval/grade", json=grade).status_code == 404
            detail = client.get("/api/skill-eval/skill/cost-review")
            assert detail.status_code == 200
            assert detail.json()["skill"]["usage_count"] == 0
            assert detail.json()["recent_grades"] == []
        identity.update(owner="author", tenant="alpha")
        with monkeypatch.context() as patch:
            patch.setattr(evaluator, "record_grade", lambda *args: (_ for _ in ()).throw(RuntimeError("secret")))
            failure = client.post("/api/skill-eval/grade", json=grade)
            assert failure.status_code == 503 and "secret" not in failure.text

    with owner_context("author", "alpha"):
        grades = evaluator.get_recent_grades("cost-review")
        assert len(grades) == 1
        assert grades[0]["grade"] == "partial" and grades[0]["reasoning"] == "Updated"
    with owner_context("other", "alpha"):
        assert evaluator.get_recent_grades("cost-review") == []
    with owner_context("author", "beta"):
        assert evaluator.get_recent_grades("cost-review") == []
    with evaluator._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM skill_counters").fetchone()[0] == 1


def test_personal_scores_deduplicate_loads_and_exclude_not_used(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from services.owner_context import owner_context, set_current_auth_source
    from services.skill_eval import SkillEvaluator

    evaluator = SkillEvaluator(db_path=tmp_path / "evaluation.sqlite")
    evaluator._init_schema()
    now = datetime.now(UTC).isoformat()
    with evaluator._connect() as conn:
        conn.executemany("INSERT INTO skill_loads_v2 VALUES (?, ?, ?, ?, ?)", [
            ("author", "__haris_local_password__", "same", "review", now),
            ("author", "haris:password:v1", "same", "review", now),
        ])
        conn.executemany("INSERT INTO skill_grades_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
            ("author", "__haris_local_password__", "same", "review", "helpful", "", now, "manual"),
            ("author", "__haris_local_password__", "unused", "review", "not_used", "", now, "manual"),
        ])
    with owner_context("author", None):
        set_current_auth_source("password")
        [score] = evaluator.get_personal_scoreboard()
        assert score.usage_count == 1
        assert score.quality_graded == 1 and score.total_graded == 2
        assert score.helpful_rate == 1.0 and score.status == "active"
        monkeypatch.setenv("SKILL_EVAL_MIN_GRADES", "1")
        monkeypatch.setenv("SKILL_EVAL_BAD_RATE", "1.1")
        assert evaluator.get_personal_scoreboard()[0].status == "underperforming"


def test_cosmos_manual_grade_uses_legacy_documents_and_etag():
    from services.owner_context import owner_context, set_current_auth_source
    from services.skill_eval_store_cosmos import CosmosSkillEvalStore

    class Conflict(Exception):
        status_code = 409

    class Container:
        def __init__(self):
            self.items = {}

        def query_items(self, *, query, parameters, partition_key):
            params = {item["name"]: item["value"] for item in parameters}
            if params["@type"] == "skill_load":
                if partition_key != "author" or params.get("@tenant", params.get("@tenant_id")) != "alpha":
                    return []
                return [{"session_id": "chat", "skill_name": "cost-review", "loaded_at": "2026-01-01"}]
            if "SELECT TOP" in query:
                return [{key: value for key, value in item.items() if key in
                         {"skill_name", "grade", "graded_at"}}
                        for item in self.items.values() if item["ownerId"] == partition_key
                        and item["tenantId"] == params["@tenant"]]
            return [{key: value for key, value in item.items() if key in
                     {"session_id", "grade", "reasoning", "graded_at", "grade_source"}}
                    for item in self.items.values() if item["ownerId"] == partition_key
                    and item["tenantId"] == params["@tenant"]
                    and item["skill_name"] == params["@skill_name"]]

        def create_item(self, *, body):
            if body["id"] in self.items:
                raise Conflict()
            self.items[body["id"]] = {**body, "_etag": "v1"}

        def read_item(self, *, item, partition_key):
            doc = self.items[item]
            assert doc["ownerId"] == partition_key
            return doc

        def replace_item(self, *, item, body, etag, match_condition):
            assert etag == "v1" and match_condition.name == "IfNotModified"
            self.items[item] = {**body, "_etag": "v2"}

    store = CosmosSkillEvalStore.__new__(CosmosSkillEvalStore)
    store._container = Container()
    with owner_context("author", "alpha"):
        set_current_auth_source("entra")
        store.record_grade("chat", "cost-review", "helpful", "First")
        store.record_grade("chat", "cost-review", "partial", "Updated")
        assert store.get_recent_grades("cost-review")[0]["reasoning"] == "Updated"
        loads, grades = store.get_personal_history(("alpha",), "alpha")
        assert loads == [("chat", "cost-review", "2026-01-01")]
        assert grades[0][:2] == ("cost-review", "partial")
        [doc] = store._container.items.values()
        assert doc["schemaVersion"] == 2 and doc["tenantId"] == "alpha"
        doc["_etag"] = "*"
        with pytest.raises(ValueError, match="ETag"):
            store.record_grade("chat", "cost-review", "helpful")
        store.record_outcome("chat", 0.2, 20, 1)
        store.record_outcome("chat", 0.8, 30, 0)
        outcome = next(item for item in store._container.items.values() if item["type"] == "session_outcome")
        assert outcome["success_signal"] == 0.8 and outcome["transcript_len"] == 30
    with owner_context("other", "alpha"):
        set_current_auth_source("entra")
        assert store.get_recent_grades("cost-review") == []
