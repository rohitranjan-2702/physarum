import asyncio
import contextvars
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest

from agentic_platform.agent.jira_agent import jira_agent as jira_agent_module
from agentic_platform.agent.jira_agent.jira_agent import BILLING_TOOL_GUIDANCE, StrandsJiraAgent
from agentic_platform.core.context.request_context import auth_token_var, get_auth_token
from agentic_platform.core.models.api_models import AgenticRequest

BILLING_URL = "http://billing.test/mcp"


class FakeMCPClient:
    """Records every client the agent builds so tests can inspect per-request construction."""

    instances = []

    def __init__(self, transport_callable, **kwargs):
        self.transport_callable = transport_callable
        self.kwargs = kwargs
        self.entered = 0
        self.exited = 0
        self.fail_on_enter = False
        self.fail_on_list = False
        self.tools = [f"tool-{len(FakeMCPClient.instances)}"]
        FakeMCPClient.instances.append(self)

    def __enter__(self):
        if self.fail_on_enter:
            raise RuntimeError("connection refused")
        self.entered += 1
        return self

    def __exit__(self, *exc):
        self.exited += 1

    def list_tools_sync(self):
        if self.fail_on_list:
            raise RuntimeError("list failed")
        return list(self.tools)


@pytest.fixture(autouse=True)
def reset_instances():
    FakeMCPClient.instances = []


@pytest.fixture
def agent_cls():
    """StrandsJiraAgent with Bedrock/MCP/Strands Agent replaced by fakes."""
    with patch.object(jira_agent_module, "MCPClient", FakeMCPClient), \
         patch.object(jira_agent_module, "BedrockModel") as model_cls, \
         patch.object(jira_agent_module, "Agent") as agent_cls, \
         patch.object(jira_agent_module, "streamablehttp_client") as http_client:
        agent_cls.return_value.return_value = "agent answer"
        model_cls.http_client = http_client
        agent_cls.model_cls = model_cls
        agent_cls.http_client = http_client
        yield agent_cls


def make_request():
    return AgenticRequest.from_text("What does invoice INV-1 say?")


def with_token(token):
    """Run in a fresh context holding the given caller token (what the request middleware does)."""
    ctx = contextvars.copy_context()
    ctx.run(auth_token_var.set, token)
    return ctx


def captured_headers(client, agent_cls):
    """Call the client's transport factory and return the headers it asked streamablehttp_client for."""
    agent_cls.http_client.reset_mock()
    client.transport_callable()
    return agent_cls.http_client.call_args.kwargs["headers"], agent_cls.http_client.call_args


class TestModelConfig:
    def test_output_tokens_are_capped(self, agent_cls):
        StrandsJiraAgent()
        assert agent_cls.model_cls.call_args.kwargs["max_tokens"] == jira_agent_module.MAX_OUTPUT_TOKENS


