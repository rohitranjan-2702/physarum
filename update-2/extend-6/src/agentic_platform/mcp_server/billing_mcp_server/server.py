"""MCP Server exposing a read-only, caller-scoped billing tool (get_invoice)."""

import hashlib
import json
import logging
import os
import re
import time
from typing import Optional

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from agentic_platform.core.middleware.path_middleware import PathTransformMiddleware
from agentic_platform.core.middleware.request_context_middleware import RequestContextMiddleware
from agentic_platform.mcp_server.billing_mcp_server.auth_middleware import (
    UserOnlyAuthMiddleware,
    validate_auth_config,
)
from agentic_platform.mcp_server.billing_mcp_server.billing_client import (
    BillingClient,
    BillingUnavailable,
    InvoiceNotFound,
)
from agentic_platform.mcp_server.billing_mcp_server.caller_identity import (
    AuthenticationRequired,
    get_caller_user_id,
)
from agentic_platform.mcp_server.billing_mcp_server.invoice_view import shape_invoice

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ALB forwards the full path (/api + ingress.path), so it is stripped before routing.
PATH_PREFIX = "/api/billing-mcp-server"

INVOICE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # used with fullmatch: "$" would admit a trailing newline
MAX_LINE_ITEMS_OFFSET = 100_000

# Stable, generic messages: these are all the model ever sees on failure.
ERR_NOT_FOUND = "not_found: no such invoice"
ERR_UNAVAILABLE = "billing_unavailable: billing is temporarily unavailable, do not retry, tell the user to try again later"
ERR_INVALID = "invalid_request: invoice_id or line_items_offset is invalid"
ERR_UNAUTHORIZED = "unauthorized: an authenticated user is required"


def _caller_tag(user_id: str) -> str:
    """Non-reversible short tag so logs can correlate calls without storing the raw user id."""
    return hashlib.sha256(user_id.encode()).hexdigest()[:12]


class BillingMCPServer:
    """MCP server for read-only access to the authenticated caller's invoices."""

    def __init__(self, name: str = "billing", billing_client: Optional[BillingClient] = None):
        # stateless_http + json_response: one request, one JSON reply, so the per-request
        # Authorization header and auth context line up with exactly one tool call.
        self.mcp = FastMCP(
            name,
            host="0.0.0.0",  # nosec B104 - Binding to all interfaces within container is intended
            port=8080,
            stateless_http=True,
            json_response=True,
        )

        self.billing_client = billing_client or BillingClient(
            base_url=os.getenv("BILLING_API_BASE_URL", ""),
            api_token=os.getenv("BILLING_API_TOKEN", ""),
        )

        self._register_tools()
        self._register_routes()

    def _register_routes(self):
        @self.mcp.custom_route("/health", methods=["GET"])
        async def health(_: Request) -> JSONResponse:
            return JSONResponse({"status": "healthy"})

    def _register_tools(self):
        """Register all tools. Only read tools exist on this server."""

        # structured_output=False: the JSON string is returned once as text, not duplicated as structuredContent.
        @self.mcp.tool(structured_output=False)
        def get_invoice(invoice_id: str, line_items_offset: int = 0) -> str:
            """Get one of the signed-in user's invoices by invoice id (read-only).

            Only invoices belonging to the authenticated user can be retrieved; the
            owner is determined by the server and cannot be specified. Large invoices
            are paged: if `truncated` is true, call again with `line_items_offset` set
            to `next_line_items_offset`.

            Args:
                invoice_id: The invoice identifier, e.g. "INV-1042"
                line_items_offset: Index of the first line item to return (default 0)

            Returns:
                JSON with invoice totals, status and line items, or an error message
            """
            started = time.monotonic()
            outcome = "error"
            caller = "anonymous"
            try:
                try:
                    owner_id = get_caller_user_id()
                except AuthenticationRequired:
                    outcome = "unauthorized"
                    raise ToolError(ERR_UNAUTHORIZED)
                caller = _caller_tag(owner_id)

                if (
                    not isinstance(invoice_id, str)
                    or not INVOICE_ID_PATTERN.fullmatch(invoice_id)
                    or not isinstance(line_items_offset, int)
                    or not 0 <= line_items_offset <= MAX_LINE_ITEMS_OFFSET
                ):
                    outcome = "invalid"
                    raise ToolError(ERR_INVALID)

                try:
                    raw = self.billing_client.get_invoice(invoice_id, owner_id)
                except InvoiceNotFound:
                    # Same response for "missing" and "not yours": ids cannot be enumerated.
                    outcome = "not_found"
                    raise ToolError(ERR_NOT_FOUND)
                except BillingUnavailable as e:
                    outcome = f"unavailable:{e}"
                    raise ToolError(ERR_UNAVAILABLE)

                outcome = "ok"
                return json.dumps(shape_invoice(raw, line_items_offset), separators=(",", ":"))
            finally:
                logger.info(
                    "get_invoice caller=%s invoice_id=%s outcome=%s latency_ms=%d",
                    caller,
                    invoice_id if isinstance(invoice_id, str) and INVOICE_ID_PATTERN.fullmatch(invoice_id) else "<invalid>",
                    outcome,
                    (time.monotonic() - started) * 1000,
                )

    def get_server(self) -> FastMCP:
        """Return the configured MCP server."""
        return self.mcp

    def build_app(self) -> Starlette:
        """Streamable-HTTP ASGI app with request-context, user-only auth and path transform.

        Middleware order mirrors core.middleware.configure_middleware: the last one added
        runs first, so the path is rewritten, then the caller is authenticated, then the
        auth context is stored for the tool to read.
        """
        validate_auth_config()
        app = self.mcp.streamable_http_app()
        app.add_middleware(RequestContextMiddleware)
        app.add_middleware(UserOnlyAuthMiddleware, excluded_paths=["/health"])
        app.add_middleware(PathTransformMiddleware, path_prefix=PATH_PREFIX)
        return app


def create_app() -> Starlette:
    return BillingMCPServer().build_app()


if __name__ == "__main__":
    logger.info("Starting Billing MCP Server (streamable-http)")
    uvicorn.run(create_app(), host="0.0.0.0", port=8080)  # nosec B104 - Binding to all interfaces within container is intended
