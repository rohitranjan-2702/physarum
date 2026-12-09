import asyncio
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from agentic_platform.mcp_server.billing_mcp_server import server as server_module
from agentic_platform.mcp_server.billing_mcp_server.billing_client import (
    BillingUnavailable,
    InvoiceNotFound,
)
from agentic_platform.mcp_server.billing_mcp_server.server import BillingMCPServer

CALLER = "caller-user"
OTHER = "other-user"

MCP_URL = "/api/billing-mcp-server/mcp"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class FakeBilling:
    """Stands in for BillingClient: invoices are keyed by (owner, id), like a real owner-filtered API."""

    def __init__(self):
        self.invoices = {
            (CALLER, "INV-1"): {"id": "INV-1", "status": "paid", "total": 100, "line_items": []},
            (OTHER, "INV-2"): {"id": "INV-2", "status": "open", "total": 999, "line_items": []},
        }
        self.calls = []
        self.error = None

    def get_invoice(self, invoice_id, owner_id):
        self.calls.append((invoice_id, owner_id))
        if self.error:
            raise self.error
        if (owner_id, invoice_id) not in self.invoices:
            raise InvoiceNotFound()
        return self.invoices[(owner_id, invoice_id)]


@pytest.fixture
def billing():
    return FakeBilling()


@pytest.fixture
def server(billing):
    return BillingMCPServer(billing_client=billing)


def call_tool(server, arguments):
    """Call get_invoice through FastMCP (argument validation + error wrapping) and return its text."""
    result = asyncio.run(server.mcp.call_tool("get_invoice", arguments))
    content = result[0] if isinstance(result, tuple) else result
    return content[0].text


class TestToolRegistration:
    def test_only_get_invoice_is_exposed(self, server):
        tools = asyncio.run(server.mcp.list_tools())
        assert [t.name for t in tools] == ["get_invoice"]

    def test_schema_has_no_customer_argument(self, server):
        tool = asyncio.run(server.mcp.list_tools())[0]
        assert set(tool.inputSchema["properties"]) == {"invoice_id", "line_items_offset"}
        assert tool.inputSchema["required"] == ["invoice_id"]

    def test_construction_requires_billing_config(self, monkeypatch):
        monkeypatch.delenv("BILLING_API_BASE_URL", raising=False)
        monkeypatch.delenv("BILLING_API_TOKEN", raising=False)
        with pytest.raises(ValueError):
            BillingMCPServer()


class TestGetInvoiceScoping:
    def test_returns_callers_own_invoice(self, server, billing, caller_auth):
        body = json.loads(call_tool(server, {"invoice_id": "INV-1"}))
        assert body["id"] == "INV-1"
        assert body["total"] == 100
        assert billing.calls == [("INV-1", CALLER)]

    def test_owner_always_comes_from_token_not_arguments(self, server, billing, caller_auth, other_user_id):
        # A model-supplied customer/owner id is not part of the schema and must be ignored.
        call_tool(server, {"invoice_id": "INV-1", "customer_id": other_user_id, "owner_id": other_user_id})
        assert billing.calls == [("INV-1", CALLER)]

    def test_other_customers_invoice_is_not_found(self, server, billing, caller_auth):
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": "INV-2"})
        assert "not_found" in str(exc.value)
        assert "999" not in str(exc.value)
        assert billing.calls == [("INV-2", CALLER)]  # queried as the caller, so billing refuses

    def test_missing_and_not_owned_are_indistinguishable(self, server, caller_auth):
        with pytest.raises(ToolError) as not_owned:
            call_tool(server, {"invoice_id": "INV-2"})
        with pytest.raises(ToolError) as missing:
            call_tool(server, {"invoice_id": "INV-404"})
        assert str(not_owned.value) == str(missing.value)

    def test_other_user_sees_their_own_invoice_only(self, server, billing, set_auth, other_user_id):
        from agentic_platform.core.models.auth_models import AgenticPlatformAuth, UserAuth
        set_auth(AgenticPlatformAuth.from_user(UserAuth(user_id=other_user_id)))
        assert json.loads(call_tool(server, {"invoice_id": "INV-2"}))["id"] == "INV-2"
        with pytest.raises(ToolError):
            call_tool(server, {"invoice_id": "INV-1"})

    def test_no_auth_context_fails_closed_without_calling_billing(self, server, billing):
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": "INV-1"})
        assert "unauthorized" in str(exc.value)
        assert billing.calls == []

    def test_service_identity_fails_closed_without_calling_billing(self, server, billing, service_auth):
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": "INV-1"})
        assert "unauthorized" in str(exc.value)
        assert billing.calls == []


class TestInputValidation:
    @pytest.mark.parametrize("invoice_id", [
        "../../etc/passwd", "INV-1/../INV-2", "INV 1", "INV-1?owner_id=other", "", "x" * 65, "-leading-dash", "INV-1\n",
    ])
    def test_malformed_invoice_ids_never_reach_billing(self, server, billing, caller_auth, invoice_id):
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": invoice_id})
        assert "invalid_request" in str(exc.value)
        assert billing.calls == []

    @pytest.mark.parametrize("offset", [-1, 100_001])
    def test_out_of_range_offset_is_rejected(self, server, billing, caller_auth, offset):
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": "INV-1", "line_items_offset": offset})
        assert "invalid_request" in str(exc.value)
        assert billing.calls == []


