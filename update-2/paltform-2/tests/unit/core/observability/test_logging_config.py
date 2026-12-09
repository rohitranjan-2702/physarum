"""Unit tests for core/observability/logging_config.py."""
import io
import json
import logging

import pytest

from agentic_platform.core.context import correlation_context as cc
from agentic_platform.core.context.request_context import auth_context_var
from agentic_platform.core.models.auth_models import AgenticPlatformAuth, UserAuth
from agentic_platform.core.observability.logging_config import (
    _HANDLER_MARK,
    configure_logging,
    scrub,
)


@pytest.fixture
def log_stream():
    """Configure JSON logging into a buffer and restore the root logger afterwards."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    stream = io.StringIO()
    configure_logging("test-service", level="DEBUG", stream=stream)
    yield stream
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def _last(stream: io.StringIO) -> dict:
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    return json.loads(lines[-1])


class TestJsonOutput:
    def test_emits_valid_json_with_core_fields(self, log_stream):
        logging.getLogger("t").info("hello %s", "world")
        line = _last(log_stream)
        assert line["message"] == "hello world"
        assert line["level"] == "INFO"
        assert line["logger"] == "t"
        assert line["service"] == "test-service"

    def test_timestamp_is_utc_iso8601_with_millis(self, log_stream):
        logging.getLogger("t").info("x")
        ts = _last(log_stream)["timestamp"]
        assert ts.endswith("+00:00")
        assert "." in ts

    def test_context_fields_present_and_null_outside_request(self, log_stream):
        logging.getLogger("t").info("x")
        line = _last(log_stream)
        for key in ("request_id", "session_id", "agent_id", "user_id", "trace_id", "span_id"):
            assert key in line and line[key] is None

    def test_ids_stamped_inside_request(self, log_stream):
        token = cc.start_correlation("req-12345678")
        try:
            cc.bind_session("sess-1", "agentic-chat")
            logging.getLogger("t").info("x")
        finally:
            cc.reset_correlation(token)
        line = _last(log_stream)
        assert (line["request_id"], line["session_id"], line["agent_id"]) == ("req-12345678", "sess-1", "agentic-chat")

    def test_user_id_from_auth_context(self, log_stream):
        token = auth_context_var.set(AgenticPlatformAuth.from_user(UserAuth(user_id="user-9")))
        try:
            logging.getLogger("t").info("x")
        finally:
            auth_context_var.reset(token)
        assert _last(log_stream)["user_id"] == "user-9"

    def test_explicit_extra_wins_over_context(self, log_stream):
        token = auth_context_var.set(AgenticPlatformAuth.from_user(UserAuth(user_id="from-context")))
        try:
            logging.getLogger("t").info("x", extra={"user_id": "explicit"})
        finally:
            auth_context_var.reset(token)
        assert _last(log_stream)["user_id"] == "explicit"

    def test_extra_fields_are_included(self, log_stream):
        logging.getLogger("t").info("x", extra={"event": "something", "duration_ms": 12.5})
        line = _last(log_stream)
        assert line["event"] == "something"
        assert line["duration_ms"] == 12.5

    def test_non_serializable_extra_does_not_break_logging(self, log_stream):
        logging.getLogger("t").info("x", extra={"obj": object()})
        assert "obj" in _last(log_stream)

    def test_version_fields(self, log_stream, monkeypatch):
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setenv("APP_VERSION", "2.0.0")
        logging.getLogger("t").info("x")
        line = _last(log_stream)
        assert (line["git_sha"], line["app_version"]) == ("abc1234", "2.0.0")

    def test_exception_is_captured(self, log_stream):
        try:
            raise ValueError("boom")
        except ValueError:
            logging.getLogger("t").exception("failed")
        line = _last(log_stream)
        assert "ValueError: boom" in line["exception"]

    def test_one_line_per_record(self, log_stream):
        logging.getLogger("t").info("line one\nline two")
        assert len(log_stream.getvalue().strip().splitlines()) == 1


class TestScrubbing:
    def test_scrub_bearer_token(self):
        assert scrub("Authorization: Bearer abc.def.ghi-123") == "Authorization: Bearer [REDACTED]"

    def test_scrub_is_case_insensitive(self):
        assert "secret" not in scrub("bearer secret")

    def test_scrub_leaves_normal_text(self):
        assert scrub("nothing to see") == "nothing to see"

    def test_token_in_message_is_redacted_in_output(self, log_stream):
        logging.getLogger("t").info("calling with Bearer eyJhbGciOi.payload.sig")
        assert "eyJhbGciOi" not in log_stream.getvalue()

    def test_token_in_exception_is_redacted(self, log_stream):
        try:
            raise RuntimeError("header was Bearer eyJhbGciOi.payload.sig")
        except RuntimeError:
            logging.getLogger("t").exception("failed")
        assert "eyJhbGciOi" not in log_stream.getvalue()


class TestConfigure:
    def test_idempotent_single_handler(self, log_stream):
        configure_logging("test-service", stream=io.StringIO())
        configure_logging("test-service", stream=io.StringIO())
        marked = [h for h in logging.getLogger().handlers if getattr(h, _HANDLER_MARK, False)]
        assert len(marked) == 1

    def test_level_from_env(self, monkeypatch):
        root = logging.getLogger()
        saved = root.level
        try:
            monkeypatch.setenv("LOG_LEVEL", "warning")
            handler = configure_logging("svc", stream=io.StringIO())
            assert root.level == logging.WARNING
            root.removeHandler(handler)
        finally:
            root.setLevel(saved)

    def test_invalid_level_falls_back_to_info(self):
        root = logging.getLogger()
        saved = root.level
        try:
            handler = configure_logging("svc", level="LOUD", stream=io.StringIO())
            assert root.level == logging.INFO
            root.removeHandler(handler)
        finally:
            root.setLevel(saved)

    def test_does_not_remove_foreign_handlers(self):
        root = logging.getLogger()
        foreign = logging.NullHandler()
        root.addHandler(foreign)
        saved = root.level
        try:
            handler = configure_logging("svc", stream=io.StringIO())
            assert foreign in root.handlers
            root.removeHandler(handler)
        finally:
            root.removeHandler(foreign)
            root.setLevel(saved)
