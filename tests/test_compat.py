"""Regression tests for the compatibility and context-efficiency changes (card t_fd7ef467).

Covers: kanban_create_task pass-through of the Hermes CreateTaskBody gap fields
(completion_contract / initial_status / max_retries / branch_name), compact-by-default
kanban_show sections with opt-in `expand`, kanban_bulk_update strict mode, kanban_projects
all_agents, kanban_list client-side skip/search, and pinned bound/error-handling checks.
"""

from __future__ import annotations

import json

import httpx
import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import _bulk_policy_violations, _env_bool, build_server
from tests.conftest import call
from tests.fake_hermes import FakeHermes

pytestmark = pytest.mark.anyio


def sent_json(req) -> dict:
    return json.loads(req.content)


def _server(hermes: FakeHermes, **kw):
    return build_server(HermesClient("http://h", token="secret", transport=hermes.transport), **kw)


# --- kanban_create_task: CreateTaskBody gap fields ---------------------------------------

async def test_create_task_passes_new_fields_through(mcp_client, hermes):
    err, out = await call(mcp_client, "kanban_create_task", {
        "title": "publish it", "workspace_kind": "worktree", "branch_name": "feat/pub",
        "completion_contract": "owner/repo", "initial_status": "blocked", "max_retries": 2})
    assert not err, out
    body = sent_json(hermes.calls("POST", "/tasks")[-1])
    assert body["completion_contract"] == "owner/repo"
    assert body["initial_status"] == "blocked"
    assert body["max_retries"] == 2
    assert body["branch_name"] == "feat/pub"
    # The fake persists what Hermes' create_task would: contract + parked status.
    assert hermes.tasks[out["task_id"]]["completion_contract"] == "owner/repo"
    assert out["status"] == "blocked"


async def test_create_task_omits_unset_gap_fields(mcp_client, hermes):
    _, out = await call(mcp_client, "kanban_create_task", {"title": "plain"})
    body = sent_json(hermes.calls("POST", "/tasks")[-1])
    for field in ("completion_contract", "initial_status", "max_retries", "branch_name"):
        assert field not in body, f"{field} sent while unset (would change old-Hermes behavior)"
    assert out["status"] == "todo"


async def test_branch_name_requires_worktree_workspace(mcp_client, hermes):
    err, text = await call(mcp_client, "kanban_create_task",
                           {"title": "x", "branch_name": "feat/x", "workspace_kind": "dir"})
    assert err and "worktree" in text
    assert not hermes.calls("POST", "/tasks")  # refused before any request


async def test_invalid_initial_status_rejected(mcp_client, hermes):
    err, _ = await call(mcp_client, "kanban_create_task", {"title": "x", "initial_status": "done"})
    assert err  # Literal["running", "blocked"] enforced by the tool schema


# --- kanban_show: compact sections with opt-in expand ------------------------------------

def _seed_sections(hermes: FakeHermes, tid: str, n_comments: int = 0, n_runs: int = 0,
                   n_children: int = 0, n_links: int = 0) -> None:
    hermes.comments[tid] = [{"id": i, "task_id": tid, "author": "a", "body": f"c{i}",
                             "created_at": i} for i in range(n_comments)]
    hermes.runs[tid] = [{"id": i, "task_id": tid, "status": "done", "outcome": "completed",
                         "summary": f"r{i}"} for i in range(n_runs)]
    hermes.child_results[tid] = [{"id": f"c_{i}", "title": f"child {i}", "status": "done",
                                  "latest_summary": None, "result": f"result {i}"}
                                 for i in range(n_children)]
    hermes.link_tasks[tid] = [{"id": f"l_{i}", "title": f"link {i}", "status": "done"}
                              for i in range(n_links)]


async def test_show_caps_bulky_sections_by_default(mcp_client, hermes):
    tid = hermes.add("x")
    _seed_sections(hermes, tid, n_comments=80, n_runs=60, n_children=55, n_links=51)
    err, out = await call(mcp_client, "kanban_show", {"task_id": tid})
    assert not err
    assert len(out["comments"]) == 50 and out["comments_truncated"] == 30
    assert out["comments"][-1]["id"] == 79  # most recent kept
    assert len(out["runs"]) == 50 and out["runs_truncated"] == 10
    assert len(out["child_results"]) == 50 and out["child_results_truncated"] == 5
    assert len(out["link_tasks"]) == 50 and out["link_tasks_truncated"] == 1


async def test_show_expand_returns_sections_uncapped(mcp_client, hermes):
    tid = hermes.add("x")
    _seed_sections(hermes, tid, n_comments=80, n_runs=60)
    err, out = await call(mcp_client, "kanban_show",
                          {"task_id": tid, "expand": ["comments", "runs"]})
    assert not err
    assert len(out["comments"]) == 80 and "comments_truncated" not in out
    assert len(out["runs"]) == 60 and "runs_truncated" not in out
    # Sections not expanded stay capped.
    assert len(out["child_results"]) == 0


