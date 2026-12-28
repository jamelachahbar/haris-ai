"""Tests for the authenticated response-feedback endpoint."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api import session_routes


@pytest.mark.parametrize("index", [False, True, -1, 0.5, "1", 2**53])
def test_feedback_rejects_non_ordinal_indexes(index):
    with pytest.raises(ValueError):
        session_routes.MessageFeedbackRequest(message_id="client", message_index=index, rating="up")


@pytest.mark.parametrize("seq", [None, False, True, 0, -1, 0.5, "1", 2**53])
def test_feedback_requires_valid_target(seq):
    with pytest.raises(ValueError):
        session_routes.MessageFeedbackRequest(message_id="client", reply_seq=seq, rating="up")


def test_downvote_review_only_after_durable_write(monkeypatch):
    from unittest.mock import Mock

    recorder = Mock()
    recorder.record_feedback.side_effect = RuntimeError("private")
    schedule = Mock()
    monkeypatch.setattr(session_routes, "get_session_recorder", lambda: recorder)
    monkeypatch.setattr(session_routes.review_worker, "schedule_review", schedule)
    body = session_routes.MessageFeedbackRequest(message_id="client", message_index=0,
                                                 rating="down", category="incorrect")
    with pytest.raises(HTTPException):
        asyncio.run(session_routes.submit_message_feedback("chat", body))
    schedule.assert_not_called()


def test_feedback_route_persists_response_feedback(monkeypatch):
    calls = []

    class Recorder:
        def record_feedback(self, *args):
            calls.append(args)

    monkeypatch.setattr(session_routes, "get_session_recorder", lambda: Recorder())
    body = session_routes.MessageFeedbackRequest(
        message_id="message-1",
        message_index=2,
        rating="down",
        category="incomplete",
        reason="Missing the regional comparison.",
    )

    response = asyncio.run(
        session_routes.submit_message_feedback("session-1", body, user=SimpleNamespace())
    )

    assert response == {
        "status": "recorded",
        "session_id": "session-1",
        "message_id": "message-1",
    }
    assert calls == [("session-1", "message-1", 2, "down", "incomplete", "Missing the regional comparison.")]


def test_negative_feedback_requires_a_reason_category(monkeypatch):
    monkeypatch.setattr(
        session_routes,
        "get_session_recorder",
        lambda: pytest.fail("Feedback without a category must not be stored"),
    )
    body = session_routes.MessageFeedbackRequest(
        message_id="message-1", message_index=0, rating="down"
    )

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            session_routes.submit_message_feedback("session-1", body, user=SimpleNamespace())
        )

    assert error.value.status_code == 422


@pytest.mark.parametrize("failure,status", [(PermissionError("foreign session"), 404),
                                            (RuntimeError("private detail"), 503)])
def test_feedback_errors_are_sanitized(monkeypatch, failure, status):
    class Recorder:
        def record_feedback(self, *args):
            raise failure

    monkeypatch.setattr(session_routes, "get_session_recorder", lambda: Recorder())
    body = session_routes.MessageFeedbackRequest(message_id="message-1", message_index=0, rating="up")
    with pytest.raises(HTTPException) as error:
        asyncio.run(session_routes.submit_message_feedback("session-1", body, user=SimpleNamespace()))
    assert error.value.status_code == status
    assert str(failure) not in error.value.detail
