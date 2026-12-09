# PLAN: task-to-task dependencies ("B runs after A")

Repo: `sample-autonomous-cloud-coding-agents`. Paths are relative to `cdk/src/` unless noted.
Status: draft. Nothing is implemented or run. Code references were read, not executed. Line numbers are from the current `main` and will drift.

## 1. Goal

Let a user submit task B so that it starts only after task A finishes successfully, stacked on A's unmerged branch. It must work for any task, not only sub-issues of a Linear or Jira ticket.

Requirements:
- **Gated.** B is not created until A is `COMPLETED` with a passing build.
- **Safe on failure.** If A fails, is cancelled or times out, B (and anything downstream) is `skipped`, never run on broken code.
- **Exactly once.** B is released once, however many times the trigger fires (stream replay, sweep, submit-time race).
- **Neutral.** A task group posts nothing to Linear or Jira.

Non-goals for v1:
- More than one predecessor per task (diamond). The engine supports it, but group-merge rules are not settled (see section 5, risk 2).
- Dependencies across repos.
- Editing or adding edges after B is submitted.

## 1a. The three design questions, answered

### Where does the state live, how does the engine see A, and how is B submitted?

**Lives in:** the existing `OrchestrationTable`, with a neutral group id. Key stays `(orchestration_id, sub_issue_id)`. One group is one dependency chain. `orchestration_id` is a generated group id and `sub_issue_id` is A's task id on A's adopted row and B's link id on B's row until release (Phase 1).

**Sees A:**
- The stream parser drops a terminal task that has no `orchestration_id` in `channel_metadata` (`handlers/orchestration-reconciler.ts:277-279`). A hand-submitted A has none.
- Fix: look the task up in `ChildTaskIndex` before dropping it, and give A an adopted row (Phase 2).

**Submitted by:** a new `depends_on_task_id` on `CreateTaskRequest` (`handlers/shared/types.ts:872-899`), plus a CLI flag and the mirrored types (Phase 5). B is deferred: it has no task id until released, so the API returns a link id.

### What happens when A fails, when there is a cycle, or when the trigger fires twice?

| Case | Behavior |
|---|---|
| **A fails** (`FAILED`, `CANCELLED`, `TIMED_OUT`, or `COMPLETED` with a red build) | B and every downstream task become `skipped` with a reason naming A and its status. No task is created. A submit against an already-failed A is rejected (`DEPENDENCY_ALREADY_FAILED`). |
| **Cycle** | Submit validates A's existence, owner and repo, then runs `validateDag` over A's group plus the B node. It rejects `cycle`, `dangling_edge` and `duplicate_id`. With immutable edges a cycle should not be reachable, so this is defence in depth. It also catches self-dependency and stale or hand-edited rows. |
| **Double trigger** | Release claims `waiting -> releasing -> released` with a conditional write. The idempotency key is deterministic per attempt, so a redelivered release returns the same task. Stream handler and sweep racing: one wins, the other creates nothing. |

The tests for these cases are in Phase 6 (7.1 to 7.3).

### What happens when events are lost, A changes, or B is cancelled?

| Case | Behavior |
|---|---|
| **Lost event** | Submit re-checks A's status after the write. The sweep reads A's status from TaskTable for every `waiting` row and releases if A is done. |
| **A retried** | A's adopted row is re-pointed to the new task id and branch. B goes from `skipped` back to `waiting`. Old-task events are rejected by the stale guard. What "retry A" means for a standalone task is open (O3). |
| **A changes after B started** | B is flagged stale (v1: flag only, no auto re-run). |
| **B cancelled while `waiting`** | `waiting -> cancelled` (terminal, row kept). |
| **B waits too long** | The sweep marks it `skipped` with `wait_timeout` past `wait_deadline`. |

## 2. Current state (what we build on)

