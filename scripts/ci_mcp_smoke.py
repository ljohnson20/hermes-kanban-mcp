#!/usr/bin/env python3
"""Dependency-free MCP smoke test for the streamable-HTTP endpoint.

Performs a real MCP ``initialize`` handshake, sends ``notifications/initialized``,
then ``tools/list`` and asserts the expected tool surface. Standard library only,
so it can run on a bare CI host against a freshly built or published container
image (no venv, no project dependencies).

Usage:
    python3 scripts/ci_mcp_smoke.py --url http://127.0.0.1:8000/mcp

Exit status is 0 on success, 1 on any failure (message on stderr).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-03-26"


def _post(url: str, payload: dict, session_id: str | None = None) -> tuple[dict | None, str | None]:
    """POST one JSON-RPC message; returns (parsed response or None, session id)."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["mcp-session-id"] = session_id
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read().decode()
            returned_session = response.headers.get("mcp-session-id")
            content_type = response.headers.get("content-type", "")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}: {exc.read().decode()[:400]}") from exc

    if not body.strip():
        return None, returned_session

    if "text/event-stream" in content_type:
        # Streamable HTTP may frame the reply as SSE events; find our response id.
        message = None
        for block in body.split("\n\n"):
            for line in block.splitlines():
                if not line.startswith("data:"):
                    continue
                try:
                    parsed = json.loads(line[len("data:"):].strip())
                except json.JSONDecodeError:
                    continue
                if parsed.get("id") == payload.get("id"):
                    message = parsed
                    break
            if message is not None:
                break
        if message is None:
            raise RuntimeError(f"no JSON-RPC response event for id={payload.get('id')} in SSE stream")
        return message, returned_session

    return json.loads(body), returned_session


def _unwrap(message: dict | None, what: str) -> dict:
    if message is None:
        raise RuntimeError(f"empty response to {what}")
    if "error" in message:
        raise RuntimeError(f"{what} returned error: {json.dumps(message['error'])[:400]}")
    result = message.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"{what} returned no result: {json.dumps(message)[:400]}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp",
                        help="streamable-HTTP MCP endpoint URL")
    parser.add_argument("--expect-tools", type=int, default=47,
                        help="expected number of exposed tools (default: 47, the full surface)")
    parser.add_argument("--require", default="kanban_list,kanban_show,kanban_create,kanban_comment,kanban_unblock",
                        help="comma-separated tool names that must be present")
    args = parser.parse_args(argv)

    init, session_id = _post(args.url, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "ci-mcp-smoke", "version": "1.0.0"},
        },
    })
    result = _unwrap(init, "initialize")
    server_info = result.get("serverInfo", {})
    print(f"initialize OK: server={server_info.get('name')} "
          f"protocol={result.get('protocolVersion')} session={'yes' if session_id else 'no'}")
    if not session_id:
        print("WARNING: server did not return an mcp-session-id header", file=sys.stderr)

    _post(args.url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id)

    listing, _ = _post(args.url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                       session_id)
    tools = _unwrap(listing, "tools/list").get("tools", [])
    names = {tool.get("name") for tool in tools}
    required = {name.strip() for name in args.require.split(",") if name.strip()}
    missing = required - names
    print(f"tools/list OK: {len(names)} tools")
    if missing:
        print(f"FAIL: missing required tools: {sorted(missing)}", file=sys.stderr)
        return 1
    if len(names) != args.expect_tools:
        print(f"FAIL: expected {args.expect_tools} tools, got {len(names)}", file=sys.stderr)
        return 1
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())