class TestBillingClientSelection:
    def test_no_billing_url_means_kb_tools_only(self, agent_cls, monkeypatch):
        monkeypatch.delenv("BILLING_MCP_URL", raising=False)
        agent = StrandsJiraAgent()
        with_token("user-token").run(agent.invoke, make_request())

        assert len(FakeMCPClient.instances) == 1  # only the KB client
        kwargs = agent_cls.call_args.kwargs
        assert kwargs["tools"] == ["tool-0"]
        assert BILLING_TOOL_GUIDANCE not in kwargs["system_prompt"]

    def test_no_caller_token_means_no_billing_tools(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        assert get_auth_token() is None
        agent.invoke(make_request())

        assert len(FakeMCPClient.instances) == 1
        assert agent_cls.call_args.kwargs["tools"] == ["tool-0"]

    def test_token_and_url_attach_billing_tools(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        response = with_token("user-token").run(agent.invoke, make_request())

        kb, billing = FakeMCPClient.instances
        assert agent_cls.call_args.kwargs["tools"] == ["tool-0", "tool-1"]
        assert BILLING_TOOL_GUIDANCE in agent_cls.call_args.kwargs["system_prompt"]
        assert (billing.entered, billing.exited) == (1, 1)
        assert (kb.entered, kb.exited) == (1, 1)
        assert response.message.get_text_content().text == "agent answer"

    def test_billing_client_forwards_callers_bearer_token_with_timeouts(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        with_token("user-token").run(agent.invoke, make_request())

        billing = FakeMCPClient.instances[1]
        headers, call = captured_headers(billing, agent_cls)
        assert call.args[0] == BILLING_URL
        assert headers == {"Authorization": "Bearer user-token"}
        assert call.kwargs["timeout"] == timedelta(seconds=jira_agent_module.BILLING_MCP_TIMEOUT_S)
        assert billing.kwargs["startup_timeout"] == jira_agent_module.BILLING_MCP_STARTUP_TIMEOUT_S


class TestTokenIsolation:
    def test_billing_client_is_not_cached_between_requests(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()

        with_token("token-a").run(agent.invoke, make_request())
        with_token("token-b").run(agent.invoke, make_request())

        _kb, billing1, billing2 = FakeMCPClient.instances  # KB client is built once; billing per request
        assert billing1 is not billing2
        assert captured_headers(billing1, agent_cls)[0] == {"Authorization": "Bearer token-a"}
        assert captured_headers(billing2, agent_cls)[0] == {"Authorization": "Bearer token-b"}

    def test_agent_instance_never_stores_a_token(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        with_token("secret-token").run(agent.invoke, make_request())
        assert "secret-token" not in repr(vars(agent))

    def test_concurrent_requests_each_use_their_own_token(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        built = {}

        real_build = agent._build_billing_client

        def build_and_record():
            client = real_build()
            built[get_auth_token()] = client
            return client

        agent._build_billing_client = build_and_record

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(with_token(t).run, agent.invoke, make_request()) for t in ("token-a", "token-b")]
            [f.result() for f in futures]

        assert set(built) == {"token-a", "token-b"}
        assert built["token-a"] is not built["token-b"]
        assert captured_headers(built["token-a"], agent_cls)[0] == {"Authorization": "Bearer token-a"}
        assert captured_headers(built["token-b"], agent_cls)[0] == {"Authorization": "Bearer token-b"}


class TestBillingFailureIsolation:
    def test_billing_down_at_connect_falls_back_to_kb_tools(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        original_init = FakeMCPClient.__init__

        def failing_init(self, *a, **k):
            original_init(self, *a, **k)
            if len(FakeMCPClient.instances) == 2:  # the per-request billing client
                self.fail_on_enter = True

        with patch.object(FakeMCPClient, "__init__", failing_init):
            response = with_token("user-token").run(agent.invoke, make_request())

        assert agent_cls.call_args.kwargs["tools"] == ["tool-0"]
        assert BILLING_TOOL_GUIDANCE not in agent_cls.call_args.kwargs["system_prompt"]
        assert response.message.get_text_content().text == "agent answer"

    def test_billing_list_failure_closes_client_and_falls_back(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        original_init = FakeMCPClient.__init__

        def failing_init(self, *a, **k):
            original_init(self, *a, **k)
            if len(FakeMCPClient.instances) == 2:
                self.fail_on_list = True

        with patch.object(FakeMCPClient, "__init__", failing_init):
            with_token("user-token").run(agent.invoke, make_request())

        billing = FakeMCPClient.instances[1]
        assert (billing.entered, billing.exited) == (1, 1)  # no leaked connection
        assert agent_cls.call_args.kwargs["tools"] == ["tool-0"]


class TestStreaming:
    def run_stream(self, agent, token):
        async def go():
            auth_token_var.set(token)

            async def chunks(_text):
                yield {}

            jira_agent_module.Agent.return_value.stream_async = chunks
            return [e async for e in agent.invoke_stream(make_request())]

        return asyncio.run(go())

    def test_stream_attaches_billing_with_callers_token_and_closes_clients(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        self.run_stream(agent, "stream-token")

        _kb, billing = FakeMCPClient.instances
        assert agent_cls.call_args.kwargs["tools"] == ["tool-0", "tool-1"]
        assert captured_headers(billing, agent_cls)[0] == {"Authorization": "Bearer stream-token"}
        assert (billing.entered, billing.exited) == (1, 1)

    def test_stream_without_token_uses_kb_tools_only(self, agent_cls, monkeypatch):
        monkeypatch.setenv("BILLING_MCP_URL", BILLING_URL)
        agent = StrandsJiraAgent()
        self.run_stream(agent, None)
        assert len(FakeMCPClient.instances) == 1
