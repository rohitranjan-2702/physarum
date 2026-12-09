"""Unit tests for core/context/correlation_context.py."""
import asyncio

import pytest

from agentic_platform.core.context import correlation_context as cc
from agentic_platform.core.context.request_context import auth_context_var
from agentic_platform.core.models.auth_models import AgenticPlatformAuth, ServiceAuth, UserAuth


class TestCorrelationScope:
    def test_no_scope_returns_none(self):
        assert cc.get_correlation() is None
        assert cc.get_request_id() is None
        assert cc.get_session_id() is None
        assert cc.get_agent_id() is None

    def test_start_and_reset(self):
        token = cc.start_correlation("req-12345678")
        try:
            assert cc.get_request_id() == "req-12345678"
        finally:
            cc.reset_correlation(token)
        assert cc.get_request_id() is None

    def test_bind_session_outside_scope_is_noop(self):
        cc.bind_session("s1", "agent")  # must not raise
        assert cc.get_session_id() is None

    def test_bind_session_sets_fields(self):
        token = cc.start_correlation("req-12345678")
        try:
            cc.bind_session("session-1", agent_id="agentic-chat")
            assert cc.get_session_id() == "session-1"
            assert cc.get_agent_id() == "agentic-chat"
        finally:
            cc.reset_correlation(token)

    def test_bind_session_ignores_empty_values(self):
        token = cc.start_correlation("req-12345678")
        try:
            cc.bind_session("session-1")
            cc.bind_session(None)
            assert cc.get_session_id() == "session-1"
        finally:
            cc.reset_correlation(token)

    def test_nested_scopes_restore_outer(self):
        outer = cc.start_correlation("outer-request")
        inner = cc.start_correlation("inner-request")
        assert cc.get_request_id() == "inner-request"
        cc.reset_correlation(inner)
        assert cc.get_request_id() == "outer-request"
        cc.reset_correlation(outer)


class TestSharedStateAcrossTasks:
    def test_binding_in_child_task_is_visible_to_parent(self):
        """The outer middleware must see a session bound later by the endpoint task."""

        async def scenario():
            token = cc.start_correlation("req-12345678")
            try:
                async def endpoint():
                    cc.bind_session("session-from-endpoint")

                await asyncio.create_task(endpoint())
                return cc.get_session_id()
            finally:
                cc.reset_correlation(token)

        assert asyncio.run(scenario()) == "session-from-endpoint"

    def test_concurrent_requests_do_not_leak(self):
        async def request(request_id: str, session_id: str):
            token = cc.start_correlation(request_id)
            try:
                cc.bind_session(session_id)
                await asyncio.sleep(0.01)
                return cc.get_request_id(), cc.get_session_id()
            finally:
                cc.reset_correlation(token)

        async def scenario():
            return await asyncio.gather(
                *[asyncio.create_task(request(f"req-{i:08d}", f"sess-{i}")) for i in range(20)]
            )

        results = asyncio.run(scenario())
        assert results == [(f"req-{i:08d}", f"sess-{i}") for i in range(20)]


class TestGetUserId:
    @pytest.fixture(autouse=True)
    def _restore_auth(self):
        token = auth_context_var.set(None)
        yield
        auth_context_var.reset(token)

    def test_none_when_unauthenticated(self):
        assert cc.get_user_id() is None

    def test_user_auth_returns_user_id(self):
        auth_context_var.set(AgenticPlatformAuth.from_user(UserAuth(user_id="u-1")))
        assert cc.get_user_id() == "u-1"

    def test_service_auth_returns_none(self):
        auth_context_var.set(AgenticPlatformAuth.from_service(ServiceAuth(service_id="svc", name="svc")))
        assert cc.get_user_id() is None
