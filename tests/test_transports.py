"""Launch the real ``hermes-kanban-mcp`` entry point over stdio and streamable-http, as MCPHub would.

Hermes itself is a small threaded HTTP server serving the fake so the subprocess hits real sockets.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from mcp import Client, StdioServerParameters

from tests.conftest import call
from tests.fake_hermes import FakeHermes

pytestmark = pytest.mark.anyio

ENTRY = shutil.which("hermes-kanban-mcp", path=str(Path(sys.executable).parent))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_fake():
    """Serve a FakeHermes over a real socket; yields (base_url, fake)."""
    fake = FakeHermes(token="tok")
    fake.add("seeded", "blocked", id="t_seed")
    transport = fake.transport

    class Handler(BaseHTTPRequestHandler):
        def _go(self):
            n = int(self.headers.get("content-length") or 0)
            req = httpx.Request(self.command, f"http://fake{self.path}", headers=dict(self.headers),
                                content=self.rfile.read(n) if n else b"")
            resp = transport.handle_request(req)
            resp.read()
            self.send_response(resp.status_code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(resp.content)))
            self.end_headers()
            self.wfile.write(resp.content)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _go

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", fake
    srv.shutdown()


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_stdio_entrypoint(live_fake):
    url, fake = live_fake
    params = StdioServerParameters(command=ENTRY, args=[], env={
        **os.environ, "HERMES_URL": url, "HERMES_TOKEN": "tok", "MCP_TRANSPORT": "stdio",
        "HERMES_KANBAN_TOOLS": "@core"})
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"kanban_list", "kanban_show", "kanban_create", "kanban_comment", "kanban_unblock"}
        err, out = await call(client, "kanban_unblock", {"task_id": "t_seed"})
        assert not err and out["status"] == "ready"
    assert fake.tasks["t_seed"]["status"] == "ready"


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_streamable_http_entrypoint(live_fake):
    url, fake = live_fake
    port = _free_port()
    proc = subprocess.Popen(
        [ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port)],
        env={**os.environ, "HERMES_URL": url, "HERMES_TOKEN": "tok"},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read().decode())
                time.sleep(0.1)
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            err, out = await call(client, "kanban_create", {"title": "via http"})
            assert not err and out["status"] == "triage"
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert any(t["title"] == "via http" for t in fake.tasks.values())


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
def test_missing_url_fails_fast():
    env = {k: v for k, v in os.environ.items() if k != "HERMES_URL"}
    r = subprocess.run([ENTRY], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "HERMES_URL" in r.stderr


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
def test_meta_startup_handshake(live_fake):
    """The env preset collapses the surface and announces it on stderr at startup."""
    url, fake = live_fake
    r = subprocess.run([ENTRY], input="", env={**os.environ, "HERMES_URL": url,
                                               "HERMES_TOKEN": fake.token,
                                               "HERMES_KANBAN_META_TOOLS": "true"},
                       capture_output=True, text=True, timeout=30)
    assert "meta-tool mode active" in r.stderr
    assert "47 tools catalogued" in r.stderr


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_stdio_meta_entrypoint(live_fake):
    url, fake = live_fake
    params = StdioServerParameters(command=ENTRY, args=[], env={
        **os.environ, "HERMES_URL": url, "HERMES_TOKEN": fake.token, "MCP_TRANSPORT": "stdio",
        "HERMES_KANBAN_META_TOOLS": "true"})
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"kanban_discover", "kanban_call"}
        err, out = await call(client, "kanban_discover", {"query": "unblock"})
        assert not err and any(t["name"] == "kanban_unblock" for t in out["tools"])
        err, out = await call(client, "kanban_call",
                              {"tool": "kanban_unblock", "args": {"task_id": "t_seed"}})
        assert not err and out["status"] == "ready"
    assert fake.tasks["t_seed"]["status"] == "ready"


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_meta_flag_overrides_env(live_fake):
    """--no-meta-tools wins over HERMES_KANBAN_META_TOOLS=true (BooleanOptionalAction)."""
    url, fake = live_fake
    params = StdioServerParameters(command=ENTRY, args=["--no-meta-tools"], env={
        **os.environ, "HERMES_URL": url, "HERMES_TOKEN": fake.token, "MCP_TRANSPORT": "stdio",
        "HERMES_KANBAN_META_TOOLS": "true"})
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert len(names) == 47 and "kanban_discover" not in names


@pytest.mark.skipif(ENTRY is None, reason="hermes-kanban-mcp entry point not installed (run `uv sync`)")
async def test_streamable_http_meta_entrypoint(live_fake):
    url, fake = live_fake
    port = _free_port()
    proc = subprocess.Popen(
        [ENTRY, "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port),
         "--meta-tools"],
        env={**os.environ, "HERMES_URL": url, "HERMES_TOKEN": fake.token},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail(proc.stderr.read().decode())
                time.sleep(0.1)
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert names == {"kanban_discover", "kanban_call"}
            err, out = await call(client, "kanban_call",
                                  {"tool": "kanban_create", "args": {"title": "via meta http"}})
            assert not err and out["status"] == "triage"
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert any(t["title"] == "via meta http" for t in fake.tasks.values())


DOCKER_IMAGE = os.environ.get("HERMES_KANBAN_MCP_DOCKER_IMAGE")


@pytest.mark.skipif(not DOCKER_IMAGE or not shutil.which("docker"),
                    reason="set HERMES_KANBAN_MCP_DOCKER_IMAGE (e.g. hermes-kanban-mcp:test) to test the built image")
async def test_docker_image(live_fake):
    """Run the built image (streamable-http, as deployed) against the fake via host.docker.internal."""
    url, fake = live_fake
    fake_port = url.rsplit(":", 1)[1]
    port = _free_port()
    name = f"hermes-kanban-mcp-test-{port}"
    run = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:8000",
         "--add-host", "host.docker.internal:host-gateway",
         "-e", f"HERMES_URL=http://host.docker.internal:{fake_port}", "-e", "HERMES_TOKEN=tok",
         DOCKER_IMAGE], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    try:
        deadline = time.time() + 30
        last = None
        while time.time() < deadline:
            try:
                async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                    names = {t.name for t in (await client.list_tools()).tools}
                    assert len(names) == 47 and "kanban_complete" in names
                    err, out = await call(client, "kanban_unblock", {"task_id": "t_seed"})
                    assert not err, out
                    assert out["status"] == "ready"
                    break
            except AssertionError:
                raise
            except Exception as exc:  # container still starting
                last = exc
                time.sleep(0.5)
        else:
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            pytest.fail(f"container never served MCP: {last!r}\n{logs.stdout}{logs.stderr}")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    assert fake.tasks["t_seed"]["status"] == "ready"
