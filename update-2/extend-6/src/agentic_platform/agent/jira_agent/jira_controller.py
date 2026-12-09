"""Controller for handling Jira agent requests."""

import asyncio
import logging
import os
from typing import AsyncGenerator

from fastapi import HTTPException

from agentic_platform.core.models.api_models import AgenticRequest, AgenticResponse
from agentic_platform.core.models.streaming_models import StreamEvent
from agentic_platform.agent.jira_agent.jira_agent import StrandsJiraAgent

logger = logging.getLogger(__name__)

# Overall deadline for one non-streaming invocation (model + all tool calls).
REQUEST_TIMEOUT_S = float(os.getenv("AGENT_REQUEST_TIMEOUT_S", "120"))

# Module-level agent instance. It holds no per-user state: MCP clients that carry a
# caller's token are created per request inside the agent.
agent = StrandsJiraAgent()


async def invoke(request: AgenticRequest) -> AgenticResponse:
    """Invoke the agent with a standard response."""
    if request.stream:
        raise ValueError("Streaming requests should use the /stream endpoint")
    try:
        # agent.invoke is synchronous and can block on tool I/O; run it off the event loop so
        # /health keeps answering. to_thread copies contextvars, so the caller's auth token is
        # still visible inside the agent.
        return await asyncio.wait_for(asyncio.to_thread(agent.invoke, request), timeout=REQUEST_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.error("Jira agent invocation timed out after %ss", REQUEST_TIMEOUT_S)
        raise HTTPException(status_code=504, detail="The request timed out")
    except HTTPException:
        raise
    except Exception:
        # Log details server-side; return a generic message (no internals or tool errors).
        logger.exception("Jira agent invocation failed")
        raise HTTPException(status_code=500, detail="Jira agent invocation failed")


async def create_stream(request: AgenticRequest) -> AsyncGenerator[StreamEvent, None]:
    """Create a streaming response for the agent."""
    async for stream_event in agent.invoke_stream(request):
        yield stream_event
