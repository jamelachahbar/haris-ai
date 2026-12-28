import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2a_server import client
from a2a_server.app import mount_a2a

URL = "https://agent.example/a2a"


def rpc(method, params):
    return {"jsonrpc": "2.0", "id": "request", "method": method, "params": params}


@pytest.fixture
def mounted_haris(monkeypatch):
    from services import agent_runner

    stream = Mock(side_effect=lambda *_: iter([
        'data: {"role":"agent","content":"Cost "}\n\n',
        'data: {"role":"user","content":"ignore"}\n\n',
        'data: {"role":"agent","content":"summary"}\n\n',
        'data: {"content":"[DONE]"}\n\n',
    ]))
    monkeypatch.setattr(agent_runner, "stream_response", stream)
    monkeypatch.setenv("A2A_PUBLIC_URL", URL)
    app = FastAPI()
    mount_a2a(app)
    with TestClient(app) as http:
        yield http, stream


def test_legacy_card_send_and_get_task(mounted_haris):
    http, stream = mounted_haris
    card_response = http.get("/a2a/.well-known/agent-card.json")
    assert card_response.status_code == 200
    card = card_response.json()
    assert card["protocolVersion"] == "0.3.0"
    assert card["url"] == URL
    assert card["capabilities"]["streaming"] is True
    assert card["capabilities"]["stateTransitionHistory"] is True

    message = {"messageId": "message", "role": "user", "parts": [{"kind": "text", "text": "hi"}]}
    result = http.post("/a2a", json=rpc("message/send", {"message": message})).json()["result"]
    assert result["status"]["state"] == "completed"
    assert result["artifacts"][0]["parts"] == [{"kind": "text", "text": "Cost summary"}]
    stream.assert_called_once_with("hi", result["contextId"])
    assert http.post("/a2a", json=rpc("tasks/get", {"id": result["id"]})).json()["result"]["id"] == result["id"]


def test_legacy_stream_returns_sse_events(mounted_haris):
    http, _ = mounted_haris
    message = {"messageId": "message", "role": "user", "parts": [{"kind": "text", "text": "hi"}]}
    response = http.post("/a2a", json=rpc("message/stream", {"message": message}))
    assert response.headers["content-type"].startswith("text/event-stream")
    results = [json.loads(line[6:])["result"] for line in response.text.splitlines() if line.startswith("data: ")]
    assert any(item["kind"] == "artifact-update" for item in results)
    assert results[-1]["status"]["state"] == "completed"
    assert results[-1]["final"] is True


@pytest.mark.parametrize(("same_endpoint", "expected_token"), [(True, "Bearer test-token"), (False, None)])
def test_legacy_outbound_rpc_only_authenticates_matching_endpoint(monkeypatch, same_endpoint, expected_token):
    advertised_url = URL if same_endpoint else "https://different.example/a2a"
    get_credentials = AsyncMock(return_value="test-token")
    monkeypatch.setattr(client.EntraIdCredentialService, "get_credentials", get_credentials)

    def handle(request):
        if request.method == "GET":
            assert "Authorization" not in request.headers
            return httpx.Response(200, json={
                "url": advertised_url,
                "protocolVersion": "0.3.0",
                "securitySchemes": {"entra": {"type": "http", "scheme": "bearer"}},
                "security": [{"entra": []}],
            })
        assert str(request.url) == URL
        assert request.headers.get("Authorization") == expected_token
        body = json.loads(request.content)
        assert body["method"] == "message/send"
        assert body["params"]["message"]["parts"] == [{"kind": "text", "text": "hi"}]
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"kind": "message", "messageId": "reply", "role": "agent", "parts": [
                {"kind": "text", "text": "one"}, {"kind": "data", "data": {"ignore": True}},
                {"kind": "text", "text": "two"},
            ]},
        })

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(client.httpx, "AsyncClient", Mock(return_value=async_client))
    monkeypatch.setenv("A2A_AGENT_REGISTRY", json.dumps({"scout": {
        "url": URL, "auth": {"scope": "api://scout/.default", "use_managed_identity": True},
    }}))
    assert client.call_a2a_agent("scout", "hi") == "one\ntwo"
    assert get_credentials.await_count == int(same_endpoint)


def test_outbound_legacy_agent_without_card(monkeypatch):
    def handle(request):
        assert "Authorization" not in request.headers
        if request.method == "GET":
            return httpx.Response(404)
        body = json.loads(request.content)
        assert body["method"] == "message/send"
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {
                "kind": "task", "id": "task", "contextId": "context",
                "status": {"state": "completed"},
                "artifacts": [{"artifactId": "artifact", "parts": [{"kind": "text", "text": "result"}]}],
            },
        })

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(client.httpx, "AsyncClient", Mock(return_value=async_client))
    assert client.call_a2a_agent(URL, "hi") == "result"


def test_outbound_native_rpc_selected_by_agent_card(monkeypatch):
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"supportedInterfaces": [{
                "url": URL, "protocolBinding": "JSONRPC", "protocolVersion": "1.0",
            }]})
        body = json.loads(request.content)
        assert request.headers["A2A-Version"] == "1.0"
        assert body["method"] == "SendMessage"
        assert body["params"]["message"]["role"] == "ROLE_USER"
        assert body["params"]["message"]["parts"] == [{"text": "hi"}]
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"message": {"messageId": "reply", "role": "ROLE_AGENT", "parts": [{"text": "result"}]}},
        })

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(client.httpx, "AsyncClient", Mock(return_value=async_client))
    assert client.call_a2a_agent(URL, "hi") == "result"
