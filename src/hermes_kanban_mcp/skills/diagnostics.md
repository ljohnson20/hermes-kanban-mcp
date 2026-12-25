# Diagnostics

Finding out why work is stuck, slow or failing. Tools: `kanban_diagnostics`,
`kanban_task_log`, `kanban_active_workers`, `kanban_get_run`, `kanban_inspect_run`,
`kanban_stats`, `kanban_show`.

## Board health

- `kanban_diagnostics(severity=...)`: tasks showing distress signals, worst first —
  stranded in `ready` (assignee never claims: typo'd profile, missing agent), stale
  `running` claims, running with open parents, review-dependency deadlocks.
- `kanban_stats`: counts per status and assignee, plus the age of the oldest ready task.
- `kanban_active_workers`: every running worker (run id, task, profile, pid, heartbeat,
  claim expiry).

## A single task

- `kanban_show(task_id)`: full state — comments, recent events, runs (attempts),
  parent/child links and child results. Heartbeats are dropped by default;
  `include_heartbeats` keeps them.
- `kanban_task_log(task_id, tail=...)`: the worker's stdout/stderr, last N bytes
  (default 20000).
- `kanban_get_run(run_id)` / `kanban_inspect_run(run_id)`: one attempt's
  status/outcome/summary/timings, and live process stats for its worker.

## Retry forensics

On a retry, read the prior runs before redoing work. Outcome values and what they mean:
`timed_out` (runtime cap exceeded), `crashed` (worker process died), `spawn_failed`
(profile/config problem), `reclaimed`, `gave_up` (consecutive-failure circuit breaker),
`protocol_violation` (worker exited without a board call). The run's error and summary
tell you what failed — change the approach, do not repeat the same path.