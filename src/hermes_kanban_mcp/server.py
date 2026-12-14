"""MCP server exposing a deliberately small slice of the Hermes Kanban API.

Exposed: list, show, create (always into ``triage``), comment, unblock.
Deliberately NOT exposed: complete, review verdicts (approve / reject / reopen),
assignment, archive, delete, dispatch — anything that decides a task's outcome.
"""

from __future__ import annotations

import argparse
import os
from typing import Annotated, Any, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from hermes_kanban_mcp import __version__
from hermes_kanban_mcp.client import HermesClient, HermesError

# Mirrors hermes_cli.kanban_workflow.DEFAULT_WORKFLOW column keys + ARCHIVED.
TaskStatus = Literal["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done", "archived"]

LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 200
SHOW_MAX_EVENTS = 50
# Statuses kanban_db.unblock_task accepts. PATCH status=ready from any OTHER status
# does something else entirely (review -> reopen verdict, running -> kill the worker),
# so the unblock tool refuses those up front.
UNBLOCKABLE = frozenset({"blocked", "scheduled"})

TOOL_NAMES = ("kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock")

BoardArg = Annotated[Optional[str], Field(
    description="Kanban board slug. Omit to use the server's configured default board "
                "(HERMES_BOARD) or, failing that, Hermes' active board.")]


def _compact(task: dict[str, Any]) -> dict[str, Any]:
    """Row shape for list results: enough to route on, nothing bulky."""
    row = {k: task.get(k) for k in (
        "id", "title", "status", "assignee", "priority", "tenant", "created_by",
        "created_at", "started_at", "completed_at", "block_kind", "scheduled_until")}
    if "link_counts" in task:
        row["link_counts"] = task["link_counts"]
    if "comment_count" in task:
        row["comment_count"] = task["comment_count"]
    if task.get("progress"):
        row["progress"] = task["progress"]
    if task.get("warnings"):
        row["warnings"] = task["warnings"]
    return row


def _error(exc: HermesError) -> ToolError:
    return ToolError(str(exc))


