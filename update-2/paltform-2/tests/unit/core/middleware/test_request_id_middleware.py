"""Unit tests for core/middleware/request_id_middleware.py."""
import asyncio
import logging
import re
import uuid

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agentic_platform.core.context import correlation_context as cc
from agentic_platform.core.middleware.request_id_middleware import DEFAULT_HEADER, RequestIdMiddleware

HEADER = DEFAULT_HEADER
SEEN: dict = {}


def build_app() -> Starlette:
    async def ok(request):
        SEEN["request_id"] = cc.get_request_id()
        SEEN["state_id"] = request.state.request_id
        return PlainTextResponse("ok")

    async def session(request):
        cc.bind_session("sess-from-endpoint", "agentic-chat")
        return PlainTextResponse("ok")

    async def boom(request):
        raise RuntimeError("kaboom")

    async def stream(request):
        async def gen():
            yield b"data: 1\n\n"
            yield b"data: 2\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def stream_fails(request):
        async def gen():
            yield b"data: 1\n\n"
            raise RuntimeError("mid-stream")

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def health(request):
        return PlainTextResponse("healthy")

    async def slow(request):
        await asyncio.sleep(0.01)
        return PlainTextResponse(cc.get_request_id())

    app = Starlette(
        routes=[
            Route("/ok", ok),
            Route("/session", session),
            Route("/boom", boom),
            Route("/stream", stream),
            Route("/stream-fails", stream_fails),
            Route("/health", health),
            Route("/slow", slow),
        ]
    )
    app.add_middleware(RequestIdMiddleware)
    return app


@pytest.fixture
def client():
    return TestClient(build_app(), raise_server_exceptions=False)


def _events(caplog, name):
    return [r for r in caplog.records if getattr(r, "event", None) == name]


class TestRequestIdAssignment:
    def test_generates_uuid_when_absent(self, client):
        response = client.get("/ok")
        assert uuid.UUID(response.headers[HEADER])

    def test_echoes_valid_inbound_id(self, client):
        response = client.get("/ok", headers={HEADER: "client-req-0001"})
        assert response.headers[HEADER] == "client-req-0001"

    def test_inbound_header_is_case_insensitive(self, client):
        response = client.get("/ok", headers={"x-request-id": "lower-case-0001"})
        assert response.headers[HEADER] == "lower-case-0001"

    @pytest.mark.parametrize(
        "bad",
        ["short", "has spaces in it!!", "x" * 129, "semi;colon-injection", "unicode-é-id-12345"],
    )
    def test_invalid_inbound_id_is_replaced(self, client, bad):
        try:
            response = client.get("/ok", headers={HEADER: bad})
        except (UnicodeEncodeError, httpx.InvalidURL, ValueError):
            pytest.skip("client refuses to send this header value")
        returned = response.headers[HEADER]
        assert returned != bad
        assert uuid.UUID(returned)

    def test_ids_are_unique_per_request(self, client):
        assert client.get("/ok").headers[HEADER] != client.get("/ok").headers[HEADER]

    def test_id_visible_to_endpoint_and_request_state(self, client):
        response = client.get("/ok", headers={HEADER: "visible-0001"})
        assert response.status_code == 200
        assert SEEN["request_id"] == "visible-0001"
        assert SEEN["state_id"] == "visible-0001"

    def test_header_on_404(self, client):
        response = client.get("/nope")
        assert response.status_code == 404
        assert response.headers[HEADER]

    def test_header_on_streaming_response(self, client):
        response = client.get("/stream", headers={HEADER: "stream-0001"})
        assert response.headers[HEADER] == "stream-0001"
        assert response.text == "data: 1\n\ndata: 2\n\n"


class TestErrorHandling:
    def test_unhandled_exception_returns_500_with_request_id(self, client):
        response = client.get("/boom", headers={HEADER: "boom-request-1"})
        assert response.status_code == 500
        assert response.headers[HEADER] == "boom-request-1"
        assert response.text == "Internal Server Error"

    def test_exception_is_logged_with_id(self, client, caplog):
        from agentic_platform.core.observability.logging_config import ContextFilter

        context_filter = ContextFilter("test-service")
        caplog.handler.addFilter(context_filter)
        try:
            with caplog.at_level(logging.INFO):
                client.get("/boom", headers={HEADER: "boom-request-2"})
        finally:
            caplog.handler.removeFilter(context_filter)
        failed = _events(caplog, "request_failed")
        assert len(failed) == 1
        assert failed[0].request_id == "boom-request-2"
        assert failed[0].exc_info is not None

    def test_finish_line_reports_500(self, client, caplog):
        with caplog.at_level(logging.INFO):
            client.get("/boom")
        assert _events(caplog, "request_finished")[0].status_code == 500

    def test_mid_stream_failure_is_not_swallowed_into_a_second_response(self, caplog):
        app = build_app()
        with caplog.at_level(logging.INFO):
            with pytest.raises(RuntimeError, match="mid-stream"):
                TestClient(app).get("/stream-fails")
        assert len(_events(caplog, "request_failed")) == 1


