"""End-to-end through an in-process MCP client -> server -> fake Hermes."""

from __future__ import annotations

import json

import pytest

from tests.conftest import call

CORE = {"kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock"}

pytestmark = pytest.mark.anyio


# --- surface ----------------------------------------------------------------

async def test_core_tools_present_and_every_tool_annotated(mcp_client):
    tools = (await mcp_client.list_tools()).tools
    names = {t.name for t in tools}
    assert CORE <= names and len(names) == 49
    for t in tools:
        a = t.annotations
        assert a is not None and a.read_only_hint is not None and a.destructive_hint is not None, t.name
        assert a.open_world_hint is False
        if a.read_only_hint:
            assert a.destructive_hint is False, t.name


async def test_kanban_create_still_cannot_assign_or_skip_triage(mcp_client):
    create = next(t for t in (await mcp_client.list_tools()).tools if t.name == "kanban_create")
    props = set(create.input_schema["properties"])
    assert props == {"title", "body", "priority", "tenant", "idempotency_key", "board"}


async def test_admin_writes_are_not_exposed(mcp_client):
    names = {t.name for t in (await mcp_client.list_tools()).tools}
    for gone in ("kanban_create_board", "kanban_update_board", "kanban_delete_board", "kanban_switch_board",
                 "kanban_export_board", "kanban_import_board", "kanban_set_profile_description",
                 "kanban_auto_describe_profile", "kanban_set_orchestration"):
        assert gone not in names
    assert {"kanban_list_boards", "kanban_list_profiles", "kanban_get_orchestration"} <= names


async def test_outcome_tools_are_marked_destructive(mcp_client):
    by_name = {t.name: t for t in (await mcp_client.list_tools()).tools}
    for name in ("kanban_complete", "kanban_reopen_review", "kanban_reopen", "kanban_archive", "kanban_delete",
                 "kanban_bulk_update", "kanban_reclaim", "kanban_terminate_run",
                 "kanban_delete_attachment", "kanban_unlink"):
        assert by_name[name].annotations.destructive_hint is True, name
    for name in ("kanban_list", "kanban_show", "kanban_stats", "kanban_task_log", "kanban_list_boards"):
        assert by_name[name].annotations.read_only_hint is True, name


# --- kanban_list ------------------------------------------------------------

async def test_list_flattens_columns_and_compacts_rows(mcp_client, hermes):
    hermes.add("a", "triage")
    hermes.add("b", "blocked", assignee="coder")
    err, out = await call(mcp_client, "kanban_list")
    assert not err
    assert [r["title"] for r in out["tasks"]] == ["a", "b"]  # column order
    row = out["tasks"][1]
    assert row["status"] == "blocked" and row["assignee"] == "coder"
    assert "diagnostics" not in row and "body" not in row
    assert out["total_matching"] == 2 and out["truncated"] is False


async def test_list_filters_status_and_assignee(mcp_client, hermes):
    hermes.add("a", "blocked", assignee="coder")
    hermes.add("b", "blocked", assignee="reviewer")
    hermes.add("c", "ready", assignee="coder")
    _, out = await call(mcp_client, "kanban_list", {"status": "blocked", "assignee": "coder"})
    assert [r["title"] for r in out["tasks"]] == ["a"]


async def test_list_tenant_is_passed_to_hermes(mcp_client, hermes):
    hermes.add("a", tenant="t1")
    hermes.add("b", tenant="t2")
    _, out = await call(mcp_client, "kanban_list", {"tenant": "t1"})
    assert [r["title"] for r in out["tasks"]] == ["a"]
    assert hermes.calls("GET", "/board")[-1].url.params["tenant"] == "t1"


async def test_list_limit_truncates(mcp_client, hermes):
    for i in range(5):
        hermes.add(f"t{i}")
    _, out = await call(mcp_client, "kanban_list", {"limit": 2})
    assert out["returned"] == 2 and out["total_matching"] == 5 and out["truncated"] is True


async def test_list_limit_bounds_enforced(mcp_client):
    err, _ = await call(mcp_client, "kanban_list", {"limit": 500})
    assert err
    err, _ = await call(mcp_client, "kanban_list", {"status": "bogus"})
    assert err


async def test_list_archived_status_requests_archived(mcp_client, hermes):
    hermes.add("old", "archived")
    hermes.add("new", "todo")
    _, out = await call(mcp_client, "kanban_list")
    assert [r["title"] for r in out["tasks"]] == ["new"]
    _, out = await call(mcp_client, "kanban_list", {"status": "archived"})
    assert [r["title"] for r in out["tasks"]] == ["old"]


# --- kanban_show ------------------------------------------------------------

async def test_show_returns_task_and_drops_heartbeats(mcp_client, hermes):
    tid = hermes.add("x", body="details")
    hermes.events[tid] += [{"id": i, "task_id": tid, "kind": "heartbeat", "payload": None,
                            "created_at": i, "run_id": 1} for i in range(10, 20)]
    err, out = await call(mcp_client, "kanban_show", {"task_id": tid})
    assert not err
    assert out["task"]["body"] == "details"
    assert [e["kind"] for e in out["events"]] == ["created"]
    _, out = await call(mcp_client, "kanban_show", {"task_id": tid, "include_heartbeats": True})
    assert len(out["events"]) == 11


