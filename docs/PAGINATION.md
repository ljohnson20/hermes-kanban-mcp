# Proposal: true pagination for Kanban task lists (upstream-ready)

Status: proposal — not implemented. Needs a Hermes dashboard API change first.

## Current state

- `GET /board` (Hermes `plugins/kanban/dashboard/plugin_api.py`) returns the **whole board**
  grouped by status column: `{"columns": [{"name", "tasks": [...]}], ...}`. There is no
  `offset`, `limit`, cursor or search parameter on it.
- `kanban_list` in this server fetches that snapshot, filters client-side
  (`status`, `assignee`, `tenant`, and since v0.3 `search` on titles and `skip`/`limit`
  paging), then truncates to `limit` (1–200, default 50) with `truncated`/`total_matching`
  metadata.
- Consequence: on a large board every `kanban_list` call transfers and parses the full board,
  even when the agent wants five rows. `skip` pages correctly but re-fetches everything per
  page. This is fine for boards in the hundreds of tasks; it degrades past that.

## Why it cannot be fixed in this repo alone

Pagination has to happen where the rows live. The dashboard router owns the query
(`kanban_db`), so an offset/cursor must be applied there (or a new list route added); an MCP
client cannot page a response that is always sent whole. Per the project constraint "use the
supported dashboard API only", the server-side change belongs upstream in hermes-agent.

## Proposed Hermes-side change (small, backward compatible)

Add optional query parameters to `GET /board`:

- `limit: int | None` — cap tasks returned **per column** (or globally across columns in
  dispatch order; per-column is simpler to implement and to reason about).
- `offset: int | None` — skip the first N matching tasks in the same ordering.
- Optionally `q: str | None` — case-insensitive substring match on task titles, applied
  server-side.

Defaults unchanged (no parameters = today's whole-board response), so the dashboard UI, the
agent toolset and this MCP server keep working untouched. The existing `tenant`,
`include_archived`, `workflow_template_id` and `current_step_key` filters compose with it.

Sketch (router level, ordering by the existing column/dispatch order):

```python
@router.get("/board")
def get_board(board: ..., tenant: ..., include_archived: ..., ...):
    ...  # existing query
    columns = [...]  # as today
    if limit is not None or offset is not None:
        columns = [
            {**c, "tasks": c["tasks"][offset or 0 : (offset or 0) + limit] if limit is not None
             else c["tasks"][offset or 0 :]}
            for c in columns
        ]
    return {"columns": columns, ..., "page": {"limit": limit, "offset": offset or 0}}
```

(Exact shape is for the Hermes maintainer; the contract this repo needs is: bounded response,
stable ordering, and enough metadata to know when to stop.)

## Proposed MCP-side follow-up (after the Hermes change lands)

- Pass `limit`/`offset`/`q` through from `kanban_list` when the server reports support
  (feature-detect via a probe request or a version gate), keeping today's client-side
  filtering as the fallback.
- Expose `next_cursor`/`has_more` so agents can page without guessing.
- Document the race: a cursor over a mutating board can shift between pages; `total_matching`
  stays authoritative for "how many exist".

## Interim (already shipped in this PR)

- `kanban_list(skip=..., search=...)`: client-side paging and title-substring filtering over
  the fetched snapshot. Bounded, no API change, honest `truncated` metadata.

## Acceptance criteria for the eventual implementation

1. `GET /board` with no new parameters returns byte-identical shape to today (regression test).
2. `limit`/`offset` bound the response and compose with `tenant`/`include_archived`.
3. Ordering is stable across calls on an unchanged board.
4. `kanban_list` uses them when available and falls back to client-side paging otherwise.
5. Coverage test updated: the new parameters appear in the wrapped route's param list.