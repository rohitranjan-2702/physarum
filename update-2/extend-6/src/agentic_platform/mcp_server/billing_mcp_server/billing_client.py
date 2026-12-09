"""Read-only HTTP client for the billing API.

Only GET is ever issued. The credential is held here (server side) and never by the agent.
The billing API is assumed to expose:

    GET {BILLING_API_BASE_URL}/invoices/{invoice_id}?owner_id=<owner>

and to return 404 when the invoice does not exist *or* is not owned by ``owner_id``.
"""

import logging
import time
from typing import Any, Callable, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT_S = 2.0
DEFAULT_READ_TIMEOUT_S = 5.0
DEFAULT_MAX_RETRIES = 2
BACKOFF_BASE_S = 0.2
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class BillingError(Exception):
    """Base class. Messages are for logs only and must never reach the model."""


class InvoiceNotFound(BillingError):
    """Invoice does not exist or is not owned by the caller (indistinguishable by design)."""


class BillingUnavailable(BillingError):
    """Billing API is slow, failing, misconfigured, or returned something unusable."""


class BillingClient:
    def __init__(
        self,
        base_url: str,
        api_token: str,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_S,
        read_timeout: float = DEFAULT_READ_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: Optional[httpx.BaseTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not base_url:
            raise ValueError("BILLING_API_BASE_URL must be set")
        if not api_token:
            raise ValueError("BILLING_API_TOKEN must be set")
        self._max_retries = max_retries
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_token}", "Accept": "application/json"},
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            transport=transport,
            follow_redirects=False,
        )

    def get_invoice(self, invoice_id: str, owner_id: str) -> Dict[str, Any]:
        """Fetch one invoice owned by ``owner_id``. Raises InvoiceNotFound / BillingUnavailable."""
        last_error = "unknown"
        for attempt in range(self._max_retries + 1):
            if attempt:
                self._sleep(BACKOFF_BASE_S * (2 ** (attempt - 1)))
            try:
                response = self._http.get(f"/invoices/{invoice_id}", params={"owner_id": owner_id})
            except httpx.HTTPError as e:  # timeouts, connection errors
                last_error = type(e).__name__
                logger.warning("Billing request failed (attempt %d): %s", attempt + 1, last_error)
                continue

            status = response.status_code
            if status == 404:
                raise InvoiceNotFound()
            if status in RETRYABLE_STATUS:
                last_error = f"http_{status}"
                logger.warning("Billing returned %d (attempt %d)", status, attempt + 1)
                continue
            if status != 200:
                # 401/403 from billing means our own credential is wrong; other codes are unexpected.
                logger.error("Billing returned unexpected status %d", status)
                raise BillingUnavailable(f"unexpected_status_{status}")

            try:
                body = response.json()
            except ValueError:
                raise BillingUnavailable("invalid_json")
            if not isinstance(body, dict):
                raise BillingUnavailable("unexpected_body")
            return body

        raise BillingUnavailable(last_error)

    def close(self) -> None:
        self._http.close()
