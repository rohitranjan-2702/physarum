"""Unit tests for core/middleware/telemetry_middleware.py (PLAN.md, phase 2).

Planned behaviour: one server span per request carrying the correlation ids, a
``provider`` injection point for tests, and init failures that are logged at ERROR
instead of silently disabling telemetry.
"""
import logging

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agentic_platform.core.context import correlation_context as cc
from agentic_platform.core.middleware.request_id_middleware import RequestIdMiddleware
from agentic_platform.core.middleware.telemetry_middleware import TelemetryMiddleware
from agentic_platform.core.models.auth_models import AgenticPlatformAuth, UserAuth
from agentic_platform.core.observability import observability_facade as facade_module
from tests.unit.core.observability.fake_provider import FakeProvider


@pytest.fixture(autouse=True)
def reset_global_facade():
    saved = facade_module._instance
    yield
    facade_module._instance = saved


def build_app(provider, routes=None):
    async def ok(request):
        cc.bind_session("sess-span", "agentic-chat")
        request.state.auth = AgenticPlatformAuth.from_user(UserAuth(user_id="user-span"))
        return PlainTextResponse("ok")

    async def boom(request):
        raise RuntimeError("kaboom")

    async def health(request):
        return PlainTextResponse("healthy")

    app = Starlette(routes=routes or [Route("/ok", ok), Route("/boom", boom), Route("/health", health)])
    app.add_middleware(TelemetryMiddleware, service_name="svc", provider=provider)
    app.add_middleware(RequestIdMiddleware)  # outermost, as configure_middleware does
    return app


@pytest.fixture
def provider():
    return FakeProvider()


def spans(provider):
    return provider.exporter.get_finished_spans()


class TestSpanPerRequest:
    def test_creates_one_span_named_after_the_request(self, provider):
        TestClient(build_app(provider)).get("/ok")
        (span,) = spans(provider)
        assert span.name == "GET /ok"

    def test_span_carries_correlation_attributes(self, provider):
        TestClient(build_app(provider)).get("/ok", headers={"X-Request-ID": "span-request-1"})
        (span,) = spans(provider)
        assert span.attributes["request_id"] == "span-request-1"
        assert span.attributes["session_id"] == "sess-span"
        assert span.attributes["user_id"] == "user-span"
        assert span.attributes["http.status_code"] == 200

    def test_error_response_is_recorded(self, provider):
        TestClient(build_app(provider), raise_server_exceptions=False).get("/boom")
        (span,) = spans(provider)
        assert span.attributes["http.status_code"] == 500
        assert any(event.name == "exception" for event in span.events)

    def test_excluded_paths_create_no_span(self, provider):
        TestClient(build_app(provider)).get("/health")
        assert spans(provider) == ()

    def test_sequential_requests_get_separate_spans(self, provider):
        client = TestClient(build_app(provider))
        client.get("/ok")
        client.get("/ok")
        assert len(spans(provider)) == 2


class TestInitFailure:
    class ExplodingProvider(FakeProvider):
        def setup_tracing(self):
            raise RuntimeError("collector config invalid")

    def test_failure_is_logged_at_error_with_exception(self, caplog):
        with caplog.at_level(logging.ERROR):
            TestClient(build_app(self.ExplodingProvider())).get("/ok")
        records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any("collector config invalid" in (r.getMessage() + str(r.exc_info)) for r in records)

    def test_requests_still_succeed_when_telemetry_is_broken(self):
        response = TestClient(build_app(self.ExplodingProvider())).get("/ok")
        assert response.status_code == 200
        assert response.text == "ok"
