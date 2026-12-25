# Reviews and handoffs

Ending work and routing it for verification. Tools: `kanban_request_review`,
`kanban_complete`, `kanban_reopen_review`, `kanban_comment`.

## Two review models — pick from the task graph

1. **Pre-created downstream review card.** `kanban_show` lists child ids; inspect them
   before choosing the terminal action. When a child is the review/QA/release phase,
   `kanban_complete` the implementation phase — the child promotes once this parent is
   done. Do not additionally request same-card review, and do not sticky-block the parent
   with a `review-required:` reason; either choice strands or duplicates the lane.
2. **Same-card review.** `kanban_request_review(task_id, summary=..., reviewer=...)` moves
   a ready task to Review (optionally to a specific reviewer profile). It refuses running
   tasks — stop the worker with `kanban_reclaim` first.

Reviewer verdicts: approve with `kanban_complete`; send back with `kanban_reopen_review`
(a verdict that re-gates children — add a `kanban_comment` explaining what to fix); block
only for a genuine external escalation.

## Handoff shape

Carry the structured handoff on the lifecycle transition itself:
`kanban_complete(summary=..., metadata={...})` — a 1-3 sentence summary plus
machine-readable metadata (changed files, tests run, decisions, findings). No secrets,
tokens or raw PII: run rows are durable. Downstream workers read parent handoffs when
their card runs.

## Complete honestly

Call `kanban_complete` only after verifying the task's acceptance criteria — a commit or
a diff alone never completes a task. If you are blocked by something only a human can
decide, `kanban_block(reason=...)` with the specific ask; put the deeper context in a
comment. Heartbeat (`kanban_heartbeat`) during long operations so the dispatcher can see
you are alive.