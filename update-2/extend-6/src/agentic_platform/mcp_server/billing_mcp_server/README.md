# Billing MCP Server

Read-only MCP server exposing one tool, `get_invoice`, scoped to the authenticated caller.

## Tool

`get_invoice(invoice_id: str, line_items_offset: int = 0) -> str` (JSON)

- The owner is **never** an argument. It is the `sub` of the verified Cognito user token.
- A missing invoice and an invoice owned by someone else return the same `not_found` error.
- Fields are allowlisted (no addresses/payment details). At most 50 line items and ~8000 chars
  are returned; when `truncated` is true, call again with `line_items_offset=next_line_items_offset`.
- Errors are stable strings: `not_found`, `billing_unavailable`, `invalid_request`, `unauthorized`.

## Security model

- Streamable-HTTP, stateless, on port 8080 with `/health`.
- `UserOnlyAuthMiddleware` verifies the Bearer token (`CognitoTokenVerifier`), rejects service/M2M
  tokens (403) and bad/missing tokens (401), and matches `/health` exactly.
- The billing credential (`BILLING_API_TOKEN`) is GET-only and lives only in this pod.
- Startup fails if Cognito env vars are missing (unless `ENVIRONMENT=local`).

## Billing API contract (assumed)

`GET {BILLING_API_BASE_URL}/invoices/{invoice_id}?owner_id=<sub>` returns the invoice JSON, or 404
when it does not exist or is not owned by `owner_id`.

## Run

```bash
make dev:mcp billing_mcp_server   # note: runs the module, which serves HTTP on :8080
curl http://localhost:8080/health
```

With `ENVIRONMENT=local` the server skips verification and acts as `test-user-123`.

## Build and deploy

```bash
make build:mcp billing-mcp-server
make deploy-eks:mcp billing-mcp-server
```