| Need | Piece | Where |
|---|---|---|
| Gate on predecessors | `computeReconcilePlan` | `handlers/shared/orchestration-reconcile.ts:127-137` |
| "A is done" | `COMPLETED` and `build_passed !== false` | `handlers/shared/orchestration-reconcile.ts:84-86` |
| Skip dependents on failure | transitive skip | `handlers/shared/orchestration-reconcile.ts:140-162` |
| Recover after a fix | un-skip and re-release | `handlers/shared/orchestration-reconcile.ts:194-291` |
| Claim before create | `blocked\|ready -> releasing -> released` | `handlers/shared/orchestration-release.ts:451-478, 618-633` |
| Retry-safe key | key salted with prior `child_task_id` | `handlers/shared/orchestration-release.ts:429-432` |
| Create the task | `createTaskCore` | `handlers/shared/create-task-core.ts:141` |
| Choose base branch | `selectBaseBranch` | `handlers/shared/orchestration-base-branch.ts:73-93` |
| Branch to agent | `orchestration_base_branch` to `base_branch` | `handlers/shared/orchestrator.ts:850-853` |
| Wake on terminal task | TaskTable stream, terminal filter | `constructs/orchestration-reconciler.ts:150-163` |
| Task to row lookup | `ChildTaskIndex` | `constructs/orchestration-table.ts:75-76`, `handlers/orchestration-reconciler.ts:341-349` |
| Stuck-claim recovery | stranded sweep | `handlers/reconcile-stranded-orchestrations.ts:180-201` |
| Re-run order | `planRestack`, `planDirectRestack` | `handlers/shared/orchestration-restack.ts:69, 138` |
| Concurrency throttle | `readConcurrencyBudget` | `handlers/shared/orchestration-release.ts:85` |
| Cycle check | `validateDag` | `handlers/shared/orchestration-dag.ts:82` |
| Missing today | no task-to-task link, no standalone retry mechanism found, no neutral group type, no `waiting` or `cancelled` status | n/a |

## 3. Design

```
User --submit B, depends_on_task_id = A--> create-task-core
                      |  validate A (exists, same owner, same repo), validateDag
                      |  one transaction: #meta row, A adopted row, B row = waiting
                      |  re-check A in TaskTable (closes lost-event race)
                      v
               OrchestrationTable  (group_kind = task_dependency)
                      ^                                  |
   TaskTable stream --+ A terminal                       | computeReconcilePlan
   (GSI lookup if no orchestration_id)                   v
   Sweep (waiting rows vs TaskTable, wait_deadline)   releaseChild: waiting -> releasing -> released
                                                         |  createTaskCore (deterministic key)
                                                         v
                                                     Task B on A's branch (orchestration_base_branch)
```

Decisions:
1. **Reuse `OrchestrationTable`** with a neutral group id. A separate table would duplicate reconcile, claim and branch logic.
2. **Row per child, not per edge**, with a `depends_on` list. `computeReconcilePlan` and `releaseChild` already work this way. Per-edge rows would need new gating logic.
3. **A gets an adopted row** (`released`, `depends_on = []`) so the reconciler can see it.
4. **Three-state claim** `waiting -> releasing -> released` with rollback.
5. **B is `skipped`, not `failed`**, when A does not succeed, because B never ran.
6. **v1 stale handling is a flag**, not an automatic re-run.
7. **A `group_kind: 'task_dependency'` gate** on every Linear- or Jira-specific side effect.

The type definitions (new fields, statuses, skip reasons, error codes) are in `task-dependency-types.draft.ts`.

## 4. Work breakdown

### Phase 0: Audit before any code
- Audit the reconciler (1,898 lines) for every Linear or Jira post: comments, rollups, status writes. Confirm each is gated on `channel_source`. This is unverified today.
- Read `handlers/cancel-task.ts` (not read yet) and confirm whether it informs the orchestration row (E14).
- Check whether `createTaskCore` can accept a caller-supplied `task_id` (O6).
- Confirm the exact test file names under `cdk/test/` (the directory was not listed).
- Per `AGENTS.md`: approved GitHub issue (ADR-003), branch `feat/<issue-number>-...` from a worktree, and a maintainer decision on touching shared API types and the table (ask-first list).

