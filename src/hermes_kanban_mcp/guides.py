"""Bundled workflow guides (skills): MCP resources plus a callable fallback.

Six concise, platform-neutral guides ship inside the package under ``skills/`` and
are exposed two ways, so clients without MCP resources support are not left out:

- MCP resources: ``kanban://guides/index`` (versioned index) and ``kanban://guides/<topic>``
  (``text/markdown``). Enumerate with ``resources/list``, read with ``resources/read``.
- Callable fallback: the ``kanban_guide_list`` / ``kanban_guide_get`` tools return the same
  content for clients that only speak tools. They are ordinary tools, so
  ``HERMES_KANBAN_TOOLS`` / ``HERMES_KANBAN_EXCLUDE_TOOLS`` switch them off like anything else.

Resources are registered regardless of tool policy: they change nothing, and clients that do
not support resources ignore them. Guides are documentation only; no board state changes.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from importlib import resources
from typing import Any, Callable


GUIDES_VERSION = "1.0.0"


@dataclass(frozen=True)
class GuideTopic:
    topic: str              # also skills/<topic>.md and kanban://guides/<topic>
    title: str
    description: str
    tools: tuple[str, ...]  # tools the guide covers (index table + tests)


TOPICS: tuple[GuideTopic, ...] = (
    GuideTopic(
        "task-creation", "Task creation",
        "Filing work: triage vs ready, assignees, parents, idempotency, verification.",
        ("kanban_create", "kanban_create_task", "kanban_edit", "kanban_move", "kanban_specify"),
    ),
    GuideTopic(
        "delegation", "Dependency-aware delegation",
        "Choosing assignees, parent gating, links, support cards, releasing dependents.",
        ("kanban_assign", "kanban_link", "kanban_unlink", "kanban_list_profiles", "kanban_assignees"),
    ),
    GuideTopic(
        "review-handoffs", "Reviews and handoffs",
        "Same-card review vs downstream review cards, verdicts, handoff summaries.",
        ("kanban_request_review", "kanban_complete", "kanban_reopen_review", "kanban_comment"),
    ),
    GuideTopic(
        "diagnostics", "Diagnostics",
        "Distress signals, logs, runs, workers, stats and retry forensics.",
        ("kanban_diagnostics", "kanban_task_log", "kanban_active_workers",
         "kanban_get_run", "kanban_inspect_run", "kanban_stats"),
    ),
    GuideTopic(
        "state-changes", "Safe state changes",
        "Per-verb guards, what each status move really does, bulk updates, destructive tools.",
        ("kanban_unblock", "kanban_block", "kanban_schedule", "kanban_move", "kanban_reopen",
         "kanban_archive", "kanban_delete", "kanban_bulk_update", "kanban_reclaim",
         "kanban_terminate_run"),
    ),
    GuideTopic(
        "notifications", "Notification behavior",
        "Home-channel subscriptions, passive notify vs wake, creation-time subscriptions.",
        ("kanban_home_channels", "kanban_home_subscribe", "kanban_home_unsubscribe"),
    ),
)


def _skills_dir():
    return resources.files("hermes_kanban_mcp").joinpath("skills")


def guide_topics() -> list[dict[str, Any]]:
    """Manifest rows for the fallback list tool and the generated index."""
    return [
        {"topic": t.topic, "title": t.title, "description": t.description,
         "uri": f"kanban://guides/{t.topic}", "tools": list(t.tools)}
        for t in TOPICS
    ]


def read_guide(topic: str) -> str:
    """The guide markdown for ``topic``. ValueError lists the valid topics."""
    if topic not in {t.topic for t in TOPICS}:
        raise ValueError(f"unknown guide {topic!r}; available topics: "
                         f"{', '.join(t.topic for t in TOPICS)}")
    return (_skills_dir() / f"{topic}.md").read_text(encoding="utf-8")


def build_index() -> str:
    """Generate the versioned index resource from the manifest (never drifts)."""
    lines = [
        f"# Hermes Kanban workflow guides (version {GUIDES_VERSION})",
        "",
        "Concise, platform-neutral guidance for agents using this MCP server's kanban_* "
        "tools. The guides ship inside the server package; reading them changes no board "
        "state. Read the guide for the tools you are about to use.",
        "",
        "## Index",
        "",
        "| Topic | Domain | Tools covered | Resource |",
        "| --- | --- | --- | --- |",
    ]
    for t in TOPICS:
        tools = ", ".join(f"`{name}`" for name in t.tools)
        lines.append(f"| `{t.topic}` | {t.title} | {tools} | `kanban://guides/{t.topic}` |")
    lines.extend([
        "",
        "## Conventions",
        "",
        "- **List before you act.** Resolve task ids and profiles with `kanban_list`, "
        "`kanban_assignees`, `kanban_list_profiles`; never guess ids.",
        "- **Verify writes.** After create, edit or status changes, re-read with "
        "`kanban_show` and check the status and fields you intended.",
        "- **Errors are structured.** Tool errors carry Hermes' `detail`; read it before "
        "retrying.",
        "- **Idempotency.** `kanban_create` / `kanban_create_task` accept `idempotency_key` "
        "for retry-safe automation; status verbs refuse the wrong starting status instead "
        "of patching blindly.",
        "- **Prefer the narrowest tool.** Each status change has its own tool; there is no "
        "generic status setter, and `kanban_bulk_update` bypasses the per-verb guards.",
    ])
    return "\n".join(lines) + "\n"


def register_guide_resources(mcp) -> int:
    """Register the index and every topic guide as MCP resources. Returns the count."""
    def reader(text: str) -> Callable[[], str]:
        return lambda: text

    count = 0
    try:
        index_text = build_index()
    except Exception as exc:  # pragma: no cover - the manifest is static
        print(f"[hermes-kanban-mcp] warning: guide index not registered: {exc}", file=sys.stderr)
        index_text = ""
    if index_text:
        mcp.resource(
            "kanban://guides/index",
            name="guides-index",
            description=f"Hermes Kanban workflow guide index (version {GUIDES_VERSION})",
            mime_type="text/markdown",
        )(reader(index_text))
        count += 1
    for topic in TOPICS:
        try:
            text = read_guide(topic.topic)
        except (OSError, ValueError) as exc:
            print(f"[hermes-kanban-mcp] warning: guide {topic.topic!r} not registered: {exc}",
                  file=sys.stderr)
            continue
        mcp.resource(
            f"kanban://guides/{topic.topic}",
            name=f"guide-{topic.topic}",
            description=f"{topic.title}: {topic.description}",
            mime_type="text/markdown",
        )(reader(text))
        count += 1
    return count