def build_server(client: HermesClient, *, default_author: Optional[str] = None) -> MCPServer:
    mcp = MCPServer(
        "hermes-kanban",
        instructions=(
            "Tools for a Hermes Agent Kanban board. You can discover tasks (kanban_list), read one "
            "(kanban_show), file new work into the Triage column (kanban_create), leave durable notes "
            "(kanban_comment) and unblock blocked/scheduled tasks (kanban_unblock). You cannot complete "
            "tasks or give review verdicts through this server."
        ),
        version=__version__,
    )

    @mcp.tool()
    async def kanban_list(
        status: Annotated[Optional[TaskStatus], Field(description="Only tasks in this status.")] = None,
        assignee: Annotated[Optional[str], Field(description="Only tasks assigned to this profile.")] = None,
        tenant: Annotated[Optional[str], Field(description="Only tasks in this tenant/project namespace.")] = None,
        include_archived: Annotated[bool, Field(description="Include archived tasks.")] = False,
        limit: Annotated[int, Field(ge=1, le=LIST_MAX_LIMIT, description="Maximum rows to return.")] = LIST_DEFAULT_LIMIT,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """List Kanban task summaries (id, title, status, assignee, priority, link/comment counts) so you
        can discover task ids. Rows come back in board column order (triage → done); within a queue
        column, in dispatch order. Bounded by `limit`, with truncation metadata."""
        try:
            data = await client.get_board(
                board=board, tenant=tenant,
                include_archived=include_archived or status == "archived")
        except HermesError as exc:
            raise _error(exc)
        rows: list[dict[str, Any]] = []
        for column in data.get("columns", []):
            col = column.get("name")
            if status and col != status:
                continue
            for task in column.get("tasks", []):
                if assignee and task.get("assignee") != assignee:
                    continue
                row = _compact(task)
                row["status"] = task.get("status") or col
                rows.append(row)
        total = len(rows)
        return {"tasks": rows[:limit], "returned": min(total, limit), "total_matching": total,
                "truncated": total > limit, "limit": limit}

    @mcp.tool()
    async def kanban_show(
        task_id: Annotated[str, Field(description="Task id (use kanban_list to discover ids).")],
        include_heartbeats: Annotated[bool, Field(description="Keep worker heartbeat events (noisy).")] = False,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Read a task's full state: title, body, status, assignee, latest summary, comments,
        recent events, runs (attempts), parent/child links and child results."""
        try:
            data = await client.get_task(task_id, board=board)
        except HermesError as exc:
            raise _error(exc)
        events = data.get("events") or []
        if not include_heartbeats:
            events = [e for e in events if e.get("kind") != "heartbeat"]
        dropped = max(0, len(events) - SHOW_MAX_EVENTS)
        data["events"] = events[-SHOW_MAX_EVENTS:]
        if dropped:
            data["events_truncated"] = dropped
        return data

    @mcp.tool()
    async def kanban_create(
        title: Annotated[str, Field(min_length=1, description="Short task title.")],
        body: Annotated[Optional[str], Field(description="Opening post: problem, context, constraints, "
                                                         "acceptance criteria, links.")] = None,
        priority: Annotated[int, Field(description="Dispatcher tiebreaker; higher is picked sooner.")] = 0,
        tenant: Annotated[Optional[str], Field(description="Optional tenant/project namespace.")] = None,
        idempotency_key: Annotated[Optional[str], Field(
            description="If a non-archived task with this key exists, its id is returned instead of "
                        "creating a duplicate. Use for retry-safe automation.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """File a new task into the Triage column. Triage tasks are not dispatched; a specifier/
        orchestrator (or a human) fleshes them out and routes them. Assignment is intentionally not
        available here."""
        if not title.strip():
            raise ToolError("title cannot be empty")
        payload: dict[str, Any] = {"title": title.strip(), "priority": int(priority), "triage": True}
        if body is not None:
            payload["body"] = body
        if tenant:
            payload["tenant"] = tenant
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        try:
            data = await client.create_task(payload, board=board)
        except HermesError as exc:
            raise _error(exc)
        task = data.get("task") or {}
        out: dict[str, Any] = {"task_id": task.get("id"), "status": task.get("status"), "task": task}
        if data.get("warning"):
            out["warning"] = data["warning"]
        return out

    @mcp.tool()
    async def kanban_comment(
        task_id: Annotated[str, Field(description="Task id to comment on.")],
        body: Annotated[str, Field(min_length=1, description="Markdown comment body.")],
        author: Annotated[Optional[str], Field(
            description="Who is commenting (e.g. your agent name). Hermes overrides this with the "
                        "signed-in identity when the dashboard uses a personal login.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Append a durable comment to a task's thread (questions, findings, rationale). Assigned
        workers read the thread as part of their context."""
        if not body.strip():
            raise ToolError("body cannot be empty")
        try:
            await client.add_comment(task_id, body, author=(author or default_author), board=board)
        except HermesError as exc:
            raise _error(exc)
        return {"ok": True, "task_id": task_id}

    @mcp.tool()
    async def kanban_unblock(
        task_id: Annotated[str, Field(description="Id of a task currently in 'blocked' or 'scheduled'.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Unblock a blocked (or scheduled) task. It resumes where it left off: 'ready' when all parents
        are done, 'todo' while a parent is still open, or 'review' if it was blocked mid-review. Refuses
        any task that is not blocked/scheduled."""
        try:
            current = (await client.get_task(task_id, board=board)).get("task") or {}
        except HermesError as exc:
            raise _error(exc)
        previous = current.get("status")
        if previous not in UNBLOCKABLE:
            raise ToolError(
                f"task {task_id} is {previous!r}, not blocked or scheduled; nothing to unblock")
        try:
            data = await client.patch_task(task_id, {"status": "ready"}, board=board)
        except HermesError as exc:
            raise _error(exc)
        task = data.get("task") or {}
        return {"ok": True, "task_id": task_id, "previous_status": previous,
                "status": task.get("status"), "task": _compact(task) if task else None}

    return mcp


def main(argv: Optional[list[str]] = None) -> None:
    env = os.environ
    p = argparse.ArgumentParser(prog="hermes-kanban-mcp", description=__doc__)
    p.add_argument("--hermes-url", default=env.get("HERMES_URL"),
                   help="Hermes dashboard base URL, e.g. http://hermes.lan:9120 (env HERMES_URL)")
    p.add_argument("--board", default=env.get("HERMES_BOARD"),
                   help="Default board slug (env HERMES_BOARD)")
    p.add_argument("--author", default=env.get("HERMES_KANBAN_MCP_AUTHOR", "hermes-kanban-mcp"),
                   help="Default comment author (env HERMES_KANBAN_MCP_AUTHOR)")
    p.add_argument("--timeout", type=float, default=float(env.get("HERMES_TIMEOUT", "30")),
                   help="HTTP timeout in seconds (env HERMES_TIMEOUT)")
    p.add_argument("--transport", choices=["stdio", "streamable-http", "sse"],
                   default=env.get("MCP_TRANSPORT", "stdio"), help="MCP transport (env MCP_TRANSPORT)")
    p.add_argument("--host", default=env.get("MCP_HOST", "127.0.0.1"),
                   help="Bind host for HTTP transports (env MCP_HOST)")
    p.add_argument("--port", type=int, default=int(env.get("MCP_PORT", "8000")),
                   help="Bind port for HTTP transports (env MCP_PORT)")
    args = p.parse_args(argv)
    if not args.hermes_url:
        p.error("Hermes URL is required: set HERMES_URL or pass --hermes-url")

    # The token is env-only so it never shows up in a process listing.
    client = HermesClient(args.hermes_url, token=env.get("HERMES_TOKEN") or None,
                          default_board=args.board, timeout=args.timeout)
    server = build_server(client, default_author=args.author)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run(args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
