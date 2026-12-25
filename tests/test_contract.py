"""Contract test: hermes-kanban-mcp tools -> HermesClient -> the REAL hermes-agent Kanban router (in-process).

Opt-in. Needs hermes-agent importable (install it into a SEPARATE venv, see README) and
HERMES_AGENT_SRC pointing at the checkout. Mirrors the upstream fixture in
``tests/plugins/test_kanban_dashboard_plugin.py``: bare FastAPI app + router + temp HERMES_HOME.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

SRC = os.environ.get("HERMES_AGENT_SRC")
pytestmark = [pytest.mark.anyio,
              pytest.mark.skipif(not SRC, reason="HERMES_AGENT_SRC not set (contract test is opt-in)")]


@pytest.fixture
def real_app(tmp_path, monkeypatch):
    kb = pytest.importorskip("hermes_cli.kanban_db")
    fastapi = pytest.importorskip("fastapi")
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    plugin_file = Path(SRC) / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_kanban_mcp_contract_kanban_plugin", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = fastapi.FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/kanban")
    return app


@pytest.fixture
async def real(real_app):
    import httpx
    from mcp import Client

    from hermes_kanban_mcp.client import HermesClient
    from hermes_kanban_mcp.server import build_server

    http = HermesClient("http://hermes.test", transport=httpx.ASGITransport(app=real_app))
    async with Client(build_server(http, default_author="contract")) as client:
        yield client, http
    await http.aclose()


async def _blocked_task(http, title="blocked one") -> str:
    tid = (await http.create_task({"title": title}))["task"]["id"]
    await http.patch_task(tid, {"status": "ready"})
    out = await http.patch_task(tid, {"status": "blocked", "block_reason": "needs a human"})
    assert out["task"]["status"] == "blocked", out
    return tid


async def test_create_lands_in_triage_and_show_reads_it(real):
    from tests.conftest import call
    client, _ = real
    err, out = await call(client, "kanban_create", {"title": "contract", "body": "b", "priority": 3})
    assert not err, out
    assert out["status"] == "triage"
    err, shown = await call(client, "kanban_show", {"task_id": out["task_id"]})
    assert not err and shown["task"]["title"] == "contract" and shown["task"]["status"] == "triage"


async def test_list_filters_against_real_board(real):
    from tests.conftest import call
    client, http = real
    await call(client, "kanban_create", {"title": "tri"})
    tid = await _blocked_task(http)
    _, out = await call(client, "kanban_list", {"status": "blocked"})
    assert [r["id"] for r in out["tasks"]] == [tid]
    _, out = await call(client, "kanban_list", {"status": "triage"})
    assert [r["title"] for r in out["tasks"]] == ["tri"]


async def test_list_archived_query_parses(real):
    from tests.conftest import call
    client, http = real
    tid = (await http.create_task({"title": "old"}))["task"]["id"]
    await http.patch_task(tid, {"status": "archived"})
    err, out = await call(client, "kanban_list", {"status": "archived"})
    assert not err and [r["id"] for r in out["tasks"]] == [tid]


async def test_unblock_real_blocked_task(real):
    from tests.conftest import call
    client, http = real
    tid = await _blocked_task(http)
    err, out = await call(client, "kanban_unblock", {"task_id": tid})
    assert not err, out
    assert out["previous_status"] == "blocked" and out["status"] == "ready"


async def test_unblock_refuses_triage_on_real_hermes(real):
    from tests.conftest import call
    client, _ = real
    _, created = await call(client, "kanban_create", {"title": "t"})
    err, text = await call(client, "kanban_unblock", {"task_id": created["task_id"]})
    assert err and "triage" in text


async def test_comment_roundtrip(real):
    from tests.conftest import call
    client, _ = real
    _, created = await call(client, "kanban_create", {"title": "t"})
    err, _ = await call(client, "kanban_comment", {"task_id": created["task_id"], "body": "hello"})
    assert not err
    _, shown = await call(client, "kanban_show", {"task_id": created["task_id"]})
    assert [(c["author"], c["body"]) for c in shown["comments"]] == [("contract", "hello")]


async def test_real_404_detail(real):
    from tests.conftest import call
    client, _ = real
    err, text = await call(client, "kanban_show", {"task_id": "t_does_not_exist"})
    assert err and "404" in text and "not found" in text


async def test_create_task_contract_fields_persist(real):
    """MCP kanban_create_task pass-through of the CreateTaskBody gap fields. Skips (not fails)
    on a Hermes build without the dashboard fix: the fields are then dropped and the task
    stays local-only, which is exactly the old behavior."""
    from tests.conftest import call
    client, http = real
    err, out = await call(client, "kanban_create_task", {
        "title": "contract-fields", "completion_contract": "owner/repo",
        "initial_status": "blocked", "max_retries": 1})
    assert not err, out
    task = (await http.get_task(out["task_id"]))["task"]
    if task.get("completion_contract") != "owner/repo":
        pytest.skip("Hermes build lacks the CreateTaskBody gap fix (completion_contract dropped)")
    assert task["status"] == "blocked"
    assert task["max_retries"] == 1
