"""Unit tests for core/middleware/configure_middleware.py (PLAN.md, phases 1-2)."""
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from agentic_platform.core.middleware import configure_middleware as cm
from agentic_platform.core.middleware.request_id_middleware import RequestIdMiddleware
from agentic_platform.core.middleware.telemetry_middleware import TelemetryMiddleware


def _configure(monkeypatch, otel_enabled=None, prefix="/api/agentic-chat"):
    if otel_enabled is None:
        monkeypatch.delenv("OTEL_ENABLED", raising=False)
    else:
        monkeypatch.setenv("OTEL_ENABLED", otel_enabled)
    app = FastAPI()
    with patch.object(cm, "configure_logging") as configure_logging:
        cm.configuration_server_middleware(app, path_prefix=prefix)
    return app, configure_logging


def _classes(app):
    # Starlette inserts at index 0, so index 0 is the OUTERMOST middleware.
    return [m.cls for m in app.user_middleware]


def test_request_id_middleware_is_outermost(monkeypatch):
    app, _ = _configure(monkeypatch)
    assert _classes(app)[0] is RequestIdMiddleware


def test_request_id_is_outside_cors_and_auth(monkeypatch):
    app, _ = _configure(monkeypatch)
    classes = _classes(app)
    assert classes.index(RequestIdMiddleware) < classes.index(CORSMiddleware)


def test_cors_allows_and_exposes_request_id_header(monkeypatch):
    app, _ = _configure(monkeypatch)
    cors = next(m for m in app.user_middleware if m.cls is CORSMiddleware)
    assert "X-Request-ID" in cors.kwargs["allow_headers"]
    assert "X-Request-ID" in cors.kwargs["expose_headers"]


def test_existing_cors_headers_preserved(monkeypatch):
    app, _ = _configure(monkeypatch)
    cors = next(m for m in app.user_middleware if m.cls is CORSMiddleware)
    for header in ("Authorization", "Content-Type", "X-Service-ID"):
        assert header in cors.kwargs["allow_headers"]


def test_logging_configured_once_with_service_name_from_prefix(monkeypatch):
    _, configure_logging = _configure(monkeypatch, prefix="/api/agentic-chat")
    configure_logging.assert_called_once()
    assert configure_logging.call_args.args[0] == "agentic-chat"


@pytest.mark.parametrize("value", [None, "false", "0", ""])
def test_telemetry_middleware_absent_unless_enabled(monkeypatch, value):
    app, _ = _configure(monkeypatch, otel_enabled=value)
    assert TelemetryMiddleware not in _classes(app)


def test_telemetry_middleware_present_when_enabled(monkeypatch):
    # add_middleware only records the class; the provider is built at app startup.
    app, _ = _configure(monkeypatch, otel_enabled="true")
    assert TelemetryMiddleware in _classes(app)


def test_telemetry_sits_inside_request_id_and_outside_auth(monkeypatch):
    from agentic_platform.core.middleware.auth.auth_middleware import AuthMiddleware

    app, _ = _configure(monkeypatch, otel_enabled="true")
    classes = _classes(app)
    assert classes.index(RequestIdMiddleware) < classes.index(TelemetryMiddleware)
    if AuthMiddleware in classes:  # not installed when ENVIRONMENT == "agentcore"
        assert classes.index(TelemetryMiddleware) < classes.index(AuthMiddleware)
