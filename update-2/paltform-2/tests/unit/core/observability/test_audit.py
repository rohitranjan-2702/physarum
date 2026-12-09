"""Unit tests for core/observability/audit.py."""
import json
import logging

import pytest

from agentic_platform.core.context import correlation_context as cc
from agentic_platform.core.observability.audit import EVENT_NAME, AuditRecord
from agentic_platform.core.observability.redaction import ContentMode, ContentPolicy

SECRET_PROMPT = "SYSTEM-PROMPT-SECRET"
SECRET_USER = "USER-MESSAGE-SECRET"
SECRET_ANSWER = "ASSISTANT-ANSWER-SECRET"
SECRET_ARGS = {"expression": "ARGS-SECRET"}
SECRET_RESULT = "RESULT-SECRET"

HASH_POLICY = ContentPolicy(mode=ContentMode.HASH, salt="s")
FULL_POLICY = ContentPolicy(mode=ContentMode.FULL, salt="s")


def _full_record() -> AuditRecord:
    record = AuditRecord.start(
        session_id="sess-1",
        user_id="user-1",
        agent_id="agentic-chat",
        request_id="req-12345678",
        model_alias="anthropic.claude-sonnet-4-20250514-v1:0",
        resolved_model="us.anthropic.claude-sonnet-4-20250514-v1:0",
        params={"max_tokens": 1024},
        system_prompt=SECRET_PROMPT,
        user_message=SECRET_USER,
        assistant_message=SECRET_ANSWER,
        history=["earlier message"],
        history_len=1,
    )
    record.add_tool_call("t1", "calculator", SECRET_ARGS)
    record.add_tool_result("t1", SECRET_RESULT)
    record.set_usage(10, 20, "end_turn")
    return record


class TestStart:
    def test_defaults_from_correlation_context(self):
        token = cc.start_correlation("req-ctx-0001")
        try:
            cc.bind_session("sess-ctx", "agentic-chat")
            record = AuditRecord.start()
        finally:
            cc.reset_correlation(token)
        assert (record.request_id, record.session_id, record.agent_id) == ("req-ctx-0001", "sess-ctx", "agentic-chat")

    def test_explicit_fields_win(self):
        token = cc.start_correlation("req-ctx-0001")
        try:
            assert AuditRecord.start(request_id="explicit-id").request_id == "explicit-id"
        finally:
            cc.reset_correlation(token)

    def test_outside_request_ids_are_none(self):
        record = AuditRecord.start()
        assert record.request_id is None and record.session_id is None

    def test_version_stamped(self, monkeypatch):
        monkeypatch.setenv("GIT_SHA", "abc1234")
        assert AuditRecord.start().git_sha == "abc1234"

    def test_started_at_is_utc_iso(self):
        assert AuditRecord.start().started_at.endswith("+00:00")


class TestToolCalls:
    def test_result_matched_to_call_by_id(self):
        record = AuditRecord.start()
        record.add_tool_call("a", "calculator", {"x": 1})
        record.add_tool_call("b", "weather", {"city": "x"})
        record.add_tool_result("b", "sunny")
        record.add_tool_result("a", "2", is_error=True)
        by_id = {c.id: c for c in record.tool_calls}
        assert by_id["b"].result == "sunny" and not by_id["b"].is_error
        assert by_id["a"].result == "2" and by_id["a"].is_error

    def test_duration_recorded(self):
        record = AuditRecord.start()
        record.add_tool_call("a", "calculator")
        record.add_tool_result("a", "ok")
        assert record.tool_calls[0].duration_ms is not None and record.tool_calls[0].duration_ms >= 0

    def test_orphan_result_is_kept(self):
        record = AuditRecord.start()
        record.add_tool_result("ghost", "data")
        assert record.tool_calls[0].name == "unknown"
        assert record.tool_calls[0].result == "data"

    def test_two_calls_same_tool_distinct_ids(self):
        record = AuditRecord.start()
        record.add_tool_call("1", "calculator", "a")
        record.add_tool_call("2", "calculator", "b")
        record.add_tool_result("2", "r2")
        record.add_tool_result("1", "r1")
        assert [c.result for c in record.tool_calls] == ["r1", "r2"]


