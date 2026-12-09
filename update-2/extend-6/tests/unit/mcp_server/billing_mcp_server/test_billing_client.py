import httpx
import pytest

from agentic_platform.mcp_server.billing_mcp_server.billing_client import (
    BillingClient,
    BillingUnavailable,
    InvoiceNotFound,
)


def make_client(handler, max_retries=2):
    sleeps = []
    client = BillingClient(
        base_url="https://billing.test",
        api_token="billing-secret",
        max_retries=max_retries,
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
    )
    return client, sleeps


class TestConstruction:
    def test_requires_base_url(self):
        with pytest.raises(ValueError):
            BillingClient(base_url="", api_token="t")

    def test_requires_token(self):
        with pytest.raises(ValueError):
            BillingClient(base_url="https://billing.test", api_token="")


class TestGetInvoice:
    def test_success_scopes_query_to_owner_and_sends_credential(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"id": "INV-1"})

        client, _ = make_client(handler)
        assert client.get_invoice("INV-1", owner_id="user-a") == {"id": "INV-1"}

        assert len(seen) == 1
        assert seen[0].url.path == "/invoices/INV-1"
        assert seen[0].url.params["owner_id"] == "user-a"
        assert seen[0].headers["Authorization"] == "Bearer billing-secret"

    def test_only_get_is_ever_issued(self):
        methods = []

        def handler(request):
            methods.append(request.method)
            return httpx.Response(503)

        client, _ = make_client(handler)
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")
        assert set(methods) == {"GET"}

    def test_client_exposes_no_write_methods(self):
        public = {n for n in dir(BillingClient) if not n.startswith("_")}
        assert public == {"get_invoice", "close"}

    def test_404_is_not_found_and_not_retried(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(404)

        client, sleeps = make_client(handler)
        with pytest.raises(InvoiceNotFound):
            client.get_invoice("INV-1", "user-a")
        assert len(calls) == 1
        assert sleeps == []

    def test_retries_transient_errors_then_succeeds(self):
        responses = iter([httpx.Response(503), httpx.Response(429), httpx.Response(200, json={"id": "INV-1"})])

        client, sleeps = make_client(lambda request: next(responses))
        assert client.get_invoice("INV-1", "user-a") == {"id": "INV-1"}
        assert len(sleeps) == 2
        assert sleeps[1] > sleeps[0]  # exponential backoff

    def test_retries_are_bounded(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(500)

        client, _ = make_client(handler, max_retries=2)
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")
        assert len(calls) == 3  # 1 attempt + 2 retries

    def test_timeout_is_unavailable_after_retries(self):
        calls = []

        def handler(request):
            calls.append(1)
            raise httpx.ReadTimeout("slow", request=request)

        client, _ = make_client(handler, max_retries=1)
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")
        assert len(calls) == 2

    def test_connection_error_is_unavailable(self):
        def handler(request):
            raise httpx.ConnectError("down", request=request)

        client, _ = make_client(handler, max_retries=0)
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")

    @pytest.mark.parametrize("status", [401, 403, 400, 418])
    def test_unexpected_status_is_unavailable_and_not_retried(self, status):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(status)

        client, _ = make_client(handler)
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")
        assert len(calls) == 1

    def test_invalid_json_is_unavailable(self):
        client, _ = make_client(lambda request: httpx.Response(200, content=b"<html>oops</html>"))
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")

    def test_non_object_json_is_unavailable(self):
        client, _ = make_client(lambda request: httpx.Response(200, json=["not", "an", "object"]))
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")

    def test_redirects_are_not_followed(self):
        client, _ = make_client(lambda request: httpx.Response(302, headers={"Location": "https://evil.test"}))
        with pytest.raises(BillingUnavailable):
            client.get_invoice("INV-1", "user-a")
