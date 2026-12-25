"""MCP server for the Hermes Agent Kanban dashboard API.

Every agent-facing route of ``plugins/kanban/dashboard/plugin_api.py`` is reachable through a tool.
Left out on purpose (see ``EXCLUDED_ROUTES``): the ``/events`` WebSocket, and the admin writes
(board create/update/delete/switch/export/import, profile descriptions, orchestration settings);
their read-only counterparts are included. Tools are split one
per *verb* rather than one generic "update" tool, so each capability can be switched on or off on
its own in MCPHub / Claude, and each carries MCP annotations (``readOnlyHint``,
``destructiveHint``, ``idempotentHint``) for annotation-based filtering.

The server itself can also be narrowed with ``HERMES_KANBAN_TOOLS`` / ``HERMES_KANBAN_EXCLUDE_TOOLS``
(names, globs, or the presets ``@core``, ``@readonly``, ``@all``).
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import os
import sys
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, Iterable, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from hermes_kanban_mcp import __version__
from hermes_kanban_mcp.client import HermesClient, HermesError, seg

# Mirrors hermes_cli.kanban_workflow.DEFAULT_WORKFLOW column keys + ARCHIVED.
TaskStatus = Literal["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done", "archived"]
MoveTarget = Literal["triage", "todo", "ready"]
BulkStatus = Literal["triage", "todo", "scheduled", "ready", "blocked", "review", "done"]
Severity = Literal["warning", "error", "critical"]

LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 200
SHOW_MAX_EVENTS = 50
# Compact-by-default caps for the show payload's bulky sections (comments, runs, child
# results, linked tasks). Opt-in `expand` returns a section uncapped. Mirrors SHOW_MAX_EVENTS.
SHOW_MAX_SECTION = 50
SHOW_EXPANDABLE = ("comments", "runs", "child_results", "link_tasks")
ATTACHMENT_DEFAULT_MAX_BYTES = 1_000_000
ATTACHMENT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_LLM_TIMEOUT = 180.0
# Statuses kanban_db.unblock_task accepts. PATCH status=ready from any OTHER status
# does something else entirely (review -> reopen verdict, running -> kill the worker),
# so the unblock tool refuses those up front.
UNBLOCKABLE = frozenset({"blocked", "scheduled"})
# Reopening these re-gates descendants and can stop their workers: kanban_reopen only.
REOPENABLE = frozenset({"done", "archived"})

# The original v0.1 surface: discover, read, file into triage, comment, unblock.
CORE_TOOLS = ("kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock")
# Kept for backwards compatibility with code that imported it.
TOOL_NAMES = CORE_TOOLS

# Routes deliberately not wrapped by any tool, with the reason (checked by tests/test_coverage.py).
_ADMIN = "Hermes administration, not agent work: use the dashboard (or the hermes CLI)"
EXCLUDED_ROUTES: dict[tuple[str, str], str] = {
    ("WEBSOCKET", "/events"): "live event stream; MCP tools are request/response "
                              "(kanban_show returns a task's events)",
    ("POST", "/boards"): _ADMIN,
    ("PATCH", "/boards/{slug}"): _ADMIN,
    ("DELETE", "/boards/{slug}"): _ADMIN + "; can hard-delete a whole board",
    ("POST", "/boards/{slug}/switch"): _ADMIN + "; changes the active board for every client",
    ("POST", "/boards/{slug}/export"): _ADMIN + "; writes files on the Hermes host",
    ("POST", "/boards/import"): _ADMIN + "; reads files on the Hermes host",
    ("PATCH", "/profiles/{profile_name}"): _ADMIN + "; rewrites the descriptions routing depends on",
    ("POST", "/profiles/{profile_name}/describe-auto"): _ADMIN,
    ("PUT", "/orchestration"): _ADMIN + "; rewrites config.yaml",
}

BoardArg = Annotated[Optional[str], Field(
    description="Kanban board slug. Omit to use the server's configured default board "
                "(HERMES_BOARD) or, failing that, Hermes' active board.")]
TaskId = Annotated[str, Field(description="Task id (use kanban_list to discover ids).")]


# Bulk-operation policy: which per-verb tools each bulk field duplicates. In strict mode
# (HERMES_KANBAN_BULK_STRICT) a bulk call is rejected when none of the mapped tools is enabled.
# `ready` is special: from review it reopens (kanban_reopen_review), from running it reclaims
# (kanban_reclaim), otherwise it moves (kanban_move) — any one of them satisfies the check.
_BULK_STATUS_TOOLS: dict[str, tuple[str, ...]] = {
    "done": ("kanban_complete",),
    "review": ("kanban_request_review",),
    "blocked": ("kanban_block",),
    "scheduled": ("kanban_schedule",),
    "triage": ("kanban_move",),
    "todo": ("kanban_move",),
    "ready": ("kanban_move", "kanban_reopen_review", "kanban_reclaim"),
}
_BULK_FIELD_TOOLS: dict[str, tuple[str, ...]] = {
    "archive": ("kanban_archive",),
    "assignee": ("kanban_assign",),
    "reclaim_first": ("kanban_reclaim", "kanban_terminate_run"),
    "priority": ("kanban_edit",),
    "model_override": ("kanban_edit",),
    "provider_override": ("kanban_edit",),
    "reasoning_effort": ("kanban_edit",),
    "clear_model_override": ("kanban_edit",),
    "clear_reasoning_effort": ("kanban_edit",),
}


def _bulk_policy_violations(payload: dict[str, Any], selected: Iterable[str]) -> list[str]:
    """Per-verb tools a bulk payload needs that are not in ``selected`` (strict mode)."""
    chosen = set(selected)
    violations: list[str] = []
    status = payload.get("status")
    if status:
        allowed = _BULK_STATUS_TOOLS.get(str(status), ())
        if not any(t in chosen for t in allowed):
            violations.append(f"status={status!r} needs one of {', '.join(sorted(allowed))}")
    for field, allowed in _BULK_FIELD_TOOLS.items():
        value = payload.get(field)
        if value is None or value is False:
            continue
        if not any(t in chosen for t in allowed):
            violations.append(f"{field}={value!r} needs {', '.join(sorted(allowed))}")
    return violations


@dataclass(frozen=True)
class ToolSpec:
    name: str
    read_only: bool
    destructive: bool
    idempotent: bool
    routes: tuple[tuple[str, str], ...]
    llm: bool = False


@dataclass
class _Registry:
    specs: dict[str, ToolSpec] = field(default_factory=dict)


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


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


INSTRUCTIONS = (
    "Tools for a Hermes Agent Kanban board. Some may be disabled by the operator.\n"
    "- Discover/read: kanban_list (ids + status), kanban_show (full task), kanban_task_log, kanban_stats, "
    "kanban_diagnostics, kanban_assignees, kanban_list_boards.\n"
    "- File work: kanban_create (always into Triage, safest) or kanban_create_task (full options; an "
    "assigned non-triage task can be dispatched to a worker immediately).\n"
    "- Collaborate: kanban_comment, kanban_link / kanban_unlink, attachments.\n"
    "- Move work: kanban_unblock, kanban_block, kanban_schedule, kanban_move, kanban_assign, "
    "kanban_request_review.\n"
    "- Outcome decisions (only when you are entitled to make them): kanban_complete, "
    "kanban_reopen_review, kanban_reopen, kanban_archive, kanban_delete.\n"
    "- Worker control: kanban_reclaim, kanban_terminate_run, kanban_dispatch.\n"
    "Each status change has its own tool; there is no generic status setter. Every task-scoped tool "
    "takes an optional `board`."
)


def build_server(
    client: HermesClient,
    *,
    default_author: Optional[str] = None,
    llm_timeout: float = DEFAULT_LLM_TIMEOUT,
    enabled: Optional[Iterable[str]] = None,
    disabled: Optional[Iterable[str]] = None,
    bulk_strict: bool = False,
) -> MCPServer:
    """Build the server. ``enabled`` / ``disabled`` take tool names, fnmatch globs, or the presets
    ``@core`` (the original five), ``@readonly`` (tools that change nothing) and ``@all``.
    ``bulk_strict`` makes kanban_bulk_update reject operations whose per-verb tool is disabled
    (env HERMES_KANBAN_BULK_STRICT); default off keeps the documented bulk bypass."""
    mcp = MCPServer("hermes-kanban", instructions=INSTRUCTIONS, version=__version__)
    reg = _Registry()
    selected_holder: set[str] = set()  # filled after tool selection; read by the bulk strict check

    def tool(*routes: tuple[str, str], read_only: bool = False, destructive: bool = False,
             idempotent: bool = False, llm: bool = False) -> Callable:
        def deco(fn: Callable) -> Callable:
            reg.specs[fn.__name__] = ToolSpec(fn.__name__, read_only, destructive, idempotent, routes, llm)
            ann = ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=(destructive if not read_only else False),
                idempotent_hint=(True if read_only else idempotent),
                open_world_hint=False)
            return mcp.tool(annotations=ann)(fn)
        return deco

    async def api(method: str, path: str, **kw: Any) -> Any:
        try:
            return await client.request(method, path, **kw)
        except HermesError as exc:
            raise ToolError(str(exc))

    async def current_status(task_id: str, board: Optional[str]) -> str:
        data = await api("GET", f"/tasks/{seg(task_id, 'task_id')}", board=board)
        return (data.get("task") or {}).get("status")

    async def patch(task_id: str, payload: dict[str, Any], board: Optional[str]) -> dict[str, Any]:
        return await api("PATCH", f"/tasks/{seg(task_id, 'task_id')}", board=board, json=payload)

    async def refuse_running(task_id: str, board: Optional[str], verb: str) -> str:
        previous = await current_status(task_id, board)
        if previous == "running":
            raise ToolError(f"task {task_id} is running; {verb} would end the live run. Stop the worker "
                            f"first with kanban_reclaim (it returns the task to ready), then retry")
        return previous

    def task_result(task_id: str, data: dict[str, Any], **extra: Any) -> dict[str, Any]:
        task = data.get("task") or {}
        return {"ok": True, "task_id": task_id, **extra, "status": task.get("status"),
                "task": _compact(task) if task else None}

    # ===================================================================================
    # Core five (unchanged since v0.1)
    # ===================================================================================

    @tool(("GET", "/board"), read_only=True)
    async def kanban_list(
        status: Annotated[Optional[TaskStatus], Field(description="Only tasks in this status.")] = None,
        assignee: Annotated[Optional[str], Field(description="Only tasks assigned to this profile.")] = None,
        tenant: Annotated[Optional[str], Field(description="Only tasks in this tenant/project namespace.")] = None,
        include_archived: Annotated[bool, Field(description="Include archived tasks.")] = False,
        limit: Annotated[int, Field(ge=1, le=LIST_MAX_LIMIT, description="Maximum rows to return.")] = LIST_DEFAULT_LIMIT,
        skip: Annotated[int, Field(ge=0, description="Client-side offset into the filtered rows "
                                                     "(page through large boards; the board snapshot "
                                                     "is fetched whole — see docs/PAGINATION.md).")] = 0,
        search: Annotated[Optional[str], Field(
            description="Client-side case-insensitive substring filter on task titles (Hermes' "
                        "/board has no server-side search).")] = None,
        workflow_template_id: Annotated[Optional[str], Field(
            description="Only tasks using this workflow template id.")] = None,
        current_step_key: Annotated[Optional[str], Field(
            description="Only tasks at this workflow step key.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """List Kanban task summaries (id, title, status, assignee, priority, link/comment counts) so you
        can discover task ids. Rows come back in board column order (triage → done); within a queue
        column, in dispatch order. Bounded by `limit`, with truncation metadata; `skip`/`search`
        filter client-side."""
        params: dict[str, Any] = {"tenant": tenant, "workflow_template_id": workflow_template_id,
                                  "current_step_key": current_step_key}
        if include_archived or status == "archived":
            params["include_archived"] = "true"
        data = await api("GET", "/board", board=board, params=params)
        needle = (search or "").strip().lower()
        rows: list[dict[str, Any]] = []
        for column in data.get("columns", []):
            col = column.get("name")
            if status and col != status:
                continue
            for task in column.get("tasks", []):
                if assignee and task.get("assignee") != assignee:
                    continue
                if needle and needle not in (task.get("title") or "").lower():
                    continue
                row = _compact(task)
                row["status"] = task.get("status") or col
                rows.append(row)
        total = len(rows)
        page = rows[skip:skip + limit]
        return {"tasks": page, "returned": len(page), "total_matching": total,
                "truncated": total > skip + len(page), "limit": limit, "skip": skip}

    @tool(("GET", "/tasks/{task_id}"), read_only=True)
    async def kanban_show(
        task_id: TaskId,
        include_heartbeats: Annotated[bool, Field(description="Keep worker heartbeat events (noisy).")] = False,
        run_state_type: Annotated[Optional[Literal["status", "outcome"]], Field(
            description="With run_state_name: filter runs by their 'status' or 'outcome' column.")] = None,
        run_state_name: Annotated[Optional[str], Field(
            description="With run_state_type: exact value to match, e.g. 'reclaimed'.")] = None,
        expand: Annotated[Optional[list[Literal["comments", "runs", "child_results", "link_tasks"]]], Field(
            description="Sections to return uncapped. By default comments, runs, child_results and "
                        "link_tasks are capped at 50 items (most recent kept) with a "
                        "<section>_truncated count, keeping the response small for agents.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Read a task's state: title, body, status, assignee, latest summary, comments,
        recent events, attachments, runs (attempts), parent/child links and child results.
        Bulky sections are compact by default (see `expand`)."""
        if (run_state_type is None) != (run_state_name is None):
            raise ToolError("run_state_type and run_state_name must be passed together")
        data = await api("GET", f"/tasks/{seg(task_id, 'task_id')}", board=board,
                         params={"run_state_type": run_state_type, "run_state_name": run_state_name})
        events = data.get("events") or []
        if not include_heartbeats:
            events = [e for e in events if e.get("kind") != "heartbeat"]
        dropped = max(0, len(events) - SHOW_MAX_EVENTS)
        data["events"] = events[-SHOW_MAX_EVENTS:]
        if dropped:
            data["events_truncated"] = dropped
        for section in SHOW_EXPANDABLE:
            items = data.get(section)
            if not isinstance(items, list) or section in (expand or ()):
                continue
            if len(items) > SHOW_MAX_SECTION:
                data[section] = items[-SHOW_MAX_SECTION:]  # keep the most recent entries
                data[f"{section}_truncated"] = len(items) - SHOW_MAX_SECTION
        return data

    @tool(("POST", "/tasks"))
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
        orchestrator (or a human) fleshes them out and routes them. This tool cannot assign or
        dispatch; use kanban_create_task for that."""
        if not title.strip():
            raise ToolError("title cannot be empty")
        payload: dict[str, Any] = {"title": title.strip(), "priority": int(priority), "triage": True}
        if body is not None:
            payload["body"] = body
        if tenant:
            payload["tenant"] = tenant
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        data = await api("POST", "/tasks", board=board, json=payload)
        task = data.get("task") or {}
        out: dict[str, Any] = {"task_id": task.get("id"), "status": task.get("status"), "task": task}
        if data.get("warning"):
            out["warning"] = data["warning"]
        return out

    @tool(("POST", "/tasks/{task_id}/comments"))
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
        await api("POST", f"/tasks/{seg(task_id, 'task_id')}/comments", board=board,
                  json=_drop_none({"body": body, "author": author or default_author}))
        return {"ok": True, "task_id": task_id}

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_unblock(
        task_id: Annotated[str, Field(description="Id of a task currently in 'blocked' or 'scheduled'.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Unblock a blocked (or scheduled) task. It resumes where it left off: 'ready' when all parents
        are done, 'todo' while a parent is still open, or 'review' if it was blocked mid-review. Refuses
        any task that is not blocked/scheduled."""
        previous = await current_status(task_id, board)
        if previous not in UNBLOCKABLE:
            raise ToolError(f"task {task_id} is {previous!r}, not blocked or scheduled; nothing to unblock")
        data = await patch(task_id, {"status": "ready"}, board)
        return task_result(task_id, data, previous_status=previous)

    # ===================================================================================
    # Task creation / editing
    # ===================================================================================

    @tool(("POST", "/tasks"))
    async def kanban_create_task(
        title: Annotated[str, Field(min_length=1, description="Short task title.")],
        body: Annotated[Optional[str], Field(description="Task description / opening post.")] = None,
        assignee: Annotated[Optional[str], Field(
            description="Profile to assign. An assigned task that is not triage/blocked by parents lands "
                        "in 'ready' and can be dispatched to a worker right away.")] = None,
        triage: Annotated[bool, Field(description="File into Triage instead of the work queue.")] = False,
        parents: Annotated[Optional[list[str]], Field(
            description="Parent task ids this task depends on (it waits in 'todo' until they are done).")] = None,
        priority: Annotated[int, Field(description="Dispatcher tiebreaker; higher is picked sooner.")] = 0,
        tenant: Annotated[Optional[str], Field(description="Tenant/project namespace.")] = None,
        workspace_kind: Annotated[Optional[str], Field(
            description="Workspace kind, e.g. 'scratch', 'dir', 'worktree'. Omit for the board default.")] = None,
        workspace_path: Annotated[Optional[str], Field(description="Workspace path for 'dir'/'worktree'.")] = None,
        skills: Annotated[Optional[list[str]], Field(description="Skills to load for the worker.")] = None,
        max_runtime_seconds: Annotated[Optional[int], Field(ge=1, description="Per-run runtime cap.")] = None,
        goal_mode: Annotated[bool, Field(description="Run the worker in goal mode.")] = False,
        goal_max_turns: Annotated[Optional[int], Field(ge=1, description="Turn cap for goal mode.")] = None,
        model_override: Annotated[Optional[str], Field(description="Model to use instead of the profile's.")] = None,
        provider_override: Annotated[Optional[str], Field(description="Provider for model_override.")] = None,
        reasoning_effort: Annotated[Optional[str], Field(
            description="Reasoning effort (e.g. none, minimal, low, medium, high); omit to inherit.")] = None,
        project_id: Annotated[Optional[str], Field(description="Project id; omit to inherit the board's.")] = None,
        idempotency_key: Annotated[Optional[str], Field(
            description="Returns the existing task's id instead of creating a duplicate.")] = None,
        completion_contract: Annotated[Optional[str], Field(
            description="Publication gate for the task: 'local-only' (default when omitted), an "
                        "'OWNER/REPO', or an exact GitHub PR URL. Requires a Hermes whose dashboard "
                        "CreateTaskBody accepts it; older Hermes ignores the field and the task stays "
                        "local-only.")] = None,
        initial_status: Annotated[Optional[Literal["running", "blocked"]], Field(
            description="Park the new task at creation instead of the derived status: 'blocked' waits "
                        "for human ops, 'running' claims immediately. Older Hermes ignores the field.")] = None,
        max_retries: Annotated[Optional[int], Field(
            ge=0, description="Failure budget before the task blocks (Hermes default applies when "
                              "omitted). Older Hermes ignores the field.")] = None,
        branch_name: Annotated[Optional[str], Field(
            description="Git branch for a 'worktree' workspace (only valid with workspace_kind="
                        "'worktree'). Older Hermes ignores the field.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Create a task with every option Hermes supports (assignee, parents, workspace, model
        overrides, ...). For a safe 'just file it' create, use kanban_create."""
        if not title.strip():
            raise ToolError("title cannot be empty")
        if branch_name is not None and workspace_kind != "worktree":
            raise ToolError("branch_name is only valid with workspace_kind='worktree'")
        payload = _drop_none({
            "title": title.strip(), "body": body, "assignee": assignee, "triage": triage,
            "parents": parents, "priority": int(priority), "tenant": tenant,
            "workspace_kind": workspace_kind, "workspace_path": workspace_path, "skills": skills,
            "max_runtime_seconds": max_runtime_seconds, "goal_mode": goal_mode,
            "goal_max_turns": goal_max_turns, "model_override": model_override,
            "provider_override": provider_override, "reasoning_effort": reasoning_effort,
            "project_id": project_id, "idempotency_key": idempotency_key,
            "completion_contract": completion_contract, "initial_status": initial_status,
            "max_retries": max_retries, "branch_name": branch_name})
        data = await api("POST", "/tasks", board=board, json=payload)
        task = data.get("task") or {}
        out: dict[str, Any] = {"task_id": task.get("id"), "status": task.get("status"), "task": task}
        if data.get("warning"):
            out["warning"] = data["warning"]
        return out

    @tool(("PATCH", "/tasks/{task_id}"), idempotent=True)
    async def kanban_edit(
        task_id: TaskId,
        title: Annotated[Optional[str], Field(description="New title.")] = None,
        body: Annotated[Optional[str], Field(description="New body (replaces the old one).")] = None,
        priority: Annotated[Optional[int], Field(description="New priority.")] = None,
        model_override: Annotated[Optional[str], Field(description="Set a per-task model override.")] = None,
        provider_override: Annotated[Optional[str], Field(description="Provider for model_override.")] = None,
        clear_model_override: Annotated[bool, Field(description="Remove the model override.")] = False,
        reasoning_effort: Annotated[Optional[str], Field(description="Set the reasoning effort.")] = None,
        clear_reasoning_effort: Annotated[bool, Field(description="Inherit the profile's effort again.")] = False,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Edit a task's content and settings (title, body, priority, model/reasoning overrides).
        Does not change status or assignee; those have their own tools."""
        payload = _drop_none({
            "title": title, "body": body, "priority": priority, "model_override": model_override,
            "provider_override": provider_override, "reasoning_effort": reasoning_effort})
        if clear_model_override:
            payload["clear_model_override"] = True
        if clear_reasoning_effort:
            payload["clear_reasoning_effort"] = True
        if not payload:
            raise ToolError("nothing to change: pass at least one field")
        if title is not None and not title.strip():
            raise ToolError("title cannot be empty")
        return task_result(task_id, await patch(task_id, payload, board))

    @tool(("POST", "/tasks/{task_id}/reassign"), idempotent=True)
    async def kanban_assign(
        task_id: TaskId,
        profile: Annotated[str, Field(description="Profile to assign; empty string unassigns.")],
        reason: Annotated[Optional[str], Field(description="Why (recorded on the task).")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Assign (or unassign) a task's profile. Refused while the task is running; release the
        worker first with kanban_reclaim."""
        data = await api("POST", f"/tasks/{seg(task_id, 'task_id')}/reassign", board=board,
                         json=_drop_none({"profile": profile, "reclaim_first": False, "reason": reason}))
        return {"ok": True, "task_id": task_id, "assignee": data.get("assignee")}

    @tool(("DELETE", "/tasks/{task_id}"), destructive=True)
    async def kanban_delete(task_id: TaskId, board: BoardArg = None) -> dict[str, Any]:
        """Permanently delete a task (no undo). Prefer kanban_archive to just hide it."""
        return await api("DELETE", f"/tasks/{seg(task_id, 'task_id')}", board=board)

    # ===================================================================================
    # Status verbs (one tool each so each can be enabled on its own)
    # ===================================================================================

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True)
    async def kanban_complete(
        task_id: TaskId,
        result: Annotated[Optional[str], Field(description="Final result text stored on the task.")] = None,
        summary: Annotated[Optional[str], Field(description="Handoff summary for downstream tasks.")] = None,
        metadata: Annotated[Optional[dict[str, Any]], Field(description="Structured handoff metadata.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Mark a task done (also how a review is approved). Overrides a live worker's claim, like the
        dashboard does. Refused while a parent is still open. Children waiting on it may start."""
        previous = await current_status(task_id, board)
        data = await patch(task_id, _drop_none(
            {"status": "done", "result": result, "summary": summary, "metadata": metadata}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_request_review(
        task_id: TaskId,
        summary: Annotated[Optional[str], Field(description="What was done and what to check.")] = None,
        reviewer: Annotated[Optional[str], Field(description="Profile to route the review to.")] = None,
        metadata: Annotated[Optional[dict[str, Any]], Field(description="Structured handoff metadata.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Send a 'ready' task to the Review column (optionally to a specific reviewer profile).
        Refuses running tasks: stop the worker with kanban_reclaim first."""
        previous = await refuse_running(task_id, board, "requesting review")
        data = await patch(task_id, _drop_none(
            {"status": "review", "summary": summary, "metadata": metadata, "assignee": reviewer}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True)
    async def kanban_reopen_review(
        task_id: Annotated[str, Field(description="Id of a task currently in 'review'.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Reject a review: send a task in 'review' back for more work (ready, or todo while a parent
        is open). Add a kanban_comment explaining what to fix. Refuses tasks not in review."""
        previous = await current_status(task_id, board)
        if previous != "review":
            raise ToolError(f"task {task_id} is {previous!r}, not in review")
        return task_result(task_id, await patch(task_id, {"status": "ready"}, board), previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_block(
        task_id: TaskId,
        reason: Annotated[Optional[str], Field(description="Why it is blocked / what it needs.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Block a 'ready' task (Hermes allows nothing else here). Refuses running tasks: stop the
        worker with kanban_reclaim first. Undo with kanban_unblock."""
        previous = await refuse_running(task_id, board, "blocking")
        data = await patch(task_id, _drop_none({"status": "blocked", "block_reason": reason}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_schedule(
        task_id: TaskId,
        reason: Annotated[Optional[str], Field(description="What it is waiting for.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Park a todo/ready/blocked task in 'scheduled' (waiting on time or an external event).
        Refuses running tasks: stop the worker with kanban_reclaim first. Resume with kanban_unblock."""
        previous = await refuse_running(task_id, board, "scheduling")
        data = await patch(task_id, _drop_none({"status": "scheduled", "block_reason": reason}), board)
        return task_result(task_id, data, previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"))
    async def kanban_move(
        task_id: TaskId,
        to: Annotated[MoveTarget, Field(description="Target column: triage, todo or ready.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Move an open task between triage, todo and ready (e.g. promote a specified triage task).
        'ready' is refused while a parent is still open. Refuses running tasks (use kanban_reclaim),
        tasks in review (kanban_complete / kanban_reopen_review) and finished tasks (kanban_reopen)."""
        previous = await current_status(task_id, board)
        if previous == "running":
            raise ToolError(f"task {task_id} is running; use kanban_reclaim to stop the worker first")
        if previous == "review":
            raise ToolError(f"task {task_id} is in review; use kanban_complete or kanban_reopen_review")
        if previous in REOPENABLE:
            raise ToolError(f"task {task_id} is {previous}; use kanban_reopen to reopen finished work")
        return task_result(task_id, await patch(task_id, {"status": to}, board), previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True)
    async def kanban_reopen(
        task_id: Annotated[str, Field(description="Id of a task in 'done' or 'archived'.")],
        to: Annotated[MoveTarget, Field(description="Where it goes: triage, todo or ready.")] = "todo",
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Reopen finished (done or archived) work. Its dependents are re-gated: children that had
        started because of it are pulled back and their running workers are stopped. Refuses any
        task that is not done/archived."""
        previous = await current_status(task_id, board)
        if previous not in REOPENABLE:
            raise ToolError(f"task {task_id} is {previous!r}, not done or archived")
        return task_result(task_id, await patch(task_id, {"status": to}, board), previous_status=previous)

    @tool(("PATCH", "/tasks/{task_id}"), destructive=True, idempotent=True)
    async def kanban_archive(task_id: TaskId, board: BoardArg = None) -> dict[str, Any]:
        """Archive a task (hidden from the board, kept in history). Counts as satisfied for children."""
        previous = await current_status(task_id, board)
        return task_result(task_id, await patch(task_id, {"status": "archived"}, board), previous_status=previous)

    @tool(("POST", "/tasks/bulk"), destructive=True)
    async def kanban_bulk_update(
        ids: Annotated[list[str], Field(min_length=1, description="Task ids to update.")],
        status: Annotated[Optional[BulkStatus], Field(
            description="Status verb applied to each task (done completes, review requests review, "
                        "ready from review reopens it, ready from running reclaims it).")] = None,
        archive: Annotated[bool, Field(description="Archive every task.")] = False,
        assignee: Annotated[Optional[str], Field(description="Assign every task; empty string unassigns.")] = None,
        reclaim_first: Annotated[bool, Field(description="With assignee: stop running workers first.")] = False,
        priority: Annotated[Optional[int], Field(description="Set priority on every task.")] = None,
        result: Annotated[Optional[str], Field(description="With status=done: result text.")] = None,
        summary: Annotated[Optional[str], Field(description="With status=done/review: summary.")] = None,
        metadata: Annotated[Optional[dict[str, Any]], Field(description="With status=done/review.")] = None,
        model_override: Annotated[Optional[str], Field(description="Set a model override on every task.")] = None,
        provider_override: Annotated[Optional[str], Field(description="Provider for model_override.")] = None,
        clear_model_override: Annotated[bool, Field(description="Remove model overrides.")] = False,
        reasoning_effort: Annotated[Optional[str], Field(description="Set reasoning effort.")] = None,
        clear_reasoning_effort: Annotated[bool, Field(description="Clear reasoning effort.")] = False,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Apply one change to many tasks; returns a per-id ok/error list. POWERFUL: it can complete,
        reopen, reclaim or archive many tasks at once and bypasses the per-verb tools' guards.
        Not atomic: Hermes iterates the ids independently, so a failed id does not abort its
        siblings. With HERMES_KANBAN_BULK_STRICT, operations whose per-verb tool is disabled are
        rejected up front instead."""
        payload = _drop_none({
            "ids": ids, "status": status, "assignee": assignee, "priority": priority, "result": result,
            "summary": summary, "metadata": metadata, "model_override": model_override,
            "provider_override": provider_override, "reasoning_effort": reasoning_effort})
        for flag, value in (("archive", archive), ("reclaim_first", reclaim_first),
                            ("clear_model_override", clear_model_override),
                            ("clear_reasoning_effort", clear_reasoning_effort)):
            if value:
                payload[flag] = True
        if len(payload) == 1:
            raise ToolError("nothing to change: pass at least one field besides ids")
        if bulk_strict:
            violations = _bulk_policy_violations(payload, selected_holder)
            if violations:
                raise ToolError("bulk strict mode: " + "; ".join(violations)
                                + " — enable the per-verb tools or unset HERMES_KANBAN_BULK_STRICT")
        return await api("POST", "/tasks/bulk", board=board, json=payload)

    # ===================================================================================
    # Dependencies
    # ===================================================================================

    @tool(("POST", "/links"), idempotent=True)
    async def kanban_link(
        parent_id: Annotated[str, Field(description="Task that must finish first.")],
        child_id: Annotated[str, Field(description="Task that depends on the parent.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Make child_id depend on parent_id. `gated` is true when the child was pulled back to wait."""
        return await api("POST", "/links", board=board, json={"parent_id": parent_id, "child_id": child_id})

    @tool(("DELETE", "/links"), destructive=True, idempotent=True)
    async def kanban_unlink(
        parent_id: Annotated[str, Field(description="Parent task id.")],
        child_id: Annotated[str, Field(description="Child task id.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Remove a dependency. The child may become ready immediately."""
        return await api("DELETE", "/links", board=board, params={"parent_id": parent_id, "child_id": child_id})

    # ===================================================================================
    # Workers, runs, dispatch
    # ===================================================================================

    @tool(("POST", "/tasks/{task_id}/reclaim"), destructive=True)
    async def kanban_reclaim(
        task_id: TaskId,
        reason: Annotated[Optional[str], Field(description="Why the worker is being stopped.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Stop a running task's worker now (SIGTERM, then SIGKILL) and return the task to the queue."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/reclaim", board=board,
                         json=_drop_none({"reason": reason}))

    @tool(("GET", "/workers/active"), read_only=True)
    async def kanban_active_workers(board: BoardArg = None) -> dict[str, Any]:
        """Every running worker: run id, task, profile, pid, heartbeat and claim expiry."""
        return await api("GET", "/workers/active", board=board)

    @tool(("GET", "/runs/{run_id}"), read_only=True)
    async def kanban_get_run(
        run_id: Annotated[int, Field(description="Run id (from kanban_show runs or kanban_active_workers).")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Read one run (attempt) of a task: status, outcome, summary, timings."""
        return await api("GET", f"/runs/{seg(run_id, 'run_id')}", board=board)

    @tool(("GET", "/runs/{run_id}/inspect"), read_only=True)
    async def kanban_inspect_run(
        run_id: Annotated[int, Field(description="Run id.")], board: BoardArg = None,
    ) -> dict[str, Any]:
        """Live process stats for a run's worker (alive, cpu, memory, threads, command line)."""
        return await api("GET", f"/runs/{seg(run_id, 'run_id')}/inspect", board=board)

    @tool(("POST", "/runs/{run_id}/terminate"), destructive=True)
    async def kanban_terminate_run(
        run_id: Annotated[int, Field(description="Run id of an in-flight run.")],
        reason: Annotated[Optional[str], Field(description="Why it is being terminated.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Kill an in-flight run's worker (same effect as kanban_reclaim on its task)."""
        return await api("POST", f"/runs/{seg(run_id, 'run_id')}/terminate", board=board,
                         json=_drop_none({"reason": reason}))

    @tool(("GET", "/tasks/{task_id}/log"), read_only=True)
    async def kanban_task_log(
        task_id: TaskId,
        tail: Annotated[Optional[int], Field(ge=1, le=2_000_000, description="Only the last N bytes.")] = 20_000,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Worker stdout/stderr log for a task (the last `tail` bytes; default 20000)."""
        return await api("GET", f"/tasks/{seg(task_id, 'task_id')}/log", board=board, params={"tail": tail})

    @tool(("POST", "/dispatch"))
    async def kanban_dispatch(
        dry_run: Annotated[bool, Field(description="Only report what would be spawned.")] = False,
        max_spawn: Annotated[int, Field(ge=1, le=64, description="Most workers to spawn this pass.")] = 8,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Run one dispatcher pass now (instead of waiting for the ~60 s tick): spawns workers for
        ready, assigned tasks."""
        return await api("POST", "/dispatch", board=board,
                         params={"dry_run": "true" if dry_run else "false", "max": max_spawn})

    # ===================================================================================
    # Board-level reads
    # ===================================================================================

    @tool(("GET", "/stats"), read_only=True)
    async def kanban_stats(board: BoardArg = None) -> dict[str, Any]:
        """Counts per status and per assignee, plus the age of the oldest ready task."""
        return await api("GET", "/stats", board=board)

    @tool(("GET", "/assignees"), read_only=True)
    async def kanban_assignees(board: BoardArg = None) -> dict[str, Any]:
        """Profiles that tasks can be assigned to (configured profiles plus any in use on the board)."""
        return await api("GET", "/assignees", board=board)

    @tool(("GET", "/diagnostics"), read_only=True)
    async def kanban_diagnostics(
        severity: Annotated[Optional[Severity], Field(description="Minimum severity to include.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Tasks showing distress signals (stuck, crash loops, stale claims...), worst first."""
        return await api("GET", "/diagnostics", board=board, params={"severity": severity})

    @tool(("GET", "/workflow"), read_only=True)
    async def kanban_workflow() -> dict[str, Any]:
        """The board workflow: columns in order and which manual moves are allowed."""
        return await api("GET", "/workflow", scoped=False)

    @tool(("GET", "/config"), read_only=True)
    async def kanban_config() -> dict[str, Any]:
        """Kanban dashboard preferences (default tenant, lane-by-profile, archived default, markdown)."""
        return await api("GET", "/config", scoped=False)

    @tool(("GET", "/model-options"), read_only=True)
    async def kanban_model_options() -> dict[str, Any]:
        """Providers and models valid for model_override."""
        return await api("GET", "/model-options", scoped=False)

    @tool(("GET", "/projects"), read_only=True)
    async def kanban_projects(
        all_agents: Annotated[bool, Field(
            description="Return every agent's projects (each tagged with its owner profile, id/name "
                        "only) instead of the active agent's (id, slug, name, primary path).")] = False,
    ) -> dict[str, Any]:
        """Projects a board can be scoped to (id, slug, name, primary path)."""
        return await api("GET", "/projects", scoped=False,
                         params={"all_agents": "true"} if all_agents else None)

    # ===================================================================================
    # Auxiliary-LLM helpers (slow: these get the longer HERMES_LLM_TIMEOUT)
    # ===================================================================================

    @tool(("POST", "/tasks/{task_id}/specify"), llm=True)
    async def kanban_specify(
        task_id: Annotated[str, Field(description="A triage task to flesh out.")],
        author: Annotated[Optional[str], Field(description="Recorded as the specifier.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Have Hermes' specifier model rewrite a triage task into a full spec (title + body). Slow.
        `ok: false` with a `reason` is a normal outcome, not an error."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/specify", board=board,
                         json=_drop_none({"author": author or default_author}), timeout=llm_timeout)

    @tool(("POST", "/tasks/{task_id}/decompose"), llm=True)
    async def kanban_decompose(
        task_id: Annotated[str, Field(description="A triage task to split up.")],
        author: Annotated[Optional[str], Field(description="Recorded as the decomposer.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Have Hermes' decomposer fan a triage task out into child tasks (returns child_ids). Slow;
        the children are real tasks that may get dispatched."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/decompose", board=board,
                         json=_drop_none({"author": author or default_author}), timeout=llm_timeout)

    @tool(("POST", "/tasks/{task_id}/estimate"), ("POST", "/estimate"), read_only=True, llm=True)
    async def kanban_estimate(
        task_id: Annotated[Optional[str], Field(description="Estimate an existing task...")] = None,
        title: Annotated[Optional[str], Field(description="...or a draft: its title...")] = None,
        body: Annotated[Optional[str], Field(description="...and description.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Rough effort estimate (tokens, S/M/L complexity, rationale) from Hermes' auxiliary model.
        Not a dollar cost. Pass task_id, or a title (+ body) for a task not yet created."""
        if task_id:
            return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/estimate", board=board,
                             timeout=llm_timeout)
        if not (title or "").strip():
            raise ToolError("pass task_id, or a title to estimate a draft")
        return await api("POST", "/estimate", scoped=False, json={"title": title, "body": body},
                         timeout=llm_timeout)

    # ===================================================================================
    # Attachments
    # ===================================================================================

    @tool(("GET", "/tasks/{task_id}/attachments"), read_only=True)
    async def kanban_list_attachments(task_id: TaskId, board: BoardArg = None) -> dict[str, Any]:
        """List a task's attachments (id, filename, content type, size, uploader)."""
        return await api("GET", f"/tasks/{seg(task_id, 'task_id')}/attachments", board=board)

    @tool(("GET", "/attachments/{attachment_id}"), read_only=True)
    async def kanban_get_attachment(
        attachment_id: Annotated[int, Field(description="Attachment id (from kanban_list_attachments).")],
        max_bytes: Annotated[int, Field(ge=1, le=ATTACHMENT_MAX_BYTES,
                                        description="Size cap for the returned content.")] = ATTACHMENT_DEFAULT_MAX_BYTES,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Download an attachment. Text comes back as `text` (truncated to max_bytes); binary files
        come back as `content_base64` (refused if larger than max_bytes)."""
        try:
            resp = await client.request_raw("GET", f"/attachments/{seg(attachment_id, 'attachment_id')}",
                                            board=board)
        except HermesError as exc:
            raise ToolError(str(exc))
        raw = resp.content
        ctype = resp.headers.get("content-type", "application/octet-stream")
        filename = _filename_from(resp.headers.get("content-disposition"))
        out: dict[str, Any] = {"attachment_id": attachment_id, "filename": filename,
                               "content_type": ctype, "size": len(raw)}
        text = _as_text(raw, ctype)
        if text is not None:
            clipped = raw[:max_bytes].decode("utf-8", errors="ignore") if len(raw) > max_bytes else text
            out.update(text=clipped, truncated=len(raw) > max_bytes)
            return out
        if len(raw) > max_bytes:
            raise ToolError(f"attachment is {len(raw)} bytes of binary data, over max_bytes={max_bytes}")
        out["content_base64"] = base64.b64encode(raw).decode("ascii")
        return out

    @tool(("POST", "/tasks/{task_id}/attachments"))
    async def kanban_upload_attachment(
        task_id: TaskId,
        filename: Annotated[str, Field(min_length=1, description="File name to store it under.")],
        text: Annotated[Optional[str], Field(description="File content as text (UTF-8)...")] = None,
        content_base64: Annotated[Optional[str], Field(description="...or as base64 for binary files.")] = None,
        content_type: Annotated[Optional[str], Field(description="MIME type, e.g. text/markdown.")] = None,
        uploaded_by: Annotated[Optional[str], Field(description="Recorded as the uploader.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Attach a file to a task (workers can read it). Pass exactly one of text / content_base64."""
        if (text is None) == (content_base64 is None):
            raise ToolError("pass exactly one of text or content_base64")
        if text is not None:
            content = text.encode("utf-8")
            content_type = content_type or "text/plain; charset=utf-8"
        else:
            try:
                content = base64.b64decode(content_base64, validate=True)
            except (ValueError, TypeError) as exc:
                raise ToolError(f"content_base64 is not valid base64: {exc}")
        try:
            return await client.upload(
                f"/tasks/{seg(task_id, 'task_id')}/attachments", filename=filename, content=content,
                content_type=content_type, form=_drop_none({"uploaded_by": uploaded_by or default_author}),
                board=board)
        except HermesError as exc:
            raise ToolError(str(exc))

    @tool(("DELETE", "/attachments/{attachment_id}"), destructive=True)
    async def kanban_delete_attachment(
        attachment_id: Annotated[int, Field(description="Attachment id.")], board: BoardArg = None,
    ) -> dict[str, Any]:
        """Delete an attachment (file and record)."""
        return await api("DELETE", f"/attachments/{seg(attachment_id, 'attachment_id')}", board=board)

    # ===================================================================================
    # Home-channel notifications
    # ===================================================================================

    @tool(("GET", "/home-channels"), read_only=True)
    async def kanban_home_channels(
        task_id: Annotated[Optional[str], Field(description="Also report whether this task is subscribed.")] = None,
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Messaging platforms with a configured home channel (Telegram, Discord, ...)."""
        return await api("GET", "/home-channels", board=board, params={"task_id": task_id})

    @tool(("POST", "/tasks/{task_id}/home-subscribe/{platform}"), idempotent=True)
    async def kanban_home_subscribe(
        task_id: TaskId,
        platform: Annotated[str, Field(description="Platform name from kanban_home_channels.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Send a task's updates to a platform's home channel."""
        return await api("POST", f"/tasks/{seg(task_id, 'task_id')}/home-subscribe/{seg(platform, 'platform')}",
                         board=board)

    @tool(("DELETE", "/tasks/{task_id}/home-subscribe/{platform}"), idempotent=True)
    async def kanban_home_unsubscribe(
        task_id: TaskId,
        platform: Annotated[str, Field(description="Platform name.")],
        board: BoardArg = None,
    ) -> dict[str, Any]:
        """Stop sending a task's updates to a platform's home channel."""
        return await api("DELETE", f"/tasks/{seg(task_id, 'task_id')}/home-subscribe/{seg(platform, 'platform')}",
                         board=board)

    # ===================================================================================
    # Boards, profiles, orchestration: read-only (the admin writes are in EXCLUDED_ROUTES)
    # ===================================================================================

    @tool(("GET", "/boards"), read_only=True)
    async def kanban_list_boards(
        include_archived: Annotated[bool, Field(description="Include archived boards.")] = False,
    ) -> dict[str, Any]:
        """Every board with task counts, its project, and which one is current."""
        return await api("GET", "/boards", scoped=False,
                         params={"include_archived": "true" if include_archived else None})

    @tool(("GET", "/profiles"), read_only=True)
    async def kanban_list_profiles() -> dict[str, Any]:
        """Installed Hermes profiles with their model, provider, description and skill count."""
        return await api("GET", "/profiles", scoped=False)

    @tool(("GET", "/orchestration"), read_only=True)
    async def kanban_get_orchestration() -> dict[str, Any]:
        """Orchestration settings: orchestrator profile, default assignee, auto-decompose,
        auto-promote-children (explicit and resolved values)."""
        return await api("GET", "/orchestration", scoped=False)

    # ===================================================================================

    selected = select_tools(reg.specs, enabled, disabled)
    selected_holder.update(selected)
    for name in list(reg.specs):
        if name not in selected:
            mcp.remove_tool(name)
    mcp.kanban_tool_specs = {n: s for n, s in reg.specs.items() if n in selected}  # type: ignore[attr-defined]
    mcp.kanban_all_tool_specs = dict(reg.specs)  # type: ignore[attr-defined]
    return mcp


# --- tool selection ------------------------------------------------------------------

def _expand(tokens: Iterable[str], specs: dict[str, ToolSpec]) -> set[str]:
    out: set[str] = set()
    for raw in tokens:
        tok = raw.strip()
        if not tok:
            continue
        if tok == "@all":
            matched = set(specs)
        elif tok == "@core":
            matched = set(CORE_TOOLS)
        elif tok == "@readonly":
            matched = {n for n, s in specs.items() if s.read_only}
        elif tok.startswith("@"):
            raise ValueError(f"unknown tool preset {tok!r} (use @all, @core or @readonly)")
        else:
            matched = set(fnmatch.filter(specs, tok))
            if not matched:
                raise ValueError(f"{tok!r} matches no tool")
        out |= matched
    return out


def select_tools(specs: dict[str, ToolSpec], enabled: Optional[Iterable[str]],
                 disabled: Optional[Iterable[str]]) -> set[str]:
    enabled = [t for t in (enabled or []) if t.strip()]
    chosen = _expand(enabled, specs) if enabled else set(specs)
    chosen -= _expand(disabled or [], specs)
    if not chosen:
        raise ValueError("tool selection is empty: check HERMES_KANBAN_TOOLS / HERMES_KANBAN_EXCLUDE_TOOLS")
    return chosen


def _split(value: Optional[str]) -> list[str]:
    return [t for t in (value or "").replace(";", ",").split(",") if t.strip()]


def _env_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# --- attachment helpers -----------------------------------------------------------------

_TEXT_TYPES = ("text/", "application/json", "application/xml", "application/yaml", "application/x-yaml",
               "application/javascript", "application/toml", "application/x-sh")


def _as_text(raw: bytes, content_type: str) -> Optional[str]:
    ctype = content_type.split(";")[0].strip().lower()
    looks_text = ctype.startswith(_TEXT_TYPES) or ctype.endswith(("+json", "+xml"))
    if not looks_text and ctype not in ("application/octet-stream", ""):
        return None
    if b"\x00" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _filename_from(disposition: Optional[str]) -> Optional[str]:
    if not disposition:
        return None
    from email.message import Message

    msg = Message()
    msg["content-disposition"] = disposition
    return msg.get_filename()


# --- entry point ------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> None:
    env = os.environ
    p = argparse.ArgumentParser(prog="hermes-kanban-mcp", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hermes-url", default=env.get("HERMES_URL"),
                   help="Hermes dashboard base URL, e.g. http://hermes.lan:9120 (env HERMES_URL)")
    p.add_argument("--board", default=env.get("HERMES_BOARD"),
                   help="Default board slug (env HERMES_BOARD)")
    p.add_argument("--author", default=env.get("HERMES_KANBAN_MCP_AUTHOR", "hermes-kanban-mcp"),
                   help="Default comment/upload author (env HERMES_KANBAN_MCP_AUTHOR)")
    p.add_argument("--timeout", type=float, default=float(env.get("HERMES_TIMEOUT", "30")),
                   help="HTTP timeout in seconds (env HERMES_TIMEOUT)")
    p.add_argument("--llm-timeout", type=float, default=float(env.get("HERMES_LLM_TIMEOUT", str(DEFAULT_LLM_TIMEOUT))),
                   help="Timeout for the auxiliary-LLM tools: specify, decompose, estimate "
                        "(env HERMES_LLM_TIMEOUT)")
    p.add_argument("--tools", default=env.get("HERMES_KANBAN_TOOLS"),
                   help="Comma-separated allowlist: names, globs, @core, @readonly, @all "
                        "(env HERMES_KANBAN_TOOLS; default all)")
    p.add_argument("--exclude-tools", default=env.get("HERMES_KANBAN_EXCLUDE_TOOLS"),
                   help="Comma-separated denylist, same syntax (env HERMES_KANBAN_EXCLUDE_TOOLS)")
    p.add_argument("--bulk-strict", action=argparse.BooleanOptionalAction,
                   default=_env_bool(env.get("HERMES_KANBAN_BULK_STRICT")),
                   help="Reject kanban_bulk_update operations whose per-verb tool is disabled "
                        "(env HERMES_KANBAN_BULK_STRICT; default off keeps the documented bypass)")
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
    try:
        server = build_server(client, default_author=args.author, llm_timeout=args.llm_timeout,
                              enabled=_split(args.tools), disabled=_split(args.exclude_tools),
                              bulk_strict=args.bulk_strict)
    except ValueError as exc:
        p.error(str(exc))
    print(f"hermes-kanban-mcp {__version__}: {len(server.kanban_tool_specs)} tools enabled",  # type: ignore[attr-defined]
          file=sys.stderr)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run(args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