### Phase 1: Data model (`handlers/shared/orchestration-store.ts`)
- Two rows are written when B is submitted against A:
  - **A's row** (if A is not already in a group): `child_status = released`, `child_task_id = A`, `child_branch_name = A's branch`, `depends_on = []`. Adopted, not created by the engine.
  - **B's row**: `child_status = waiting`, `depends_on = [A]`, `repo`, owner, `ttl`, `wait_deadline`.
- Add `ChildStatus` values `waiting` (use or alias `blocked`) and `cancelled` (terminal).
  - Add `cancelled` to the terminal set at `orchestration-reconcile.ts:76-80` so the all-children-terminal check at `:169-171` still holds when a waiting task is cancelled.
  - Update the `UNSTARTED` list (`orchestration-store.ts:634`), which must stay in step with the status union.
- Linear-shaped fields (`parent_issue_ref`, `credentials_ref`; `orchestration-release.ts:375-398`) get neutral defaults and are stamped only when `channelSource === 'linear'`.
- The group needs a `#meta` row (`orchestration-store.ts:425, 993-1020`). The reconciler reads the release context from it (`handlers/orchestration-reconciler.ts:909-910`), so a group without one cannot release B. It carries `release_context.platform_user_id` (the owner), `channel_source: 'api'`, and a new `group_kind: 'task_dependency'`.
- Writer for a group: meta, adopted A and waiting B in one transaction.
- Ship the reader (handles the new values) before the writer. An older reconciler build running mid-deploy must not meet rows it does not understand (E13).
- Cap chain length (`DEPENDENCY_CHAIN_TOO_LONG`), because `loadOrchestration` reads the whole group (`orchestration-store.ts:1088`).

### Phase 2: Make A visible to the reconciler (`handlers/orchestration-reconciler.ts`)
- In `parseTerminalTaskRecord`, when `orchestration_id` is absent, look the task up in `ChildTaskIndex` before dropping it (`:277-279`, and again at `:656-660`).
- Cost: one GSI query per terminal task platform-wide. The index is sparse and the stream is already filtered to terminal statuses. Measure before shipping.
- Rejected alternative: stamping `orchestration_id` onto A's task record. It mutates another task's record, and `channel_metadata` is set at creation.
- Grant the lookup permission in `constructs/orchestration-reconciler.ts` if needed.
- Gate every Linear or Jira side effect on `group_kind`.

### Phase 3: Submit flow (`handlers/shared/create-task-core.ts`)
1. Validate A exists, has the same owner as B, and the same repo. Reject otherwise.
2. Cycle check: load A's group (if any), add the B node, pass the nodes to `validateDag`. Reject with `DEPENDENCY_CYCLE`.
3. If A is already terminal and failed, cancelled or timed out, reject (`DEPENDENCY_ALREADY_FAILED`). If A is `COMPLETED` with a passing build, release B immediately (step 5).
4. Write A's row (if absent) and B's row `waiting` in one transaction. Instead of invoking the orchestrator (`:769, 878`), write the group.
5. **Re-check A's status from TaskTable after the write.** If A reached `COMPLETED` in between, its stream event has passed, so release B now. This closes the lost-event race.
6. B is not a task yet. The API returns the link id. CLI and web show "waiting on A".
7. API surface (O5): `depends_on_task_id` on `CreateTaskRequest` (`handlers/shared/types.ts:872-899`), response fields, error codes, and field validation in `validation.ts`.

### Phase 4: Release, outcomes and sweep
**Release** (`handlers/shared/orchestration-release.ts`, reuse `releaseChild` unchanged in shape):
1. Claim `waiting -> releasing`, conditional on `child_status = waiting`.
2. `createTaskCore` with idempotency key `{group}_{B}_{prior child_task_id if any}`. Deterministic, not random, so a redelivered release returns the same task.
3. Finalize `releasing -> released`, stamping `child_task_id` and `child_branch_name`.
4. On a transient create failure (5xx or throw), roll back to `waiting`. On a deterministic 4xx, mark the row `failed` with a `failure_reason` (`orchestration-release.ts:563-601`).
5. Throttle by `readConcurrencyBudget`. Leftovers stay `waiting`.
6. Re-check owner, repo onboarding and budget at release time (E7).
7. The base branch comes from `selectBaseBranch` with A's `child_branch_name`, passed through `orchestration_base_branch`.

