"""Unit tests for agent/agentic_chat/session_store.py.

Policy under test: memory-gateway failure degrades to NO HISTORY (the chat request
still answers) and, because upsert replaces the whole message list, a degraded load
must never be followed by a save.
"""
import logging
from unittest.mock import MagicMock

import pytest
import requests

from agentic_platform.agent.agentic_chat.session_store import (
    DEFAULT_AGENT_ID,
    MAX_TRACKED_REQUEST_IDS,
    LoadedSession,
    SessionStore,
)
from agentic_platform.core.models.memory_models import (
    GetSessionContextResponse,
    Message,
    SessionContext,
    UpsertSessionContextResponse,
)

SESSION_ID = "6f1f3a52-0a4e-4c7e-9a52-1f0a8f7a0001"


@pytest.fixture
def client():
    return MagicMock()


@pytest.fixture
def store(client):
    return SessionStore(client=client)


def _stored(messages=None, metadata=None) -> GetSessionContextResponse:
    return GetSessionContextResponse(
        results=[
            SessionContext(
                session_id=SESSION_ID,
                agent_id=DEFAULT_AGENT_ID,
                messages=messages or [],
                session_metadata=metadata,
            )
        ]
    )


def _events(caplog, name):
    return [r for r in caplog.records if getattr(r, "event", None) == name]


class TestLoad:
    def test_returns_stored_messages_and_metadata(self, store, client):
        history = [Message.from_text("user", "hi"), Message.from_text("assistant", "hello")]
        client.get_session_context.return_value = _stored(history, {"request_ids": ["r1"]})
        loaded = store.load(SESSION_ID)
        assert [m.text for m in loaded.messages] == ["hi", "hello"]
        assert loaded.metadata == {"request_ids": ["r1"]}
        assert loaded.available is True

    def test_requests_by_session_id(self, store, client):
        client.get_session_context.return_value = _stored()
        store.load(SESSION_ID)
        sent = client.get_session_context.call_args.args[0]
        assert sent.session_id == SESSION_ID

    def test_new_session_is_empty_but_available(self, store, client):
        client.get_session_context.return_value = GetSessionContextResponse(results=[])
        loaded = store.load(SESSION_ID)
        assert loaded.messages == [] and loaded.available is True

    def test_no_session_id_skips_the_call(self, store, client):
        loaded = store.load(None)
        assert loaded.messages == [] and loaded.available is True
        client.get_session_context.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            requests.ConnectionError("refused"),
            requests.Timeout("timed out"),
            requests.HTTPError("403 Client Error: Forbidden"),
            ValueError("bad payload"),
        ],
    )
    def test_gateway_failure_degrades_to_no_history(self, store, client, error):
        client.get_session_context.side_effect = error
        loaded = store.load(SESSION_ID)  # must not raise
        assert loaded.messages == []
        assert loaded.available is False

    def test_failure_is_logged_without_payload(self, store, client, caplog):
        client.get_session_context.side_effect = requests.ConnectionError("refused")
        with caplog.at_level(logging.WARNING):
            store.load(SESSION_ID)
        event = _events(caplog, "memory_unavailable")[0]
        assert event.operation == "load"
        assert event.error_type == "ConnectionError"

    def test_long_error_text_is_truncated(self, store, client, caplog):
        client.get_session_context.side_effect = RuntimeError("x" * 5000)
        with caplog.at_level(logging.WARNING):
            store.load(SESSION_ID)
        assert len(_events(caplog, "memory_unavailable")[0].error) == 200


