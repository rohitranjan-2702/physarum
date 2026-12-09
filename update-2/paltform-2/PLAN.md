# PLAN: End-to-end observability for the chat request path

Target repo: `sample-agentic-platform`. Paths are relative to `src/agentic_platform/` (source) or the repo root (`tests/`, `k8s/`, `Makefile`) unless stated.
This folder (`paltform-2/`) mirrors the repo layout and holds **only the new files**. The source repo has not been changed. Existing files that must change are listed per phase and were validated in a scratch copy (see section 7).

## 0. Goal

Given "the chat agent gave a wrong answer at 3:10 pm yesterday", an engineer can:

1. Find the request by time, `user_id` or `session_id` and get one `request_id`.
2. Follow that `request_id` across agent -> LiteLLM gateway -> memory gateway -> tools.
3. Establish the system prompt, history, user message, tool calls, model alias and resolved model, parameters, token usage, latency and deployed code version.

## 1. Decisions (resolved)

| # | Decision | Consequence |
|---|----------|-------------|
| D1 | **In prod, log hashes only.** `AUDIT_CONTENT_MODE=hash` is the default. `full` is honoured only when `ENVIRONMENT` is `local/dev/development/test`; any other value, **including unset**, falls back to hash and logs a warning. Hashes are HMAC-SHA256 keyed by `AUDIT_HASH_SALT`. | Logs can *verify* a suspected prompt or message (hash match) but cannot *reveal* it. The readable conversation comes from the session store (D2), which is access-controlled. Set `AUDIT_HASH_SALT` in prod, or short messages can be recovered by guessing. |
| D2 | **Memory-gateway failure degrades to no history; the chat still answers.** | Needs the data-loss guard in D3. Each failed call can cost up to the client timeout (7 s, `memory_gateway_client.py:15`), twice per request in an outage. Consider a short circuit-breaker later. |
| D3 | **A degraded load is never followed by a save.** The gateway upsert replaces the whole `messages` list (`pg_memory_client.py:134-143`), so saving one turn after a failed load would erase the stored conversation. | `SessionStore.save_turn` skips and logs `memory_save_skipped` when the load was degraded. That turn is therefore *not persisted* and is reconstructable only from hashed logs. Two concurrent requests on one session can still lose an update (last write wins); accepted for now. |
| D4 | Structured JSON logs are the backbone; OTel spans are layered on top and opt-in (`OTEL_ENABLED=true`). | Logs already reach CloudWatch (`k8s/helm/charts/otel/templates/collector-logs.yaml`), so value does not depend on the trace pipeline. |
| D5 | `RequestIdMiddleware` is pure ASGI, added **last** (outermost). It answers unhandled exceptions with its own 500 carrying `X-Request-ID`. | Starlette's `ServerErrorMiddleware` sits outside user middleware, so its 500 would otherwise lack the ID, the one case where the user most needs it. Once a response has started (mid-SSE) the exception is re-raised instead. |
| D6 | Correlation state lives in a **mutable object** in a contextvar (`CorrelationState`). | An endpoint can call `bind_session(...)` and the outer middleware still sees it when logging the finish line (a plain contextvar set in a child task would not propagate up). |

## 2. Gaps this plan closes (verified by reading code)

| # | Gap | Where |
|---|-----|-------|
| G1 | `TelemetryMiddleware` is never installed | `core/middleware/configure_middleware.py:23-41` |
| G2 | Facade calls `setup_tracing/metrics/logging`, which no provider defines (`AttributeError`, swallowed) | `core/observability/observability_facade.py:28-30`, `provider/otel_provider.py:66-110`, `core/middleware/telemetry_middleware.py:43-45` |
| G3 | No span is ever created (`start_span`/`get_facade` have no callers) | repo-wide grep |
| G4 | OTel log provider has no exporter; README empty | `provider/otel_provider.py:95-111`, `core/observability/README.md` |
| G5 | No request/trace ID; `session_id`/`user_id` never logged | `core/models/api_models.py:25` |
| G6 | LiteLLM and memory-gateway clients forward no correlation ID | `core/client/llm_gateway/litellm_gateway_client.py:33-41`, `core/client/memory_gateway/memory_gateway_client.py:24-29` |
| G7 | Agent logs have no timestamps; no per-request record | `agent/agentic_chat/server.py:16-18` |
| G8 | `SYSTEM_PROMPT` never used by the agent | `agent/agentic_chat/agent/agentic_chat_agent.py:43-46` |
| G9 | One singleton `Agent` serves all sessions | `agent/agentic_chat/controller/agentic_chat_controller.py:13` |
| G10 | Tool calls/results not logged server-side; `/invoke` drops them | `agentic_chat_agent.py:52-57`, `streaming/strands_converter.py:107-147` |
| G11 | Memory gateway never called by any agent; its logs dump whole payloads at INFO | `service/memory_gateway/client/memory/pg_memory_client.py:82,127,235` |
| G12 | LiteLLM `disable_spend_logs: true`, no callbacks | `k8s/helm/charts/litellm/templates/configmap.yaml:64` |
| G13 | Image tag `latest`; no version recorded | `k8s/helm/values/applications/agentic-chat-values.yaml:12-14` |
| G14 | Resolved model and token usage not recorded | `core/models/model_config.py:15` (alias only) |

