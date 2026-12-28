from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import skill_eval_routes
from services.owner_context import owner_context
from services.session_store import SqliteSessionRecorder
from services.skill_eval import SkillEvaluator


@pytest.mark.parametrize(
    ("disabled", "evaluator", "expected"),
    [
        ("1", None, "disabled"),
        ("1", SimpleNamespace(_unavailable=False, _initialized=True, _store=None), "disabled"),
        ("", None, "unknown"),
        ("", SimpleNamespace(_unavailable=True, _initialized=False, _store=None), "unavailable"),
        ("", SimpleNamespace(_unavailable=False, _initialized=False, _store=None), "unknown"),
        ("", SimpleNamespace(_unavailable=False, _initialized=True, _store=None), "initialized"),
        ("", SimpleNamespace(_unavailable=False, _initialized=False, _store=object()), "initialized"),
    ],
)
def test_health_is_anonymous_sanitized_and_uses_existing_state(monkeypatch, disabled, evaluator, expected):
    from services import skill_eval

    monkeypatch.setenv("SKILL_EVAL_DISABLE", disabled)
    monkeypatch.setattr(skill_eval, "_evaluator", evaluator)
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: pytest.fail("must not initialize"))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: pytest.fail("must not initialize"))
    if evaluator is not None:
        evaluator.db_path = "cosmos://private-account/private-database/private-container"
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    with TestClient(app) as client:
        response = client.get("/api/skill-eval/health")
    assert response.status_code == 200
    assert response.json() == {"service": "skill-eval", "status": expected}
    assert "private" not in response.text


@pytest.fixture
def evaluation_api(tmp_path, monkeypatch):
    from auth import entra_auth
    from core import config

    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", False)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    evaluator = SkillEvaluator(db_path=tmp_path / "eval.sqlite")
    sessions = SqliteSessionRecorder(db_path=tmp_path / "sessions.sqlite")
    sessions.claim_owner("owned", "owner-a", "tenant-a")
    with owner_context("owner-a", "tenant-a"):
        evaluator.record_load("owned", "shared-skill")
        evaluator.record_grade("owned", "shared-skill", "helpful", "private reasoning")
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: evaluator)
    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: sessions)
    monkeypatch.setattr(evaluator, "_catalog_skill_names", lambda: {"shared-skill"})
    identity = {"owner": "owner-a", "tenant": "tenant-a"}

    def current_user(_token):
        return SimpleNamespace(user_id=identity["owner"], tenant_id=identity["tenant"])

    monkeypatch.setattr(entra_auth, "authenticate_bearer_token", current_user)
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    with TestClient(app, headers={"Authorization": "Bearer valid"}) as client:
        yield client, identity, sessions, evaluator


def test_health_reports_real_initialized_evaluator(evaluation_api, monkeypatch):
    from services import skill_eval

    client, _, _, evaluator = evaluation_api
    monkeypatch.setattr(skill_eval, "_evaluator", evaluator)
    with TestClient(client.app) as anonymous_client:
        response = anonymous_client.get("/api/skill-eval/health")
    assert response.status_code == 200
    assert response.json() == {"service": "skill-eval", "status": "initialized"}
    assert str(evaluator.db_path) not in response.text


def test_scoreboard_catalog_failure_is_sanitized(evaluation_api, monkeypatch, caplog):
    client, _, _, evaluator = evaluation_api

    def fail():
        raise RuntimeError("synthetic-secret-catalog")

    monkeypatch.setattr(evaluator, "_catalog_skill_names", fail)
    response = client.get("/api/skill-eval/scoreboard?view=personal")
    assert response.status_code == 503
    assert response.json()["detail"] == "Skill persistence unavailable"
    assert "synthetic-secret-catalog" not in response.text + caplog.text


def test_routes_authorize_sessions_without_claiming(evaluation_api):
    client, identity, sessions, evaluator = evaluation_api
    assert client.get("/api/skill-eval/loaded/owned").json()["skills"] == ["shared-skill"]
    assert client.get("/api/skill-eval/skill/shared-skill").json()["recent_grades"][0]["reasoning"] == "private reasoning"
    payload = {"session_id": "owned", "skill_name": "missing", "grade": "helpful"}
    assert client.post("/api/skill-eval/grade", json=payload).status_code == 400
    for owner, tenant in [("owner-b", "tenant-a"), ("owner-a", "tenant-b")]:
        identity.update(owner=owner, tenant=tenant)
        assert client.get("/api/skill-eval/loaded/owned").status_code == 404
        payload["skill_name"] = "shared-skill"
        assert client.post("/api/skill-eval/grade", json=payload).status_code == 404
        assert client.get("/api/skill-eval/scoreboard?view=personal").json()["scores"][0]["usage_count"] == 0
        assert client.get("/api/skill-eval/skill/shared-skill").json()["recent_grades"] == []
        assert client.get("/api/skill-eval/loaded/unknown").status_code == 404
        payload["session_id"] = "unknown"
        assert client.post("/api/skill-eval/grade", json=payload).status_code == 404
        payload["session_id"] = "owned"
    with sessions._connect() as conn:
        assert conn.execute("SELECT session_id, owner_id, tenant_id FROM session_owners").fetchall() == [
            ("owned", "owner-a", "tenant-a")
        ]
    with owner_context("owner-a", "tenant-a"):
        assert evaluator.get_recent_grades("shared-skill")[0]["reasoning"] == "private reasoning"


