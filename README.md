# hermes-kanban-mcp

An MCP server that gives agents a **limited** view of a self-hosted
[Hermes Agent](https://github.com/NousResearch/hermes-agent) Kanban board, through the
dashboard's HTTP API (`/api/plugins/kanban/*`).

| MCP tool         | Hermes endpoint                                   | Notes |
| ---------------- | ------------------------------------------------- | ----- |
| `kanban_list`    | `GET /board`                                      | Flattens the board into compact rows. Filters: `status`, `assignee`, `tenant`, `include_archived`, `limit` (default 50, max 200). |
| `kanban_show`    | `GET /tasks/{id}`                                 | Full task, comments, runs and links. Drops heartbeat events and keeps only the last 50 events. |
| `kanban_create`  | `POST /tasks` with `triage: true`                 | **Always lands in Triage.** No assignee, workspace or model overrides. |
| `kanban_comment` | `POST /tasks/{id}/comments`                       | `author` defaults to `HERMES_KANBAN_MCP_AUTHOR`. |
| `kanban_unblock` | `GET /tasks/{id}` then `PATCH /tasks/{id}` with `{"status":"ready"}` | Refuses unless the task is `blocked` or `scheduled` (see below). |

Not exposed: complete, review verdicts, assign/reassign, archive, delete, dispatch, links, and
boards.

**Why unblock checks first.** Hermes has no dedicated unblock route. The dashboard unblocks by
setting `status=ready`, and the same PATCH does something different depending on the task's
current status:

- from `review`, it *reopens the review*, which is a verdict;
- from `running`, it reclaims the run and kills the worker.

So `kanban_unblock` reads the task first and only sends the PATCH for `blocked` or `scheduled`.
A small race remains: the status could change between the read and the PATCH.

## Configuration

| Env var             | Flag            | Default       | Purpose |
| ------------------- | --------------- | ------------- | ------- |
| `HERMES_URL`        | `--hermes-url`  | *(required)*  | Hermes gateway Webapp base URL (gateway Webapp default 9120; standalone `hermes serve`/`hermes dashboard` default 9119 — use whichever one you run), e.g. `http://hermes.lan:9120`. A path prefix (from a reverse proxy) is kept. |
| `HERMES_TOKEN`      | (env only)      | none          | Sent as `Authorization: Bearer …`. This is Hermes' `HERMES_DASHBOARD_SESSION_TOKEN`. |
| `HERMES_BOARD`      | `--board`       | active board  | Default board slug. Each tool also accepts `board` to override it. |
| `HERMES_KANBAN_MCP_AUTHOR` | `--author`      | `hermes-kanban-mcp`  | Default comment author. |
| `HERMES_TIMEOUT`    | `--timeout`     | `30`          | HTTP timeout in seconds. |
| `MCP_TRANSPORT`     | `--transport`   | `stdio`       | `stdio`, `streamable-http` or `sse`. |
| `MCP_HOST`          | `--host`        | `127.0.0.1`   | Bind address for the HTTP transports. Use `0.0.0.0` in a container. |
| `MCP_PORT`          | `--port`        | `8000`        | Port for the HTTP transports. The MCP endpoint path is `/mcp`. |

### Hermes-side requirements

0. **Hermes ≥ 0.23.0** if Hermes listens on anything but loopback. The `session-token` sign-in
   provider first shipped in v0.23.0. On older versions with the sign-in gate on (any LAN bind),
   only browser-login sessions are accepted, so a static token gets `401` and `/api/status` never
   lists `session-token`. Check with `curl -s http://<host>:<port>/api/status | jq .version`.
1. **Auth token.** Hermes gates every `/api/` route. There is no UI or CLI that mints an API
   token; you provision one yourself as `HERMES_DASHBOARD_SESSION_TOKEN` in the environment of
   the Hermes gateway process, then give the same value to this server as `HERMES_TOKEN`:

   ```sh
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))'   # >= 32 chars, or Hermes warns
   ```

   - Set it on the gateway's service (systemd `Environment=`, launchd plist, Docker/k8s env from a
     Secret), or as `HERMES_DASHBOARD_SESSION_TOKEN=file:/path/to/token` to read it from a secret
     file. A line in `~/.hermes/.env` works only if the launcher doesn't already inject its own
     value: an inherited value wins over `.env`.
   - Restart the gateway. If unset, Hermes mints a random per-process token you can't retrieve.
   - It can sit alongside a browser sign-in (password / OIDC / Nous); it's just one more accepted
     credential. Leave `dashboard.session_token_auth.enabled` at its default (true).
   - Verify:
     ```sh
     curl -s http://<host>:9120/api/status | jq '.auth_required, .auth_providers'   # should list "session-token"
     curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TOKEN" \
       http://<host>:9120/api/plugins/kanban/board                                 # 200
     ```

   `API_SERVER_KEY` is **not** this token: it authenticates Hermes' separate OpenAI-compatible API
   server (port 8642), and the dashboard rejects it. Basic-auth / OIDC logins don't work either:
   they issue short-lived browser sessions, not a static credential a service can hold.

   The token is full, owner-level access to that Hermes (not just Kanban), with no per-user
   identity. Treat it like a password and keep it in a Secret.
