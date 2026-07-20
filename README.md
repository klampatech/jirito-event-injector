# jirito-event-injector

Standalone Hermes plugin that bridges Jirito ticket events to the Squad v2.0 Redis pub/sub backbone.

## What it does

- Subscribes to `jirito_events` on Redis
- Routes ticket events (`ticket.created`, `ticket.review`, `ticket.assigned`, etc.) to agent-specific Redis channels (`squad/agent/<name>`) via `EventBus.publish_to()`
- Posts FYI notifications to Discord for triage events
- No JSONL writes in the production path

## Architecture

- **Layer 1**: `_route_event()` returns a list of `{channel, event_type, envelope}` routes
- **Layer 2**: `_handle_event()` publishes each route via `EventBus.publish_to()`
- **Layer 3**: Discord FYI posts (existing)
- **Layer 4**: squad-relay subscription (downstream consumer)

## Testing

Run individual test files directly (do not use pytest discovery):

```
python3 test_post_phase_7_dispatch.py
python3 test_instance_id_gate.py
python3 test_route_suppress_fyi_noise.py
```

## Deployment

Plugin is deployed as a systemd user service: `jirito-event-injector.service`