**When A finishes:**

| A's outcome | B |
|---|---|
| `COMPLETED`, build passed, `code_changed` true | release B on A's branch |
| `COMPLETED`, build passed, `code_changed` false (no branch to stack on) | `skipped`, reason "A made no changes" (O2) |
| `COMPLETED`, build failed | `skipped` |
| `FAILED`, `CANCELLED`, `TIMED_OUT` | `skipped`, reason names A and its status |

"No changes" is read from `code_changed` (`orchestration-reconciler.ts:284`), not from `pr_url`. `pr_url` is written in a separate step from the status transition (`:355-358`), so reading it at the terminal event can skip B in error.

**Retry of A:** a retry produces a new task id. Re-point A's adopted row (`child_task_id`, `child_branch_name`; the `ChildTaskIndex` entry moves with it). Reset B from `skipped` to `waiting` using the recovery logic at `orchestration-reconcile.ts:194-291`. Old-task events are rejected by the stale guard (`orchestration-reconciler.ts:690-700`). I did not find a retry mechanism for standalone tasks, so define it first (O3).

**Stale B:** a branch change arrives as a GitHub `pull_request` event resolved through `ChildBranchIndex`, so A's adopted row must carry `child_branch_name`. v1 flags B as stale (a field and a visible marker). The restack path creates new tasks and handles only dependents that have started, so reuse `planRestack` for ordering only if auto re-run is added.

**Cancel and timeout:**
- Cancel B while `waiting`: conditional `waiting -> cancelled`. If `releasing` or `released`, go through the task's normal cancel path (`handlers/cancel-task.ts`).
- Cancel A: treated like failure, so B is `skipped` (O4).
- Timeout: the sweep marks a `waiting` row past `wait_deadline` as `skipped` with a reason. `ttl` (`constructs/orchestration-table.ts:65`) is for cleanup of terminal rows only.

**Sweep** (`handlers/reconcile-stranded-orchestrations.ts`):
- Reset an aged `releasing` row to `waiting` (existing, `:180-201`).
- For each `waiting` row, read A's status from TaskTable and release if A is done. This covers lost stream events and the submit-time race.
- Apply `wait_deadline`.
- Add a periodic branch-existence check for A's branch (E12, to add).

### Phase 5: Surfaces
- `cli/src/types.ts` and `web/src/core/api/types.ts`: mirror the request and response fields. `mise run check:types-sync` enforces it.
- CLI: `--after <task-id>` flag (`cli/src/commands/submit.ts`, name unconfirmed).
- Web: "waiting on A" and stale markers. Surface `waiting` rows in the API, since B has no task record (E15).
- Metric and alarm on rows older than `wait_deadline`, and on reconciler DLQ depth.
- Docs: update `docs/design/` and `docs/guides/`, then run `mise //docs:sync`. Never edit `docs/src/content/docs/` by hand.

### Phase 6: Tests
Unit tests use jest under `cdk/test/`. Existing suites to extend or mirror: `cdk/test/handlers/shared/` for `orchestration-reconcile`, `orchestration-release`, `orchestration-dag` and `orchestration-base-branch`, and `cdk/test/handlers/` for the reconciler and the stranded sweep. Confirm the exact file names before writing.

**6.1 A fails (required)**

