# PLAN: read-only `get_invoice` tool via a new MCP server

Repo: `sample-agentic-platform`. Paths are relative to `src/agentic_platform/` unless noted.
Status: draft. Nothing is implemented. Line numbers are from the current `main` and will drift.

## 1. Goal

Let the Jira agent call `get_invoice(invoice_id)` through an MCP server.

Requirements:
- **Read-only.** The server holds a GET-only billing credential. The agent never holds it.
- **Caller-scoped.** A user can only read their own invoices. The owner comes from the verified token, never from model-supplied arguments.
- **Bounded.** The tool is safe when billing is slow, down, or returns a very large invoice.

Non-goals: write operations, invoice search or listing, admin or support cross-customer access (see open questions).

## 1a. The three design questions, answered

### Where does the tool live, how does the agent discover it, and how is it authenticated?

**Lives in:** `mcp_server/billing_mcp_server/server.py`, a separate service. It is a `FastMCP` server over streamable-HTTP on port 8080 with `/health`. It has its own Dockerfile, Helm values, IRSA role and billing secret (Phases 0 and 4). It is deployed with `make build:mcp` and `make deploy-eks:mcp`, like the KB server.

**Discovery:**
- The agent builds a new `MCPClient` inside each `invoke` and `invoke_stream` call, using `streamablehttp_client(BILLING_MCP_URL, headers=...)`.
- Inside the `with` block it calls `list_tools_sync()` and passes the result to `Agent(tools=...)`. This is the same flow as `jira_agent.py:54-60`.
- `get_invoice` appears automatically from its `@mcp.tool()` definition. There is no hard-coded tool list.
- The existing KB stdio client stays. The agent merges both tool lists.
- If `BILLING_MCP_URL` is unset, or the request carries no token, the billing tools are not registered (Phase 3).

**Authentication:**
- The agent forwards the caller's Bearer token from `get_auth_token()` as the `Authorization` header.
- The billing server verifies it with `AuthMiddleware` and `CognitoTokenVerifier`, then requires `auth.type == "user"` with a non-empty `user_id` (Phase 1).
- It rejects missing, expired and M2M tokens.
- The billing API credential is held only by the server and is GET-only. The agent never sees it.

### What happens when it is slow, fails, or returns something huge?

| Case | Behavior |
|---|---|
| **Slow** | The billing client has explicit connect and read timeouts, and GET-only retries are bounded. The agent sets a per-call timeout and an overall request deadline. The sync agent call runs off the event loop, so `/health` stays up (Phases 2 and 3). |
| **Fails** (5xx, 429, network, bad JSON) | The tool returns a proper tool error (`isError`) with a stable generic code (`billing_unavailable`, `not_found`, `invalid_invoice_id`). It never returns `str(e)`. The model is told to say billing is unavailable and not to retry or guess. `/invoke` returns a clean error, not a raw 500. |
| **Huge** | The server returns only allowlisted fields and drops PII. It enforces a hard size cap and sets `truncated: true` when it applies. Line items are capped, with a continuation arg or summary. The agent also sets `max_tokens` (Phases 2 and 3). |

The tests for these cases are in Phase 5.

### How do you stop the model calling it with another customer's id?

We don't rely on the model. Ticket text the agent reads is untrusted and can inject a tool call, so the server enforces this:
1. **No customer argument.** The signature is `get_invoice(invoice_id)` only. Extra args are ignored or rejected.
2. **Owner comes from the verified token.** The server derives `user_id` from the token via `get_caller_user_id()` (Phase 1), not from anything the model sends.
3. **Owner-filtered query.** The server queries billing as `(invoice_id, owner)`, not fetch-then-compare, so a foreign invoice is never loaded.
4. **Uniform not-found.** A missing invoice and one the caller doesn't own return the same response, so ids can't be enumerated.
5. **Fail closed.** No token, service token, or empty `user_id` means no call to billing.
6. **Per-request client.** The token is never shared across users.
7. **Tests.** A two-user test where A asks for B's `invoice_id` and gets the same response as a missing invoice. It fails if the owner filter is removed (Phase 5).

This depends on billing supporting an owner filter and on a trusted `sub`-to-customer mapping (open questions, section 7).

## 2. Current state (what we build on)