class TestFailureHandling:
    def test_billing_unavailable_returns_generic_message(self, server, billing, caller_auth):
        billing.error = BillingUnavailable("http_503 from https://billing.internal/secret-host")
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": "INV-1"})
        message = str(exc.value)
        assert "billing_unavailable" in message
        assert "do not retry" in message
        assert "secret-host" not in message
        assert "503" not in message

    def test_unexpected_exception_is_not_swallowed_into_a_success(self, server, billing, caller_auth):
        billing.error = RuntimeError("boom with internals")
        with pytest.raises(ToolError) as exc:
            call_tool(server, {"invoice_id": "INV-1"})
        # FastMCP wraps it as an error result; it must never look like a normal invoice.
        assert "INV-1" not in str(exc.value).replace("Error executing tool get_invoice", "")


class TestLargeResults:
    def test_huge_invoice_is_capped_and_paged(self, server, billing, caller_auth):
        billing.invoices[(CALLER, "INV-BIG")] = {
            "id": "INV-BIG",
            "total": 1,
            "billing_address": "1 Secret Street",
            "line_items": [
                {"description": "d" * 500, "quantity": 1, "unit_price": 1, "amount": 1} for _ in range(10_000)
            ],
        }
        text = call_tool(server, {"invoice_id": "INV-BIG"})
        assert len(text) <= 8000
        body = json.loads(text)
        assert body["truncated"] is True
        assert body["line_items_total"] == 10_000
        assert "Secret Street" not in text

        next_page = json.loads(call_tool(server, {"invoice_id": "INV-BIG", "line_items_offset": body["next_line_items_offset"]}))
        assert next_page["line_items_offset"] == body["next_line_items_offset"]


class TestLogging:
    def test_invalid_ids_are_not_logged_verbatim(self, server, caller_auth, caplog):
        caplog.set_level("INFO", logger=server_module.__name__)
        with pytest.raises(ToolError):
            call_tool(server, {"invoice_id": "INV-1\nFAKE LOG LINE ../../x"})
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "FAKE LOG LINE" not in logged
        assert "invoice_id=<invalid>" in logged

    def test_logs_hashed_caller_and_never_raw_id_or_body(self, server, caller_auth, caplog):
        caplog.set_level("INFO", logger=server_module.__name__)
        call_tool(server, {"invoice_id": "INV-1"})
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "outcome=ok" in logged
        assert "invoice_id=INV-1" in logged
        assert CALLER not in logged
        assert "total" not in logged


@pytest.mark.usefixtures("fake_tokens")
class TestHttpApp:
    """End to end through the ASGI app: path prefix, auth middleware, context propagation, tool."""

    def rpc(self, tool_args, token=None, url=MCP_URL):
        headers = dict(MCP_HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_invoice", "arguments": tool_args},
        }
        return self.client.post(url, json=payload, headers=headers)

    @pytest.fixture(autouse=True)
    def _client(self, billing):
        app = BillingMCPServer(billing_client=billing).build_app()
        with TestClient(app) as client:
            self.client = client
            self.billing = billing
            yield

    def test_health_is_open_and_prefixed(self):
        assert self.client.get("/health").status_code == 200
        assert self.client.get("/api/billing-mcp-server/health").status_code == 200

    def test_no_token_is_401(self):
        response = self.rpc({"invoice_id": "INV-1"})
        assert response.status_code == 401
        assert self.billing.calls == []

    def test_service_token_is_403(self):
        response = self.rpc({"invoice_id": "INV-1"}, token="service-token")
        assert response.status_code == 403
        assert self.billing.calls == []

    def test_valid_user_gets_own_invoice(self):
        response = self.rpc({"invoice_id": "INV-1"}, token="user-token")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["isError"] is False
        assert json.loads(result["content"][0]["text"])["id"] == "INV-1"
        assert "structuredContent" not in result  # payload is sent once, not duplicated
        # The identity reached the tool through the context variable, not the arguments.
        assert self.billing.calls == [("INV-1", CALLER)]

    def test_each_request_is_scoped_to_its_own_token(self):
        self.rpc({"invoice_id": "INV-2"}, token="other-user-token")
        self.rpc({"invoice_id": "INV-1"}, token="user-token")
        assert self.billing.calls == [("INV-2", OTHER), ("INV-1", CALLER)]

    def test_other_customers_invoice_is_an_error_result(self):
        response = self.rpc({"invoice_id": "INV-2"}, token="user-token")
        result = response.json()["result"]
        assert result["isError"] is True
        assert "not_found" in result["content"][0]["text"]

    def test_tools_list_requires_auth_and_lists_only_get_invoice(self):
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        assert self.client.post(MCP_URL, json=payload, headers=MCP_HEADERS).status_code == 401
        headers = {**MCP_HEADERS, "Authorization": "Bearer user-token"}
        tools = self.client.post(MCP_URL, json=payload, headers=headers).json()["result"]["tools"]
        assert [t["name"] for t in tools] == ["get_invoice"]


class TestBuildApp:
    def test_refuses_to_start_without_cognito_config(self, billing, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "test")
        monkeypatch.delenv("COGNITO_USER_CLIENT_ID", raising=False)
        with pytest.raises(ValueError):
            BillingMCPServer(billing_client=billing).build_app()
