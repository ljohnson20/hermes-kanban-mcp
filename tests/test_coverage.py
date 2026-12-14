"""Every route in Hermes' Kanban plugin router is wrapped by a tool or explicitly excluded.

Opt-in: point it at a hermes-agent checkout (or the single file) and it scans the router source,
so new upstream routes fail this test instead of silently going missing:

    HERMES_AGENT_SRC=/path/to/hermes-agent uv run pytest tests/test_coverage.py -v
    HERMES_KANBAN_PLUGIN_API=/path/to/plugin_api.py uv run pytest tests/test_coverage.py -v
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import EXCLUDED_ROUTES, build_server


def _plugin_api() -> Path | None:
    if os.environ.get("HERMES_KANBAN_PLUGIN_API"):
        return Path(os.environ["HERMES_KANBAN_PLUGIN_API"])
    if os.environ.get("HERMES_AGENT_SRC"):
        return Path(os.environ["HERMES_AGENT_SRC"]) / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    return None


SRC = _plugin_api()
ROUTE_RE = re.compile(r'^@router\.(get|post|patch|put|delete|websocket)\(\s*"([^"]+)"', re.M)


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _wrapped() -> set[tuple[str, str]]:
    specs = build_server(HermesClient("http://x")).kanban_all_tool_specs
    return {(m, _norm(p)) for s in specs.values() for m, p in s.routes}


def test_declared_routes_look_sane():
    for method, path in _wrapped():
        assert method in {"GET", "POST", "PATCH", "PUT", "DELETE"} and path.startswith("/")


@pytest.mark.skipif(SRC is None, reason="set HERMES_AGENT_SRC or HERMES_KANBAN_PLUGIN_API to scan the real router")
def test_every_upstream_route_is_covered():
    upstream = {(m.upper(), _norm(p)) for m, p in ROUTE_RE.findall(SRC.read_text())}
    assert len(upstream) > 10, f"found suspiciously few routes in {SRC}"
    excluded = {(m, _norm(p)) for m, p in EXCLUDED_ROUTES}
    wrapped = _wrapped()
    missing = upstream - wrapped - excluded
    assert not missing, f"upstream routes with no tool and no exclusion: {sorted(missing)}"
    stale = (wrapped | excluded) - upstream
    assert not stale, f"tools reference routes upstream no longer has: {sorted(stale)}"
