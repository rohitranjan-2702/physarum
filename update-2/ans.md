# E1: dependencies between any two tasks

**In short:** the platform already releases sub-issues of one ticket in order. E1 lets any task name one predecessor and reuses that machinery. This is a design only, with open questions.

**One predecessor in v1, but the row stores a list.** The API accepts a single `depends_on_task_id`. `depends_on` is a list because the existing engine already stores and checks it that way (`orchestration-reconcile.ts` uses `depends_on.every(...)`, and `orchestration-dag.ts` takes a list), so I reuse that shape and add no new schema. v1 deliberately stops at one predecessor. A task with two predecessors (a diamond) needs rules I have not settled: B could join two different groups, and there is no single base branch to start from. Until those are decided, submit rejects it.

## Where it plugs in

- **Declare:** `bgagent submit --after <task-id>` (flag name unconfirmed), plus an optional `depends_on_task_id` on `CreateTaskRequest`. It is mirrored in the CLI and web types.
- **Store:** the existing `OrchestrationTable`, with a generated group id per chain.
  - There is one row per task, with a `depends_on` list (one entry in v1). A gets an adopted row, B's row is `waiting`, and a `#meta` row carries `group_kind: 'task_dependency'` so Linear and Jira paths stay silent.
- **Checks at submit:** A exists, same owner, same repo, and A hasn't already failed.
  - A cheap `validateDag` cycle check stays as defence in depth.
  - A is re-read after the write, to close the race where it finishes in between.
- **Release:** claim `waiting` → `releasing`, create the task, then mark it `released`.
  - The idempotency key is deterministic per attempt.
  - A 5xx rolls back to `waiting`, and a 4xx marks B `failed`.
- **Triggers:** the stream reconciler, which needs a `ChildTaskIndex` lookup to see a hand-submitted A. A sweep also releases `waiting` rows whose A is done, reading status from `TaskTable`, and applies the deadline.
- **Branch:** B starts on A's unmerged branch via the existing `selectBaseBranch`.

## Data and API

B has no task record until release, so it has no task id yet. The API returns a link id, and the CLI and web show "waiting on A". Whether `createTaskCore` accepts a caller-supplied id is unchecked (O6). If it doesn't, B gets a different task id at release. Budget, owner and repo checks run at release.

## Rules

- A failed, cancelled, timed out or built red makes B `skipped`.
- "No changes" is read from `code_changed`, not `pr_url`. Skip versus run on main is open (O2).
- B has a `wait_deadline`, after which the sweep skips it.
- Cancelling B while it waits sets it to `cancelled`.

## Tests

- Two deliveries start B once (D1).
- A fails so B is skipped (F1–F6).
- A crash between claim and create is recovered by the sweep (D4).

## What can go wrong

- **A's PR changes while B runs.** v1 only flags B as stale. Restack creates new tasks, so it isn't a flag. It would only be reused for ordering if auto re-run is added (O1).
- **Retrying A gives a new task id.** The row must be re-pointed, and standalone retry isn't defined (O3).
- **Cancelling A is treated like failure.** `cancel-task.ts` wasn't read (O4).
- **Linear and Jira side effects.** Not every one is confirmed to be gated, so audit that first.
- **A's branch may be gone before B starts.** This needs a fallback.
- **Lost events recover slowly.** The safety net is a 10-minute sweep.
# E6: read-only `get_invoice(invoice_id)`

**In short:** the model supplies only the invoice ID. The owner comes from the verified token and is applied as a server-side filter on the billing query.

## Where it plugs in

- **Server:** new `mcp_server/billing_mcp_server/server.py`. It is a FastMCP server with `stateless_http=True` on port 8080, with `/health`, its own Dockerfile and Helm values, and an explicit HTTP `CMD`.
- **Identity:** the agent forwards `get_auth_token()`. The server verifies it with `AuthMiddleware` and `CognitoTokenVerifier`. It requires `auth.type == "user"` with a non-empty `user_id`, as in `caller_identity.py`, and rejects missing, expired and M2M tokens with 401. Startup fails if the Cognito env vars are unset.
- **Agent:** build the `MCPClient` per request in `invoke` and `invoke_stream`, since `jira_controller.py:13` builds one at import. If `BILLING_MCP_URL` or the token is missing, the billing tools are not registered. The agent call runs in a worker thread or under a deadline. The KB stdio client stays.

