from __future__ import annotations

import json
from typing import Any

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import build_server
from tests.fake_hermes import FakeHermes


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def hermes() -> FakeHermes:
    return FakeHermes(token="secret")


@pytest.fixture
async def mcp_client(hermes: FakeHermes):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, default_author="test-agent")
    async with Client(server) as client:
        yield client
    await http.aclose()


async def call(client: Client, name: str, args: dict[str, Any] | None = None) -> tuple[bool, Any]:
    """Call a tool; return (is_error, payload). Payload is parsed JSON on success, text on error."""
    result = await client.call_tool(name, args or {})
    text = "".join(getattr(c, "text", "") for c in result.content)
    if result.is_error:
        return True, text
    if result.structured_content is not None:
        return False, result.structured_content
    return False, json.loads(text)
