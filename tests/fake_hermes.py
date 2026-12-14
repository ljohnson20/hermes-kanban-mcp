"""In-memory stand-in for the Hermes Kanban dashboard API, served over httpx.MockTransport.

Shapes and status codes follow hermes-agent ``plugins/kanban/dashboard/plugin_api.py``:
- every /api/ route 401s without the session token (``auth_middleware``)
- ``GET /board`` -> ``{"columns": [{"name", "tasks"}], ...}``
- ``GET /tasks/{id}`` -> ``{"task", "comments", "events", ...}``; 404 ``{"detail": "task X not found"}``
- ``POST /tasks`` -> ``{"task": {...}}`` (+ optional ``warning``)
- ``POST /tasks/{id}/comments`` -> ``{"ok": true}``; 400 on blank body
- ``PATCH /tasks/{id}`` status=ready from blocked/scheduled -> unblock (todo while a parent is open)
"""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx

COLUMNS = ["triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done"]
PREFIX = "/api/plugins/kanban"


class FakeHermes:
    def __init__(self, token: Optional[str] = "secret", mount: str = ""):
        self.token = token
        self.mount = mount.rstrip("/")
        self.tasks: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.open_parents: set[str] = set()  # task ids whose parents are not done
        self.requests: list[httpx.Request] = []
        self.create_warning: Optional[str] = None
        self.force_status: Optional[tuple[int, str]] = None
        self._n = 0

    # --- seeding ----------------------------------------------------------

    def add(self, title: str, status: str = "todo", **fields: Any) -> str:
        self._n += 1
        tid = fields.pop("id", f"t_{self._n:04d}")
        self.tasks[tid] = {
            "id": tid, "title": title, "body": None, "assignee": None, "status": status,
            "priority": 0, "created_by": "seed", "created_at": 1_700_000_000 + self._n,
            "started_at": None, "completed_at": None, "workspace_kind": "scratch",
            "workspace_path": None, "claim_lock": None, "claim_expires": None, "tenant": None,
            "block_kind": None, "scheduled_until": None, "idempotency_key": None,
            "age": {}, "latest_summary": None, "current_run_started_at": None, **fields}
        self.comments[tid] = []
        self.events[tid] = [{"id": 1, "task_id": tid, "kind": "created", "payload": None,
                             "created_at": 1, "run_id": None}]
        return tid

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def calls(self, method: str, path_suffix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(path_suffix)]

    # --- routing ----------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.force_status:
            code, detail = self.force_status
            return httpx.Response(code, json={"detail": detail})
        if self.token and request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "Unauthorized"})
        path = request.url.path
        base = self.mount + PREFIX
        if not path.startswith(base):
            return httpx.Response(404, json={"detail": "Not Found"})
        parts = [p for p in path[len(base):].split("/") if p]
        body = json.loads(request.content) if request.content else None
        m = request.method

        if m == "GET" and parts == ["board"]:
            return self._board(request)
        if m == "POST" and parts == ["tasks"]:
            return self._create(body)
        if len(parts) >= 2 and parts[0] == "tasks":
            tid = parts[1]
            if tid not in self.tasks:
                return httpx.Response(404, json={"detail": f"task {tid} not found"})
            if m == "GET" and len(parts) == 2:
                return self._show(tid)
            if m == "PATCH" and len(parts) == 2:
                return self._patch(tid, body)
            if m == "POST" and parts[2:] == ["comments"]:
                if not (body.get("body") or "").strip():
                    return httpx.Response(400, json={"detail": "body is required"})
                self.comments[tid].append({"id": len(self.comments[tid]) + 1, "task_id": tid,
                                           "author": body.get("author") or "host", "body": body["body"],
                                           "created_at": 2})
                return httpx.Response(200, json={"ok": True})
        return httpx.Response(405, json={"detail": "Method Not Allowed"})

    def _board(self, request: httpx.Request) -> httpx.Response:
        tenant = request.url.params.get("tenant")
        include_archived = request.url.params.get("include_archived") == "true"
        cols = {c: [] for c in COLUMNS}
        if include_archived:
            cols["archived"] = []
        for t in self.tasks.values():
            if tenant and t["tenant"] != tenant:
                continue
            if t["status"] == "archived" and not include_archived:
                continue
            card = {**t, "link_counts": {"parents": 0, "children": 0},
                    "comment_count": len(self.comments[t["id"]]), "progress": None,
                    "diagnostics": [{"kind": "noise"}]}
            cols[t["status"] if t["status"] in cols else "todo"].append(card)
        return httpx.Response(200, json={"columns": [{"name": n, "tasks": v} for n, v in cols.items()],
                                         "tenants": [], "assignees": [], "latest_event_id": 0, "now": 0})

    def _show(self, tid: str) -> httpx.Response:
        return httpx.Response(200, json={
            "task": self.tasks[tid], "comments": self.comments[tid], "events": self.events[tid],
            "attachments": [], "links": {"parents": [], "children": []}, "link_tasks": [],
            "child_results": [], "runs": []})

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        if not (body.get("title") or "").strip():
            return httpx.Response(400, json={"detail": "title is required"})
        status = "triage" if body.get("triage") else ("ready" if body.get("assignee") else "todo")
        fields = {k: body[k] for k in ("body", "priority", "tenant", "idempotency_key", "assignee") if k in body}
        tid = self.add(body["title"], status=status, created_by="hermes-kanban-mcp", **fields)
        out: dict[str, Any] = {"task": self.tasks[tid]}
        if self.create_warning:
            out["warning"] = self.create_warning
        return httpx.Response(200, json=out)

    def _patch(self, tid: str, body: dict[str, Any]) -> httpx.Response:
        task = self.tasks[tid]
        s = body.get("status")
        if s == "ready":
            if task["status"] in ("blocked", "scheduled"):
                task["status"] = "todo" if tid in self.open_parents else "ready"
                self.events[tid].append({"id": 99, "task_id": tid, "kind": "unblocked", "payload": None,
                                         "created_at": 3, "run_id": None})
            else:
                # Real Hermes would reopen a review / reclaim a running worker here.
                task["status"] = "ready"
        elif s is not None:
            task["status"] = s
        return httpx.Response(200, json={"task": task})
