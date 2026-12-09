## U1: "Fix the typo in the README" (ABCA)

**In short:** the model only makes the edit. The platform decides whether the task may run, isolates it and guarantees delivery.

**Flow**
1. **CLI** (`bgagent`, `cli/src/commands/submit.ts`): sends `POST /v1/tasks` with a Cognito login and workflow `coding/new-task-v1`.
2. **API** (`cdk/src/handlers/create-task.ts`, `shared/create-task-core.ts`): checks the request, saves it as `SUBMITTED` and invokes the orchestrator asynchronously.
3. **Orchestrator** (durable Lambda, `orchestrate-task.ts`): admits, pre-flights, gathers context and starts a session.
4. **Runtime** (`agent/src/server.py`): AgentCore by default, one Firecracker microVM per session (per `docs/design/COMPUTE.md`).
5. **Work** (`agent/src/pipeline.py`): clones, branches and runs a baseline build; Claude on Bedrock makes the edit. The GitHub token comes from Secrets Manager.
6. **Publish** (`agent/src/post_hooks.py`): commits leftovers, builds, lints and opens the PR (`ensure_pr`). It reuses a PR the agent already opened, skips if there are no commits, and still opens one if the build fails, marked `FAIL`.
7. **Finish:** the pipeline writes the final status; the orchestrator polls it and frees the slot. The CLI reads it via `GET /v1/tasks/{id}`.

**Checked before agent compute**
- **At submit:** login → input → repo onboarded → duplicate request → budget → content guardrail. Budget and guardrail fail closed.
- **In the orchestrator:** concurrency (otherwise `QUEUED`) → GitHub reachable with enough repo access.

**State and crashes** (DynamoDB; conditional writes guard status changes)
- `SUBMITTED → HYDRATING → RUNNING → COMPLETED / FAILED / CANCELLED / TIMED_OUT`
- Python error: pipeline writes `FAILED`.
- Killed process (AgentCore): heartbeat stops, `FAILED` after about 4 minutes.
- Never started: `reconcile-stranded-tasks.ts` fails it after 20 minutes.
- I found no resume or retry of a half-done run; unpushed work is lost.

**Limits**

| Limit | Enforced in |
|---|---|
| Cost per task (optional, no default) | `agent/src/runner.py` |
| Monthly budget (at submit only) | `shared/create-task-core.ts` |
| 100 turns by default | `agent/src/runner.py` |
| 3 concurrent tasks per user | `shared/orchestrator.ts` |
| 8-hour runtime | `cdk/src/stacks/agent.ts` |
| Tool rules: block or ask a human | `agent/src/hooks.py`, `agent/policies/` |
| Data scoped to task and user | `cdk/src/constructs/agent-session-role.ts` |

**Weakness:** the DNS firewall only alerts (`observationMode: true`, `cdk/src/stacks/agent.ts`), and the agent runs with `bypassPermissions`. A prompt-injected run could send repo data to an outside host. **Fix:** block unlisted domains once the allowlist is tuned.


## U2: "Summarise what we discussed yesterday"

**In short:** this agent can't answer that. It never reads or writes the memory gateway. The only history is a list held in the process, **shared by all users**.

**Path (streaming)**
1. **Client:** `POST /stream` with a Cognito token, the message and a `session_id`.
2. **Middleware** (`core/middleware/configure_middleware.py`, `auth/auth_middleware.py`): rewrites the path and verifies the token. **Identity enters here.**
3. **Thin server** (`agent/agentic_chat/server.py`): turns events into Server-Sent Events.
4. **Controller** (`controller/agentic_chat_controller.py`): the "business logic" layer, but it only passes calls through to one module-level agent.
5. **Agent** (`agent/agentic_chat_agent.py`): Strands, with one `calculator` tool.
6. **LLM gateway:** calls the LiteLLM proxy with a shared agent key; LiteLLM calls the model.
7. **Back:** `streaming/strands_converter.py` converts each chunk and the server streams it.

`/invocations` is the non-streaming route.

**Identity, history, model input**
- Identity stops at the agent server. History and the model call never use the user ID.
- History: no gateway read or write. `session_id` only labels the response.
- The model gets the accumulated messages and the calculator tool. **No system prompt**: `prompt/agentic_chat_prompt.py` is never used.

**The serious problem:** one agent object (`controller/agentic_chat_controller.py`, module level) serves every request, so user B's call includes user A's messages. A restart loses them.
- **Read in the code, not yet run:** the lock file pins `strands-agents` 1.23.0, and the same version is installed in the repo's `.venv`. In `strands/agent/agent.py`, `Agent.messages` is appended on every call and never cleared. The default `SlidingWindowConversationManager` only trims it to the last 40 messages.
- **Second effect:** `stream_async` takes a non-blocking `_invocation_lock`. A request that arrives while another is running raises `ConcurrencyException`, which the stream returns as an `ErrorEvent`. So each pod handles one chat at a time, on top of the leak.
- **Not checked:** that the deployed image builds from `uv.lock` (`pyproject.toml` only says `>=1.0.1`), and I have not run a two-user test. I would run that test first.

**Fix:** build the agent per request, load history from the memory gateway (`/get-session-context`) scoped to the verified user, and save it afterwards. "Yesterday" also needs a lookup by user and date.

**Why gateways**

| Gain                                        | Cost                                                             |
| ------------------------------------------- | ---------------------------------------------------------------- |
| Agent's IAM role only reads its own secret  | It still holds a gateway key, so a leaked key gives model access |
| One place for models, budgets and logging   | Extra network hop and a shared point of failure                  |
| Swap models without changing agent code     | A shared key hides which user spent what                         |


## U3: One company, both systems

<img width="1163" height="580" alt="Pasted image 20261209010811" src="https://gist.github.com/user-attachments/assets/d65f6e7d-b8db-4e3a-85f4-7a89a7a71f6e" />


**Principle:** share what governs access and spend; keep separate what executes and what remembers.

Memory can share one service and API, but with separate stores and access rules.

**What the coding agent gains**
- **No direct model permissions in the sandbox:** today it calls Bedrock itself (`agent/src/runner.py`); with a gateway it needs only a short-lived, revocable token.
- **One budget:** per user and team across chat and coding, with limits applied during a run, not just at submit.
- **Central control:** model routing, rate limits and fallback.
- **Shared tools and retrieval:** build each connector once.

**What would be hard**
- **API fit:** the coding agent uses the Claude Agent SDK on Bedrock; the chat agent uses LiteLLM's OpenAI-style API. Prompt caching, thinking and tool streaming must be tested through the gateway, or cost and quality could suffer.
- **Identity:** the memory gateway accepts only a logged-in **user** and rejects service callers. A background agent needs delegated identity: "agent acting for user X on task Y".
- **Long runs:** tokens must refresh over hours, and a gateway blip must not kill a half-finished task.

**Two biggest risks**
1. **One workload starves or stops the other.** A burst of coding tasks can use up model quota, and a gateway outage takes down both. *Reduce with:* separate quotas, chat given priority and a redundant gateway.
2. **Data crosses boundaries.** A prompt-injected coding agent could read chat data, or write bad "memory" that chat agents later trust. *Reduce with:* separate namespaces, per-agent keys and tool permissions, and checks on memory writes.

**Order preferrable:** LLM gateway and cost tracking first, tools next, memory last, since it carries the most risk.


Chats.txt
https://gist.github.com/rohitranjan-2702/62fbe301f3290dda5453d3b9ffb353a3