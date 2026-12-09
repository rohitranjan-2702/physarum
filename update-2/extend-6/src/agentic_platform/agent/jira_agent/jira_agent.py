"""Jira Agent implementation using Strands with MCP Knowledge Base integration."""

import logging
import os
from contextlib import ExitStack
from datetime import timedelta
from typing import AsyncGenerator, List, Optional

from mcp import stdio_client, StdioServerParameters
from mcp.client.streamable_http import streamablehttp_client
from strands import Agent
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient

from agentic_platform.core.context.request_context import get_auth_token
from agentic_platform.core.models.api_models import AgenticRequest, AgenticResponse
from agentic_platform.core.models.memory_models import Message, TextContent
from agentic_platform.core.models.streaming_models import StreamEvent
from agentic_platform.core.converter.strands_converters import StrandsStreamingConverter
from agentic_platform.core.models.model_config import SONNET_MODEL_ID
from agentic_platform.agent.jira_agent.jira_prompt import JiraPrompt

logger = logging.getLogger(__name__)

# Billing tools live in a separate HTTP MCP server and are only attached when a caller token exists.
BILLING_MCP_TIMEOUT_S = float(os.getenv("BILLING_MCP_TIMEOUT_S", "10"))
BILLING_MCP_STARTUP_TIMEOUT_S = int(os.getenv("BILLING_MCP_STARTUP_TIMEOUT_S", "10"))
MAX_OUTPUT_TOKENS = int(os.getenv("JIRA_AGENT_MAX_TOKENS", "4096"))

BILLING_TOOL_GUIDANCE = """

You can look up the signed-in user's invoices with the get_invoice tool. It only returns that
user's own invoices. If it returns not_found, say the invoice could not be found. If it returns
billing_unavailable, tell the user billing is temporarily unavailable and do not retry or guess
invoice contents. If a result is truncated, only request the next page if the user needs it.
"""


class StrandsJiraAgent:
    """Jira Agent implementation using Strands framework with MCP KB integration."""

    def __init__(self):
        """Initialize the agent with Strands framework and MCP client."""

        # Use Bedrock directly for local testing
        self.model = BedrockModel(
            model_id=SONNET_MODEL_ID,
            region_name=os.getenv("AWS_REGION", "us-east-1"),
            max_tokens=MAX_OUTPUT_TOKENS,
        )

        self.prompt = JiraPrompt()

        # Initialize MCP client for Bedrock KB using stdio
        self.mcp_client = MCPClient(lambda: stdio_client(
            StdioServerParameters(
                command="uv",
                args=["run", "python", "-m", "agentic_platform.mcp_server.bedrock_kb_mcp_server.server"],
                env={
                    "KNOWLEDGE_BASE_ID": os.getenv("KNOWLEDGE_BASE_ID", ""),
                    "AWS_REGION": os.getenv("AWS_REGION", "us-east-1"),
                    **os.environ
                }
            )
        ))

    def _build_billing_client(self) -> Optional[MCPClient]:
        """Build a billing MCP client for THIS request, carrying THIS caller's token.

        Never cached or stored on self: a shared client would leak one user's token to another
        (and Strands refuses concurrent sessions on a single client). Returns None when billing
        is not configured or the request carries no token (e.g. local mock user), in which case
        the agent simply runs without billing tools.
        """
        url = os.getenv("BILLING_MCP_URL")
        token = get_auth_token()
        if not url or not token:
            return None

        headers = {"Authorization": f"Bearer {token}"}
        return MCPClient(
            lambda: streamablehttp_client(
                url,
                headers=headers,
                timeout=timedelta(seconds=BILLING_MCP_TIMEOUT_S),
                sse_read_timeout=timedelta(seconds=BILLING_MCP_TIMEOUT_S),
            ),
            startup_timeout=BILLING_MCP_STARTUP_TIMEOUT_S,
        )

    def _open_tools(self, stack: ExitStack) -> tuple[List, str]:
        """Enter the KB client and (if available) the billing client; return tools and system prompt."""
        stack.enter_context(self.mcp_client)
        tools = list(self.mcp_client.list_tools_sync())
        system_prompt = self.prompt.system_prompt

        billing_client = self._build_billing_client()
        if billing_client is not None:
            try:
                stack.enter_context(billing_client)
                tools.extend(billing_client.list_tools_sync())
                system_prompt += BILLING_TOOL_GUIDANCE
            except Exception:
                # Billing being down must not take the rest of the agent (KB tools) down with it.
                logger.warning("Billing MCP server unavailable; continuing without billing tools", exc_info=True)
        return tools, system_prompt

    def invoke(self, request: AgenticRequest) -> AgenticResponse:
        """Invoke the Strands Jira agent synchronously."""

        text_content = request.message.get_text_content()
        
        with ExitStack() as stack:
            tools, system_prompt = self._open_tools(stack)
            agent = Agent(
                model=self.model,
                system_prompt=system_prompt,
                tools=tools
            )
            result = agent(text_content.text)

        response_message = Message(
            role="assistant",
            content=[TextContent(text=str(result))]
        )

        return AgenticResponse(
            message=response_message,
            session_id=request.session_id,
            metadata={"agent_type": "strands_jira_agent"}
        )

    async def invoke_stream(self, request: AgenticRequest) -> AsyncGenerator[StreamEvent, None]:
        """Invoke the Strands Jira agent with streaming support."""
        converter = StrandsStreamingConverter(request.session_id)
        text_content = request.message.get_text_content()

        try:
            with ExitStack() as stack:
                tools, system_prompt = self._open_tools(stack)
                agent = Agent(
                    model=self.model,
                    system_prompt=system_prompt,
                    tools=tools
                )
                async for event in agent.stream_async(text_content.text):
                    platform_events = converter.convert_chunks_to_events(event)
                    for platform_event in platform_events:
                        yield platform_event

        except Exception as e:
            logger.error(f"Error in streaming: {e}")
            from agentic_platform.core.models.streaming_models import ErrorEvent
            yield ErrorEvent(session_id=request.session_id, error=str(e))
