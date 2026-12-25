# Notification behavior

Getting durable updates about tasks without polling. Tools: `kanban_home_channels`,
`kanban_home_subscribe`, `kanban_home_unsubscribe`.

## Home-channel subscriptions

- `kanban_home_channels(task_id=...)`: messaging platforms with a configured home channel;
  with a task id, it also reports whether that task is subscribed.
- `kanban_home_subscribe` / `kanban_home_unsubscribe` (both idempotent): send or stop a
  task's updates to a platform's home channel.

These are **passive** notifications: state changes appear in the channel; they do not wake
a running session.

## Hermes-side subscriptions (context)

A task created from a gateway, TUI or Desktop chat is subscribed to its completion and
block events by default — the create result's `subscribed` flag says which. Classic CLI,
cron and scripted creates are not subscribed; subscribe afterwards with the home-channel
tools (or `hermes kanban notify-subscribe`, whose `--notifier-profile` selects the agent
that delivers the notification). Dashboard/HTTP creates have no calling session, so
nothing subscribes automatically.

## Events

`kanban_show` returns a task's events — the durable transition log (`promoted`, `claimed`,
`completed`, `blocked`, `review_requested`, `changes_requested`, `reclaimed`, `crashed`,
`timed_out`, `gave_up`, ...). The live `/events` WebSocket is intentionally not wrapped:
MCP tools are request/response.