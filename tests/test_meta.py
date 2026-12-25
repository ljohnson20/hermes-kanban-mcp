"""Discovery mode (HERMES_KANBAN_META_TOOLS=true): the collapsed kanban_discover/kanban_call
surface, policy gating, bulk-bypass enforcement, typed/meta equivalence and error hygiene."""

from __future__ import annotations

import json

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import (DISCOVER_MAX_RESULTS, META_TOOL_NAMES, TOOL_CATEGORIES,
                                      _bulk_policy_violations, build_server)
from tests.conftest import call
from tests.fake_hermes import FakeHermes

pytestmark = pytest.mark.anyio


def _client(hermes: FakeHermes, token: str | None = None, **kw) -> Client:
    # Token comes from the fake at runtime so no literal can drift out of sync.
    http = HermesClient("http://hermes.test:9119", token=token or hermes.token,
                        transport=hermes.transport)
    kw.setdefault("default_author", "test-agent")
    return Client(build_server(http, **kw))


# --- surface ----------------------------------------------------------------

async def test_meta_surface_is_exactly_the_two_meta_tools(hermes):
    async with _client(hermes, meta_tools=True) as client:
        tools = (await client.list_tools()).tools
        assert {t.name for t in tools} == set(META_TOOL_NAMES)
        by_name = {t.name: t for t in tools}
        # Discovery is a pure catalog lookup: read-only, idempotent, non-destructive.
        d = by_name["kanban_discover"].annotations
        assert (d.read_only_hint, d.destructive_hint, d.idempotent_hint) == (True, False, True)
        # A meta invocation can run any catalogued tool, so it is conservatively
        # non-read-only and potentially destructive.
        c = by_name["kanban_call"].annotations
        assert (c.read_only_hint, c.destructive_hint, c.idempotent_hint) == (False, True, False)


async def test_typed_mode_default_is_unchanged(hermes):
    async with _client(hermes) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert len(names) == 47
        assert not names & set(META_TOOL_NAMES)


async def test_meta_instructions_point_at_discovery(hermes):
    http = HermesClient("http://hermes.test:9119", token=hermes.token)
    server = build_server(http, meta_tools=True)
    assert "kanban_discover" in server.instructions and "kanban_call" in server.instructions
    typed = build_server(HermesClient("http://hermes.test:9119"))
    assert "kanban_discover" not in typed.instructions


async def test_categories_cover_the_whole_catalogue(hermes):
    # Drift guard: every catalogued tool has exactly one category, and every
    # category is used. Checked against the full spec map, not the selection.
    all_specs = build_server(HermesClient("http://hermes.test:9119")).kanban_all_tool_specs
    assert set(TOOL_CATEGORIES) == set(all_specs)
    assert set(TOOL_CATEGORIES.values()) == {"core", "create-edit", "status", "dependencies",
                                             "workers-runs", "board-reads", "llm", "attachments",
                                             "notifications"}


# --- kanban_discover ---------------------------------------------------------

async def test_discover_empty_query_lists_category_index(hermes):
    async with _client(hermes, meta_tools=True) as client:
        err, out = await call(client, "kanban_discover")
        assert not err and out["ok"] and out["mode"] == "categories"
        assert out["total"] == 47
        assert sum(c["count"] for c in out["categories"].values()) == 47
        assert "tools" not in out  # index only; schemas come with a search


async def test_discover_searches_names_and_descriptions(hermes):
    async with _client(hermes, meta_tools=True) as client:
        _, out = await call(client, "kanban_discover", {"query": "unblock"})
        names = [t["name"] for t in out["tools"]]
        assert "kanban_unblock" in names
        hit = next(t for t in out["tools"] if t["name"] == "kanban_unblock")
        assert "task_id" in hit["input_schema"]["properties"]  # on-demand schema
        assert hit["annotations"]["readOnlyHint"] is False  # unblock is a write
        # Case-insensitive, and description matching works too ("estimate" is not in the name
        # of any other tool; "effort" only appears in kanban_estimate's docstring).
        _, out = await call(client, "kanban_discover", {"query": "UNBLOCK"})
        assert "kanban_unblock" in [t["name"] for t in out["tools"]]
        _, out = await call(client, "kanban_discover", {"query": "effort estimate"})
        assert [t["name"] for t in out["tools"]] == ["kanban_estimate"]


