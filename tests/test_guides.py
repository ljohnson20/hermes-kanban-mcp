"""Bundled workflow guides: MCP resources, the callable fallback tools, and policy behaviour."""

from __future__ import annotations

from importlib import resources

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.guides import GUIDES_VERSION, TOPICS, build_index, guide_topics, read_guide
from hermes_kanban_mcp.server import build_server
from tests.conftest import call

pytestmark = pytest.mark.anyio

INDEX_URI = "kanban://guides/index"


# --- manifest / shipped files -------------------------------------------------

def test_manifest_matches_shipped_files():
    skills = resources.files("hermes_kanban_mcp").joinpath("skills")
    names = sorted(p.name for p in skills.iterdir() if p.name.endswith(".md"))
    assert names == sorted(f"{t.topic}.md" for t in TOPICS)


def test_read_guide_unknown_lists_valid_topics():
    with pytest.raises(ValueError) as exc:
        read_guide("nope")
    assert "delegation" in str(exc.value)


def test_index_manifest_covers_every_tool():
    text = build_index()
    assert GUIDES_VERSION in text
    for topic in TOPICS:
        assert topic.topic in text and topic.title in text


# --- resources -----------------------------------------------------------------

async def test_guide_resources_are_listed(mcp_client):
    result = await mcp_client.list_resources()
    uris = {r.uri for r in result.resources}
    assert uris == {INDEX_URI} | {f"kanban://guides/{t.topic}" for t in TOPICS}
    for r in result.resources:
        assert r.mime_type == "text/markdown" and r.description and r.name


async def test_index_resource_is_versioned_and_complete(mcp_client):
    result = await mcp_client.read_resource(INDEX_URI)
    text = result.contents[0].text
    assert GUIDES_VERSION in text
    for topic in TOPICS:
        assert topic.topic in text


async def test_every_guide_reads_and_covers_its_tools(mcp_client):
    for topic in TOPICS:
        result = await mcp_client.read_resource(f"kanban://guides/{topic.topic}")
        text = result.contents[0].text
        assert text.startswith("#")
        for tool in topic.tools:
            assert tool in text, (topic.topic, tool)


# --- callable fallback tools ----------------------------------------------------

async def test_guide_list_tool(mcp_client):
    err, out = await call(mcp_client, "kanban_guide_list")
    assert not err
    assert out["guides_version"] == GUIDES_VERSION
    assert out["topics"] == guide_topics()
    assert {row["topic"] for row in out["topics"]} == {t.topic for t in TOPICS}


async def test_guide_get_tool_matches_resource(mcp_client):
    err, out = await call(mcp_client, "kanban_guide_get", {"topic": "delegation"})
    assert not err
    resource = (await mcp_client.read_resource("kanban://guides/delegation")).contents[0].text
    assert out["content"] == resource
    assert out["guides_version"] == GUIDES_VERSION


async def test_guide_get_unknown_topic_is_an_error(mcp_client):
    err, out = await call(mcp_client, "kanban_guide_get", {"topic": "nope"})
    assert err
    assert "delegation" in out


async def test_guide_tools_are_read_only_and_idempotent(mcp_client):
    by_name = {t.name: t for t in (await mcp_client.list_tools()).tools}
    for name in ("kanban_guide_list", "kanban_guide_get"):
        ann = by_name[name].annotations
        assert ann.read_only_hint is True and ann.idempotent_hint is True
        assert ann.destructive_hint is False and ann.open_world_hint is False


# --- operator policy -------------------------------------------------------------

async def test_guide_tools_obey_the_allowlist_and_resources_survive(hermes):
    """HERMES_KANBAN_TOOLS=@core drops the fallback tools; resources are policy-independent."""
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, enabled=["@core"])
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "kanban_guide_list" not in names and "kanban_list" in names
        uris = {r.uri for r in (await client.list_resources()).resources}
        assert INDEX_URI in uris and len(uris) == len(TOPICS) + 1
    await http.aclose()


async def test_guide_tools_obey_the_denylist(hermes):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, disabled=["kanban_guide*"])
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "kanban_guide_list" not in names and "kanban_guide_get" not in names
        assert "kanban_list" in names
    await http.aclose()