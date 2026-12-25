# Safe state changes

Every status change has its own tool; there is no generic status setter. The status tools
read the task's current status first and refuse the wrong starting status, so the MCP
annotations stay honest: only **destructive** tools can stop a worker or reverse an
outcome.

| Tool | Accepts | Notes |
| --- | --- | --- |
| `kanban_unblock` | `blocked`, `scheduled` only | resumes where it left off: ready, todo (parent open) or review |
| `kanban_block`, `kanban_schedule`, `kanban_request_review` | not `running` | refuse running tasks — `kanban_reclaim` first |
| `kanban_move` | triage/todo/ready | refuses `running`, `review`, `done`, `archived` |
| `kanban_reopen_review` | `review` only | the reviewer's "changes requested" verdict |
| `kanban_reopen` | `done`/`archived` only | re-gates dependents and stops their workers |
| `kanban_complete`, `kanban_archive`, `kanban_delete` | outcome decisions | destructive; `kanban_delete` has no undo — prefer `kanban_archive` |
| `kanban_reclaim`, `kanban_terminate_run` | running work | stop the worker (SIGTERM, then SIGKILL) |

The underlying PATCH is status-dependent: `ready` from `running` reclaims the run (kills
the worker); `ready` from `review` reopens it. `kanban_bulk_update` applies one change to
many tasks and returns a per-id ok/error list; it is **not atomic** and it bypasses the
per-verb guards above — it can complete, reopen, reclaim or archive many tasks at once.
Only enable it for agents you would also trust with `kanban_complete` and
`kanban_archive`.

Verify every write with `kanban_show`. A small race remains between the status read and
the write.