2. **Host header.** Hermes checks the `Host` header:
   - On a specific-interface bind (e.g. `--host 192.168.1.50`), the hostname in `HERMES_URL`
     must be that bind address or the host from `dashboard.public_url`.
   - On a `0.0.0.0` bind, any host is accepted.
   - On a loopback bind, only `localhost` and `127.0.0.1` are accepted. That means MCPHub in
     another container or pod cannot reach Hermes; bind Hermes to `0.0.0.0` or set
     `public_url`.
3. **Comment authors.** With a personal login (OIDC or basic auth) Hermes ignores the `author`
   you send and uses the signed-in identity. With the session token, it keeps your `author`.

## Development

```sh
uv sync
uv run pytest            # unit + in-process MCP + real stdio/HTTP subprocess tests

# test the built container image (streamable-http, against the fake via host.docker.internal)
docker build -t hermes-kanban-mcp:test .
HERMES_KANBAN_MCP_DOCKER_IMAGE=hermes-kanban-mcp:test uv run pytest -k docker -v
```

The suite runs against a fake Hermes (`tests/fake_hermes.py`) whose routes, response shapes and
status codes are copied from `plugins/kanban/dashboard/plugin_api.py`. It covers:

- **The exposed surface:** exactly 5 tools, and `kanban_create` has no `triage` or `assignee`
  argument.
- **Triage forcing.**
- **List filters and limits.**
- **Unblock guards:** one test per refused status, checking no PATCH is ever sent.
- **Error mapping:** 401, 404 and 409 responses and transport failures become MCP tool errors
  that carry Hermes' `detail`.
- **Real transports:** the actual `hermes-kanban-mcp` entry point, run over stdio and streamable-http.

**Before going live**, run the live smoke test against your real instance. It creates one
`[hermes-kanban-mcp live test] …` triage task, exercises every tool, then deletes the task. The test
needs an explicit **scratch board** and never falls back to your active board. That way, if
`auto_decompose` is on, the decomposer can't fan the test task out to your real profiles.

```sh
hermes kanban boards create mcp-scratch --name "MCP scratch"
HERMES_LIVE_URL=http://hermes.lan:9120 HERMES_TOKEN=... HERMES_LIVE_BOARD=mcp-scratch \
  uv run pytest -m live -v
```

There is also an opt-in **contract test** (`tests/test_contract.py`). It sends `HermesClient`
through the *real* hermes-agent Kanban router (in-process, temp `HERMES_HOME`), which checks the
fake against the actual code. It needs hermes-agent installed in a **separate** venv, so this
project doesn't take on Hermes' dependencies:

```sh
git clone --depth 1 https://github.com/NousResearch/hermes-agent /tmp/hermes-agent
uv venv /tmp/contract-venv -p 3.12
VIRTUAL_ENV=/tmp/contract-venv uv pip install -e /tmp/hermes-agent -e . pytest anyio fastapi
HERMES_AGENT_SRC=/tmp/hermes-agent /tmp/contract-venv/bin/pytest tests/test_contract.py -v
```

Interactive poking: `npx @modelcontextprotocol/inspector uv run hermes-kanban-mcp` (with `HERMES_URL`
and `HERMES_TOKEN` exported).