class TestRequestLogs:
    def test_started_and_finished_logged_once_with_fields(self, client, caplog):
        with caplog.at_level(logging.INFO):
            client.get("/ok", headers={HEADER: "log-request-01"})
        started, finished = _events(caplog, "request_started"), _events(caplog, "request_finished")
        assert len(started) == 1 and len(finished) == 1
        assert (finished[0].method, finished[0].path, finished[0].status_code) == ("GET", "/ok", 200)
        assert finished[0].duration_ms >= 0
        assert started[0].path == "/ok"

    def test_log_records_carry_request_id_via_context_filter(self, client, caplog):
        from agentic_platform.core.observability.logging_config import ContextFilter

        context_filter = ContextFilter("test-service")
        caplog.handler.addFilter(context_filter)
        try:
            with caplog.at_level(logging.INFO):
                client.get("/ok", headers={HEADER: "scope-request-1"})
        finally:
            caplog.handler.removeFilter(context_filter)
        assert {r.request_id for r in _events(caplog, "request_started")} == {"scope-request-1"}
        assert {r.request_id for r in _events(caplog, "request_finished")} == {"scope-request-1"}

    def test_quiet_paths_are_not_logged_but_still_get_header(self, client, caplog):
        with caplog.at_level(logging.INFO):
            response = client.get("/health")
        assert response.headers[HEADER]
        assert not _events(caplog, "request_started")
        assert not _events(caplog, "request_finished")

    def test_session_bound_by_endpoint_appears_in_finish_line(self, client, caplog):
        with caplog.at_level(logging.INFO):
            client.get("/session")
        assert _events(caplog, "request_finished")[0].session_id == "sess-from-endpoint"

    def test_user_id_from_scope_state_appears_in_finish_line(self, caplog):
        from agentic_platform.core.models.auth_models import AgenticPlatformAuth, UserAuth

        async def inner(scope, receive, send):
            scope["state"]["auth"] = AgenticPlatformAuth.from_user(UserAuth(user_id="user-77"))
            await PlainTextResponse("ok")(scope, receive, send)

        with caplog.at_level(logging.INFO):
            TestClient(RequestIdMiddleware(inner)).get("/anything")
        assert _events(caplog, "request_finished")[0].user_id == "user-77"


class TestIsolation:
    def test_contextvar_reset_after_request(self, client):
        client.get("/ok")
        assert cc.get_request_id() is None

    def test_contextvar_reset_after_failure(self, client):
        client.get("/boom")
        assert cc.get_request_id() is None

    def test_concurrent_requests_keep_their_own_ids(self):
        app = build_app()

        async def scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                ids = [f"concurrent-{i:04d}" for i in range(25)]
                responses = await asyncio.gather(*[http.get("/slow", headers={HEADER: i}) for i in ids])
                return ids, responses

        ids, responses = asyncio.run(scenario())
        for expected, response in zip(ids, responses):
            assert response.headers[HEADER] == expected
            assert response.text == expected


class TestNonHttpScopes:
    def test_lifespan_and_websocket_pass_through(self):
        calls = []

        async def inner(scope, receive, send):
            calls.append(scope["type"])

        middleware = RequestIdMiddleware(inner)

        async def scenario():
            for scope_type in ("lifespan", "websocket"):
                await middleware({"type": scope_type}, None, None)

        asyncio.run(scenario())
        assert calls == ["lifespan", "websocket"]

    def test_custom_header_name(self):
        app = Starlette(routes=[Route("/ok", lambda r: PlainTextResponse("ok"))])
        app.add_middleware(RequestIdMiddleware, header_name="X-Trace-Request")
        response = TestClient(app).get("/ok", headers={"X-Trace-Request": "custom-header-1"})
        assert response.headers["X-Trace-Request"] == "custom-header-1"
