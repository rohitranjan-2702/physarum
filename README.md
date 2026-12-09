# Code implementation: what lives where

Written answers and draft plans. Nothing here is a runnable project. Code files are drafts that mirror the layout of the source repos.

| Path | What it is |
|---|---|
| `reflection.md` | Short reflection on what changed while working and what I would do differently. |
| `update-1/ans.md` | **U1**: how "Fix the typo in the README" flows through the autonomous cloud coding agents platform (ABCA). |
| `update-2/ans.md` | **E1**: design answer for task-to-task dependencies ("B runs after A"). |
| `update-2/extend-1/` | E1 plan: `PLAN.md` and `task-dependency-types.draft.ts` (draft types). |
| `update-2/extend-6/` | Plan and draft code for a read-only `get_invoice` tool through a new billing MCP server (`sample-agentic-platform`). `PLAN.md` is the plan; `src/`, `tests/` and `k8s/` hold only new or changed files. |
| `update-2/paltform-2/` | Plan and draft code for end-to-end observability of the chat request path (`sample-agentic-platform`). `PLAN.md` is the plan; `src/` and `tests/` hold only new files. |
| `update-2/chats.txt` | Transcript of the Claude Code session used to draft the extend-6 plan. |
| `update-3/ans.md` | **J1**: judgment of the "depends_on + scan every minute" idea, compared with E1. |

## Reading order

1. `update-1/ans.md`
2. `update-2/ans.md`, then the `PLAN.md` in each subfolder
3. `update-3/ans.md`
4. `reflection.md`