## Getting it into MCPHub (without publishing to PyPI/npm)

MCPHub supports two kinds of server. A *stdio* server is a `command` plus `args` that MCPHub
spawns itself, the way you've used `npx`/`uvx`. A *remote* server is one MCPHub reaches by URL
(`type: streamable-http`). The official `samanhappy/mcphub` image already includes `uv`/`uvx`,
Python and git. Pick one of the three options below.

### Option A: `uvx` straight from a git repo (closest to what you already do)

`uvx` can install from any git URL, so nothing goes to PyPI. This repo is public at
<https://github.com/ljohnson20/hermes-kanban-mcp>, so MCPHub needs no credentials to fetch it.
Always pin a tag (`@v0.1.0`), not `main`: MCPHub runs whatever the ref points to, with your
Hermes token in its environment. (A private fork also works, but then MCPHub needs a GitHub
token in the URL.)

Add this to `mcp_settings.json`, or add it in the MCPHub UI as a stdio server:

```json
{
  "mcpServers": {
    "hermes-kanban": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ljohnson20/hermes-kanban-mcp@v0.1.0", "hermes-kanban-mcp"],
      "env": {
        "HERMES_URL": "http://hermes.lan:9120",
        "HERMES_TOKEN": "${HERMES_TOKEN}",
        "HERMES_BOARD": "eng-pipeline"
      }
    }
  }
}
```

`${HERMES_TOKEN}` is expanded from MCPHub's own environment, so set it on the MCPHub
container or pod (e.g. from a k8s Secret) instead of writing it into the JSON.

For a **private** repo, the MCPHub container needs git credentials. Use
`git+https://<token>@github.com/...` with a read-only fine-grained PAT, or `git+ssh://` with a
mounted deploy key. Mount the uv cache (`/root/.cache/uv`) as a volume so restarts don't
reinstall the server.

### Option B: mount the source into the MCPHub container (no git remote at all)

Copy or bind-mount this folder into the MCPHub container, e.g. `-v /srv/hermes-kanban-mcp:/opt/hermes-kanban-mcp:ro`
or a k8s `hostPath`/PVC. Then:

```json
"hermes-kanban": {
  "command": "uvx",
  "args": ["--from", "/opt/hermes-kanban-mcp", "hermes-kanban-mcp"],
  "env": { "HERMES_URL": "http://hermes.lan:9120", "HERMES_TOKEN": "${HERMES_TOKEN}" }
}
```

This is the simplest option, but every update means re-copying files and restarting the server
in MCPHub. uv caches local-path installs, so add `"--reinstall"` to `args` (or clear the cache)
after changing the code.

### Option C: run it as its own service and register it by URL (recommended for k3s)

Build the image, push it to your registry, and run it next to MCPHub:

```sh
docker build -t registry.lan/hermes-kanban-mcp:0.1.0 .
docker push registry.lan/hermes-kanban-mcp:0.1.0
docker run -d --name hermes-kanban-mcp -p 8000:8000 \
  -e HERMES_URL=http://hermes.lan:9120 -e HERMES_TOKEN=... registry.lan/hermes-kanban-mcp:0.1.0
```

In k3s, use a Deployment with that image, `HERMES_TOKEN` from a Secret, and a ClusterIP Service
on port 8000. Then register it in MCPHub:

```json
"hermes-kanban": {
  "type": "streamable-http",
  "url": "http://hermes-kanban-mcp.<namespace>.svc.cluster.local:8000/mcp"
}
```

With this option the code and its dependencies live in an immutable, versioned image. MCPHub
doesn't need git credentials or a uv cache, and a crash in this server can't affect MCPHub's
process.

**Security note:** in streamable-http mode this server has no auth of its own. Anyone who can
reach port 8000 can create, comment on and unblock tasks. Keep it on a ClusterIP Service (or a
private Docker network), don't expose it through an ingress, and let agents connect through
MCPHub, which enforces bearer auth on `/mcp`.

### Connecting agents

Agents connect to MCPHub, not to this server directly:

- `http://<mcphub>:3000/mcp/hermes-kanban` for just this server, or
- `/mcp/<group>` if you put it in a group,

using an MCPHub bearer key.
