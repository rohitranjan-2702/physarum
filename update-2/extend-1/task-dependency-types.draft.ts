/**
 * DRAFT type definitions for task-to-task dependencies. Follows PLAN.md in this folder.
 *
 * Not compiled and not applied to the repo. It shows what to add to the real files, and uses the same
 * names so the diff is small.
 *
 * Targets (all under sample-autonomous-cloud-coding-agents/), by PLAN phase:
 *   - Phase 1  cdk/src/handlers/shared/orchestration-store.ts   ChildStatus, OrchestrationChildRow, OrchestrationMeta
 *   - Phase 3  cdk/src/handlers/shared/types.ts                 CreateTaskRequest, CreateTaskResponse, error codes
 *   - Phase 5  cli/src/types.ts and web/src/core/api/types.ts   mirrors of the API types
 *     (`mise run check:types-sync` fails if they drift)
 */

// ---------------------------------------------------------------------------
// Phase 1: orchestration-store.ts
// ---------------------------------------------------------------------------

/**
 * Existing: 'ready' | 'blocked' | 'releasing' | 'released' | 'succeeded' | 'failed' | 'skipped'
 * (orchestration-store.ts:54-64). Adds one non-terminal and one terminal value.
 *
 * Claim path is waiting -> releasing -> released (PLAN Phase 4). `waiting` may alias `blocked`;
 * decide once and do not keep both.
 * 'cancelled' must join the terminal set in orchestration-reconcile.ts:76-80 and the `UNSTARTED`
 * list at orchestration-store.ts:634 must stay in step (PLAN Phase 1, E13).
 */
export type ChildStatusExtended =
  | 'ready'
  | 'blocked'
  | 'waiting'
  | 'releasing'
  | 'released'
  | 'succeeded'
  | 'failed'
  | 'skipped'
  | 'cancelled';

/**
 * Why a waiting task was skipped. Machine-readable; the user-facing text is derived from it.
 * Matches PLAN 6.1 (F1-F4), Phase 4 (A finishes table, sweep) and risk 4.
 */
export type SkipReason =
  | 'predecessor_failed'
  | 'predecessor_cancelled'
  | 'predecessor_timed_out'
  | 'predecessor_build_failed'
  | 'predecessor_no_changes' // open question O2
  | 'wait_timeout'
  | 'base_branch_gone';

/** Discriminator for rows that belong to a task-dependency group. Absent on sub-issue rows. */
export type LinkKind = 'task_dependency';

/** Discriminator on the group's meta row. Every Linear- or Jira-specific path checks it before posting. */
export type GroupKind = 'task_dependency';

/**
 * The request held on B's row until release. A subset of CreateTaskRequest
 * (cdk/src/handlers/shared/types.ts:872-899): no `depends_on_task_id`, because the dependency is
 * already represented by `depends_on` on the row. Items near the 400 KB DynamoDB limit are rejected
 * at submit (E10, `DEPENDENCY_REQUEST_TOO_LARGE`).
 */
export interface DeferredTaskRequest {
  readonly repo: string;
  readonly task_description?: string;
  readonly issue_number?: number;
  readonly max_turns?: number;
  readonly max_budget_usd?: number;
  readonly workflow_ref?: string;
  readonly trace?: boolean;
}

/**
 * New optional fields on OrchestrationChildRow (orchestration-store.ts:66-124).
 *
 * Row key stays (orchestration_id, sub_issue_id). `orchestration_id` is the generated group id.
 * `sub_issue_id` is A's task id on the adopted row and B's link id on B's row until release.
 * `depends_on`, `child_task_id`, `child_branch_name` and `child_status` already exist.
 *
 *   A (adopted): child_status 'released', child_task_id A, child_branch_name A's branch, depends_on []
 *   B:           child_status 'waiting',  depends_on [A], plus the fields below
 *
 * Linear-shaped fields (`parent_issue_ref`, `credentials_ref`) get neutral defaults and are stamped
 * only when channelSource === 'linear' (orchestration-release.ts:375-398).
 */
export interface TaskDependencyRowFields {
  readonly link_kind?: LinkKind;
  /** True when the engine did not create this task; it was already submitted (A's row). */
  readonly adopted?: boolean;
  /** Submitter; checked at submit and again at release (E7). */
  readonly owner_user_id?: string;
  /** ISO-8601. After this the sweep marks a waiting row `skipped` with reason `wait_timeout`. `ttl` is cleanup only. */
  readonly wait_deadline?: string;
  readonly skip_reason?: SkipReason;
  /** The predecessor task whose outcome caused the skip. */
  readonly skip_cause_task_id?: string;
  /** Set when a release fails on a deterministic 4xx (F11); shown in CLI and web (E7). */
  readonly failure_reason?: string;
  /** v1 stale handling is a flag only (O1). Predecessor's branch changed after this task started. */
  readonly stale?: boolean;
  readonly stale_since?: string;
  readonly stale_cause_task_id?: string;
  /** Held until release. Absent on adopted rows and once released. */
  readonly request?: DeferredTaskRequest;
}

/**
 * New fields on the group's `#meta` row (orchestration-store.ts:425, 993-1020). Without a meta row the
 * reconciler cannot release B (orchestration-reconciler.ts:909-910).
 *   release_context.platform_user_id = the owner
 *   channel_source                   = 'api'
 */
export interface TaskDependencyMetaFields {
  readonly group_kind?: GroupKind;
}

// ---------------------------------------------------------------------------
// Phase 3 and 5: types.ts (and the cli / web mirrors)
// ---------------------------------------------------------------------------

/** New optional field on CreateTaskRequest (types.ts:872-899). Open question O5. */
export interface CreateTaskDependencyFields {
  /**
   * Task that must finish with a passing build before this task starts. Same owner and repo.
   * Single predecessor in v1.
   */
  readonly depends_on_task_id?: string;
}

/**
 * Added to the create-task response when the task is deferred rather than started.
 *
 * B is not a task until released, so it has no task id yet. The response carries the link id
 * (B's `sub_issue_id`); the task id appears at release. Whether `createTaskCore` can accept a
 * caller-supplied `task_id` instead is open (O6).
 */
export interface CreateTaskDeferredResponseFields {
  readonly link_id: string;
  /** Task id of the predecessor this task is waiting on. */
  readonly waiting_on: string;
  readonly status: 'WAITING';
}

// ---------------------------------------------------------------------------
// Phase 3: submit-time rejections (new error codes; add to the shared error-code list)
// ---------------------------------------------------------------------------

export type DependencyRejectionCode =
  | 'DEPENDENCY_NOT_FOUND' // missing predecessor or dangling edge (C4)
  | 'DEPENDENCY_WRONG_OWNER'
  | 'DEPENDENCY_WRONG_REPO'
  | 'DEPENDENCY_ALREADY_FAILED' // A already FAILED, CANCELLED or TIMED_OUT (F10)
  | 'DEPENDENCY_CYCLE' // self-dependency or validateDag 'cycle' (C1-C3)
  | 'DEPENDENCY_CHAIN_TOO_LONG' // loadOrchestration reads the whole group (E10)
  | 'DEPENDENCY_REQUEST_TOO_LARGE'; // item near 400 KB (E10)