async def test_show_small_task_unchanged(mcp_client, hermes):
    tid = hermes.add("x", body="details")
    _seed_sections(hermes, tid, n_comments=3, n_runs=2)
    err, out = await call(mcp_client, "kanban_show", {"task_id": tid})
    assert not err
    assert out["task"]["body"] == "details"
    assert len(out["comments"]) == 3 and len(out["runs"]) == 2
    assert not any(k.endswith("_truncated") for k in out)


# --- kanban_bulk_update strict mode -------------------------------------------------------

def test_bulk_policy_mapping():
    assert _bulk_policy_violations({"status": "done"}, {"kanban_complete"}) == []
    v = _bulk_policy_violations({"status": "done", "archive": True}, {"kanban_list"})
    assert any("kanban_complete" in x for x in v)
    assert any("kanban_archive" in x for x in v)
    # ready may be satisfied by move, reopen-review or reclaim
    assert _bulk_policy_violations({"status": "ready"}, {"kanban_reclaim"}) == []
    assert _bulk_policy_violations({"assignee": "dev", "reclaim_first": True}, {"kanban_assign"})
    assert _bulk_policy_violations({"priority": 3}, {"kanban_edit"}) == []


async def test_bulk_strict_rejects_disabled_verbs(hermes):
    hermes.add("a", id="t_a")
    async with Client(_server(hermes, enabled=["@core", "kanban_bulk_update"], bulk_strict=True)) as client:
        err, text = await call(client, "kanban_bulk_update", {"ids": ["t_a"], "status": "done"})
        assert err and "kanban_complete" in text and "strict" in text
        assert not hermes.calls("POST", "/tasks/bulk")  # refused before the request


async def test_bulk_non_strict_keeps_documented_bypass(hermes):
    hermes.add("a", id="t_a")
    async with Client(_server(hermes, enabled=["@core", "kanban_bulk_update"])) as client:
        err, out = await call(client, "kanban_bulk_update", {"ids": ["t_a"], "status": "done"})
        assert not err, out  # complete is disabled but bulk bypasses, as documented
        assert sent_json(hermes.calls("POST", "/tasks/bulk")[-1])["status"] == "done"


async def test_bulk_strict_allows_enabled_verbs(hermes):
    hermes.add("a", id="t_a")
    async with Client(_server(hermes, bulk_strict=True)) as client:  # all tools enabled
        err, out = await call(client, "kanban_bulk_update", {"ids": ["t_a"], "status": "done"})
        assert not err, out
        assert hermes.calls("POST", "/tasks/bulk")


def test_env_bool_parsing():
    assert _env_bool("true") and _env_bool("1") and _env_bool("YES")
    assert not _env_bool("false") and not _env_bool("") and not _env_bool(None)


# --- kanban_projects all_agents -----------------------------------------------------------

async def test_projects_all_agents_param(mcp_client, hermes):
    _, out = await call(mcp_client, "kanban_projects", {"all_agents": True})
    req = hermes.calls("GET", "/projects")[-1]
    assert req.url.params["all_agents"] == "true"
    _, out = await call(mcp_client, "kanban_projects")
    assert "all_agents" not in dict(hermes.calls("GET", "/projects")[-1].url.params)


# --- kanban_list skip/search ---------------------------------------------------------------

async def test_list_search_filters_titles_client_side(mcp_client, hermes):
    hermes.add("alpha one")
    hermes.add("beta two")
    _, out = await call(mcp_client, "kanban_list", {"search": "ALPHA"})
    assert [r["title"] for r in out["tasks"]] == ["alpha one"]
    assert out["total_matching"] == 1 and out["truncated"] is False


async def test_list_skip_pages_and_bounds(mcp_client, hermes):
    for i in range(5):
        hermes.add(f"t{i}")
    _, out = await call(mcp_client, "kanban_list", {"skip": 2, "limit": 2})
    assert [r["title"] for r in out["tasks"]] == ["t2", "t3"]
    assert out["returned"] == 2 and out["total_matching"] == 5 and out["truncated"] is True
    err, _ = await call(mcp_client, "kanban_list", {"skip": -1})
    assert err


# --- pinned bounds and error handling ------------------------------------------------------

async def test_task_log_tail_bound(mcp_client, hermes):
    hermes.add("t", id="T")
    err, _ = await call(mcp_client, "kanban_task_log", {"task_id": "T", "tail": 2_000_001})
    assert err and not hermes.calls("GET", "/log")
    err, _ = await call(mcp_client, "kanban_task_log", {"task_id": "T", "tail": 0})
    assert err


async def test_transport_failure_is_tool_error():
    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)

    async with Client(build_server(HermesClient("http://h", transport=httpx.MockTransport(boom)))) as client:
        err, text = await call(client, "kanban_list")
        assert err and "connection refused" in text