class TestSaveTurn:
    def test_appends_new_messages_to_history(self, store, client):
        client.upsert_session_context.return_value = MagicMock(spec=UpsertSessionContextResponse)
        loaded = LoadedSession(messages=[Message.from_text("user", "old")])
        new = [Message.from_text("user", "new"), Message.from_text("assistant", "answer")]
        assert store.save_turn(SESSION_ID, loaded, new, system_prompt="sys", request_id="req-1") is True
        context = client.upsert_session_context.call_args.args[0].session_context
        assert [m.text for m in context.messages] == ["old", "new", "answer"]
        assert context.session_id == SESSION_ID
        assert context.agent_id == DEFAULT_AGENT_ID
        assert context.system_prompt == "sys"

    def test_request_id_tracked_in_metadata(self, store, client):
        loaded = LoadedSession(metadata={"request_ids": ["r1"], "keep": "me"})
        store.save_turn(SESSION_ID, loaded, [], request_id="r2")
        metadata = client.upsert_session_context.call_args.args[0].session_context.session_metadata
        assert metadata["request_ids"] == ["r1", "r2"]
        assert metadata["keep"] == "me"

    def test_tracked_request_ids_are_capped(self, store, client):
        loaded = LoadedSession(metadata={"request_ids": [f"r{i}" for i in range(MAX_TRACKED_REQUEST_IDS)]})
        store.save_turn(SESSION_ID, loaded, [], request_id="latest")
        tracked = client.upsert_session_context.call_args.args[0].session_context.session_metadata["request_ids"]
        assert len(tracked) == MAX_TRACKED_REQUEST_IDS
        assert tracked[-1] == "latest" and tracked[0] == "r1"

    def test_extra_metadata_is_merged(self, store, client):
        store.save_turn(SESSION_ID, LoadedSession(), [], extra_metadata={"model": "sonnet", "git_sha": "abc"})
        metadata = client.upsert_session_context.call_args.args[0].session_context.session_metadata
        assert metadata["model"] == "sonnet" and metadata["git_sha"] == "abc"

    def test_does_not_mutate_loaded_state(self, store, client):
        loaded = LoadedSession(messages=[Message.from_text("user", "old")], metadata={"request_ids": ["r1"]})
        store.save_turn(SESSION_ID, loaded, [Message.from_text("user", "new")], request_id="r2")
        assert len(loaded.messages) == 1
        assert loaded.metadata == {"request_ids": ["r1"]}

    def test_tool_calls_and_results_round_trip_in_messages(self, store, client):
        from agentic_platform.core.models.memory_models import TextContent, ToolCall, ToolResult

        assistant = Message(
            role="assistant",
            content=[TextContent(text="4")],
            tool_calls=[ToolCall(name="calculator", arguments={"expression": "2+2"}, id="t1")],
            tool_results=[ToolResult(id="t1", content=[TextContent(text="4")])],
        )
        store.save_turn(SESSION_ID, LoadedSession(), [assistant])
        saved = client.upsert_session_context.call_args.args[0].session_context.messages[0]
        assert saved.tool_calls[0].name == "calculator"
        assert saved.tool_results[0].id == "t1"

    def test_no_session_id_returns_false(self, store, client):
        assert store.save_turn(None, LoadedSession(), []) is False
        client.upsert_session_context.assert_not_called()

    def test_gateway_failure_returns_false_and_does_not_raise(self, store, client, caplog):
        client.upsert_session_context.side_effect = requests.ConnectionError("down")
        with caplog.at_level(logging.WARNING):
            assert store.save_turn(SESSION_ID, LoadedSession(), []) is False
        assert _events(caplog, "memory_unavailable")[0].operation == "save"

    def test_forbidden_session_returns_false(self, store, client):
        client.upsert_session_context.side_effect = requests.HTTPError("403 Forbidden")
        assert store.save_turn(SESSION_ID, LoadedSession(), []) is False


class TestDegradedLoadNeverOverwrites:
    """The data-loss guard: upsert replaces `messages`, so never save after a failed load."""

    def test_save_is_skipped_after_degraded_load(self, store, client, caplog):
        client.get_session_context.side_effect = requests.ConnectionError("down")
        loaded = store.load(SESSION_ID)
        with caplog.at_level(logging.WARNING):
            saved = store.save_turn(SESSION_ID, loaded, [Message.from_text("user", "only this turn")])
        assert saved is False
        client.upsert_session_context.assert_not_called()
        assert _events(caplog, "memory_save_skipped")[0].reason == "history_load_degraded"

    def test_full_cycle_when_gateway_healthy(self, store, client):
        client.get_session_context.return_value = _stored([Message.from_text("user", "first")])
        loaded = store.load(SESSION_ID)
        assert store.save_turn(SESSION_ID, loaded, [Message.from_text("user", "second")]) is True
        saved = client.upsert_session_context.call_args.args[0].session_context.messages
        assert [m.text for m in saved] == ["first", "second"]

    def test_new_session_can_be_saved(self, store, client):
        client.get_session_context.return_value = GetSessionContextResponse(results=[])
        loaded = store.load(SESSION_ID)
        assert store.save_turn(SESSION_ID, loaded, [Message.from_text("user", "hello")]) is True