## Data and API

```
tool:  get_invoice(invoice_id)   # no customer argument
ok:    {invoice_id, status, amount, currency, issued_at,
        line_items[<=N], truncated?}   # allowlisted fields, no PII
error: isError with "not_found" | "billing_unavailable" | "invalid_invoice_id"
```

## Rules

- Billing is queried as `(invoice_id, owner)`. A missing invoice and another customer's invoice return the same `not_found`.
- The credential is GET-only, held only by the server and verified on the billing side.
- Connect and read timeouts, bounded GET-only retries, a size cap with `truncated`, and `max_tokens` on the agent.
- Log hashed caller ID, invoice ID, outcome and latency, never the token or the invoice body.

## Tests

- **Auth:** no token, malformed token, expired token, wrong client id, M2M token.
- **Scoping:** two-user test where A asking for B's invoice gets the same response as a missing invoice.
- **Argument abuse:** an extra `customer_id` argument is ignored or rejected.
- **Inputs and billing failures:** malformed ID, slow API, 5xx, 429, malformed JSON, huge result.
- **Read-only:** GET-only calls and no write tools registered.
- **Agent:** concurrent requests don't mix tokens, and no token means no billing tools.

## Open questions

- How a Cognito `sub` maps to a customer ID.
- Which billing system this is, and whether it supports an owner filter.
- Whether to add a per-user rate limit, since the model could probe IDs.
- Whether a token can expire mid-request.
- Retention and redaction of invoice data.
- Whether support or admin users need cross-customer access (out of scope for v1).


---

# P2: "The chat agent gave a wrong answer at 3:10 pm yesterday"

**In short:** you can't reconstruct that request today. Almost none of the telemetry is live on the chat path, there is no ID tying the hops together, and the prompt, history, tool calls and model version aren't recorded anywhere. At best, pod stdout in CloudWatch holds a time-stamped line or two.

## What the repo records per hop

- **Agent:** plain Python log lines with no timestamps. Nothing logs the request, the answer, the tools or the latency.
- **Middleware:** auth, CORS and path rewriting only. No request ID is created.
- **LLM gateway and LiteLLM:** a shared key goes out, no IDs travel with the call, and LiteLLM spend logs are disabled (`disable_spend_logs: true`).
- **Memory gateway:** it has a session table, but no agent ever calls it.
- **Tools:** calls only appear as streamed events to the client. They are never logged server-side.

## Is the telemetry wired in?

No. `TelemetryMiddleware` is defined (`core/middleware/telemetry_middleware.py`) but never added in `configure_middleware.py`. No code ever creates a span. Its setup would also fail anyway: the facade calls `setup_tracing()` and friends, which no provider defines, and the error is swallowed. The only live path is container stdout shipped to CloudWatch.

## Is there one ID tying the hops together?

No.

- **`session_id`:** it is generated server-side if the client omits it, then only echoed back and never logged.
- **`user_id`:** it sits in a contextvar and is never logged.
- **Request or trace ID:** neither exists.

## Could you rebuild the request?

- **Prompt:** no. The written `SYSTEM_PROMPT` (`prompt/agentic_chat_prompt.py`) is never used, so the model ran on Strands' default.
- **History:** not stored. One module-level `Agent` serves every session, so its in-memory `messages` list (last 40, Strands 1.23.0) is shared across users and lost on restart. This is from reading the Strands source (see U2), not from a run.
- **Tool calls:** not logged, and `/invoke` drops them from the response.
- **Model version:** only an alias is requested, and the model that actually answered isn't recorded.
- **Code version:** the image tag is `latest`, so even the running code is unpinned.

## Fix, built in `paltform-2/` (the repo itself is untouched)

- A request-ID middleware plus JSON logs carrying `request_id`, `session_id` and `user_id`.
- One audit record per request, with hashes only for content in prod.
- A session store on the memory gateway that degrades to no history if the gateway is down. It also never saves after a failed load, because the upsert replaces the whole history.
- OTel wiring fixed, LiteLLM logging re-enabled, and images pinned to a git SHA.
---
