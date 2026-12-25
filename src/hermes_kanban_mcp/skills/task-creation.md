# Task creation

How to file work so the right agent can pick it up. Tools: `kanban_create`,
`kanban_create_task`, `kanban_edit`, `kanban_move`, `kanban_specify`.

## Two creation tools

| Tool | Use when |
| --- | --- |
| `kanban_create` | "Just file it": lands in **Triage**, no assignee, cannot dispatch. The safest default; enable it without allowing work. |
| `kanban_create_task` | Full options: `assignee`, `parents`, `workspace_kind`/`workspace_path`, `skills`, `priority`, `tenant`, model/provider overrides, `goal_mode`, `max_runtime_seconds`, `idempotency_key`. An assigned, ungated task lands in **ready** and a dispatcher can spawn a worker immediately. |

Triage tasks are not dispatched: a specifier/orchestrator (or a human) fleshes them out
(`kanban_specify`, auxiliary LLM) and routes them (`kanban_move` to todo/ready, or
`kanban_assign`).

## Edit later, narrowly

`kanban_edit` changes content and settings (title, body, priority, model/reasoning
overrides). It never changes status or assignee; those have their own tools
(`kanban_move`, `kanban_assign`).

## Retry-safe creation

Pass `idempotency_key` (for example `nightly-ops-2026-12-25`): if a non-archived task with
that key exists, its id is returned instead of creating a duplicate. Use it for anything
that can be retried — cron jobs, automation, and calls whose outcome is unknown.

## Verify after creating

`kanban_show(task_id)` and check `status`, `assignee` and parent gating
(`unsatisfied_parents`) before assuming the task will run. A task with open parents waits
in `todo`; the dispatcher promotes it when every parent is done/archived.

## Common error modes

- Empty title → tool error.
- Assignee that is not a configured profile → the task stays `ready` with a
  `skipped_nonspawnable` event; check `kanban_assignees` / `kanban_list_profiles` first.
- Fields newer Hermes versions accept may be silently dropped by older versions — verify
  on the created task, not from the tool's schema alone.