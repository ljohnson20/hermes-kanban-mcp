# Dependency-aware delegation

Assigning work and sequencing it with parent/child links. Tools: `kanban_assign`,
`kanban_link`, `kanban_unlink`, `kanban_list_profiles`, `kanban_assignees`, and
`kanban_create_task(parents=...)`.

## Check assignees first

`kanban_assignees` lists the profiles tasks can be assigned to; `kanban_list_profiles`
shows installed profiles with their descriptions. Assign with `kanban_create_task`
(`assignee=...`) or `kanban_assign` — the latter is refused while the task is running
(`kanban_reclaim` first); an empty string unassigns.

## Parents gate children

- A child with open parents waits in `todo`; the dispatcher promotes it to `ready` when
  every parent is `done`/`archived`.
- `kanban_create_task(parents=[...])` declares dependencies at creation; `kanban_link`
  adds them later (it reports `gated: true` and records a `dependency_wait` event when it
  demotes a ready child). `kanban_unlink` removes a dependency; the child may become ready
  immediately.
- Linking a *running* child is rejected — a link cannot gate work already claimed. The one
  exception: an active worker linking its own card immediately before a dependency-block
  handoff.
- `kanban_complete` on a parent releases its children; `kanban_reopen` on a done parent
  re-gates them and stops their running workers.

## Support cards

A worker blocked on `t_parent` that files a support card must **not**
`kanban_link(t_parent, t_support)`: the link gates the support card behind the very card it
exists to unblock, and neither ever runs. Reference the parent id in the support card's
body instead, and block your own card with a specific reason.

## Do not busy-wait

If you depend on another card, `kanban_block(reason=...)` with a one-sentence ask — the
dispatcher respawns you when it is unblocked. Do not poll in a loop; keep working on
anything else you can finish.