| # | Case | Expected |
|---|---|---|
| F1 | A ends `FAILED`, B `waiting` | B `skipped`, `skip_reason = predecessor_failed`, `skip_cause_task_id = A`; no task created |
| F2 | A ends `CANCELLED` | B `skipped`, `predecessor_cancelled` |
| F3 | A ends `TIMED_OUT` | B `skipped`, `predecessor_timed_out` |
| F4 | A ends `COMPLETED` with `build_passed = false` | B `skipped`, `predecessor_build_failed` (never released onto broken code) |
| F5 | A ends `COMPLETED`, `build_passed` absent | B released (absent counts as passing, `orchestration-reconcile.ts:51-54`) |
| F6 | A fails, chain A to B to C | B and C both `skipped` (transitive, `orchestration-reconcile.ts:140-162`) |
| F7 | A fails, B already `released` | B is left alone; only its own terminal event decides it |
| F8 | A fails then a retry of A succeeds | A's row re-pointed, B back to `waiting`, then released once (`orchestration-reconcile.ts:194-291`) |
| F9 | Late stream event from the old A task after a retry | ignored by the stale guard (`orchestration-reconciler.ts:690-700`), B's state unchanged |
| F10 | Submit B when A is already `FAILED` | rejected with `DEPENDENCY_ALREADY_FAILED`; no row written |
| F11 | `createTaskCore` returns a deterministic 4xx at release | B `failed` with `failure_reason`, dependents `skipped` |
| F12 | `createTaskCore` returns 5xx or throws at release | B rolled back to `waiting` and retried by the next pass or the sweep |

**6.2 Cycle (required)**

| # | Case | Expected |
|---|---|---|
| C1 | B names itself as `depends_on_task_id` | rejected, `DEPENDENCY_CYCLE`; no row written |
| C2 | A's group already has A depending on B (hand-built or stale row), submit B on A | `validateDag` returns `cycle`; rejected; `offendingIds` lists A and B |
| C3 | Longer loop A to C to B to A built from rows | rejected, all three ids reported |
| C4 | Missing predecessor row (dangling edge) | rejected as `DEPENDENCY_NOT_FOUND`, not as a cycle |
| C5 | Duplicate task id in one group | rejected (`duplicate_id`) |
| C6 | Valid chain A to B to C | accepted; layers are `[A],[B],[C]` |
| C7 | A rejected submit leaves no partial state | no group, meta or task row written (transaction) |

**6.3 Double trigger (required)**

| # | Case | Expected |
|---|---|---|
| D1 | The same terminal stream event for A is delivered twice | exactly one task created for B; second pass is a no-op |
| D2 | Stream handler and sweep release B concurrently | exactly one wins the `waiting` to `releasing` claim; the loser returns `already_released` and creates nothing (`orchestration-release.ts:451-478`) |
| D3 | Two submits of B with the same idempotency key | one row, one task id returned both times |
| D4 | Crash after the claim, before `createTaskCore` | row stays `releasing`; the sweep resets it to `waiting` after the age threshold, then B is released once |
| D5 | Crash after `createTaskCore`, before finalize | re-release replays the same task (same deterministic key); finalize succeeds; still one task |
| D6 | Re-release after A's retry | key is salted with the prior `child_task_id`, so a new task is created, not the old failed one (`orchestration-release.ts:429-432`) |
| D7 | Submit-time race: A completes between validation and the link write | the post-write re-check releases B once, and the later stream event does not release it again |
| D8 | Cancel B while the claim is in flight | cancel is refused or routed to the task cancel path; no orphan running task |

**6.4 Other**
- No-change A (`code_changed = false`), A with no `pr_url` yet at its terminal event, and an A with a branch but no PR: B follows the chosen rule (O2) and does not skip on the `pr_url` race.
- Cancel B while `waiting`: row becomes `cancelled`, terminal set check still fires.
- `wait_deadline` passed: sweep marks B `skipped`, `wait_timeout`.
- Sweep: releases a `waiting` row whose A is already done (lost event).
- Concurrency throttle: over budget leaves B `waiting`, not failed.
- Neutral group posts nothing to Linear or Jira (`group_kind` gate).
- Type sync: `mise run check:types-sync` passes with the new request field in all three mirrors.
- Emulator-backed (`mise run test:integration`, `cdk/test/emulator/`): the two-task chain end to end, the stream parser's GSI lookup for a task with no `orchestration_id`, and the double-delivery case D1.

## 5. Failure modes and how the plan handles them

### 5.1 Risks of this design

| # | Risk | Mitigation in this plan |
|---|---|---|
| 1 | **Linear/Jira side effects.** I have not verified every reconciler post is gated on `channel_source`. | Phase 0 audit, `group_kind` gate, silent-group test |
| 2 | **Group merging.** B depends on a task already in another group, or on two tasks in different groups. | v1 allows one predecessor, and B joins A's group. Cap chain length. |
| 3 | **Hot-path cost.** The GSI lookup runs for every terminal task. | Measure before shipping (Phase 2) |
| 4 | **A's branch deleted or merged before B starts.** Stacking on a deleted branch fails. | Fallback: re-base on the default branch, or `skipped` with `base_branch_gone` |

