"""Shape a raw billing invoice into a bounded, PII-free view for the model."""

import json
from typing import Any, Dict, List

MAX_LINE_ITEMS = 50
MAX_STRING_CHARS = 200
MAX_RESPONSE_CHARS = 8000

# Allowlists: anything not listed (addresses, payment details, emails, internal ids) is dropped.
INVOICE_FIELDS = ("id", "status", "currency", "issued_at", "due_at", "subtotal", "tax", "total", "amount_due")
LINE_ITEM_FIELDS = ("description", "quantity", "unit_price", "amount")


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_STRING_CHARS:
        return value[:MAX_STRING_CHARS] + "…"
    return value


def _pick(source: Dict[str, Any], fields: tuple) -> Dict[str, Any]:
    return {f: _clip(source[f]) for f in fields if f in source}


def _size(view: Dict[str, Any]) -> int:
    return len(json.dumps(view, separators=(",", ":")))


def shape_invoice(raw: Dict[str, Any], line_items_offset: int = 0) -> Dict[str, Any]:
    """Return an allowlisted invoice with a capped number of line items.

    Sets ``truncated`` and ``next_line_items_offset`` when line items were cut so the model
    can ask for the next page instead of receiving an unbounded payload.
    """
    view: Dict[str, Any] = _pick(raw, INVOICE_FIELDS)

    raw_items = raw.get("line_items")
    items: List[Dict[str, Any]] = [i for i in raw_items if isinstance(i, dict)] if isinstance(raw_items, list) else []
    total = len(items)
    page = [_pick(i, LINE_ITEM_FIELDS) for i in items[line_items_offset:line_items_offset + MAX_LINE_ITEMS]]

    view.update(
        line_items=page,
        line_items_total=total,
        line_items_offset=line_items_offset,
        truncated=False,
    )

    # Enforce the hard size cap by dropping items from the tail of the page.
    while page and _size(view) > MAX_RESPONSE_CHARS:
        page.pop()

    end = line_items_offset + len(page)
    if end < total:
        view["truncated"] = True
        view["next_line_items_offset"] = end
    view["line_items"] = page
    return view