def test_routes_reject_invalid_identity_and_hide_errors(evaluation_api, monkeypatch):
    client, identity, _, evaluator = evaluation_api
    identity["tenant"] = None
    monkeypatch.setattr("core.config.AUTH_DISABLED", False)
    monkeypatch.setattr("core.config.PASSWORD_AUTH_ENABLED", False)
    assert client.get("/api/skill-eval/scoreboard").status_code == 403
    identity["tenant"] = "tenant-a"

    def fail(_skill_name, **_kwargs):
        raise RuntimeError("private token and connection details")

    monkeypatch.setattr(evaluator, "get_recent_grades", fail)
    response = client.get("/api/skill-eval/skill/shared-skill")
    assert response.status_code == 503
    assert "private token" not in response.text


def test_cosmos_session_ownership_check_is_read_only(monkeypatch):
    from services.session_store_cosmos import CosmosSessionRecorder

    class NotFoundError(Exception):
        status_code = 404

    class Container:
        def __init__(self):
            self.items = {"owned::meta": {"ownerId": "owner-a", "tenantId": "tenant-a"}}

        def read_item(self, *, item, partition_key):
            assert item == f"{partition_key}::meta"
            if item not in self.items:
                raise NotFoundError()
            return self.items[item]

        def create_item(self, **kwargs):
            raise AssertionError("Session must not be claimed")

    recorder = CosmosSessionRecorder.__new__(CosmosSessionRecorder)
    recorder._container = Container()
    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: recorder)
    with owner_context("owner-a", "tenant-a"):
        assert skill_eval_routes._session_is_owned("owned")
        assert not skill_eval_routes._session_is_owned("unknown")
    with owner_context("owner-a", "tenant-b"):
        assert not skill_eval_routes._session_is_owned("owned")
    with owner_context("owner-b", "tenant-a"):
        assert not skill_eval_routes._session_is_owned("owned")
    assert list(recorder._container.items) == ["owned::meta"]


def test_password_and_bearer_are_isolated_in_both_mode(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from auth import dependencies, entra_auth
    from auth.models import UserSession
    from core import config
    from services import skill_eval

    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    password = UserSession(user_id="same-owner", username="password", expires_at=datetime.utcnow() + timedelta(hours=1))
    bearer = UserSession(user_id="same-owner", username="entra", tenant_id="tenant-a", expires_at=password.expires_at)

    class AuthStore:
        async def get_session(self, session_id):
            return password if session_id == "valid-cookie" else None

    monkeypatch.setattr(dependencies, "get_session_store", lambda: AuthStore())
    monkeypatch.setattr(entra_auth, "authenticate_bearer_token", lambda token: bearer if token == "valid" else password)
    evaluator = skill_eval.SkillEvaluator(db_path=tmp_path / "eval.sqlite")
    recorder = SqliteSessionRecorder(db_path=tmp_path / "sessions.sqlite")
    recorder.claim_owner("password-session", "same-owner", "default")
    recorder.claim_owner("entra-session", "same-owner", "tenant-a")
    from services.owner_context import set_current_auth_source

    with owner_context("same-owner", None):
        set_current_auth_source("password")
        evaluator.record_load("password-session", "password-skill")
    with owner_context("same-owner", "tenant-a"):
        evaluator.record_load("entra-session", "entra-skill")
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: evaluator)
    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: recorder)
    monkeypatch.setattr(evaluator, "_catalog_skill_names", lambda: set())
    app = FastAPI()
    app.include_router(skill_eval_routes.router)
    with TestClient(app) as client:
        cookie = {"session_id": "valid-cookie"}
        assert client.get("/api/skill-eval/loaded/password-session", cookies=cookie).json()["skills"] == ["password-skill"]
        headers = {"Authorization": "Bearer valid"}
        assert client.get("/api/skill-eval/loaded/entra-session", headers=headers, cookies=cookie).json()["skills"] == ["entra-skill"]
        assert client.get("/api/skill-eval/loaded/password-session", headers=headers, cookies=cookie).status_code == 404
        assert client.get("/api/skill-eval/loaded/entra-session", cookies=cookie).status_code == 404
        assert client.get("/api/skill-eval/scoreboard", headers={"Authorization": "Bearer missing-tenant"}, cookies=cookie).status_code == 403
        assert client.get("/api/skill-eval/scoreboard", cookies={"session_id": "invalid"}).status_code == 401


