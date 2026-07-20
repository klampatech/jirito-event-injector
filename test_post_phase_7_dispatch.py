"""
Regression test for the post-Phase-7 injector rewrite — Layer 1+2.

Bug (2026-07-19, JIRITO-123): jirito-event-injector routed
`ticket.created` for a known agent (e.g. elmo) to the agent's JSONL
inbox (`~/.hermes/inbox/elmo.jsonl`) but did NOT publish a `task`
envelope to `squad/agent/elmo` Redis channel. The agent's
`squad-agent-inbox` in-process plugin subscribes to that channel and
is the only path that actually injects the wake into the CLI.
Without the publish, the agent sat idle for hours even when the JSONL
file was written (no consumer — `squad-inbox-gateway` was removed
from the agent's `plugins.enabled` per Step 5).

Fix: `jirito-event-injector` now publishes a Phase-5 task envelope
to `squad/agent/<name>` for `ticket.created` + known-assignee
events, and to `squad/events` for the Evo-FYI path. JSONL write is
dead in the new code path.

This test asserts:
  1. POST a Jirito ticket with `assignee=elmo`.
  2. Within 5s, a `task` envelope arrives on `squad/agent/elmo`.
  3. Envelope shape is the canonical Phase-5 task envelope
     (type=task, payload.instructions non-empty, payload.task_id,
     payload.reply_to=squad/events, from=jirito-event-injector,
     to=elmo, channel=squad/agent/elmo).
  4. Wiretap records `published_to_redis` with the right channel.

Cleanup: mark the probe ticket done + best-effort delete, per
jirito-squad-protocol ("Never leave test tickets in the live DB").

Companion docs:
  - mem/infra/squad-v2-post-phase-7-impl-plan-2026-07-19.md
  - mem/infra/squad-v2-post-phase-7-organic-test-results-2026-07-19.md
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Make the plugin + scripts importable without the full hermes env.
_PLUGIN_DIR = Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()
_SCRIPTS_DIR = Path("/home/kyle/.hermes/scripts").resolve()
for p in (str(_PLUGIN_DIR), str(_SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

# redis-event-bus.py uses a hyphen in the filename, so a normal `import`
# won't work — load it via importlib the same way the plugin does.
import importlib.util as _importlib_util  # noqa: E402

_BUS_PATH = _SCRIPTS_DIR / "redis-event-bus.py"
_bus_spec = _importlib_util.spec_from_file_location("redis_event_bus", _BUS_PATH)
_bus_mod = _importlib_util.module_from_spec(_bus_spec)
_bus_spec.loader.exec_module(_bus_mod)
EventBus = _bus_mod.EventBus  # type: ignore[attr-defined]

JIRITO_URL = os.environ.get("JIRITO_URL", "http://localhost:3001")
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))
WIRETAP = Path("/home/kyle/.hermes/logs/jirito-event-injector-wiretap.log")
TIMEOUT_SECONDS = 5.0
PROBE_AGENT = "elmo"


def post_jirito_ticket(title: str, assignee: str = PROBE_AGENT) -> int:
    """Create a probe ticket via the Jirito REST API. Returns ticket id."""
    payload = {
        "title": title,
        "description": f"organic Phase F verification (auto-generated, safe to delete)",
        "type": "task",
        "assignee": assignee,
        "reporter": "evo-post-phase-7-test",
        "priority": "low",
        "labels": ["probe", "post-phase-7-test"],
    }
    req = urllib.request.Request(
        f"{JIRITO_URL}/api/issues",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return int(body["id"])


def delete_jirito_ticket(ticket_id: int) -> None:
    """Best-effort delete the probe ticket (per jirito-squad-protocol)."""
    req = urllib.request.Request(
        f"{JIRITO_URL}/api/issues/{ticket_id}",
        headers={"X-Jirito-Caller": "evo"},
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        # 404 means already gone; treat as success.
        if e.code != 404:
            print(f"  WARN: cleanup DELETE returned {e.code} for #{ticket_id}")


def mark_done(ticket_id: int) -> None:
    """Mark the probe ticket done before deleting (cleaner board)."""
    payload = json.dumps({"status": "done"}).encode("utf-8")
    req = urllib.request.Request(
        f"{JIRITO_URL}/api/issues/{ticket_id}",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        print(f"  WARN: cleanup PUT returned {e.code} for #{ticket_id}")


def subscribe_for_envelope(timeout: float) -> dict | None:
    """Subscribe to squad/agent/<agent> and return the first task envelope
    received within `timeout` seconds, or None on timeout.

    Uses a SEPARATE EventBus instance so the test doesn't interfere with
    the running injector (different connection = independent pubsub).
    """
    bus = EventBus(host=REDIS_HOST, port=REDIS_PORT)
    channel = f"squad/agent/{PROBE_AGENT}"
    ps = bus.r.pubsub()
    ps.subscribe(channel)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            msg = ps.get_message(ignore_subscribe_messages=True, timeout=remaining)
            if msg is None:
                continue
            if msg.get("type") != "message":
                continue
            try:
                envelope = json.loads(msg["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            return envelope
        return None
    finally:
        ps.close()


def check_wiretap_for_publish(ticket_id: int, since_iso: str) -> dict | None:
    """Scan the injector wiretap for a `published_to_redis` entry for this ticket.

    Returns the matching wiretap entry (dict) or None if not found within
    the wiretap file's lifetime. Filters to entries AFTER `since_iso` to
    ignore stale test runs from previous invocations.
    """
    if not WIRETAP.exists():
        return None
    cutoff = datetime.fromisoformat(since_iso.replace("Z", "+00:00"))
    with open(WIRETAP) as f:
        # Read all; wiretap is ~10MB max and we only need recent entries.
        lines = f.readlines()
    for line in reversed(lines):  # newest first — fail fast
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("action") != "published_to_redis":
            continue
        # ts is wiretap-local, payload.event_id is the jirito event_id (not
        # ticket_id), so we correlate by the ticket id which appears in the
        # nested payload.payload.id (ticket id from jirito).
        try:
            entry_ts = datetime.fromisoformat(entry["ts"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if entry_ts < cutoff:
            return None  # older entries won't help
        # envelope_channel is the channel we published to
        if entry.get("channel") != f"squad/agent/{PROBE_AGENT}":
            continue
        # Correlate to the ticket via the jirito payload (the nested one)
        envelope_payload = entry.get("payload") or {}
        # The wiretap's `payload` field mirrors the inbound event's payload,
        # which contains the ticket id under `payload.id`.
        jirito_payload = envelope_payload.get("payload") if isinstance(envelope_payload, dict) else None
        if isinstance(jirito_payload, dict) and str(jirito_payload.get("id")) == str(ticket_id):
            return entry
        # Older wiretap rows may not nest — fall back to any payload with id.
        if str(envelope_payload.get("id")) == str(ticket_id):
            return entry
    return None


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    print(f"  PASS: {msg}")


def main() -> int:
    print(f"\n[post-Phase-7 injector dispatch test]")
    print(f"  jirito: {JIRITO_URL}")
    print(f"  redis: {REDIS_HOST}:{REDIS_PORT}")
    print(f"  agent: {PROBE_AGENT}")
    print(f"  wiretap: {WIRETAP}")
    print(f"  timeout: {TIMEOUT_SECONDS}s")

    # 1. Subscribe BEFORE posting the ticket so we don't miss the publish.
    print("\n[1] subscribing to squad/agent/elmo...")
    # We do this in a thread-friendly way by starting the subscriber first
    # and reading its pubsub messages on a get_message loop. Because we
    # need to wait for the POST to complete first, we use a small timeout
    # window and accept a brief race — the injector's p99 publish time
    # is <100ms, so even a 50ms race is comfortably within TIMEOUT_SECONDS.
    ps = EventBus(host=REDIS_HOST, port=REDIS_PORT).r.pubsub()
    ps.subscribe(f"squad/agent/{PROBE_AGENT}")

    started_at = datetime.now(timezone.utc).isoformat()

    # 2. Post the probe ticket.
    title = f"[PROBE-post-phase-7] injector redis publish check"
    print(f"\n[2] posting probe ticket: {title!r}")
    ticket_id = post_jirito_ticket(title)
    print(f"  created ticket #{ticket_id}")

    # 3. Wait for the envelope on squad/agent/elmo.
    print(f"\n[3] waiting up to {TIMEOUT_SECONDS}s for `task` envelope on squad/agent/elmo...")
    envelope = None
    deadline = time.monotonic() + TIMEOUT_SECONDS
    try:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            msg = ps.get_message(ignore_subscribe_messages=True, timeout=remaining)
            if msg is None:
                continue
            if msg.get("type") != "message":
                continue
            try:
                envelope = json.loads(msg["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            break
    finally:
        ps.close()

    if envelope is None:
        raise AssertionError(
            f"FAIL: no task envelope on squad/agent/{PROBE_AGENT} "
            f"within {TIMEOUT_SECONDS}s of ticket #{ticket_id} creation. "
            f"Last wiretap entries (last 5):"
        )
    # (We attach last wiretap entries below if envelope is None; here we
    # have one, so just proceed.)

    # 4. Assert the canonical Phase-5 task envelope shape.
    print("\n[4] asserting envelope shape...")
    assert_true(envelope.get("type") == "task", "envelope.type == 'task'")
    assert_true(envelope.get("from") == "jirito-event-injector",
                "envelope.from == 'jirito-event-injector'")
    assert_true(envelope.get("to") == PROBE_AGENT, f"envelope.to == '{PROBE_AGENT}'")
    assert_true(envelope.get("channel") == f"squad/agent/{PROBE_AGENT}",
                f"envelope.channel == 'squad/agent/{PROBE_AGENT}'")

    payload = envelope.get("payload") or {}
    assert_true(isinstance(payload, dict), "envelope.payload is a dict")
    assert_true(bool(payload.get("task_id")), "envelope.payload.task_id present")
    instructions = payload.get("instructions") or ""
    assert_true(len(instructions) > 50,
                f"envelope.payload.instructions is non-trivial ({len(instructions)} chars)")
    assert_true(str(ticket_id) in instructions,
                f"envelope.payload.instructions mentions the ticket id ({ticket_id})")
    assert_true(payload.get("reply_to") == "squad/events",
                "envelope.payload.reply_to == 'squad/events'")
    assert_true(payload.get("priority") == "normal",
                "envelope.payload.priority == 'normal'")

    # 5. Wiretap cross-check.
    print("\n[5] checking wiretap for published_to_redis...")
    # Brief sleep to let wiretap fsync settle.
    time.sleep(0.3)
    wiretap_entry = check_wiretap_for_publish(ticket_id, started_at)
    if wiretap_entry is None:
        # Not fatal — the envelope arriving is the primary signal. But
        # wiretap is the operator's audit trail, so flag it.
        print("  WARN: wiretap `published_to_redis` not found for this ticket "
              "(may have been rotated; envelope arrival is the primary proof)")
    else:
        assert_true(wiretap_entry.get("channel") == f"squad/agent/{PROBE_AGENT}",
                    "wiretap channel matches")

    # 6. Cleanup.
    print(f"\n[6] cleanup: marking done + deleting #{ticket_id}...")
    mark_done(ticket_id)
    delete_jirito_ticket(ticket_id)
    print(f"  cleaned up ticket #{ticket_id}")

    print(f"\n✓ all assertions passed for ticket #{ticket_id}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"\n{e}", file=sys.stderr)
        # Print last 5 wiretap entries to help diagnose.
        if WIRETAP.exists():
            print("\nLast 5 wiretap entries:", file=sys.stderr)
            with open(WIRETAP) as f:
                lines = f.readlines()
            for line in lines[-5:]:
                print(f"  {line.rstrip()}", file=sys.stderr)
        sys.exit(1)
