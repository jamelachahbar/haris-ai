"""Unit tests for SQLiteHistoryProvider (PR #74).

Verifies that:
  - the provider implements the framework HistoryProvider contract
  - save_messages persists user + assistant turns to the underlying SQLite
  - title is set from the first user message (once per session)
  - tool/system messages are filtered out (only user + assistant persist)
  - empty/whitespace content is skipped
  - load_messages defaults to False (audit-only mode) and get_messages
    returns an empty list
  - exceptions in the recorder don't propagate
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Add backend/ to sys.path so 'services' imports resolve
BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _fresh(monkeypatch, tmp_path):
    """Build a SQLiteHistoryProvider against a scratch DB."""
    monkeypatch.setenv("HARIS_SESSION_STORE_DB", str(tmp_path / "sessions.sqlite"))
    import services.session_store as ss
    importlib.reload(ss)
    import services.sqlite_history_provider as shp
    importlib.reload(shp)
    return shp, ss


def _mk_msg(role: str, text: str):
    """Build a minimal duck-typed framework Message."""
    msg = MagicMock()
    msg.role = role
    msg.text = text
    msg.contents = []
    return msg


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


# ----------------------------------------------------------------------
# Construction
# ----------------------------------------------------------------------

def test_defaults_audit_only_mode(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    p = shp.SQLiteHistoryProvider()
    assert p.source_id == shp.DEFAULT_SOURCE_ID
    assert p.load_messages is False  # audit-only mode is the PR #74 default
    assert p.store_inputs is True
    assert p.store_outputs is True


def test_custom_source_id(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    p = shp.SQLiteHistoryProvider(source_id="custom.id")
    assert p.source_id == "custom.id"


def test_injected_recorder_used(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    p = shp.SQLiteHistoryProvider(recorder=fake)
    assert p._recorder is fake


# ----------------------------------------------------------------------
# Framework hook: get_messages (audit-only returns empty)
# ----------------------------------------------------------------------

def test_get_messages_returns_empty_in_audit_mode(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    p = shp.SQLiteHistoryProvider()
    out = _run(p.get_messages("session-abc"))
    assert out == []


# ----------------------------------------------------------------------
# Framework hook: save_messages
# ----------------------------------------------------------------------

def test_save_messages_persists_user_and_assistant(monkeypatch, tmp_path):
    shp, ss = _fresh(monkeypatch, tmp_path)
    fake_recorder = MagicMock()
    p = shp.SQLiteHistoryProvider(recorder=fake_recorder)
    _run(p.save_messages("s1", [_mk_msg("user", "hello"), _mk_msg("assistant", "hi")]))
    calls = fake_recorder.add_message.call_args_list
    assert len(calls) == 2
    assert calls[0].args == ("s1", "user", "hello")
    assert calls[1].args == ("s1", "assistant", "hi")


def test_save_messages_sets_title_once(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    p = shp.SQLiteHistoryProvider(recorder=fake)
    _run(p.save_messages("s1", [_mk_msg("user", "first prompt")]))
    _run(p.save_messages("s1", [_mk_msg("user", "second prompt")]))
    # set_title only fires on the very first user message for the session
    fake.set_title.assert_called_once_with("s1", "first prompt")


def test_save_messages_filters_tool_and_system(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    p = shp.SQLiteHistoryProvider(recorder=fake)
    _run(p.save_messages("s1", [
        _mk_msg("system", "you are helpful"),
        _mk_msg("tool", '{"result": 42}'),
        _mk_msg("user", "hello"),
    ]))
    persisted_roles = [c.args[1] for c in fake.add_message.call_args_list]
    assert persisted_roles == ["user"]


def test_save_messages_skips_empty_content(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    p = shp.SQLiteHistoryProvider(recorder=fake)
    _run(p.save_messages("s1", [
        _mk_msg("user", ""),
        _mk_msg("user", "   "),
        _mk_msg("assistant", "real reply"),
    ]))
    persisted_text = [c.args[2] for c in fake.add_message.call_args_list]
    assert persisted_text == ["real reply"]


def test_real_framework_messages_exclude_reasoning_and_function_calls(monkeypatch, tmp_path):
    from agent_framework import Content, Message

    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    provider = shp.SQLiteHistoryProvider(recorder=fake)
    messages = [
        Message(role="assistant", contents=[Content.from_text_reasoning(text="private")]),
        Message(role="assistant", contents=[
            Content.from_text_reasoning(text="secret"),
            Content.from_text("visible"),
            Content.from_function_call("call", "tool", arguments={"value": "hidden"}),
        ]),
    ]
    _run(provider.save_messages("s1", messages))
    fake.add_message.assert_called_once_with("s1", "assistant", "visible")


def test_legacy_typed_reasoning_is_not_text(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock()
    message = _mk_msg("assistant", "private")
    message.type = "text_reasoning"
    _run(shp.SQLiteHistoryProvider(recorder=recorder).save_messages("s1", [message]))
    recorder.add_message.assert_not_called()


def test_save_messages_skips_when_no_session_id(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    p = shp.SQLiteHistoryProvider(recorder=fake)
    _run(p.save_messages(None, [_mk_msg("user", "x")]))
    _run(p.save_messages("", [_mk_msg("user", "x")]))
    fake.add_message.assert_not_called()


def test_save_messages_swallows_recorder_exception(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    fake = MagicMock()
    fake.add_message.side_effect = RuntimeError("disk on fire")
    p = shp.SQLiteHistoryProvider(recorder=fake)
    # Must not raise — recording failures cannot break an agent turn.
    _run(p.save_messages("s1", [_mk_msg("user", "hi")]))


# ----------------------------------------------------------------------
# Integration with the real SessionRecorder + SQLite
# ----------------------------------------------------------------------

def test_integration_with_real_recorder(monkeypatch, tmp_path):
    shp, ss = _fresh(monkeypatch, tmp_path)
    recorder = ss.SessionRecorder(db_path=tmp_path / "real.sqlite")
    p = shp.SQLiteHistoryProvider(recorder=recorder)
    _run(p.save_messages("s-int", [
        _mk_msg("user", "what is FOCUS?"),
        _mk_msg("assistant", "FinOps Open Cost & Usage Spec."),
    ]))
    # The recorder's own search/browse should now find this session
    sessions = recorder.browse(limit=5)
    assert any(s.get("session_id") == "s-int" for s in sessions)
    titles = [s.get("title") for s in sessions if s.get("session_id") == "s-int"]
    assert titles and "FOCUS" in (titles[0] or "")


def test_real_sqlite_search_excludes_reasoning_and_tool_content(monkeypatch, tmp_path):
    from agent_framework import Content, Message

    from services.owner_context import current_owner_id, current_tenant_id

    shp, ss = _fresh(monkeypatch, tmp_path)
    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    recorder = ss.SessionRecorder(db_path=tmp_path / "privacy.sqlite")
    recorder.claim_owner("privacy", current_owner_id(), current_tenant_id())
    provider = shp.SQLiteHistoryProvider(recorder=recorder)
    _run(provider.save_messages("privacy", [
        Message(role="assistant", contents=[Content.from_text_reasoning(text="reasoningsecret")]),
        Message(role="assistant", contents=[
            Content.from_text("visibleanswer"),
            Content.from_text_reasoning(text="anothersecret"),
            Content.from_function_call("call", "tool", arguments={"value": "toolsecret"}),
        ]),
    ]))
    assert recorder.search("visibleanswer")
    assert not recorder.search("reasoningsecret")
    assert not recorder.search("anothersecret")
    assert not recorder.search("toolsecret")


def test_keyed_framework_input_remains_compatible_with_sqlite(monkeypatch, tmp_path):
    from agent_framework import Message
    from agent_framework._sessions import AgentSession, SessionContext

    shp, ss = _fresh(monkeypatch, tmp_path)
    recorder = ss.SessionRecorder(db_path=tmp_path / "keyed.sqlite")
    provider = shp.SQLiteHistoryProvider(recorder=recorder)
    session = AgentSession(session_id="sqlite-keyed")
    message = Message(role="user", text="same", additional_properties={shp.USER_EVENT_ID_KEY: "turn"})
    context = SessionContext(session_id=session.session_id, input_messages=[message])
    _run(provider.after_run(agent=None, session=session, context=context, state={}))
    _run(provider.after_run(agent=None, session=session, context=context, state={}))
    assert len(recorder.scroll("sqlite-keyed", 1, window=10)["messages"]) == 2


def test_framework_continuation_retries_failed_input_across_providers(monkeypatch, tmp_path):
    import json

    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.owner_context import owner_context
    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, None, 1, 2, 3]
    session = AgentSession(session_id="session")
    user = Message(role="user", text="private input", additional_properties={shp.USER_EVENT_ID_KEY: "event"})
    first = SessionContext(session_id=session.session_id, input_messages=[user])
    first._response = AgentResponse(messages=[Message(role="assistant", text="first answer")])
    continuation = SessionContext(session_id=session.session_id, input_messages=[])
    continuation._response = AgentResponse(messages=[Message(role="assistant", text="continued answer")])

    with owner_context("alice", "tenant"):
        state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=first, state=state
        ))
        assert "private input" not in json.dumps(session.to_dict())
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=continuation, state=state
        ))
        assert recorder.add_message.call_count == 2
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=continuation, state=state
        ))
        assert shp._PENDING_EVENT_KEY not in state
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=continuation, state=state
        ))

    assert [call.args[1:] for call in recorder.add_message.call_args_list] == [
        ("user", "private input"), ("user", "private input"), ("user", "private input"),
        ("assistant", "first answer"), ("assistant", "continued answer"),
    ]


def test_failed_input_preserves_completed_output_across_provider_instances(monkeypatch, tmp_path):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, 1, 2, 3]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    user = Message(role="user", text="question", additional_properties={shp.USER_EVENT_ID_KEY: "event"})
    first = SessionContext(session_id="session", input_messages=[user])
    first._response = AgentResponse(messages=[Message(role="assistant", text="first answer")])
    continuation = SessionContext(session_id="session", input_messages=[])
    continuation._response = AgentResponse(messages=[Message(role="assistant", text="next answer")])
    for context in (first, continuation):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    assert [call.args[1:] for call in recorder.add_message.call_args_list] == [
        ("user", "question"), ("user", "question"),
        ("assistant", "first answer"), ("assistant", "next answer"),
    ]


def test_retry_preserves_order_and_idempotency_after_lost_assistant_ack(monkeypatch, tmp_path):
    import json

    from agent_framework import AgentResponse, Content, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.owner_context import owner_context
    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    writes = []
    events = {}
    lost_ack = True

    def add_message(session_id, role, content, *, event_id):
        nonlocal lost_ack
        if event_id not in events:
            events[event_id] = (role, content)
            writes.append((role, content))
        else:
            assert events[event_id] == (role, content)
        if role == "assistant" and lost_ack:
            lost_ack = False
            return None
        return len(writes)

    recorder.add_message.side_effect = add_message
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    first_user = Message(role="user", text="same", additional_properties={shp.USER_EVENT_ID_KEY: "one"})
    next_user = Message(role="user", text="same", additional_properties={shp.USER_EVENT_ID_KEY: "two"})
    first_answer = Message(role="assistant", contents=[
        Content.from_text("answer"), Content.from_text_reasoning(text="reasoning secret"),
        Content.from_function_call("call", "tool", arguments={"value": "tool secret"}),
    ])
    second_answer = Message(role="assistant", text="answer")
    first = SessionContext(session_id="session", input_messages=[first_user])
    first._response = AgentResponse(messages=[first_answer])
    second = SessionContext(session_id="session", input_messages=[first_user, next_user])
    second._response = AgentResponse(messages=[first_answer, second_answer])
    with owner_context("alice", "tenant"):
        for context in (first, second, second):
            _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
                agent=None, session=session, context=context, state=state
            ))
        serialized = json.dumps(session.to_dict())
    assert writes == [("user", "same"), ("assistant", "answer"),
                      ("user", "same"), ("assistant", "answer")]
    assert all(secret not in serialized for secret in ("same", "answer", "reasoning secret", "tool secret"))


def test_pending_key_conflict_fails_closed_before_writes(monkeypatch, tmp_path, caplog):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, 1, 2]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    user = Message(role="user", text="original secret", additional_properties={shp.USER_EVENT_ID_KEY: "key"})
    changed = Message(role="user", text="changed secret", additional_properties={shp.USER_EVENT_ID_KEY: "key"})
    original = SessionContext(session_id="session", input_messages=[user])
    original._response = AgentResponse(messages=[Message(role="assistant", text="answer secret")])
    conflict = SessionContext(session_id="session", input_messages=[changed])
    for context in (original, conflict):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    assert recorder.add_message.call_count == 1
    assert "conflicting session event key" in caplog.text
    assert all(secret not in caplog.text for secret in ("original secret", "changed secret", "answer secret"))
    _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
        agent=None, session=session, context=original, state=state
    ))
    assert [call.args[1:] for call in recorder.add_message.call_args_list] == [
        ("user", "original secret"), ("user", "original secret"), ("assistant", "answer secret"),
    ]


def test_reconstructed_assistant_message_id_is_not_queued_twice(monkeypatch, tmp_path):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, 1, 2]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    first = SessionContext(session_id="session", input_messages=[])
    first._response = AgentResponse(messages=[Message(role="assistant", text="answer", message_id="message-one")])
    second = SessionContext(session_id="session", input_messages=[])
    second._response = AgentResponse(messages=[
        Message(role="assistant", text="answer", message_id="message-one"),
        Message(role="assistant", text="answer", message_id="message-two"),
    ])
    for context in (first, second):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    calls = recorder.add_message.call_args_list
    assert len(calls) == 3
    assert calls[0].kwargs["event_id"] == calls[1].kwargs["event_id"]
    assert calls[1].kwargs["event_id"] != calls[2].kwargs["event_id"]


def test_pending_queue_overflow_is_bounded_and_reported(monkeypatch, tmp_path, caplog):
    import json

    from agent_framework import Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(shp, "_MAX_PENDING_EVENTS", 2)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.return_value = None
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    for index in range(4):
        message = Message(role="user", text=f"secret {index}",
                          additional_properties={shp.USER_EVENT_ID_KEY: f"event-{index}"})
        context = SessionContext(session_id="session", input_messages=[message])
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    pending = state[shp._PENDING_EVENT_KEY]
    assert len(pending.events) == 2 and pending.blocked
    assert "queue overflow" in caplog.text
    assert "secret" not in caplog.text
    assert "secret" not in json.dumps(session.to_dict())


def test_total_pending_content_limit_blocks_without_retaining_excess(monkeypatch, tmp_path, caplog):
    from agent_framework import Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(shp, "_MAX_PENDING_TOTAL_CONTENT", 8)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.return_value = None
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    for event_id in ("one", "two"):
        message = Message(role="user", text="secret", additional_properties={shp.USER_EVENT_ID_KEY: event_id})
        context = SessionContext(session_id="session", input_messages=[message])
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    pending = state[shp._PENDING_EVENT_KEY]
    assert pending.blocked and [event.content for event in pending.events] == ["secret"]
    assert "queue overflow" in caplog.text and "secret" not in caplog.text


def test_recorder_exception_retains_pending_output_without_logging_content(monkeypatch, tmp_path, caplog):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [RuntimeError("private error"), 1, 2]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    message = Message(role="user", text="private user", additional_properties={shp.USER_EVENT_ID_KEY: "key"})
    context = SessionContext(session_id="session", input_messages=[message])
    context._response = AgentResponse(messages=[Message(role="assistant", text="private answer")])
    for _ in range(2):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    assert [call.args[1:] for call in recorder.add_message.call_args_list] == [
        ("user", "private user"), ("user", "private user"), ("assistant", "private answer"),
    ]
    assert "could not persist session history" in caplog.text
    assert "private" not in caplog.text


def test_pending_state_rejects_tenant_mismatch(monkeypatch, tmp_path, caplog):
    from agent_framework import Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.owner_context import owner_context
    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.return_value = None
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    message = Message(role="user", text="secret", additional_properties={shp.USER_EVENT_ID_KEY: "key"})
    context = SessionContext(session_id="session", input_messages=[message])
    with owner_context("alice", "tenant-one"):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    with owner_context("alice", "tenant-two"):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    assert recorder.add_message.call_count == 1
    assert "mismatched history state" in caplog.text
    assert "secret" not in caplog.text


def test_framework_pending_input_isolated_and_survives_cancellation(monkeypatch, tmp_path):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.owner_context import owner_context
    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [asyncio.CancelledError(), 1, 2]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    user = Message(role="user", text="private", additional_properties={shp.USER_EVENT_ID_KEY: "event"})
    first = SessionContext(session_id="session", input_messages=[user])
    continuation = SessionContext(session_id="session", input_messages=[])
    continuation._response = AgentResponse(messages=[Message(role="assistant", text="answer")])
    other = SessionContext(session_id="other", input_messages=[])
    other._response = continuation._response

    with owner_context("alice", "tenant"):
        with pytest.raises(asyncio.CancelledError):
            _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
                agent=None, session=session, context=first, state=state
            ))
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=other, state=state
        ))
    with owner_context("bob", "tenant"):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=continuation, state=state
        ))
    assert recorder.add_message.call_count == 1
    with owner_context("alice", "tenant"):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=continuation, state=state
        ))
    assert shp._PENDING_EVENT_KEY not in state
    assert [call.args[1] for call in recorder.add_message.call_args_list] == [
        "user", "user", "assistant",
    ]


def test_multiple_pending_inputs_are_private_and_restored_state_fails_closed(monkeypatch, tmp_path):
    import json

    from agent_framework import Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.owner_context import owner_context
    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, None]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    with owner_context("alice", "tenant"):
        for text, event_id in (("private first", "key-one"), ("private second", "key-two")):
            message = Message(role="user", text=text, additional_properties={shp.USER_EVENT_ID_KEY: event_id})
            context = SessionContext(session_id="session", input_messages=[message])
            _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
                agent=None, session=session, context=context, state=state
            ))
        serialized = json.dumps(session.to_dict())
        assert all(secret not in serialized for secret in ("private first", "private second", "key-one", "key-two"))
        restored = AgentSession.from_dict(session.to_dict())
        message = Message(role="user", text="third", additional_properties={shp.USER_EVENT_ID_KEY: "key-three"})
        context = SessionContext(session_id="session", input_messages=[message])
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=restored, context=context, state=restored.state[shp.DEFAULT_SOURCE_ID]
        ))
    assert recorder.add_message.call_count == 2


def test_oversized_pending_input_retries_only_on_exact_replay(monkeypatch, tmp_path, caplog):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(shp, "_MAX_PENDING_CONTENT", 5)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, 1, 2]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    user = Message(role="user", text="large input", additional_properties={shp.USER_EVENT_ID_KEY: "event"})
    first = SessionContext(session_id="session", input_messages=[user])
    continuation = SessionContext(session_id="session", input_messages=[])
    continuation._response = AgentResponse(messages=[Message(role="assistant", text="answer")])
    different = Message(role="user", text="other input", additional_properties={shp.USER_EVENT_ID_KEY: "event"})
    mismatch = SessionContext(session_id="session", input_messages=[different])
    mismatch._response = continuation._response
    replay = SessionContext(session_id="session", input_messages=[user])
    replay._response = continuation._response
    for context in (first, continuation, mismatch, replay):
        _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
            agent=None, session=session, context=context, state=state
        ))
    assert shp._PENDING_EVENT_KEY not in state
    assert [call.args[1:] for call in recorder.add_message.call_args_list] == [
        ("user", "large input"), ("user", "large input"), ("assistant", "answer"),
    ]
    assert "oversized pending event requires exact replay" in caplog.text
    assert "pending event requires exact replay; history blocked" in caplog.text
    assert "large input" not in caplog.text


def test_serialized_pending_state_fails_closed_until_reset(monkeypatch, tmp_path):
    from agent_framework import AgentResponse, Message
    from agent_framework._sessions import AgentSession, SessionContext

    from services.session_store_cosmos import CosmosSessionRecorder

    shp, _ = _fresh(monkeypatch, tmp_path)
    recorder = MagicMock(spec=CosmosSessionRecorder)
    recorder.add_message.side_effect = [None, 1]
    session = AgentSession(session_id="session")
    state = session.state.setdefault(shp.DEFAULT_SOURCE_ID, {})
    user = Message(role="user", text="private", additional_properties={shp.USER_EVENT_ID_KEY: "event"})
    first = SessionContext(session_id="session", input_messages=[user])
    _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
        agent=None, session=session, context=first, state=state
    ))
    restored = AgentSession.from_dict(session.to_dict())
    restored_state = restored.state[shp.DEFAULT_SOURCE_ID]
    continuation = SessionContext(session_id="session", input_messages=[])
    continuation._response = AgentResponse(messages=[Message(role="assistant", text="answer")])
    _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
        agent=None, session=restored, context=continuation, state=restored_state
    ))
    assert recorder.add_message.call_count == 1
    restored_state.clear()
    _run(shp.SQLiteHistoryProvider(recorder=recorder).after_run(
        agent=None, session=restored, context=continuation, state=restored_state
    ))
    assert recorder.add_message.call_args.args == ("session", "assistant", "answer")


# ----------------------------------------------------------------------
# Async context manager (mirrors CosmosHistoryProvider shape)
# ----------------------------------------------------------------------

def test_async_context_manager(monkeypatch, tmp_path):
    shp, _ = _fresh(monkeypatch, tmp_path)
    async def run():
        async with shp.SQLiteHistoryProvider() as p:
            assert p is not None
            assert isinstance(p, shp.SQLiteHistoryProvider)
    asyncio.run(run())
