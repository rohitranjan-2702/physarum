import json

from agentic_platform.mcp_server.billing_mcp_server import invoice_view
from agentic_platform.mcp_server.billing_mcp_server.invoice_view import shape_invoice


def make_invoice(n_items=3, **extra):
    raw = {
        "id": "INV-1",
        "status": "paid",
        "currency": "USD",
        "issued_at": "2026-01-01",
        "due_at": "2026-01-31",
        "subtotal": 90,
        "tax": 10,
        "total": 100,
        "amount_due": 0,
        "line_items": [
            {"description": f"item {i}", "quantity": 1, "unit_price": 1, "amount": 1, "sku_internal": "x"}
            for i in range(n_items)
        ],
    }
    raw.update(extra)
    return raw


class TestShapeInvoice:
    def test_keeps_allowlisted_fields(self):
        view = shape_invoice(make_invoice())
        assert view["id"] == "INV-1"
        assert view["total"] == 100
        assert view["line_items_total"] == 3
        assert view["truncated"] is False
        assert "next_line_items_offset" not in view

    def test_drops_pii_and_unknown_fields(self):
        raw = make_invoice(
            customer_email="a@b.com",
            billing_address={"street": "1 Main"},
            card={"last4": "4242"},
            internal_notes="secret",
        )
        encoded = json.dumps(shape_invoice(raw))
        for leaked in ("a@b.com", "1 Main", "4242", "secret", "sku_internal"):
            assert leaked not in encoded

    def test_line_items_are_paged(self):
        raw = make_invoice(n_items=invoice_view.MAX_LINE_ITEMS + 10)
        first = shape_invoice(raw)
        assert len(first["line_items"]) == invoice_view.MAX_LINE_ITEMS
        assert first["truncated"] is True
        assert first["next_line_items_offset"] == invoice_view.MAX_LINE_ITEMS

        second = shape_invoice(raw, line_items_offset=first["next_line_items_offset"])
        assert len(second["line_items"]) == 10
        assert second["truncated"] is False
        assert second["line_items"][0]["description"] == f"item {invoice_view.MAX_LINE_ITEMS}"

    def test_offset_past_the_end_returns_empty_page(self):
        view = shape_invoice(make_invoice(n_items=3), line_items_offset=50)
        assert view["line_items"] == []
        assert view["truncated"] is False

    def test_long_strings_are_clipped(self):
        raw = make_invoice(n_items=1)
        raw["line_items"][0]["description"] = "x" * 10_000
        view = shape_invoice(raw)
        assert len(view["line_items"][0]["description"]) <= invoice_view.MAX_STRING_CHARS + 1

    def test_response_size_is_hard_capped(self):
        raw = make_invoice(n_items=0)
        raw["line_items"] = [
            {"description": "d" * 190, "quantity": 1, "unit_price": 1, "amount": 1} for _ in range(5000)
        ]
        view = shape_invoice(raw)
        assert len(json.dumps(view, separators=(",", ":"))) <= invoice_view.MAX_RESPONSE_CHARS
        assert view["truncated"] is True
        assert view["next_line_items_offset"] == len(view["line_items"])
        assert view["line_items_total"] == 5000

    def test_missing_or_malformed_line_items(self):
        assert shape_invoice({"id": "INV-1"})["line_items"] == []
        assert shape_invoice({"id": "INV-1", "line_items": "nope"})["line_items"] == []
        assert shape_invoice({"id": "INV-1", "line_items": ["a", None]})["line_items"] == []
