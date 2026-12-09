import asyncio
import threading
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from agentic_platform.agent.jira_agent import jira_controller
from agentic_platform.core.models.api_models import AgenticRequest, AgenticResponse
from agentic_platform.core.models.memory_models import Message, TextContent


def make_response():
    return AgenticResponse(
        message=Message(role="assistant", content=[TextContent(text="ok")]),
        session_id="s",
    )


def run(coro):
    return asyncio.run(coro)


class TestInvoke:
    def test_returns_agent_response(self):
        with patch.object(jira_controller, "agent") as agent:
            agent.invoke.return_value = make_response()
            result = run(jira_controller.invoke(AgenticRequest.from_text("hi")))
        assert result.message.get_text_content().text == "ok"

    def test_stream_requests_are_rejected(self):
        with pytest.raises(ValueError):
            run(jira_controller.invoke(AgenticRequest.from_text("hi", stream=True)))

    def test_blocking_agent_runs_off_the_event_loop(self):
        seen = {}

        def blocking_invoke(request):
            seen["thread"] = threading.current_thread()
            return make_response()

        async def go():
            seen["loop_thread"] = threading.current_thread()
            with patch.object(jira_controller, "agent") as agent:
                agent.invoke.side_effect = blocking_invoke
                await jira_controller.invoke(AgenticRequest.from_text("hi"))

        run(go())
        assert seen["thread"] is not seen["loop_thread"]

    def test_event_loop_stays_responsive_while_agent_blocks(self):
        release = threading.Event()

        def slow_invoke(request):
            release.wait(timeout=5)
            return make_response()

        async def go():
            with patch.object(jira_controller, "agent") as agent:
                agent.invoke.side_effect = slow_invoke
                task = asyncio.create_task(jira_controller.invoke(AgenticRequest.from_text("hi")))
                await asyncio.sleep(0.05)  # a /health request would be served here
                still_running = not task.done()
                release.set()
                await task
                return still_running

        assert run(go()) is True

    def test_caller_token_is_visible_inside_the_worker_thread(self):
        from agentic_platform.core.context.request_context import auth_token_var, get_auth_token
        seen = {}

        def invoke(request):
            seen["token"] = get_auth_token()
            return make_response()

        async def go():
            auth_token_var.set("caller-token")
            with patch.object(jira_controller, "agent") as agent:
                agent.invoke.side_effect = invoke
                await jira_controller.invoke(AgenticRequest.from_text("hi"))

        run(go())
        assert seen["token"] == "caller-token"

    def test_timeout_is_a_504(self):
        release = threading.Event()

        def hang(request):
            release.wait(timeout=5)
            return make_response()

        async def go():
            with patch.object(jira_controller, "agent") as agent, \
                 patch.object(jira_controller, "REQUEST_TIMEOUT_S", 0.05):
                agent.invoke.side_effect = hang
                try:
                    await jira_controller.invoke(AgenticRequest.from_text("hi"))
                finally:
                    release.set()

        with pytest.raises(HTTPException) as exc:
            run(go())
        assert exc.value.status_code == 504

    def test_agent_errors_become_a_generic_500(self):
        with patch.object(jira_controller, "agent") as agent:
            agent.invoke.side_effect = RuntimeError("billing at https://internal-host/secret exploded")
            with pytest.raises(HTTPException) as exc:
                run(jira_controller.invoke(AgenticRequest.from_text("hi")))
        assert exc.value.status_code == 500
        assert "internal-host" not in exc.value.detail


class TestCreateStream:
    def test_streams_events_from_agent(self):
        async def fake_stream(request):
            for item in ("a", "b"):
                yield item

        async def go():
            with patch.object(jira_controller, "agent") as agent:
                agent.invoke_stream = fake_stream
                return [e async for e in jira_controller.create_stream(AgenticRequest.from_text("hi", stream=True))]

        assert run(go()) == ["a", "b"]
