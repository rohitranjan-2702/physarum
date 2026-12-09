"""Unit tests for core/client/memory_gateway/memory_gateway_client.py.

Covers the planned change: forward the current request id as X-Request-ID.
(Depends on the edit described in PLAN.md, phase 1.)
"""
from unittest.mock import MagicMock, patch

import pytest

from agentic_platform.core.client.memory_gateway.memory_gateway_client import MemoryGatewayClient
from agentic_platform.core.context import correlation_context as cc
from agentic_platform.core.context.request_context import auth_token_var
from agentic_platform.core.models.memory_models import (
    GetMemoriesRequest,
    GetSessionContextRequest,
    SessionContext,
    UpsertSessionContextRequest,
)

PATH = "agentic_platform.core.client.memory_gateway.memory_gateway_client.requests.post"


def _response(payload):
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


@pytest.fixture
def no_auth_token():
    token = auth_token_var.set(None)
    yield
    auth_token_var.reset(token)


class TestRequestIdPropagation:
    def test_get_session_context_sends_request_id(self, no_auth_token):
        scope = cc.start_correlation("req-propagate-1")
        try:
            with patch(PATH, return_value=_response({"results": []})) as post:
                MemoryGatewayClient.get_session_context(GetSessionContextRequest(session_id="s"))
        finally:
            cc.reset_correlation(scope)
        assert post.call_args.kwargs["headers"]["X-Request-ID"] == "req-propagate-1"

    def test_upsert_sends_request_id(self, no_auth_token):
        context = SessionContext(session_id="s")
        scope = cc.start_correlation("req-propagate-2")
        try:
            with patch(PATH, return_value=_response({"session_context": context.model_dump()})) as post:
                MemoryGatewayClient.upsert_session_context(UpsertSessionContextRequest(session_context=context))
        finally:
            cc.reset_correlation(scope)
        assert post.call_args.kwargs["headers"]["X-Request-ID"] == "req-propagate-2"

    def test_get_memories_sends_request_id(self, no_auth_token):
        scope = cc.start_correlation("req-propagate-3")
        try:
            with patch(PATH, return_value=_response({"memories": []})) as post:
                MemoryGatewayClient.get_memories(GetMemoriesRequest(user_id="u"))
        finally:
            cc.reset_correlation(scope)
        assert post.call_args.kwargs["headers"]["X-Request-ID"] == "req-propagate-3"

    def test_no_request_id_header_outside_a_request(self, no_auth_token):
        with patch(PATH, return_value=_response({"results": []})) as post:
            MemoryGatewayClient.get_session_context(GetSessionContextRequest(session_id="s"))
        assert "X-Request-ID" not in post.call_args.kwargs["headers"]


class TestAuthHeaderUnchanged:
    def test_bearer_token_still_forwarded_alongside_request_id(self):
        token = auth_token_var.set("jwt-123")
        scope = cc.start_correlation("req-propagate-4")
        try:
            with patch(PATH, return_value=_response({"results": []})) as post:
                MemoryGatewayClient.get_session_context(GetSessionContextRequest(session_id="s"))
        finally:
            cc.reset_correlation(scope)
            auth_token_var.reset(token)
        headers = post.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer jwt-123"
        assert headers["X-Request-ID"] == "req-propagate-4"