### 5.2 What could go wrong with the current architecture

These are properties of the engine as it exists today. Task dependencies inherit them, and some get worse because standalone tasks have no human watching a Linear panel. "Evidence" is code I read; anything marked unverified is a suspicion, not a finding.

| # | What could go wrong | Evidence | Impact on B | Handled by |
|---|---|---|---|---|
| E1 | **One consumer decides everything.** A single Lambda reads the whole TaskTable stream (filtered to terminal statuses). A record that keeps failing goes to a DLQ after 3 retries and is no longer processed. | `constructs/orchestration-reconciler.ts:141-163` (`retryAttempts: 3`, `bisectBatchOnError`, DLQ at `:125-129`) | A's terminal event is lost, B waits | the sweep (E2); alarm on DLQ depth (to add) |
| E2 | **Recovery is slow.** The safety net for a lost event is a scheduled sweep, 10 minutes by default. | `constructs/stranded-orchestration-reconciler.ts:45, 107`; `handlers/shared/orchestration-release.ts:585-589` | up to ~10 min extra latency after any lost event | accept, or shorten the schedule for task-dependency groups |
| E3 | **Events before deploy are gone.** The stream starts at `LATEST`. DynamoDB stream records also expire after 24 hours (a platform property, not checked in this repo). | `constructs/orchestration-reconciler.ts:141-147` | a B submitted against an A that finished during an outage is never released by events | submit-time re-check (Phase 3 step 5) and the sweep reading TaskTable |
| E4 | **Task records are written again after they end.** A later write re-delivers the old terminal status. The guard works only if the row still names that task. | `handlers/orchestration-reconciler.ts:690-700` | a replayed event could re-skip or re-release B after A was retried | stale guard plus conditional writes; tests F9, D1 |
| E5 | **`pr_url` arrives separately from the status change.** | `handlers/orchestration-reconciler.ts:355-358` | "no PR, skip B" can fire on a race | use `code_changed` (`:284`), not `pr_url` |
| E6 | **Duplicate creation relies on an eventually consistent check.** `createTaskCore`'s own idempotency is a read-then-write over a GSI. The claim on the row is the only real serialisation point. | `handlers/shared/orchestration-release.ts:434-450` | two agents and two PRs for one B, if the claim is ever bypassed | three-state claim; tests D2, D4, D5 |
| E7 | **Auth and limits are captured at seed time.** A B that waits for hours is released with an old user context, repo onboarding state and budget. | `handlers/shared/orchestration-store.ts:176-188, 993-1020`; `orchestration-release.ts:210-243` (422 repo not onboarded, 429 budget) | B fails at release time, long after submit, with a reason the user may not see | re-check at release; surface `failure_reason` in CLI and web |
| E8 | **The concurrency budget is a snapshot.** Read once per release pass; leftovers wait for the next event or sweep. | `handlers/shared/orchestration-release.ts:73-83`; `orchestration-reconciler.ts:910-915` | B can sit `waiting` with no event to wake it except the sweep | sweep covers it; consider a "waiting for capacity" marker |
| E9 | **Failure is sticky and all-or-nothing.** Any non-success of A skips every downstream task, and a red build counts as failure. | `handlers/shared/orchestration-reconcile.ts:84-86, 140-162, 194-291` | one flaky A kills a whole chain | by design; make the skip reason visible and recovery reachable (O3) |
| E10 | **Whole-group reads on every event.** Each terminal event loads every row of the group. | `handlers/shared/orchestration-store.ts:1083-1104` | long chains make each event slower and costlier; one hot partition per group | cap chain length; items near 400 KB (`request` payload) are rejected at submit |
| E11 | **The handler is Linear- and Jira-shaped.** Rows carry renamed legacy Linear attributes that the loader translates. | `handlers/orchestration-reconciler.ts` (size); `orchestration-store.ts:128-162` (`toChildRow`, `readRenamed`) | a neutral group could post to Linear, or crash on missing Linear fields | `group_kind` gate; silent-group test. Whether every side effect is gated is unverified |
| E12 | **Branch lifecycle is outside the engine.** If A's branch is deleted, force-pushed or squash-merged, B's base changes underneath it. The stale signal arrives only via a GitHub webhook. | `constructs/orchestration-table.ts:75-90`; `handlers/shared/orchestration-restack.ts` header | B built on code that no longer exists, or no stale flag because a webhook was missed | `base_branch_gone` skip reason; periodic branch check in the sweep (to add) |
| E13 | **The status set is a closed union.** Adding `waiting` and `cancelled` while an older reconciler build is running can leave rows it does not understand. | `handlers/shared/orchestration-store.ts:54-64`, `UNSTARTED` at `:634` | rows stuck or mis-handled mid-deploy | ship the reader before the writer; gate on `group_kind` |
| E14 | **Cancel is split across paths.** `cancel-task.ts` was not read. I do not know whether it informs the orchestration row. | `handlers/cancel-task.ts` (not read) | a cancelled A may or may not reach the reconciler; a cancelled B may leave a `waiting` row | verify in Phase 0; tests F2, D8 |
| E15 | **Little visibility.** A waiting B has no task record, so task lists and metrics will not show it. | Phase 3 (B is not a task until released) | users cannot tell "waiting" from "lost" | surface `waiting` rows in the API; metric and alarm on rows older than `wait_deadline` |