class TestOutcome:
    def test_ttft_set_once(self):
        record = AuditRecord.start()
        record.mark_first_token()
        first = record.ttft_ms
        record.mark_first_token()
        assert record.ttft_ms == first

    def test_usage_and_stop_reason(self):
        record = AuditRecord.start()
        record.set_usage(5, 7, "max_tokens")
        assert record.usage == {"input_tokens": 5, "output_tokens": 7}
        assert record.stop_reason == "max_tokens"

    def test_fail_marks_error_and_truncates(self):
        record = AuditRecord.start()
        record.fail(RuntimeError("x" * 2000))
        assert record.status == "error"
        assert record.error.startswith("RuntimeError: ")
        assert len(record.error) == 500

    def test_finish_is_idempotent(self):
        record = AuditRecord.start()
        record.finish()
        first = record.duration_ms
        record.finish()
        assert record.duration_ms == first and first is not None


class TestRendering:
    def test_hash_mode_contains_no_raw_content(self):
        dumped = json.dumps(_full_record().to_log_dict(HASH_POLICY))
        for secret in (SECRET_PROMPT, SECRET_USER, SECRET_ANSWER, "ARGS-SECRET", SECRET_RESULT, "earlier message"):
            assert secret not in dumped

    def test_hash_mode_keeps_metadata_in_clear(self):
        out = _full_record().to_log_dict(HASH_POLICY)
        assert out["content_mode"] == "hash"
        assert out["model_alias"] == "anthropic.claude-sonnet-4-20250514-v1:0"
        assert out["resolved_model"] == "us.anthropic.claude-sonnet-4-20250514-v1:0"
        assert out["usage"] == {"input_tokens": 10, "output_tokens": 20}
        assert out["tool_calls"][0]["name"] == "calculator"
        assert out["session_id"] == "sess-1" and out["request_id"] == "req-12345678"

    def test_hash_mode_hashes_each_content_field(self):
        out = _full_record().to_log_dict(HASH_POLICY)
        assert out["system_prompt"]["hash"] == HASH_POLICY.digest(SECRET_PROMPT)
        assert out["user_message"]["hash"] == HASH_POLICY.digest(SECRET_USER)
        assert out["history"][0]["hash"] == HASH_POLICY.digest("earlier message")
        assert out["tool_calls"][0]["arguments"]["hash"] == HASH_POLICY.digest(SECRET_ARGS)
        assert out["tool_calls"][0]["result"]["hash"] == HASH_POLICY.digest(SECRET_RESULT)

    def test_full_mode_includes_text(self):
        out = _full_record().to_log_dict(FULL_POLICY)
        assert out["system_prompt"]["text"] == SECRET_PROMPT
        assert out["assistant_message"]["text"] == SECRET_ANSWER
        assert out["tool_calls"][0]["result"]["text"] == SECRET_RESULT

    def test_missing_content_renders_none(self):
        out = AuditRecord.start().to_log_dict(HASH_POLICY)
        assert out["system_prompt"] is None and out["history"] == []

    def test_output_is_json_serializable(self):
        json.dumps(_full_record().to_log_dict(FULL_POLICY))

    def test_default_policy_is_hash_in_prod(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setenv("AUDIT_CONTENT_MODE", "full")
        out = _full_record().to_log_dict()
        assert out["content_mode"] == "hash"
        assert SECRET_USER not in json.dumps(out)


class TestEmit:
    def test_emits_one_info_record_with_event_and_audit(self, caplog):
        record = _full_record()
        with caplog.at_level(logging.INFO):
            record.emit(policy=HASH_POLICY)
        emitted = [r for r in caplog.records if getattr(r, "event", None) == EVENT_NAME]
        assert len(emitted) == 1
        assert emitted[0].levelno == logging.INFO
        assert emitted[0].audit["request_id"] == "req-12345678"
        assert emitted[0].audit["duration_ms"] is not None

    def test_error_record_logged_at_error_level(self, caplog):
        record = _full_record()
        record.fail(RuntimeError("model timeout"))
        with caplog.at_level(logging.INFO):
            record.emit(policy=HASH_POLICY)
        emitted = [r for r in caplog.records if getattr(r, "event", None) == EVENT_NAME]
        assert emitted[0].levelno == logging.ERROR
        assert emitted[0].audit["status"] == "error"

    def test_emit_never_raises(self, caplog):
        class Exploding(ContentPolicy):
            def render(self, value):
                raise RuntimeError("policy bug")

        record = _full_record()
        with caplog.at_level(logging.INFO):
            record.emit(policy=Exploding(mode=ContentMode.HASH))  # must not raise
        assert any(getattr(r, "event", None) == "audit_emit_failed" for r in caplog.records)

    def test_emit_sets_duration(self, caplog):
        record = AuditRecord.start()
        with caplog.at_level(logging.INFO):
            record.emit(policy=HASH_POLICY)
        assert record.duration_ms is not None