def test_authenticated_streams_copy_provenance_and_isolate_requests(tmp_path, monkeypatch):
    import asyncio
    import contextvars
    import threading
    from datetime import UTC, datetime, timedelta

    import httpx
    from fastapi import Depends
    from fastapi.responses import StreamingResponse

    from auth import dependencies, entra_auth
    from auth.models import UserSession
    from core import config
    from services.owner_context import current_auth_source, current_owner_id
    from services.skill_eval import evaluation_identity

    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    expires = datetime.now(UTC) + timedelta(hours=1)
    password = UserSession(user_id="same-owner", username="password", expires_at=expires)
    bearer = UserSession(user_id="same-owner", username="entra", tenant_id="tenant-a", expires_at=expires)

    class AuthStore:
        calls = 0

        async def get_session(self, session_id):
            self.calls += 1
            return password if session_id == "valid-cookie" else None

    store = AuthStore()
    monkeypatch.setattr(dependencies, "get_session_store", lambda: store)

    def authenticate_bearer(token):
        if token == "valid":
            return bearer
        if token == "missing-tenant":
            return password
        raise entra_auth.EntraAuthError("invalid token")

    monkeypatch.setattr(entra_auth, "authenticate_bearer_token", authenticate_bearer)
    evaluator = SkillEvaluator(db_path=tmp_path / "stream-eval.sqlite")
    sessions = SqliteSessionRecorder(db_path=tmp_path / "stream-sessions.sqlite")
    sessions.claim_owner("chat", "same-owner", "default")
    sessions.claim_owner("approval", "same-owner", "default")
    sessions.claim_owner("entra", "same-owner", "tenant-a")
    monkeypatch.setattr(skill_eval_routes, "get_skill_evaluator", lambda: evaluator)
    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: sessions)
    app = FastAPI()
    app.include_router(skill_eval_routes.router)

    @app.get("/stream/{session_id}")
    async def stream(session_id: str, user=Depends(dependencies.get_current_user)):
        def produce():
            for index in range(2):
                seen = []

                def agent_work():
                    seen.append((current_auth_source(), evaluation_identity()))
                    evaluator.record_load(session_id, f"skill-{index}")

                context = contextvars.copy_context()
                thread = threading.Thread(target=lambda: context.run(agent_work))
                thread.start()
                thread.join()
                assert seen == [(current_auth_source(), evaluation_identity())]
                with owner_context("different-owner", user.tenant_id):
                    assert current_auth_source() is None
                    if user.tenant_id is None:
                        with pytest.raises(PermissionError):
                            evaluation_identity()
                with owner_context(user.user_id, "different-tenant"):
                    assert current_auth_source() is None
                assert seen[0][1] == evaluation_identity()
                yield f"{seen[0][0]}:{seen[0][1][1]}\n"

        def scoped():
            iterator = iter(produce())
            while True:
                try:
                    with owner_context(user.user_id, user.tenant_id):
                        chunk = next(iterator)
                except StopIteration:
                    return
                yield chunk

        return StreamingResponse(scoped(), media_type="text/plain")

    @app.get("/optional")
    async def optional(user=Depends(dependencies.get_optional_user)):
        return {"authenticated": user is not None, "source": current_auth_source(), "owner": current_owner_id()}

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cookie = {"Cookie": "session_id=valid-cookie"}
            for session_id in ("chat", "approval"):
                response = await client.get(f"/stream/{session_id}", headers=cookie)
                assert response.text.splitlines() == ["password:__haris_local_password__"] * 2
                before = store.calls
                response = await client.get(f"/api/skill-eval/loaded/{session_id}", headers=cookie)
                assert response.json()["skills"] == ["skill-0", "skill-1"]
                assert store.calls == before + 1
            headers = {**cookie, "Authorization": "Bearer valid"}
            response = await client.get("/stream/entra", headers=headers)
            assert response.text.splitlines() == ["entra:tenant-a"] * 2
            assert (await client.get("/api/skill-eval/loaded/entra", headers=headers)).json()["skills"] == ["skill-0", "skill-1"]
            assert (await client.get("/api/skill-eval/loaded/chat", headers=headers)).status_code == 404
            assert (await client.get("/api/skill-eval/scoreboard", headers={**cookie, "Authorization": "Bearer missing-tenant"})).status_code == 403
            assert (await client.get("/stream/chat", headers=cookie)).status_code == 200
            assert (await client.get("/optional", headers={"Cookie": "session_id=invalid"})).json() == {
                "authenticated": False, "source": None, "owner": "default"
            }
            assert (await client.get("/api/skill-eval/scoreboard", headers={**cookie, "Authorization": "Bearer invalid"})).status_code == 401
            monkeypatch.setattr(config, "AUTH_DISABLED", True)
            response = await client.get("/stream/demo")
            assert response.text.splitlines() == ["demo:__haris_local_demo__"] * 2

    contextvars.Context().run(asyncio.run, exercise())


