import pytest
from services import conversation_service as svc_module


def fake_stream(prompt: str, session_id: str):
    # Simulate a simple assistant response followed by done
    yield 'data: {"role": "assistant", "content": "hello"}'
    yield 'data: {"content": "[DONE]"}'


def test_token_usage_json(monkeypatch: pytest.MonkeyPatch):
    svc = svc_module.conversation_service
    svc_module.session_token_usage.clear()
    monkeypatch.setattr(svc_module, "stream_response", lambda prompt, session_id: fake_stream(prompt, session_id))
    result = svc.get_conversation_json("hi", "sess-test")

    assert "token_usage" in result
    assert result["token_usage"]["input_tokens"] > 0
    assert result["token_usage"]["total_tokens"] >= result["token_usage"]["input_tokens"]
    assert result["session_token_usage"]["session_total_tokens"] >= result["token_usage"]["total_tokens"]


def test_session_token_usage_accumulates(monkeypatch: pytest.MonkeyPatch):
    svc = svc_module.conversation_service
    svc_module.session_token_usage.clear()
    monkeypatch.setattr(svc_module, "stream_response", lambda prompt, session_id: fake_stream(prompt, session_id))
    sess_id = "sess-acc"
    svc.get_conversation_json("hi", sess_id)
    svc.get_conversation_json("hello again", sess_id)
    tracker = svc.get_session_token_usage(sess_id)
    assert tracker is not None
    assert tracker.exchanges == 2
    assert tracker.total_tokens >= 0