async def test_discover_category_filter_and_unknown_category(hermes):
    async with _client(hermes, meta_tools=True) as client:
        _, out = await call(client, "kanban_discover", {"category": "attachments"})
        assert sorted(t["name"] for t in out["tools"]) == [
            "kanban_delete_attachment", "kanban_get_attachment",
            "kanban_list_attachments", "kanban_upload_attachment"]
        err, out = await call(client, "kanban_discover", {"category": "nope"})
        assert out["ok"] is False and out["error_type"] == "unknown_category"
        assert "core" in out["valid_categories"] and "llm" in out["valid_categories"]


async def test_discover_results_are_bounded(hermes):
    async with _client(hermes, meta_tools=True) as client:
        _, out = await call(client, "kanban_discover", {"query": "kanban"})
        assert out["count"] == DISCOVER_MAX_RESULTS == 20
        assert out["total_matching"] == 47 and out["truncated"] is True


async def test_discover_never_shows_disabled_tools(hermes):
    async with _client(hermes, meta_tools=True, enabled=["@core"]) as client:
        _, out = await call(client, "kanban_discover")
        assert out["total"] == 5
        assert {t for c in out["categories"].values() for t in c["tools"]} == set(
            ["kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock"])
        _, out = await call(client, "kanban_discover", {"query": "stats"})
        assert out["total_matching"] == 0


# --- kanban_call -------------------------------------------------------------

async def test_call_unknown_tool_suggests_close_matches(hermes):
    async with _client(hermes, meta_tools=True) as client:
        _, out = await call(client, "kanban_call", {"tool": "kanban_lst"})
        assert out["ok"] is False and out["error_type"] == "unknown_tool"
        assert "kanban_list" in out["close_matches"]
        assert out["known_tool_count"] == 47


async def test_call_cannot_recurse_into_the_meta_tools(hermes):
    async with _client(hermes, meta_tools=True) as client:
        for name in ("kanban_call", "kanban_discover"):
            _, out = await call(client, "kanban_call", {"tool": name})
            assert out["error_type"] == "unknown_tool", name


async def test_call_malformed_args_are_structured_validation_errors(hermes):
    async with _client(hermes, meta_tools=True) as client:
        # args is typed dict[str, Any] on kanban_call itself, so a non-object is rejected
        # by the SDK before dispatch (the handler's isinstance check is defense in depth).
        err, text = await call(client, "kanban_call", {"tool": "kanban_list", "args": "notadict"})
        assert err and ("dict" in text.lower() or "validation" in text.lower())
        _, out = await call(client, "kanban_call", {"tool": "kanban_comment", "args": {"task_id": "t"}})
        assert out["error_type"] == "validation_error"
        assert any(i["field"] == "body" for i in out["issues"])
        _, out = await call(client, "kanban_call",
                            {"tool": "kanban_list", "args": {"status": "bogus"}})
        assert out["error_type"] == "validation_error"


async def test_call_without_args_defaults_to_empty(hermes):
    async with _client(hermes, meta_tools=True) as client:
        result = await client.call_tool("kanban_call", {"tool": "kanban_list"})
        out = result.structured_content or json.loads("".join(c.text for c in result.content))
        # kanban_list returns rows + bound metadata (no "ok" key); an empty board yields none.
        assert out["tasks"] == [] and out["returned"] == 0 and out["truncated"] is False


async def test_call_dispatches_through_the_same_handlers(hermes):
    hermes.add("seeded", "blocked", id="t_seed")
    async with _client(hermes, meta_tools=True) as client:
        _, out = await call(client, "kanban_call",
                            {"tool": "kanban_unblock", "args": {"task_id": "t_seed"}})
        assert out["ok"] and out["status"] == "ready" and out["previous_status"] == "blocked"
        assert hermes.tasks["t_seed"]["status"] == "ready"