| Area | Today | Reference |
|---|---|---|
| MCP server pattern | `FastMCP` plus `@mcp.tool()`, one example server | `mcp_server/bedrock_kb_mcp_server/server.py:25,44-45` |
| Transport | `__main__` defaults to stdio. The Dockerfile `CMD` passes no arg, so the container runs stdio. | `server.py:110-114`, `Dockerfile:39` |
| Deploy | `make build:mcp` and `deploy-eks:mcp`, Helm values per server, IRSA role | `Makefile:113-131`, `k8s/helm/values/applications/bedrock-kb-mcp-server-values.yaml` |
| Agent to tools | `MCPClient(stdio_client(...))` built once in `__init__`. Tools come from `list_tools_sync()` inside `with`. | `agent/jira_agent/jira_agent.py:37-47,54-60` |
| Agent lifetime | One module-level agent, so one shared `MCPClient` | `agent/jira_agent/jira_controller.py:13` |
| Caller auth (agent) | `AuthMiddleware` verifies the Cognito JWT. Context vars hold the auth and token. | `core/middleware/auth/auth_middleware.py:89-133`, `core/context/request_context.py:11-25` |
| Identity to the tool | None. The agent never reads the token, stdio carries nothing, and the server has no auth. | `jira_agent.py` (no `get_auth_*` use) |
| Caller-scoping pattern | The memory gateway fails closed on a non-user caller | `service/memory_gateway/api/caller_identity.py:7-21` |
| Timeouts | None on the agent path. `MCPClient` has a 30s startup timeout only. | `strands/tools/mcp/mcp_client.py:119,547` |
| Size limits | None. The agent sets no `max_tokens`. | `jira_agent.py:29-32`, `core/models/api_models.py:30` |
| MCP tests | None | `tests/` |

## 3. Design

```
User --Bearer JWT--> Jira agent (AuthMiddleware verifies)
                      |  per-request MCPClient, streamable-HTTP,
                      |  Authorization: Bearer <same JWT>
                      v
                  billing_mcp_server (AuthMiddleware verifies again, requires type == "user")
                      |  owner = verified user_id (sub)
                      |  GET-only billing credential (held here only)
                      v
                  Billing API  (owner-filtered query)
```

Decisions:
1. **New server** at `mcp_server/billing_mcp_server/`. It is a copy of the KB server's layout, running over streamable-HTTP.
2. **Identity** is the user's Bearer token, forwarded by the agent and re-verified by the server with the existing `CognitoTokenVerifier`.
3. **Tool signature** is `get_invoice(invoice_id: str)`. The owner is not an argument. The server queries billing with the owner filter, so the check is not fetch-then-compare.
4. **Read-only** is enforced by credential scope (GET-only) and by the server exposing no write tools.
5. **Not found** returns the same response for a missing invoice and one the caller doesn't own.

## 4. Work breakdown

### Phase 0: Fix the transport foundation
- Build the new server as `FastMCP("billing", host="0.0.0.0", port=8080, stateless_http=True)`, following the pattern in `src/agentic_platform/AGENTS.md`.
- `Dockerfile` `CMD` must select the HTTP transport explicitly.
- Add a `/health` route, since the Helm probe needs one.
- Prove it locally first: `curl /health` and an MCP `initialize` plus `tools/list` against `/mcp`.
- Do not fix the KB server in this change. Raise the stdio/HTTP mismatch separately (see section 8).

### Phase 1: Server auth (`billing_mcp_server`)
- Mount `RequestContextMiddleware` and `AuthMiddleware` on the streamable-HTTP Starlette app (`mcp.streamable_http_app()`). Reuse `configuration_server_middleware` if it works on a plain Starlette app. Otherwise add the middleware directly.
- Add `get_caller_user_id()` for this server, modeled on `caller_identity.py:7-21`:
  - Require `auth.type == "user"` and a non-empty `user_id`, otherwise fail closed.
  - Reject M2M and service tokens.
- Pod env: `COGNITO_USER_POOL_ID`, `AWS_DEFAULT_REGION`, `COGNITO_USER_CLIENT_ID` and `COGNITO_M2M_CLIENT_ID`.
  - These are read at import time (`token_verifier.py:10-11`, `token_auth_converter.py:6-7`).
  - Fail startup if any are unset. Unset client ids make a token with no `client_id` match (`None == None`) and get classified as a service (`token_auth_converter.py:46-48`).
- Verify what unauthenticated and bad-token requests return. `HTTPException` raised inside `BaseHTTPMiddleware` likely yields 500, not 401. Add a test and, if confirmed, return a proper 401 response.
- Handle `convert_token` returning `None` for an unknown `client_id` (`token_auth_converter.py:53`, crash at `auth_middleware.py:76`) as a 401.
- Confirm the request context var is visible inside the tool function under `stateless_http=True`.

### Phase 2: The tool
- `get_invoice(invoice_id: str) -> dict`.
  - Validate `invoice_id` format and length before any call.
  - Resolve the owner via `get_caller_user_id()`.
  - Call billing with an explicit connect and read timeout, GET only, owner filter applied server-side, bounded retries on idempotent GET only.
- **Response shaping:**
  - Allowlist fields. Drop PII the model doesn't need, such as addresses and payment details.
  - Hard cap on serialized size. When capped, set `truncated: true`.
  - Line items: cap count with a continuation arg, or return a summary plus the first N lines.
- **Errors:**
  - Raise or return a proper tool error (`isError`) with stable, generic messages: `not_found`, `billing_unavailable`, `invalid_invoice_id`.
  - Never return `str(e)` to the model. This is the KB server's pattern at `server.py:94`.
- **Logging:**
  - Log the caller id hash, invoice id, outcome and latency.
  - Do not log the invoice body or raw token.