async def test_show_caps_events(mcp_client, hermes):
    tid = hermes.add("x")
    hermes.events[tid] = [{"id": i, "task_id": tid, "kind": "status", "payload": None,
                           "created_at": i, "run_id": None} for i in range(120)]
    _, out = await call(mcp_client, "kanban_show", {"task_id": tid})
    assert len(out["events"]) == 50 and out["events"][-1]["id"] == 119
    assert out["events_truncated"] == 70


async def test_show_unknown_task_is_tool_error(mcp_client):
    err, text = await call(mcp_client, "kanban_show", {"task_id": "missing"})
    assert err and "404" in text and "task missing not found" in text


# --- kanban_create ----------------------------------------------------------

async def test_create_always_lands_in_triage(mcp_client, hermes):
    err, out = await call(mcp_client, "kanban_create", {
        "title": "  Add rate limiting  ", "body": "ctx", "priority": 2,
        "tenant": "web", "idempotency_key": "k1"})
    assert not err
    assert out["status"] == "triage"
    sent = json.loads(hermes.calls("POST", "/tasks")[-1].content)
    assert sent == {"title": "Add rate limiting", "body": "ctx", "priority": 2, "triage": True,
                    "tenant": "web", "idempotency_key": "k1"}
    assert hermes.tasks[out["task_id"]]["status"] == "triage"


async def test_create_ignores_smuggled_assignee(mcp_client, hermes):
    err, out = await call(mcp_client, "kanban_create", {"title": "x", "assignee": "coder", "triage": False})
    if not err:  # either rejected outright, or the extra args are dropped
        sent = json.loads(hermes.calls("POST", "/tasks")[-1].content)
        assert "assignee" not in sent and sent["triage"] is True
        assert out["status"] == "triage"
    else:
        assert not hermes.calls("POST", "/tasks")


async def test_create_rejects_blank_title_without_calling_hermes(mcp_client, hermes):
    err, _ = await call(mcp_client, "kanban_create", {"title": "   "})
    assert err and not hermes.calls("POST", "/tasks")


async def test_create_passes_through_warning(mcp_client, hermes):
    hermes.create_warning = "no dispatcher running"
    _, out = await call(mcp_client, "kanban_create", {"title": "x"})
    assert out["warning"] == "no dispatcher running"


# --- kanban_comment ---------------------------------------------------------

async def test_comment_uses_default_author(mcp_client, hermes):
    tid = hermes.add("x")
    err, out = await call(mcp_client, "kanban_comment", {"task_id": tid, "body": "found it"})
    assert not err and out == {"ok": True, "task_id": tid}
    assert hermes.comments[tid][0] == {**hermes.comments[tid][0], "author": "test-agent", "body": "found it"}


async def test_comment_author_override(mcp_client, hermes):
    tid = hermes.add("x")
    await call(mcp_client, "kanban_comment", {"task_id": tid, "body": "hi", "author": "researcher"})
    assert hermes.comments[tid][0]["author"] == "researcher"


async def test_comment_blank_body_rejected(mcp_client, hermes):
    tid = hermes.add("x")
    err, _ = await call(mcp_client, "kanban_comment", {"task_id": tid, "body": "  "})
    assert err and not hermes.calls("POST", "/comments")


async def test_comment_unknown_task(mcp_client):
    err, text = await call(mcp_client, "kanban_comment", {"task_id": "nope", "body": "x"})
    assert err and "404" in text


# --- kanban_unblock ---------------------------------------------------------

@pytest.mark.parametrize("start", ["blocked", "scheduled"])
async def test_unblock_moves_blocked_to_ready(mcp_client, hermes, start):
    tid = hermes.add("x", start)
    err, out = await call(mcp_client, "kanban_unblock", {"task_id": tid})
    assert not err
    assert out["previous_status"] == start and out["status"] == "ready"
    assert json.loads(hermes.calls("PATCH")[-1].content) == {"status": "ready"}


async def test_unblock_reports_parent_gated_todo(mcp_client, hermes):
    tid = hermes.add("x", "blocked")
    hermes.open_parents.add(tid)
    _, out = await call(mcp_client, "kanban_unblock", {"task_id": tid})
    assert out["status"] == "todo"


@pytest.mark.parametrize("start", ["triage", "todo", "ready", "running", "review", "done", "archived"])
async def test_unblock_refuses_non_blocked_without_patching(mcp_client, hermes, start):
    # PATCH status=ready from review would be a review verdict; from running it kills the worker.
    tid = hermes.add("x", start)
    err, text = await call(mcp_client, "kanban_unblock", {"task_id": tid})
    assert err and start in text
    assert not hermes.calls("PATCH")
    assert hermes.tasks[tid]["status"] == start


async def test_unblock_conflict_is_surfaced(mcp_client, hermes):
    tid = hermes.add("x", "blocked")
    real = hermes._patch
    hermes._patch = lambda *_: __import__("httpx").Response(
        409, json={"detail": "status transition to 'ready' not valid from current state"})
    err, text = await call(mcp_client, "kanban_unblock", {"task_id": tid})
    hermes._patch = real
    assert err and "409" in text and "not valid" in text


async def test_unauthorized_is_reported(mcp_client, hermes):
    hermes.token = "rotated"
    err, text = await call(mcp_client, "kanban_list")
    assert err and "401" in text
