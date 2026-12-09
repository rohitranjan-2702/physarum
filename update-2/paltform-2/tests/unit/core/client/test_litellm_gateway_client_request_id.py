"""Request-id propagation tests for LiteLLMGatewayClient.

Kept in a separate file because the existing test_litellm_gateway_client.py is not
touched by this plan; merge into it if preferred. (Depends on PLAN.md, phase 1.)
"""
from agentic_platform.core.client.llm_gateway.litellm_gateway_client import LiteLLMGatewayClient
from agentic_platform.core.context import correlation_context as cc


def test_headers_include_request_id_inside_a_request():
    client = LiteLLMGatewayClient(api_key="k")
    scope = cc.start_correlation("req-llm-0001")
    try:
        headers = client._get_headers()
    finally:
        cc.reset_correlation(scope)
    assert headers["X-Request-ID"] == "req-llm-0001"
    assert headers["Authorization"] == "Bearer k"


def test_headers_omit_request_id_outside_a_request():
    headers = LiteLLMGatewayClient(api_key="k")._get_headers()
    assert "X-Request-ID" not in headers


def test_session_id_forwarded_when_bound():
    client = LiteLLMGatewayClient(api_key="k")
    scope = cc.start_correlation("req-llm-0002")
    try:
        cc.bind_session("sess-llm")
        headers = client._get_headers()
    finally:
        cc.reset_correlation(scope)
    assert headers["x-litellm-session-id"] == "sess-llm"