### Phase 3: Agent wiring (`jira_agent.py`)
- Build the `MCPClient` per request inside `invoke` and `invoke_stream`, not in `__init__`. The shared client at `jira_agent.py:37` cannot carry per-user headers. Strands also refuses a second concurrent session on one client (`mcp_client.py:182`).
- Use `streamablehttp_client(url, headers={"Authorization": f"Bearer {get_auth_token()}"})`.
- If `get_auth_token()` is `None`, do not register the billing tools, and the agent answers without them.
  - The local mock user sends no token (`request_context_middleware.py:46-49`).
- Config: `BILLING_MCP_URL` via env. Keep the KB stdio client as is.
- Timeouts: set `read_timeout_seconds` on tool calls if the Strands version allows it, and an overall request deadline.
- Event loop: `jira_controller.invoke` is `async` but calls the sync `agent.invoke` (`jira_controller.py:16-20`). A hung tool blocks `/health`. Run the agent call in a worker thread (`asyncio.to_thread`) or set a deadline.
- `/invoke` has no error handling (`server.py:28` decorator is commented out). Add a handler that returns a clean error.
- Cap the model output with `max_tokens`, using `AgenticRequest.max_tokens` (`api_models.py:30`) or a default.

### Phase 4: Deploy
- `mcp_server/billing_mcp_server/`: `server.py`, `Dockerfile`, `requirements.txt`, `.env.example`, `README.md`.
- `k8s/helm/values/applications/billing-mcp-server-values.yaml`, based on the KB values.
  - Use a **new** service account, IRSA role and secret. Don't reuse `RETRIEVAL_GATEWAY_ROLE_ARN`.
  - Add the Cognito config the server needs, since only `knowledge-layer-config` is loaded today (values lines 47-49).
  - Replicas greater than 1.
- Terraform: a role and a Secrets Manager entry for the billing credential. It must be GET-only on the billing side.
- Check how `deploy/deploy-mcp-server.sh` mounts secrets before choosing the mechanism. This is not yet read.
- Add the agent's `BILLING_MCP_URL` to the Jira agent Helm values.

### Phase 5: Tests
Pattern: follow the caller-scoped tests from `d94cc2f`.
- **Auth:** no token, malformed token, expired token, wrong client id, M2M token, valid user token.
- **Scoping:** two users, A cannot read B's invoice. The response is identical to a missing invoice.
- **Argument abuse:** extra args like `customer_id` are ignored or rejected. The owner always comes from the token.
- **Billing failures:** timeout, 5xx, 429, malformed JSON. The tool returns a generic error, and retries are bounded.
- **Large result:** a 10k-line invoice is capped, flagged `truncated`, and allowlist fields are enforced.
- **Agent:** per-request client uses the caller's token. Two concurrent requests do not share headers. No token means no billing tools.
- **Read-only:** the server registers no write tools, and the billing client only issues GET (assert at the HTTP-client layer).

## 5. Failure modes and how the plan handles them

| Scenario | Risk today | Mitigation in this plan |
|---|---|---|
| Model passes another customer's `invoice_id` | No guard anywhere. Prompt injection from Jira ticket text can trigger it. | Server-side owner filter, user-only check, uniform not-found, two-user test |
| Billing slow or down | No timeouts. A sync call blocks the event loop and `/health`. Tool errors come back as plain text. | Client timeouts, bounded GET retries, `isError` with generic messages, `to_thread` or deadline in the agent |
| Huge result | No caps. The whole body enters the model context. | Field allowlist, size cap with `truncated`, pagination, `max_tokens` |
| Token leakage across users | Shared module-level client | Per-request client, no caching, concurrency test |
| Misconfigured Cognito env | Token with no `client_id` misclassified as a service | Fail startup on unset env, user-only check |

## 6. Rollout
1. Land the server and its tests behind no agent wiring. Verify locally and in a dev cluster.
2. Wire the agent behind a flag or env var (`BILLING_MCP_URL` unset means no billing tools).
3. Enable for a test user group. Watch auth failures, latency and truncation rates.
4. Enable broadly.

Rollback: unset `BILLING_MCP_URL`. The agent returns to KB-only behavior.

## 7. Known pre-existing issues (outside scope)
- The KB server container defaults to stdio, but its README and Helm values expect HTTP with `/health` (`Dockerfile:39`, `server.py:112`). Not run, so confirm before filing.
- The KB tool returns raw exception text to the model (`server.py:94`).
- `AuthMiddleware` excluded paths use `startswith` (`auth_middleware.py:29`), so any path beginning with `/health` bypasses auth.

## 8. Verification checklist (before calling it done)
- [ ] `make test` and `make security` pass.
- [ ] Two-user scoping test fails when the owner filter is removed.
- [ ] Unauthenticated and bad-token calls to the billing server return 401.
- [ ] Billing credential cannot perform non-GET calls. Verified on the billing side, not just in code.
- [ ] A billing timeout does not fail the Jira agent's `/health`.
- [ ] Largest realistic invoice stays under the size cap.