## 3. New files (all created in this folder)

### Source (`src/agentic_platform/`)

| File | Purpose |
|------|---------|
| `core/context/correlation_context.py` | `CorrelationState` contextvar: `request_id`, `session_id`, `agent_id`; `start/reset_correlation`, `bind_session`, `get_*`, `get_user_id()` (reads the existing auth context). Replaces the earlier idea of editing `request_context.py`. |
| `core/middleware/request_id_middleware.py` | Pure-ASGI. Accepts a valid inbound `X-Request-ID` (`^[A-Za-z0-9._-]{8,128}$`) or generates a UUID4; sets contextvar, `scope["state"]["request_id"]`, response header; logs `request_started` / `request_finished` (status, duration, `user_id` from `scope["state"]["auth"]`, `session_id`); quiet paths `/health /ping /metrics`; D5 behaviour on errors. |
| `core/observability/logging_config.py` | `configure_logging(service_name)`: one JSON handler on root (idempotent, leaves foreign handlers alone), `LOG_LEVEL` env, UTC ms timestamps, fields `service, app_version, git_sha, request_id, session_id, agent_id, user_id, trace_id, span_id`, `extra=` merged, bearer tokens scrubbed from messages and tracebacks. |
| `core/observability/redaction.py` | `ContentPolicy` / `resolve_content_mode()` implementing D1. `render(value)` -> `{hash, alg, len}` (+ `text`, `truncated` in full mode). |
| `core/observability/audit.py` | `AuditRecord`: one `chat_request_completed` event per request. Clear metadata (ids, model alias + resolved model, params, usage, stop reason, TTFT, timings, tool names/ids/durations/errors, memory load/save flags); content via `ContentPolicy`. `emit()` never raises; ERROR level if the request failed. |
| `core/observability/version.py` | `get_version_info()` from `APP_VERSION` / `GIT_SHA`. |
| `agent/agentic_chat/session_store.py` | `SessionStore.load/save_turn` over `MemoryGatewayClient` implementing D2 + D3; records `request_ids` (capped at 50) in `session_metadata`. Persists tool calls/results because `Message` already carries them. |

### Tests (`tests/unit/`, mirroring source, one file per module)

| File | Covers |
|------|--------|
| `core/context/test_correlation_context.py` | scope start/reset/nesting, no-op outside scope, child-task visibility, 20 concurrent requests don't leak, `get_user_id` for user/service/none |
| `core/middleware/test_request_id_middleware.py` | generate/echo/replace invalid IDs, header on 200/404/SSE/500, 500 body, request logs and fields, quiet paths, session and user in finish line, mid-stream failure re-raised, contextvar reset, 25 concurrent requests, non-HTTP scopes, custom header name |
| `core/observability/test_logging_config.py` | JSON shape, UTC timestamp, null IDs outside a request, IDs/user inside, explicit `extra` wins, version fields, exception capture, single line per record, token scrubbing, idempotency, level handling, foreign handlers kept |
| `core/observability/test_redaction.py` | mode resolution (all non-prod envs, prod, staging, unset, garbage), downgrade warning, hash-only output has no text, salt/alg, canonical hashing of structures, full-mode truncation, env fallbacks |
| `core/observability/test_audit.py` | defaults from context, tool call/result matching and orphan results, TTFT once, usage, `fail` truncation, idempotent finish, **hash mode leaks none of the 6 secret strings**, full mode, `emit` levels, `emit` never raises |
| `core/observability/test_version.py` | defaults, env, empty values, no caching |
| `agent/agentic_chat/test_session_store.py` | load/save round trip, new session, 4 failure types degrade, error text truncated, request-id tracking and cap, metadata merge, no mutation, tool calls round-trip, **degraded load never saves**, save failure returns False |
| `core/client/test_memory_gateway_client.py` | `X-Request-ID` on all calls, absent outside a request, `Authorization` preserved *(needs edit E6)* |
| `core/client/test_litellm_gateway_client_request_id.py` | `X-Request-ID`, `x-litellm-session-id` *(needs edit E6; separate file so the existing test file is untouched, merge if preferred)* |
| `core/middleware/test_configure_middleware.py` | RequestId outermost, CORS allow/expose header, existing CORS headers kept, logging configured with service name, Telemetry only when `OTEL_ENABLED=true`, ordering *(needs edit E5)* |
| `core/middleware/test_telemetry_middleware.py` | one span per request with `request_id/session_id/user_id/http.status_code`, exceptions recorded, excluded paths, init failure logged at ERROR and requests still succeed *(needs edit E4)* |
| `core/observability/test_otel_provider.py` | `setup_*` abstract in base, public + idempotent in OTel provider, no global registration at construction *(needs edit E2)* |
| `core/observability/test_observability_facade.py` | setups run once, span attributes, lazy counters/histograms, `get_facade()` never `None` *(needs edit E3)* |
| `core/observability/fake_provider.py` | shared test double (not a test module) |

