# hermes-kanban-mcp

An MCP server for a self-hosted [Hermes Agent](https://github.com/NousResearch/hermes-agent)
Kanban board, through the dashboard's HTTP API (`/api/plugins/kanban/*`).

It wraps every **agent-facing** route of Hermes' Kanban plugin API in 47 tools, enough for
creating, working and debugging tickets. `tests/test_coverage.py` checks this against Hermes
v0.23.6. A few routes are left out on purpose:

- **Admin writes:** creating, updating, deleting, switching, exporting and importing boards;
  editing or auto-generating profile descriptions; changing orchestration settings. These are
  Hermes administration, not agent work, and some do a lot of damage, such as hard-deleting a
  whole board or rewriting `config.yaml`. Use the dashboard or the `hermes` CLI for them. Their
  read-only counterparts (`kanban_list_boards`, `kanban_list_profiles`,
  `kanban_get_orchestration`) are included for debugging.
- **The `/events` WebSocket:** MCP tools are request/response, and `kanban_show` already
  returns a task's events.

The full list with reasons is `EXCLUDED_ROUTES` in `server.py`.

## Choosing which tools are on

Agents get only the tools you enable. Each tool is one capability: status changes are split one
per verb (complete, request review, reopen review, block, schedule, move, reopen, archive), with no
generic "set status" tool. So you can, for example, allow filing and commenting but never
completion. There are three places to switch tools off:

1. **MCPHub:** toggle tools on the server's Tools list, or pick them per group. Every tool
   carries MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`), so MCPHub's
   group filters for read-only or destructive tools work.
2. **Claude / the agent's own MCP config:** allow or deny individual tool names.
3. **This server:** `HERMES_KANBAN_TOOLS` (allowlist) and `HERMES_KANBAN_EXCLUDE_TOOLS`
   (denylist). Both are comma-separated and take tool names, globs, or a preset:
   - `@core`: the original five (list, show, create-to-triage, comment, unblock);
   - `@readonly`: every tool that changes nothing;
   - `@all`.

   A tool removed here doesn't exist for any client, so it's the strongest of the three. For
   example, `HERMES_KANBAN_TOOLS=@core` restores the v0.1.0 behavior exactly, and
   `HERMES_KANBAN_EXCLUDE_TOOLS=kanban_delete*,kanban_bulk_update,kanban_terminate_run`
   keeps everything except those.

`kanban_bulk_update` can set any status on many tasks at once, which gets around per-verb
toggles. Only enable it for agents you'd also trust with `kanban_complete` and `kanban_archive`.

## Discovery mode (optional)

`HERMES_KANBAN_META_TOOLS=true` (or `--meta-tools`) collapses the 47-tool surface to two meta
tools, for clients that struggle with a large tool list:

- `kanban_discover(query, category)` — searches the tool catalog: names, descriptions, input
  schemas and annotation hints. An empty query returns a per-category index; results are
  capped (`total_matching`/`truncated` report what was cut). It never touches the board.
- `kanban_call(tool, args)` — runs a catalogued tool. Args are validated against that tool's
  own schema before dispatch — the same handler and validation as typed mode. Unknown names
  return close matches, and `kanban_call` cannot call itself.

The full typed surface stays the compatibility default; nothing changes unless you opt in.
`HERMES_KANBAN_TOOLS`/`HERMES_KANBAN_EXCLUDE_TOOLS` (names, globs, `@core`, `@readonly`,
`@all`) apply to the catalog too: disabled tools are invisible to `kanban_discover` and
rejected by `kanban_call`. Only an explicit deny removes a meta tool itself.

One tightening applies in discovery mode: `kanban_call` enforces the bulk policy, so a
`kanban_bulk_update` whose verbs map to disabled tools (e.g. `status=done` while
`kanban_complete` is off) is refused with a `bulk_policy` error — the bulk path cannot bypass
per-verb toggles. Typed `kanban_bulk_update` keeps its documented bypass.

Meta annotations are conservative: `kanban_discover` is read-only and idempotent (catalog
lookup only); `kanban_call` is non-read-only and potentially destructive, because it can run
any catalogued tool.

## Tools

"Kind" is the tool's MCP annotation. **destructive** tools decide outcomes, stop workers, or
delete things. LLM tools call Hermes' auxiliary model and take a while (see `HERMES_LLM_TIMEOUT`).

#### Core (the v0.1 set, `@core`)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_list` | `GET /board` | read-only | List Kanban task summaries (id, title, status, assignee, priority, link/comment counts) so you can discover task ids. |
| `kanban_show` | `GET /tasks/{task_id}` | read-only | Read a task's full state: title, body, status, assignee, latest summary, comments, recent events, attachments, runs (attempts), parent/child links and child results. |
| `kanban_create` | `POST /tasks` | write | File a new task into the Triage column. |
| `kanban_comment` | `POST /tasks/{task_id}/comments` | write | Append a durable comment to a task's thread (questions, findings, rationale). |
| `kanban_unblock` | `PATCH /tasks/{task_id}` | write | Unblock a blocked (or scheduled) task. |

#### Create, edit, assign, delete

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_create_task` | `POST /tasks` | write | Create a task with every option Hermes supports (assignee, parents, workspace, model overrides, ...). |
| `kanban_edit` | `PATCH /tasks/{task_id}` | write | Edit a task's content and settings (title, body, priority, model/reasoning overrides). |
| `kanban_assign` | `POST /tasks/{task_id}/reassign` | write | Assign (or unassign) a task's profile. |
| `kanban_delete` | `DELETE /tasks/{task_id}` | **destructive** | Permanently delete a task (no undo). |

#### Status changes (one tool per verb)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_complete` | `PATCH /tasks/{task_id}` | **destructive** | Mark a task done (also how a review is approved). |
| `kanban_request_review` | `PATCH /tasks/{task_id}` | write | Send a 'ready' task to the Review column (optionally to a specific reviewer profile). |
| `kanban_reopen_review` | `PATCH /tasks/{task_id}` | **destructive** | Reject a review: send a task in 'review' back for more work (ready, or todo while a parent is open). |
| `kanban_block` | `PATCH /tasks/{task_id}` | write | Block a 'ready' task (Hermes allows nothing else here). |
| `kanban_schedule` | `PATCH /tasks/{task_id}` | write | Park a todo/ready/blocked task in 'scheduled' (waiting on time or an external event). |
| `kanban_move` | `PATCH /tasks/{task_id}` | write | Move an open task between triage, todo and ready (e.g. |
| `kanban_reopen` | `PATCH /tasks/{task_id}` | **destructive** | Reopen finished (done or archived) work. |
| `kanban_archive` | `PATCH /tasks/{task_id}` | **destructive** | Archive a task (hidden from the board, kept in history). |
| `kanban_bulk_update` | `POST /tasks/bulk` | **destructive** | Apply one change to many tasks; returns a per-id ok/error list. |

#### Dependencies

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_link` | `POST /links` | write | Make child_id depend on parent_id. |
| `kanban_unlink` | `DELETE /links` | **destructive** | Remove a dependency. |

#### Workers, runs, dispatch

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_reclaim` | `POST /tasks/{task_id}/reclaim` | **destructive** | Stop a running task's worker now (SIGTERM, then SIGKILL) and return the task to the queue. |
| `kanban_active_workers` | `GET /workers/active` | read-only | Every running worker: run id, task, profile, pid, heartbeat and claim expiry. |
| `kanban_get_run` | `GET /runs/{run_id}` | read-only | Read one run (attempt) of a task: status, outcome, summary, timings. |
| `kanban_inspect_run` | `GET /runs/{run_id}/inspect` | read-only | Live process stats for a run's worker (alive, cpu, memory, threads, command line). |
| `kanban_terminate_run` | `POST /runs/{run_id}/terminate` | **destructive** | Kill an in-flight run's worker (same effect as kanban_reclaim on its task). |
| `kanban_task_log` | `GET /tasks/{task_id}/log` | read-only | Worker stdout/stderr log for a task (the last `tail` bytes; default 20000). |
| `kanban_dispatch` | `POST /dispatch` | write | Run one dispatcher pass now (instead of waiting for the ~60 s tick): spawns workers for ready, assigned tasks. |

#### Board-level reads

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_stats` | `GET /stats` | read-only | Counts per status and per assignee, plus the age of the oldest ready task. |
| `kanban_assignees` | `GET /assignees` | read-only | Profiles that tasks can be assigned to (configured profiles plus any in use on the board). |
| `kanban_diagnostics` | `GET /diagnostics` | read-only | Tasks showing distress signals (stuck, crash loops, stale claims...), worst first. |
| `kanban_workflow` | `GET /workflow` | read-only | The board workflow: columns in order and which manual moves are allowed. |
| `kanban_config` | `GET /config` | read-only | Kanban dashboard preferences (default tenant, lane-by-profile, archived default, markdown). |
| `kanban_model_options` | `GET /model-options` | read-only | Providers and models valid for model_override. |
| `kanban_projects` | `GET /projects` | read-only | Projects a board can be scoped to (id, slug, name, primary path). |

#### Auxiliary-LLM helpers (slow)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_specify` | `POST /tasks/{task_id}/specify` | write, LLM | Have Hermes' specifier model rewrite a triage task into a full spec (title + body). |
| `kanban_decompose` | `POST /tasks/{task_id}/decompose` | write, LLM | Have Hermes' decomposer fan a triage task out into child tasks (returns child_ids). |
| `kanban_estimate` | `POST /tasks/{task_id}/estimate`<br>`POST /estimate` | read-only, LLM | Rough effort estimate (tokens, S/M/L complexity, rationale) from Hermes' auxiliary model. |

#### Attachments

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_list_attachments` | `GET /tasks/{task_id}/attachments` | read-only | List a task's attachments (id, filename, content type, size, uploader). |
| `kanban_get_attachment` | `GET /attachments/{attachment_id}` | read-only | Download an attachment. |
| `kanban_upload_attachment` | `POST /tasks/{task_id}/attachments` | write | Attach a file to a task (workers can read it). |
| `kanban_delete_attachment` | `DELETE /attachments/{attachment_id}` | **destructive** | Delete an attachment (file and record). |

#### Notifications

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_home_channels` | `GET /home-channels` | read-only | Messaging platforms with a configured home channel (Telegram, Discord, ...). |
| `kanban_home_subscribe` | `POST /tasks/{task_id}/home-subscribe/{platform}` | write | Send a task's updates to a platform's home channel. |
| `kanban_home_unsubscribe` | `DELETE /tasks/{task_id}/home-subscribe/{platform}` | write | Stop sending a task's updates to a platform's home channel. |

#### Boards, profiles & orchestration (read-only)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_list_boards` | `GET /boards` | read-only | Every board with task counts, its project, and which one is current. |
| `kanban_list_profiles` | `GET /profiles` | read-only | Installed Hermes profiles with their model, provider, description and skill count. |
| `kanban_get_orchestration` | `GET /orchestration` | read-only | Orchestration settings: orchestrator profile, default assignee, auto-decompose, auto-promote-children (explicit and resolved values). |

### Status guards

Hermes has no dedicated unblock, reopen or move routes. The dashboard does all of them with
`PATCH /tasks/{id}` and a target status, and that PATCH means different things depending on the
task's *current* status:

- `ready` from `blocked`/`scheduled` unblocks it;
- `ready` from `review` reopens the review, which is a verdict;
- `ready` from `running` reclaims the run and kills the worker.

- moving a `done`/`archived` task back re-gates its dependents and stops their workers.

Blocking, scheduling or requesting review on a `running` task also ends the live run.

So the tools that use it read the task first and refuse the wrong starting status, without
sending the PATCH. That keeps each tool's annotation honest: only tools marked **destructive**
can stop a worker or reverse an outcome.

- `kanban_unblock` accepts only `blocked`/`scheduled`.
- `kanban_reopen_review` accepts only `review`.
- `kanban_reopen` accepts only `done`/`archived`.
- `kanban_move` refuses `running`, `review`, `done` and `archived`.
- `kanban_block`, `kanban_schedule` and `kanban_request_review` refuse `running`. Use
  `kanban_reclaim` (destructive) first; it returns the task to `ready`.

A small race remains: the status could change between the read and the PATCH.

`kanban_create` always files into Triage and has no assignee argument, so you can enable it
without allowing dispatch. `kanban_create_task` has every option; an assigned, ungated task
lands in `ready` and can be picked up by a worker immediately.

## Configuration

| Env var             | Flag            | Default       | Purpose |
| ------------------- | --------------- | ------------- | ------- |
| `HERMES_URL`        | `--hermes-url`  | *(required)*  | Hermes gateway Webapp base URL (gateway Webapp default 9120; standalone `hermes serve`/`hermes dashboard` default 9119 — use whichever one you run), e.g. `http://hermes.lan:9120`. A path prefix (from a reverse proxy) is kept. |
| `HERMES_TOKEN`      | (env only)      | none          | Sent as `Authorization: Bearer …`. This is Hermes' `HERMES_DASHBOARD_SESSION_TOKEN`. |
| `HERMES_BOARD`      | `--board`       | active board  | Default board slug. Each tool also accepts `board` to override it. |
| `HERMES_KANBAN_MCP_AUTHOR` | `--author`      | `hermes-kanban-mcp`  | Default author for comments, uploads, specify and decompose. |
| `HERMES_TIMEOUT`    | `--timeout`     | `30`          | HTTP timeout in seconds. |
| `HERMES_LLM_TIMEOUT` | `--llm-timeout` | `180`        | Timeout for the auxiliary-LLM tools (specify, decompose, estimate). |
| `HERMES_KANBAN_TOOLS` | `--tools`     | all tools     | Allowlist: names, globs, `@core`, `@readonly`, `@all`. |
| `HERMES_KANBAN_EXCLUDE_TOOLS` | `--exclude-tools` | none | Denylist, same syntax. |
| `HERMES_KANBAN_META_TOOLS` | `--meta-tools` / `--no-meta-tools` | off | Discovery mode: expose `kanban_discover` + `kanban_call` only (see above). |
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

- **The surface:** all 47 tools annotated, admin writes absent, outcome tools marked destructive, and
  `kanban_create` still unable to assign or skip triage.
- **Tool selection:** presets, globs, the denylist, and bad input.
- **Request shapes:** for every tool, the method, path, query string and body it sends. That
  includes sending `?board=` only on board-scoped routes and URL-encoding path segments.
- **Status guards:** one test per refused status for unblock, reopen-review, reopen, move, block,
  schedule and request-review, each checking that no PATCH is sent.
- **Attachments:** text and binary round trips, size caps, and upload validation.
- **Timeouts:** the LLM tools use `HERMES_LLM_TIMEOUT`.
- **Error mapping:** 401, 404 and 409 responses and transport failures become MCP tool errors
  that carry Hermes' `detail`.
- **Real transports:** the actual `hermes-kanban-mcp` entry point, run over stdio (with
  `HERMES_KANBAN_TOOLS=@core`) and streamable-http.
- **Discovery mode:** the collapsed two-tool surface, catalog search/category bounding,
  disabled-tool invisibility, the bulk-policy enforcement in `kanban_call`, typed/meta
  equivalence, and the stdio/streamable-http meta handshakes (`tests/test_meta.py`,
  `tests/test_transports.py`).

**Route coverage.** `tests/test_coverage.py` scans the real router source for `@router.*`
routes. It fails if a route has no tool and isn't listed in `EXCLUDED_ROUTES`, or if a tool
points at a route upstream removed. New upstream routes therefore surface as a decision: wrap
the route or exclude it. Run it after a Hermes upgrade:

```sh
HERMES_AGENT_SRC=/path/to/hermes-agent uv run pytest tests/test_coverage.py -v
```

**Before going live**, run the live tests against your real instance. They need an explicit
**scratch board** and never fall back to your active board, so an `auto_decompose` decomposer
can't fan test tasks out to your real profiles.

- `test_live_roundtrip` covers the core tools.
- `test_live_extended` covers the rest while keeping its tasks away from the dispatcher and the
  auto-decomposer:
  - it creates no triage tasks;
  - its gate task is scheduled the moment it's created;
  - every other task depends on that gate, so it stays in `todo`;
  - nothing is assigned.

Every task they create is deleted at the end.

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
Always pin a tag (`@v0.2.0`), not `main`: MCPHub runs whatever the ref points to, with your
Hermes token in its environment. (A private fork also works, but then MCPHub needs a GitHub
token in the URL.)

Add this to `mcp_settings.json`, or add it in the MCPHub UI as a stdio server:

```json
{
  "mcpServers": {
    "hermes-kanban": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ljohnson20/hermes-kanban-mcp@v0.2.0", "hermes-kanban-mcp"],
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

If you enable the LLM tools (`kanban_specify`, `kanban_decompose`, `kanban_estimate`), raise the server's **Timeout** in MCPHub (Runtime & Advanced;
default 60000 ms) to at least `HERMES_LLM_TIMEOUT` (180 s), e.g. `200000`. Otherwise MCPHub
gives up before Hermes answers. To limit tools at the source, add `HERMES_KANBAN_TOOLS` or
`HERMES_KANBAN_EXCLUDE_TOOLS` to the same `env` block.

**Upgrading:** change the tag in the `--from` argument (e.g. `@v0.1.0` → `@v0.2.0`) and save;
MCPHub restarts the server with the new version. **v0.2.0 adds 42 tools** (complete, delete,
reclaim, terminate, bulk update, ...). Every agent with a key for this server gets
them unless you restrict them in the same edit. Either add
`HERMES_KANBAN_TOOLS=@core` (plus whatever you want to add), or toggle the tools off in MCPHub
before agents reconnect.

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
reach port 8000 can use every enabled tool, including destructive ones. Keep it on a ClusterIP Service (or a
private Docker network), don't expose it through an ingress, and let agents connect through
MCPHub, which enforces bearer auth on `/mcp`.

### Connecting agents

Agents connect to MCPHub, not to this server directly:

- `http://<mcphub>:3000/mcp/hermes-kanban` for just this server, or
- `/mcp/<group>` if you put it in a group,

using an MCPHub bearer key.
