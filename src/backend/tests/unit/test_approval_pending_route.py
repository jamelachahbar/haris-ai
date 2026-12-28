"""Pending approvals can be presented again after the dialog is dismissed or the chat remounts."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api import routes
from auth.dependencies import get_current_user
from auth.models import UserSession
from services.harness import runner

SESSION = "session-pending-approval"
USER = UserSession(user_id="owner", username="owner", expires_at=datetime.utcnow() + timedelta(hours=1))


def _request(request_id="req-1", name="query_costs", arguments='{"scope":"subscription"}'):
    return SimpleNamespace(id=request_id, function_call=SimpleNamespace(name=name, arguments=arguments))


def _client():
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: USER
    return TestClient(app)


@pytest.mark.parametrize("fields", [
    {}, {"request_ids": []}, {"request_ids": [" "]}, {"request_ids": ["a", "a"]},
    {"request_ids": "a"}, {"request_ids": [None]}, {"request_ids": ["a"], "approved": "yes"},
])
def test_decision_requires_explicit_batch(fields):
    response = _client().post(
        "/api/approval-response", json={"sessionId": SESSION, "approved": True, **fields},
    )
    assert response.status_code == 422


def test_pending_requests_only_when_ready(monkeypatch):
    monkeypatch.setitem(runner.session_pending_approvals, SESSION, {"requests": [_request()]})
    assert runner.pending_approval_requests(SESSION) == [
        {"function_name": "query_costs", "arguments": '{"scope":"subscription"}', "request_id": "req-1"},
    ]
    for status in ("collecting", "running", "uncertain", "completed"):
        runner.session_pending_approvals[SESSION]["status"] = status
        assert runner.pending_approval_requests(SESSION) == []
    assert runner.pending_approval_requests("unknown-session") == []


@pytest.mark.parametrize("ids", [["a"], ["b", "a"], ["a", "b", "c"], ["a", "stale"]])
def test_post_rejects_nonmatching_batch_before_stream(monkeypatch, ids):
    async def authorize(*_args):
        pass

    monkeypatch.setattr(routes, "_authorize_chat_session", authorize)
    monkeypatch.setattr(routes, "stream_approval_response", lambda *_: pytest.fail("stale decision"))
    pending = {"status": "ready", "requests": [_request("a"), _request("b")]}
    monkeypatch.setitem(runner.session_pending_approvals, SESSION, pending)
    body = {"sessionId": SESSION, "approved": False, "request_ids": ids}
    assert _client().post("/api/approval-response", json=body).status_code == 409
    assert pending["status"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ready", "completed"])
async def test_batch_replaced_after_http_check_is_not_decided_or_replayed(monkeypatch, status):
    async def authorize(*_args):
        pass

    monkeypatch.setattr(routes, "_authorize_chat_session", authorize)
    monkeypatch.setitem(runner.session_pending_approvals, SESSION, {"requests": [_request("old")]})
    body = routes.ApprovalResponseInput(sessionId=SESSION, approved=True, request_ids=["old"])
    response = await routes.approval_response(body, USER)
    replacement = {"status": status, "requests": [_request("new")], "events": ["private result"]}
    runner.session_pending_approvals[SESSION] = replacement
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: pytest.fail("stale execution"))
    events = "".join([event async for event in response.body_iterator])
    assert "Approval changed" in events and "private result" not in events
    assert "decision" not in replacement and events.count("[DONE]") == 1


def test_route_returns_requests_to_session_owner(monkeypatch):
    monkeypatch.setitem(runner.session_pending_approvals, SESSION, {"requests": [_request()]})
    checked = []

    async def authorize(session_id, user):
        checked.append((session_id, user.user_id))

    monkeypatch.setattr(routes, "_authorize_chat_session", authorize)
    response = _client().get("/api/approval-pending", params={"sessionId": SESSION})
    assert response.status_code == 200
    assert response.json()["requests"][0]["request_id"] == "req-1"
    assert checked == [(SESSION, "owner")]


def test_password_cookie_binds_chat_and_continuation_to_password_team(monkeypatch):
    from unittest.mock import AsyncMock

    from auth import dependencies
    from core import config
    from services import agent_runner, owner_context, review_worker, skill_store
    from services.tool_steps import ToolTurn

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant-a")
    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
    auth_store = SimpleNamespace(get_session=AsyncMock(return_value=USER))
    monkeypatch.setattr(dependencies, "get_session_store", lambda: auth_store)
    claims = []
    monkeypatch.setattr(agent_runner, "require_session_owner", lambda *args: claims.append(args))
    monkeypatch.setattr(review_worker, "schedule_review", lambda *args, **kwargs: None)
    monkeypatch.setitem(runner.session_pending_approvals, SESSION, {"requests": [_request()]})
    turns = []

    def stream(*args):
        assert owner_context.current_auth_source() == "password"
        assert owner_context.current_identity_tenant_id() is None
        assert owner_context.current_tenant_id() == "default"
        assert skill_store.team(cosmos=True) == skill_store.PASSWORD_TEAM
        if turns:
            assert turns[0].matches(SESSION)
        turns.append(ToolTurn(SESSION))
        yield "verified"

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_conversation_service] = lambda: SimpleNamespace(stream_conversation=stream)
    monkeypatch.setattr(routes, "stream_approval_response", stream)
    client = TestClient(app)
    client.cookies.set("session_id", "test-only")
    query = {"prompt": "test", "sessionId": SESSION}
    assert client.get("/api/ask-stream", params=query).text == "verified"
    body = {"sessionId": SESSION, "approved": False, "request_ids": ["req-1"]}
    assert client.post("/api/approval-response", json=body).text == "verified"
    assert len(turns) == 2
    assert claims == [(SESSION, USER.user_id, "default")] * 2
    with owner_context.owner_context(USER.user_id, None):
        assert not turns[0].matches(SESSION)
    auth_store.get_session.return_value = USER.model_copy(update={"tenant_id": "tenant-a"})
    assert client.get("/api/ask-stream", params=query).status_code == 401


def test_route_hides_foreign_and_unknown_sessions(monkeypatch):
    monkeypatch.setitem(runner.session_pending_approvals, SESSION, {"requests": [_request()]})

    async def deny(*_args):
        raise HTTPException(status_code=404, detail="Session not found. Start a new chat.")

    monkeypatch.setattr(routes, "_authorize_chat_session", deny)
    client = _client()
    assert client.get("/api/approval-pending", params={"sessionId": SESSION}).json() == {"requests": []}
    assert client.get("/api/approval-pending", params={"sessionId": "unknown"}).json() == {"requests": []}
