"""Smoke test against a REAL Hermes instance.

Skipped unless BOTH HERMES_LIVE_URL and HERMES_LIVE_BOARD are set. The board is required and never
falls back to the active board: a triage task on a board with ``auto_decompose`` on could be fanned
out into real child tasks for real profiles before cleanup runs. Point it at a scratch board:

    hermes kanban boards create mcp-scratch --name "MCP scratch"
    HERMES_LIVE_URL=http://hermes.lan:9120 HERMES_TOKEN=... HERMES_LIVE_BOARD=mcp-scratch \
        uv run pytest -m live -v

It creates one triage task titled "[hermes-kanban-mcp live test] ...", exercises show/list/comment/
unblock-refusal through the MCP server, then deletes the task directly via the API (delete is
deliberately not an MCP tool).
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