## 4. Edits to existing files

| Id | File | Change |
|----|------|--------|
| E1 | `core/observability/provider/base_observability_provider.py` | declare abstract `setup_tracing/metrics/logging` |
| E2 | `core/observability/provider/otel_provider.py` | public idempotent `setup_tracing/metrics`; no setup work in `__init__`; `setup_logging` becomes a no-op (JSON logs own stdout); `get_logger` returns a plain logger (removes the duplicate-handler and `%(otelTraceID)s` problem) |
| E3 | `core/observability/observability_facade.py` | add `NullObservabilityFacade`; `get_facade()` never returns `None` |
| E4 | `core/middleware/telemetry_middleware.py` | `provider` injection param; init failure -> `logger.exception`; one `SERVER` span per request with ids and status. Limitation: for SSE the span ends at response headers (time-to-first-byte); the request log has total duration |
| E5 | `core/middleware/configure_middleware.py` | call `configure_logging(<last prefix segment>)`; add `TelemetryMiddleware` after `PathTransform` when `OTEL_ENABLED=true`; add `X-Request-ID` to CORS `allow_headers` and `expose_headers`; add `RequestIdMiddleware` **last** |
| E6 | `core/client/memory_gateway/memory_gateway_client.py`, `core/client/llm_gateway/litellm_gateway_client.py` | send `X-Request-ID`; LiteLLM also `x-litellm-session-id` (**UNVERIFIED** the deployed LiteLLM honours it; confirm before relying on it) |
| E7 | `agent/agentic_chat/server.py` | drop `basicConfig(DEBUG)`; `bind_session(request.session_id, "agentic-chat")` in `invoke` and `stream`; include `request_id` and `session_id` in the SSE `error` payload; re-enable error handling on `/invoke` |
| E8 | `agent/agentic_chat/agent/agentic_chat_agent.py`, `controller/agentic_chat_controller.py` | see phase 3 |
| E9 | `core/models/api_models.py` / `streaming_models.py` usage | add `request_id` to response / `StartEvent` / `DoneEvent` metadata (additive) |
| E10 | `service/memory_gateway/client/memory/pg_memory_client.py`, `service/memory_gateway/api/*.py` | replace INFO dumps of payloads (lines 82, 127, 235; `print` at 213) with ids/counts/durations; log `session_id`, caller `user_id`, outcome incl. 403 |
| E11 | `k8s/helm/charts/litellm/templates/configmap.yaml` (+ `service/litellm_gateway/litellm_config.yaml`) | `disable_spend_logs: false`; success/failure callback (Langfuse or OTel, see open question 2) |
| E12 | `k8s/helm/values/applications/*.yaml`, each agent `Dockerfile`, `Makefile` build targets | pin `image.tag` to the git SHA; `ARG/ENV GIT_SHA APP_VERSION`; env `LOG_LEVEL`, `OTEL_ENABLED`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`, `AUDIT_CONTENT_MODE=hash`, `AUDIT_HASH_SALT` (from a secret) |
| E13 | `core/observability/README.md`, `src/agentic_platform/AGENTS.md` | document env vars, log schema, "find a request" runbook (README is currently empty) |

## 5. Phases

1. **Correlation foundation**: new files for context, middleware, logging, version, redaction; edits E5, E6, E7(part). Safe to ship alone; the only client-visible change is a response header.
2. **OTel scaffold fixed and wired**: E1-E4, E5(telemetry part), E12 env vars. Opt-in via `OTEL_ENABLED`.
3. **Chat agent + LLM hop + tools** (E8, E9): apply `SYSTEM_PROMPT` (render `{{currentDateTime}}` per request) **or confirm it is intentionally unused**; per-session history loaded through `SessionStore` instead of the shared singleton; explicit `max_tokens`/`temperature`; build an `AuditRecord` per request in `invoke` and `invoke_stream` and `emit()` in `finally`; capture tool calls/results via Strands hooks; return tool calls from `/invoke`; send the request-id header on the Strands -> LiteLLM call (Strands uses the OpenAI client with `client_args`, so `_get_headers()` is not on this path: use `default_headers` or an httpx event hook). Ship behind `CHAT_SESSION_HISTORY=true`.
4. **Session persistence** (E10): call `SessionStore.load` at the start and `save_turn` at the end of each request; log gateway events as metadata only.
5. **Gateway and deployment** (E11, E12): LiteLLM logging, pinned image tags, env vars; CloudWatch Logs Insights saved queries on `event="chat_request_completed"`.
6. **Docs** (E13).

### Audit record fields (`event="chat_request_completed"`)
`request_id, session_id, user_id, agent_id, started_at, duration_ms, status, error, streamed, app_version, git_sha, model_alias, resolved_model, params, history_len, history_loaded, history_saved, usage{input_tokens,output_tokens}, stop_reason, ttft_ms, content_mode, tool_calls[{id,name,duration_ms,is_error,arguments,result}], system_prompt, user_message, assistant_message, history[]`. The last six content fields are `{hash,alg,len}` in prod.

## 6. Tests not yet written (and why)

| Test | Blocked on |
|------|-----------|
| `tests/unit/agent/agentic_chat/test_agentic_chat_agent.py`: audit record built for normal / tool / exception / stream paths; system prompt applied; two sessions don't share history; `/invoke` returns tool calls; request-id header reaches the LiteLLM call | Strands hook/callback API and metrics field names (pyproject says `>=1.0.1`, `agentic_chat/requirements.txt` says `>=0.1.6`; which is deployed?) |
| `tests/unit/agent/agentic_chat/test_agentic_chat_controller.py`: lazy agent construction, injectable fake | Phase 3 design of the controller |
| `tests/unit/service/memory_gateway/client/memory/test_pg_memory_client_logging.py`: logs contain no message bodies | E10 |
| `tests/integ/observability/test_request_id_across_hops.py`: one `request_id` in the audit record, response header, stub LiteLLM's inbound header, and stream start/done events | Phase 3; needs a stub LiteLLM server and a fake memory gateway (repo uses `tests/integ/`, not `tests/integration/`) |
| Helm render test for new env vars / callbacks | E11, E12 |
| Reproduce the 3:10 pm scenario in a dev cluster | deployment |

## 7. Verification performed

Method: copied the repo to a scratch directory (outside the repo), overlaid this folder, applied edits E1-E6 there, and ran `tests/unit` with the repo's own virtualenv. The real repo was untouched (`git status` clean).

| Run | Result |
|-----|--------|
| Pristine repo, `tests/unit` | 163 passed, 9 failed, 4 collection errors (**pre-existing**) |
| Repo + new files + edits E1-E6 | 345 passed, 1 skipped, the **same** 9 failed + 4 errors |
| New failures introduced | **0** |

- The 1 skip is an inbound `X-Request-ID` containing non-ASCII that the HTTP test client refuses to send.
- Pre-existing failures, unrelated to this work: 4 collection errors (`tests/unit/agent/diy_agent/*`, `tests/unit/agent/pydanticai_agent/*`: the `diy_agent` module does not exist), 4 in `test_litellm_gateway_client.py`, 5 in `test_memory_client.py`.
- The new tests for the existing files (`test_memory_gateway_client`, `test_litellm_gateway_client_request_id`, `test_configure_middleware`, `test_telemetry_middleware`, `test_otel_provider`, `test_observability_facade`) **fail against the unmodified repo by design** until E1-E6 are applied.
- The edits themselves are not stored here; apply them from section 4. Say the word and I will export the validated edits as a patch.

Repo rules to follow when implementing: `tests/AGENTS.md` requires a test plan approved by the user before modifying existing tests, then `make test`; root `AGENTS.md` requires `make security` after every commit.

## 8. Rollout and risk

- Phases 1-2 change no behaviour except a response header and new log format. **Log consumers** (CloudWatch queries, alarms) that parse the old plain-text format must be updated first.
- Phase 3 changes answers (system prompt, per-session history); flag-gate and compare in dev.
- Phase 4 adds a soft dependency on the memory gateway (D2); watch `memory_unavailable` and `memory_save_skipped` counts.
- Hash-only prod logs (D1) mean content for a failed-save turn is unrecoverable; alert on `memory_save_skipped`.
- Log volume: audit records are metadata plus hashes in prod, so small; `full` mode is dev-only by construction.

## 9. Not yet read (verify before implementing phases 3-5)

`core/client/llm_gateway/bedrock_gateway_client.py`, `core/client/retrieval_gateway/retrieval_gateway_client.py`, `service/memory_gateway/client/memory/memory_client.py` and the AgentCore memory client, `agent/langgraph_chat/chat_workflow.py`, `core/converter/litellm_converters.py`, Strands/OpenAI client internals, `k8s/helm/charts/agentic-service` config templates, `Makefile` build targets, `tests/integ/conftest.py`.