async def test_typed_and_meta_are_equivalent(hermes):
    fake_t, fake_m = FakeHermes(), FakeHermes()
    for fake in (fake_t, fake_m):
        fake.add("seeded", "blocked", id="t_seed")
    async with _client(fake_t) as typed, _client(fake_m, meta_tools=True) as meta:
        # create
        _, t_out = await call(typed, "kanban_create", {"title": "same", "body": "b"})
        _, m_out = await call(meta, "kanban_call",
                              {"tool": "kanban_create", "args": {"title": "same", "body": "b"}})
        assert t_out == m_out and fake_t.tasks == fake_m.tasks
        tid = t_out["task_id"]
        # list / show / comment / unblock / bulk
        for t_args, m_args in (
            (("kanban_list", {}), ("kanban_call", {"tool": "kanban_list", "args": {}})),
            (("kanban_show", {"task_id": tid}),
             ("kanban_call", {"tool": "kanban_show", "args": {"task_id": tid}})),
            (("kanban_comment", {"task_id": tid, "body": "hi"}),
             ("kanban_call", {"tool": "kanban_comment", "args": {"task_id": tid, "body": "hi"}})),
            (("kanban_unblock", {"task_id": "t_seed"}),
             ("kanban_call", {"tool": "kanban_unblock", "args": {"task_id": "t_seed"}})),
            (("kanban_bulk_update", {"ids": [tid], "status": "done"}),
             ("kanban_call", {"tool": "kanban_bulk_update", "args": {"ids": [tid], "status": "done"}})),
        ):
            _, t_out = await call(typed, t_args[0], t_args[1])
            _, m_out = await call(meta, m_args[0], m_args[1])
            assert t_out == m_out, t_args
        assert fake_t.tasks == fake_m.tasks


# --- policy: disabled ops invisible everywhere -------------------------------

async def test_bulk_bypass_cannot_reach_disabled_verbs(hermes):
    async with _client(hermes, meta_tools=True,
                       disabled=["kanban_complete", "kanban_archive"]) as client:
        _, out = await call(client, "kanban_call",
                            {"tool": "kanban_bulk_update", "args": {"ids": ["a"], "status": "done"}})
        assert out["error_type"] == "bulk_policy"
        assert out["violations"] == [{"feature": "status=done", "disabled_tool": "kanban_complete"}]
        _, out = await call(client, "kanban_call",
                            {"tool": "kanban_bulk_update", "args": {"ids": ["a"], "archive": True}})
        assert out["violations"] == [{"feature": "archive", "disabled_tool": "kanban_archive"}]
        # An allowed bulk still goes through.
        _, out = await call(client, "kanban_call",
                            {"tool": "kanban_bulk_update", "args": {"ids": ["a"], "status": "todo"}})
        assert out["ok"] and out["echo"]["json"]["status"] == "todo"


def test_bulk_policy_violations_unit():
    selected = {"kanban_list", "kanban_move"}
    assert _bulk_policy_violations({"status": "done"}, selected) == [
        {"feature": "status=done", "disabled_tool": "kanban_complete"}]
    assert _bulk_policy_violations({"ids": ["x"], "status": "ready"}, selected) == []
    # False/None features are off, so they cannot bypass anything.
    assert _bulk_policy_violations({"ids": ["x"], "archive": False, "reclaim_first": False},
                                   selected) == []
    assert _bulk_policy_violations({"ids": ["x"], "archive": True},
                                   selected) == [{"feature": "archive",
                                                  "disabled_tool": "kanban_archive"}]


async def test_denied_meta_tool_is_removed_and_globs_validate(hermes):
    async with _client(hermes, meta_tools=True, disabled=["kanban_call"]) as client:
        assert {t.name for t in (await client.list_tools()).tools} == {"kanban_discover"}
        _, out = await call(client, "kanban_discover", {"query": "unblock"})
        assert out["ok"]
    # A glob that matches every tool (and both meta names) empties the selection.
    with pytest.raises(ValueError, match="tool selection is empty"):
        _client(hermes, meta_tools=True, disabled=["kanban_*"])


async def test_allow_list_keeps_meta_tools_registered(hermes):
    async with _client(hermes, meta_tools=True, enabled=["kanban_list"]) as client:
        assert {t.name for t in (await client.list_tools()).tools} == set(META_TOOL_NAMES)
        _, out = await call(client, "kanban_discover")
        assert out["total"] == 1
        _, out = await call(client, "kanban_call", {"tool": "kanban_stats"})
        assert out["error_type"] == "tool_not_allowed"


# --- error hygiene -----------------------------------------------------------

async def test_meta_errors_do_not_disclose_the_token(hermes):
    # Runtime-derived mismatch: the client sends a token the fake does not accept -> 401.
    fake_token = hermes.token
    client_token = fake_token + "-nope"
    hermes.token = client_token
    async with _client(hermes, token=fake_token, meta_tools=True) as client:
        _, out = await call(client, "kanban_call", {"tool": "kanban_list"})
        assert out["error_type"] == "tool_error" and "401" in out["message"]
        blob = json.dumps(out)
        assert fake_token not in blob and client_token not in blob
        _, out = await call(client, "kanban_call", {"tool": "kanban_comment", "args": {}})
        blob = json.dumps(out)
        assert fake_token not in blob and client_token not in blob