Mitigations that appear more than once, so they are the first things to build: the submit-time re-check plus the sweep reading TaskTable (E2, E3), the claim and deterministic key (E4, E6), and the `group_kind` gate (E11, E13).

### 5.3 Fixes applied from review

| Review finding | Fix in this plan |
|---|---|
| `waiting -> released` has no safe point between claim and create | Three-state claim with rollback (Phase 4) |
| Cycle check at submit is mostly vacuous | Kept as a cheap `validateDag` defence-in-depth check, with A's existence, owner and repo validated first (Phase 3); tests C1-C7 |
| Lost event if A finishes before the link is written | Re-check A after the write; sweep reads TaskTable |
| Separate table duplicates reconcile, claim and branch logic | Reuse `OrchestrationTable` with a neutral group id |
| One row per edge keyed by predecessor does not match the key schema | Row per child with `depends_on`; A gets an adopted row |
| A is invisible to the reconciler | GSI lookup in `parseTerminalTaskRecord`; adopted A row |
| "No PR, skip B" can fire on a race | Use `code_changed`, not `pr_url` |
| Restack is not a "stale flag" | v1 is a flag; restack reuse is ordering only |
| Random per-attempt idempotency key defeats dedupe | Deterministic key salted with prior task id |
| Retry re-pointing assumed a mechanism | Re-point defined; retry semantics left open (O3) |
| `ttl` is not a timeout | Sweep applies `wait_deadline`; `ttl` is cleanup |
| Deleting B's row breaks the all-terminal check | `cancelled` terminal status instead of delete |

## 6. Rollout
1. Ship the reader first: the reconciler change that understands `waiting`, `cancelled` and `group_kind`, with no writer. Verify in a dev stack (E13).
2. Ship the writer behind a flag, so `depends_on_task_id` is rejected when the flag is off.
3. Enable for a test user. Watch DLQ depth, sweep releases (a high count means lost events), GSI lookup latency, and `waiting` rows past `wait_deadline`.
4. Enable broadly.

Rollback: turn the flag off. Existing groups keep reconciling and finish or time out. No Linear or Jira group is touched.

## 7. Open questions
- **O1.** Flag-only or automatic re-run for a stale B?
- **O2.** If A made no changes: skip B, or run B on `main`?

## 8. Known pre-existing issues (outside scope)
- The reconciler is 1,898 lines and is Linear- and Jira-shaped (E11). This change touches it but does not refactor it.
- No standalone-task retry mechanism was found (O3). The `@bgagent retry` flow I read is the orchestration one.
- `cancel-task.ts` was not read, so its interaction with orchestration rows is unknown (E14).

