"""Smoke test against a REAL Hermes instance.

Skipped unless BOTH HERMES_LIVE_URL and HERMES_LIVE_BOARD are set. The board is required and never
falls back to the active board: a triage task on a board with ``auto_decompose`` on could be fanned
out into real child tasks for real profiles before cleanup runs. Point it at a scratch board:

    hermes kanban boards create mcp-scratch --name "MCP scratch"
    HERMES_LIVE_URL=http://hermes.lan:9120 HERMES_TOKEN=... HERMES_LIVE_BOARD=mcp-scratch \
        uv run pytest -m live -v

``test_live_roundtrip`` creates one triage task titled "[hermes-kanban-mcp live test] ...", exercises
the core tools, then deletes it.

``test_live_extended`` exercises the v0.2 tools while keeping its tasks out of reach of the
dispatcher and the auto-decomposer. It creates no triage tasks: the decomposer only takes triage
cards. Its gate task is created and immediately scheduled. Scheduled tasks are never dispatched or
routed to ``kanban.default_assignee``, and only unassigned *ready* tasks are. Every other task
depends on that open gate, so it stays in ``todo``. Nothing is assigned, and every task it creates
is deleted at the end.
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest
from mcp import Client

from hermes_kanban_mcp.client import API_PREFIX, HermesClient
from hermes_kanban_mcp.server import build_server
from tests.conftest import call

URL = os.environ.get("HERMES_LIVE_URL")
TOKEN = os.environ.get("HERMES_TOKEN")
BOARD = os.environ.get("HERMES_LIVE_BOARD")

pytestmark = [pytest.mark.anyio, pytest.mark.live, pytest.mark.skipif(not (URL and BOARD), reason="HERMES_LIVE_URL and HERMES_LIVE_BOARD (a scratch board) must both be set")]


async def test_live_roundtrip():
    http = HermesClient(URL, token=TOKEN, default_board=BOARD)
    server = build_server(http, default_author="hermes-kanban-mcp-live-test")
    title = f"[hermes-kanban-mcp live test] {uuid.uuid4().hex[:8]}"
    task_id = None
    try:
        async with Client(server) as client:
            err, out = await call(client, "kanban_list", {"limit": 1})
            assert not err, out

            err, out = await call(client, "kanban_create", {"title": title, "body": "safe to delete"})
            assert not err, out
            task_id = out["task_id"]
            assert out["status"] == "triage"

            err, out = await call(client, "kanban_show", {"task_id": task_id})
            assert not err, out
            assert out["task"]["title"] == title

            err, out = await call(client, "kanban_comment", {"task_id": task_id, "body": "live test comment"})
            assert not err, out
            _, out = await call(client, "kanban_show", {"task_id": task_id})
            assert any(c["body"] == "live test comment" for c in out["comments"])

            _, out = await call(client, "kanban_list", {"status": "triage", "limit": 200})
            assert any(r["id"] == task_id for r in out["tasks"])

            err, text = await call(client, "kanban_unblock", {"task_id": task_id})
            assert err and "triage" in text
    finally:
        await http.aclose()
        if task_id:
            headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
            params = {"board": BOARD}
            async with httpx.AsyncClient(headers=headers) as raw:
                await raw.delete(f"{URL.rstrip('/')}{API_PREFIX}/tasks/{task_id}", params=params)


async def test_live_extended():
    http = HermesClient(URL, token=TOKEN, default_board=BOARD)
    server = build_server(http, default_author="hermes-kanban-mcp-live-test")
    tag = uuid.uuid4().hex[:8]
    created: list[str] = []
    try:
        async with Client(server) as client:
            async def ok(name, args=None):
                err, out = await call(client, name, args or {})
                assert not err, f"{name}: {out}"
                return out

            out = await ok("kanban_create_task", {"title": f"[hermes-kanban-mcp live test] gate {tag}",
                                                  "body": "safe to delete"})
            parent = out["task_id"]
            created.append(parent)
            out = await ok("kanban_schedule", {"task_id": parent, "reason": "live test gate"})
            assert out["status"] == "scheduled", out
            out = await ok("kanban_create_task", {"title": f"[hermes-kanban-mcp live test] child {tag}",
                                                  "parents": [parent], "body": "safe to delete"})
            child = out["task_id"]
            created.append(child)
            assert out["status"] == "todo", out  # gated by the scheduled parent

            out = await ok("kanban_edit", {"task_id": child, "title": f"[hermes-kanban-mcp live test] edited {tag}",
                                           "priority": 1})
            assert out["task"]["title"].endswith(f"edited {tag}")

            # The real unblock path, safely: todo -> scheduled -> unblock -> todo (parent still open).
            out = await ok("kanban_schedule", {"task_id": child, "reason": "live test"})
            assert out["status"] == "scheduled"
            out = await ok("kanban_unblock", {"task_id": child})
            assert out["previous_status"] == "scheduled" and out["status"] == "todo", out

            err, text = await call(client, "kanban_reopen_review", {"task_id": child})
            assert err and "not in review" in text
            err, text = await call(client, "kanban_move", {"task_id": child, "to": "ready"})
            assert err and "409" in text  # Hermes refuses: parent not done

            out = await ok("kanban_create_task", {"title": f"[hermes-kanban-mcp live test] sibling {tag}",
                                                  "parents": [parent]})
            sibling = out["task_id"]
            created.append(sibling)
            assert out["status"] == "todo", out
            # Add a second gate (child -> sibling) and remove it; the scheduled parent still holds it.
            await ok("kanban_link", {"parent_id": child, "child_id": sibling})
            shown = await ok("kanban_show", {"task_id": sibling})
            assert child in shown["links"]["parents"]
            await ok("kanban_unlink", {"parent_id": child, "child_id": sibling})
            shown = await ok("kanban_show", {"task_id": sibling})
            assert shown["task"]["status"] == "todo"

            att = (await ok("kanban_upload_attachment", {"task_id": parent, "filename": "live.md",
                                                         "text": f"live {tag}"}))["attachment"]
            got = await ok("kanban_get_attachment", {"attachment_id": att["id"]})
            assert got["text"] == f"live {tag}"
            listed = await ok("kanban_list_attachments", {"task_id": parent})
            assert any(a["id"] == att["id"] for a in listed["attachments"])
            await ok("kanban_delete_attachment", {"attachment_id": att["id"]})

            out = await ok("kanban_archive", {"task_id": sibling})
            assert out["status"] == "archived"

            for name in ("kanban_stats", "kanban_assignees", "kanban_diagnostics", "kanban_workflow",
                         "kanban_config", "kanban_list_boards", "kanban_active_workers", "kanban_list_profiles",
                         "kanban_get_orchestration", "kanban_home_channels", "kanban_projects"):
                await ok(name)
            await ok("kanban_task_log", {"task_id": child})
            await ok("kanban_dispatch", {"dry_run": True})

            for tid in reversed(created):
                await ok("kanban_delete", {"task_id": tid})
            created.clear()
    finally:
        await http.aclose()
        if created:  # a step failed: clean up directly
            headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
            async with httpx.AsyncClient(headers=headers) as raw:
                for tid in created:
                    await raw.delete(f"{URL.rstrip('/')}{API_PREFIX}/tasks/{tid}", params={"board": BOARD})
