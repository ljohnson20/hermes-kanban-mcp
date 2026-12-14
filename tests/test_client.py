"""HermesClient: URL joining, auth header, board param, error mapping."""

from __future__ import annotations

import httpx
import pytest

from hermes_kanban_mcp.client import HermesClient, HermesError
from tests.fake_hermes import FakeHermes

pytestmark = pytest.mark.anyio


async def test_sends_bearer_token_and_hits_plugin_prefix():
    fake = FakeHermes(token="secret")
    tid = fake.add("x")
    c = HermesClient("http://hermes.test:9119/", token="secret", transport=fake.transport)
    data = await c.get_task(tid)
    assert data["task"]["id"] == tid
    req = fake.requests[-1]
    assert req.headers["authorization"] == "Bearer secret"
    assert req.url.path == f"/api/plugins/kanban/tasks/{tid}"


async def test_keeps_reverse_proxy_path_prefix():
    fake = FakeHermes(token=None, mount="/hermes")
    fake.add("x", id="t1")
    c = HermesClient("https://proxy.lan/hermes", transport=fake.transport)
    await c.get_task("t1")
    assert fake.requests[-1].url.path == "/hermes/api/plugins/kanban/tasks/t1"
    assert "authorization" not in fake.requests[-1].headers


async def test_missing_or_wrong_token_is_401_error():
    fake = FakeHermes(token="secret")
    fake.add("x", id="t1")
    c = HermesClient("http://hermes.test", token="wrong", transport=fake.transport)
    with pytest.raises(HermesError) as ei:
        await c.get_task("t1")
    assert ei.value.status == 401 and ei.value.detail == "Unauthorized"


async def test_default_board_and_per_call_override():
    fake = FakeHermes(token=None)
    fake.add("x", id="t1")
    c = HermesClient("http://hermes.test", default_board="eng-pipeline", transport=fake.transport)
    await c.get_task("t1")
    assert fake.requests[-1].url.params["board"] == "eng-pipeline"
    await c.get_task("t1", board="other")
    assert fake.requests[-1].url.params["board"] == "other"


async def test_no_board_param_when_unset():
    fake = FakeHermes(token=None)
    c = HermesClient("http://hermes.test", transport=fake.transport)
    await c.get_board()
    assert "board" not in fake.requests[-1].url.params


async def test_404_detail_is_surfaced():
    fake = FakeHermes(token=None)
    c = HermesClient("http://hermes.test", transport=fake.transport)
    with pytest.raises(HermesError) as ei:
        await c.get_task("nope")
    assert ei.value.status == 404
    assert "task nope not found" in str(ei.value)


async def test_task_id_cannot_escape_route():
    fake = FakeHermes(token=None)
    c = HermesClient("http://hermes.test", transport=fake.transport)
    with pytest.raises(HermesError):
        await c.get_task("../board")
    assert fake.requests[-1].url.raw_path.endswith(b"/tasks/..%2Fboard")


async def test_transport_failure_becomes_hermes_error():
    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)

    c = HermesClient("http://hermes.test", transport=httpx.MockTransport(boom))
    with pytest.raises(HermesError) as ei:
        await c.get_board()
    assert ei.value.status is None and "connection refused" in ei.value.detail


def test_base_url_required():
    with pytest.raises(ValueError):
        HermesClient("")