## 9. Files touched in this repo

All under `sample-autonomous-cloud-coding-agents/`. "Read" says whether I opened the file. A "no" or "partly" means the real diff may differ.

| File | Change | Read |
|---|---|---|
| `cdk/src/handlers/shared/orchestration-store.ts` | `ChildStatus` (`waiting`, `cancelled`), `OrchestrationChildRow` and `OrchestrationMeta` new fields, group writer (meta, adopted A, waiting B in one transaction), `UNSTARTED` list (`:634`) | yes |
| `cdk/src/handlers/shared/orchestration-reconcile.ts` | terminal set (`:76-80`) adds `cancelled`; skip reasons; recovery for a re-pointed A | yes |
| `cdk/src/handlers/shared/orchestration-release.ts` | `releaseChild` builds the task from `request` when `link_kind` is set; neutral metadata; key per Phase 4 | yes |
| `cdk/src/handlers/shared/orchestration-base-branch.ts` | none expected; `base_branch_gone` fallback only if handled here | yes |
| `cdk/src/handlers/shared/orchestration-dag.ts` | none; called at submit | yes |
| `cdk/src/handlers/shared/orchestration-restack.ts` | ordering reuse only if auto re-run is chosen (O1) | partly |
| `cdk/src/handlers/shared/create-task-core.ts` | accept `depends_on_task_id`, validate, write the group (`:769, 878`) | partly |
| `cdk/src/handlers/shared/types.ts` | `CreateTaskRequest.depends_on_task_id` (`:872-899`), response fields, error codes | yes |
| `cdk/src/handlers/shared/validation.ts` | request-size and field validation | no |
| `cdk/src/handlers/orchestration-reconciler.ts` | GSI lookup when `orchestration_id` is absent (`:257-285`); `group_kind` gate on every Linear/Jira side effect; stale flag from the branch event | partly |
| `cdk/src/handlers/reconcile-stranded-orchestrations.ts` | sweep: waiting rows vs TaskTable, `wait_deadline` (`:180-201`) | partly |
| `cdk/src/handlers/cancel-task.ts` | cancel B while `waiting` | no |
| `cdk/src/constructs/orchestration-table.ts` | no schema change expected; update the header comment | yes |
| `cdk/src/constructs/orchestration-reconciler.ts` | lookup permission for `ChildTaskIndex` | partly |
| `cdk/src/constructs/task-status.ts` | only if "create B up front as `WAITING`" is chosen | no |
| `cli/src/types.ts`, `web/src/core/api/types.ts` | mirror the request and response fields | no |
| `cli/src/commands/submit.ts` (name unconfirmed) | `--after <task-id>` flag | no |
| `web/src/` | "waiting on A" and stale markers | no |
| `docs/design/`, `docs/guides/` | document the feature; run `mise //docs:sync` | no |
| `cdk/test/...` | tests from Phase 6 | no |

New files in this folder (`code-implementation/extend-1/`):
- `task-dependency-types.draft.ts`: draft type definitions for the table above.

## 10. Verification checklist (before calling it done)
- [ ] `mise run build` and `mise run security` pass.
- [ ] `mise run check:types-sync` passes with the new field in all three mirrors.
- [ ] Every F, C and D test in Phase 6 passes. D2 fails if the conditional claim is removed.
- [ ] A rejected submit leaves no group, meta or task row (C7).
- [ ] A neutral group posts nothing to Linear or Jira (audit from Phase 0 done).
- [ ] A B submitted against an already-finished A is released once, not zero or twice (D7).
- [ ] `mise run test:integration`: the two-task chain and double delivery pass on the emulator.
- [ ] GSI lookup cost measured on the terminal-task path.

## 11. Process
Per `AGENTS.md`: an approved GitHub issue before implementation (ADR-003), a branch named `feat/<issue-number>-...` from a worktree, and a maintainer decision on touching shared API types and the table (ask-first list). Run `mise run build` before a PR. Update `docs/design/` and run `mise //docs:sync` if the orchestration docs change.