def test_route_storage_failures_and_disabled_are_not_empty_success(evaluation_api, monkeypatch):
    client, _, _, evaluator = evaluation_api
    payload = {"session_id": "owned", "skill_name": "shared-skill", "grade": "helpful"}
    for name in ("", " ", " shared-skill"):
        assert client.post("/api/skill-eval/grade", json={**payload, "skill_name": name}).status_code == 400
    monkeypatch.setenv("SKILL_EVAL_DISABLE", "1")
    assert client.post("/api/skill-eval/grade", json=payload).status_code == 503
    assert client.get("/api/skill-eval/scoreboard?view=personal").status_code == 503
    monkeypatch.delenv("SKILL_EVAL_DISABLE")
    with monkeypatch.context() as patch:
        patch.setattr(evaluator, "record_grade", lambda *_args: None)
        assert client.post("/api/skill-eval/grade", json=payload).status_code == 503

    def broken_connect():
        raise RuntimeError("private storage failure")

    monkeypatch.setattr(evaluator, "_connect", broken_connect)
    for path in ("/api/skill-eval/scoreboard?view=personal", "/api/skill-eval/skill/shared-skill", "/api/skill-eval/loaded/owned"):
        response = client.get(path)
        assert response.status_code == 503
        assert "private storage failure" not in response.text
    assert client.post("/api/skill-eval/grade", json=payload).status_code == 503
    with owner_context("owner-a", "tenant-a"):
        assert evaluator.get_loaded_skills("owned") == []
        with pytest.raises(RuntimeError, match="private storage failure"):
            evaluator.get_personal_scoreboard()


def test_session_ownership_survives_class_replacement_and_reports_failure(evaluation_api, monkeypatch):
    from services import session_store

    client, _, recorder, _ = evaluation_api
    monkeypatch.setattr(session_store, "SqliteSessionRecorder", type("Replacement", (), {}))
    assert client.get("/api/skill-eval/loaded/owned").status_code == 200
    assert client.get("/api/skill-eval/loaded/unknown").status_code == 404
    monkeypatch.setattr(recorder, "_connect", lambda: (_ for _ in ()).throw(RuntimeError("storage down")))
    assert client.get("/api/skill-eval/loaded/owned").status_code == 503


def test_cosmos_read_failures_are_not_not_found(evaluation_api, monkeypatch):
    client, _, recorder, evaluator = evaluation_api

    class BrokenContainer:
        def read_item(self, **_kwargs):
            raise RuntimeError("private storage failure")

    class Recorder:
        _container = BrokenContainer()

        def _meta_id(self, session_id):
            return f"{session_id}::meta"

    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: Recorder())
    assert client.get("/api/skill-eval/loaded/owned").status_code == 503
    assert client.post("/api/skill-eval/grade", json={"session_id": "unknown", "skill_name": "x", "grade": "helpful"}).status_code == 503
    monkeypatch.setattr("services.session_store.get_session_recorder", lambda: recorder)

    class BrokenEvalStore:
        def get_loaded_skills(self, _session_id):
            raise RuntimeError("private query failure")

    evaluator._store = BrokenEvalStore()
    assert client.get("/api/skill-eval/loaded/owned").status_code == 503
    assert client.get("/api/skill-eval/scoreboard?view=personal").status_code == 503
    assert client.post("/api/skill-eval/grade", json={"session_id": "owned", "skill_name": "x", "grade": "helpful"}).status_code == 503
    with owner_context("owner-a", "tenant-a"):
        assert evaluator.get_loaded_skills("owned") == []
        with pytest.raises(AttributeError):
            evaluator.get_personal_scoreboard()
