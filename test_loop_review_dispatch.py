#!/usr/bin/env python3
"""Regression + live E2E test for the §2.3 loop/review handoff.

This test covers the full review signal path:
  Jirito ticket.review -> jirito-event-injector -> Redis loop/review
  -> squad-relay subscription / Evo wake handling.

Run directly (not via pytest discovery):
    python3 test_loop_review_dispatch.py

The live portion creates a disposable, assignee=evo probe ticket, moves it to
review, observes the Redis envelope, checks the relay subscriber/trace, then
marks the ticket done and deletes it in a finally block.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import types
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_DIR = Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()
RELAY_DIR = Path("/home/kyle/.hermes/plugins/squad-relay").resolve()
SCRIPTS_DIR = Path("/home/kyle/.hermes/scripts").resolve()
for path in (PLUGIN_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

# The injector imports only formatting + its optional loop-state loader, but
# these stubs keep this test runnable without the full Hermes runtime.
for module_name in ("hermes_plugin", "hermes_plugins", "hermes.utils", "hermes"):
    if module_name not in sys.modules:
        module = types.ModuleType(module_name)
        module.__path__ = []
        sys.modules[module_name] = module

class _StubContext:
    pass

sys.modules["hermes_plugin"].PluginContext = _StubContext

from plugin import JiritoEventInjector  # type: ignore  # noqa: E402

# Load squad-relay directly from its standalone plugin path. It is intentionally
# not part of the injector repository, but the handoff requires a regression
# check that the live relay subscribes to loop/review and wakes Evo.
relay_spec = importlib.util.spec_from_file_location(
    "squad_relay_loop_review_test", RELAY_DIR / "plugin.py"
)
assert relay_spec and relay_spec.loader
relay_module = importlib.util.module_from_spec(relay_spec)
relay_spec.loader.exec_module(relay_module)
SquadRelay = relay_module.SquadRelay

JIRITO_URL = os.environ.get("JIRITO_URL", "http://localhost:3001")
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))
WIRETAP = Path("/home/kyle/.hermes/logs/jirito-event-injector-wiretap.log")
RELAY_WIRETAP = Path("/home/kyle/.hermes/logs/squad-relay-wiretap.log")
TIMEOUT_SECONDS = 5.0


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(f"FAIL: {message}")
    print(f"  PASS: {message}")


def make_injector() -> JiritoEventInjector:
    injector = JiritoEventInjector.__new__(JiritoEventInjector)
    injector.known_agents = {"elmo", "bert", "ernie", "grover"}
    injector.fyi_on_assigned = True
    injector._wiretap = lambda *_args, **_kwargs: None
    return injector


def review_payload(ticket_id: int | str) -> dict:
    return {
        "id": ticket_id,
        "title": "[PROBE-loop-review] review routing check",
        "description": "Disposable review routing verification; safe to delete.",
        "assignee": "evo",
        "prUrl": "https://github.com/klampatech/jirito-event-injector/pull/1",
        "projectId": "default",
        "labels": ["probe", "verification", "e2e"],
        "from": "inprogress",
        "to": "review",
    }


def test_unit_route_shape() -> dict:
    print("\n[1] unit route shape: ticket.review -> loop/review")
    payload = review_payload(987654)
    data = {"event_id": "review-unit-event", "event_type": "ticket.review"}
    routes = make_injector()._route_event(
        "ticket.review", payload, "review-unit-event", data
    )
    assert_true(len(routes) == 1, "ticket.review produces exactly one route")
    route = routes[0]
    assert_true(route["channel"] == "loop/review", "route channel == loop/review")
    assert_true(route["event_type"] == "loop.review", "route event_type == loop.review")
    envelope = route["envelope"]
    assert_true(envelope["type"] == "task", "envelope.type == task")
    assert_true(envelope["from"] == "jirito-event-injector", "envelope.from is injector")
    assert_true(envelope["to"] == "evo", "envelope.to == evo")
    assert_true(envelope["channel"] == "loop/review", "envelope.channel == loop/review")
    body = envelope["payload"]
    assert_true(body["dispatch_kind"] == "DISPATCH", "payload.dispatch_kind == DISPATCH")
    assert_true("987654" in body["instructions"], "instructions mention the ticket id")
    assert_true(body["reply_to"] == "squad/events", "payload.reply_to == squad/events")
    return envelope


def test_unit_relay_wake(envelope: dict) -> None:
    print("\n[2] unit relay behavior: loop/review is an Evo wake")
    relay = SquadRelay(config={"wake_on": ["loop.review"]})
    assert_true("loop/review" in relay.channels, "relay subscribes to loop/review")

    discord_messages: list[str] = []
    injected: list[dict] = []
    relay._send_discord = discord_messages.append

    class Context:
        def inject_synthetic_event(self, text: str, **kwargs) -> bool:
            injected.append({"text": text, "kwargs": kwargs})
            return True

    relay._ctx = Context()
    relay._handle_event("loop/review", envelope)
    assert_true(discord_messages, "loop/review is relayed to Discord")
    assert_true("987654" in discord_messages[0], "Discord relay mentions the ticket id")
    assert_true(injected, "gateway relay invokes the synthetic Evo wake")
    assert_true("987654" in injected[0]["text"], "synthetic wake mentions the ticket id")


def post_ticket() -> int:
    payload = {
        "title": "[PROBE-loop-review] live review channel check",
        "description": "Disposable §2.3 loop/review verification; safe to delete.",
        "type": "task",
        "assignee": "evo",
        "reporter": "evo-loop-review-test",
        "priority": "low",
        "labels": ["probe", "verification", "e2e", "loop-review"],
    }
    request = urllib.request.Request(
        f"{JIRITO_URL}/api/issues",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return int(json.loads(response.read())["id"])


def move_to_review(ticket_id: int) -> None:
    request = urllib.request.Request(
        f"{JIRITO_URL}/api/issues/{ticket_id}",
        data=json.dumps({"status": "review"}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Jirito-Caller": "evo",
        },
        method="PUT",
    )
    with urllib.request.urlopen(request, timeout=5):
        pass


def mark_done(ticket_id: int) -> None:
    payload = {
        "status": "done",
        "verification": "loop/review E2E observed; disposable probe cleanup",
    }
    request = urllib.request.Request(
        f"{JIRITO_URL}/api/issues/{ticket_id}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Jirito-Caller": "evo",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=5):
            pass
    except urllib.error.HTTPError as error:
        print(f"  WARN: cleanup PUT returned {error.code}")


def delete_ticket(ticket_id: int) -> None:
    request = urllib.request.Request(
        f"{JIRITO_URL}/api/issues/{ticket_id}",
        headers={"X-Jirito-Caller": "evo"},
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(request, timeout=5):
            pass
    except urllib.error.HTTPError as error:
        if error.code != 404:
            print(f"  WARN: cleanup DELETE returned {error.code}")


def wait_for_message(pubsub, timeout: float) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = pubsub.get_message(
            ignore_subscribe_messages=True,
            timeout=max(0.1, deadline - time.monotonic()),
        )
        if not message or message.get("type") != "message":
            continue
        try:
            envelope = json.loads(message["data"])
        except (TypeError, json.JSONDecodeError):
            continue
        return envelope
    return None


def wiretap_has_ticket(path: Path, ticket_id: int, since: datetime) -> bool:
    if not path.exists():
        return False
    for line in reversed(path.read_text().splitlines()):
        raw_line = line
        prefix_ts = ""
        if line.startswith("[") and "] " in line:
            prefix_ts, raw_line = line[1:].split("] ", 1)
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        try:
            timestamp = datetime.fromisoformat(
                str(prefix_ts or row.get("ts", "")).replace("Z", "+00:00")
            )
        except ValueError:
            continue
        if timestamp < since:
            break
        raw = json.dumps(row)
        if str(ticket_id) in raw:
            return True
    return False


def run_live(envelope_for_shape: dict) -> None:
    print("\n[3] live E2E: subscribe before creating review ticket")
    from redis import Redis

    redis_client = Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
    pubsub = redis_client.pubsub()
    pubsub.subscribe("loop/review")
    ticket_id: int | None = None
    started = datetime.now(timezone.utc)
    try:
        ticket_id = post_ticket()
        print(f"  created disposable ticket #{ticket_id}")
        move_to_review(ticket_id)
        print(f"  moved #{ticket_id} to review")

        envelope = wait_for_message(pubsub, TIMEOUT_SECONDS)
        assert_true(envelope is not None, f"received envelope within {TIMEOUT_SECONDS}s")
        assert_true(envelope.get("type") == "task", "live envelope.type == task")
        assert_true(envelope.get("from") == "jirito-event-injector", "live envelope.from is injector")
        assert_true(envelope.get("to") == "evo", "live envelope.to == evo")
        assert_true(envelope.get("channel") == "loop/review", "live envelope.channel == loop/review")
        payload = envelope.get("payload") or {}
        assert_true(payload.get("dispatch_kind") == "DISPATCH", "live dispatch_kind == DISPATCH")
        assert_true(str(ticket_id) in str(payload.get("instructions", "")), "live instructions mention ticket id")
        assert_true(payload.get("reply_to") == "squad/events", "live reply_to == squad/events")
        assert_true(envelope_for_shape["channel"] == "loop/review", "unit and live route agree on channel")

        subscriber_counts = dict(redis_client.pubsub_numsub("loop/review"))
        print(f"  loop/review subscriber probe: {subscriber_counts}")
        assert_true(subscriber_counts.get("loop/review", 0) >= 1, "loop/review has a live subscriber")
        time.sleep(0.3)
        assert_true(
            wiretap_has_ticket(WIRETAP, ticket_id, started),
            "injector wiretap contains the live ticket",
        )
        relay_deadline = time.monotonic() + TIMEOUT_SECONDS
        while time.monotonic() < relay_deadline and not wiretap_has_ticket(
            RELAY_WIRETAP, ticket_id, started
        ):
            time.sleep(0.1)
        assert_true(
            wiretap_has_ticket(RELAY_WIRETAP, ticket_id, started),
            f"relay wiretap contains the live ticket within {TIMEOUT_SECONDS}s",
        )
    finally:
        pubsub.close()
        redis_client.close()
        if ticket_id is not None:
            print(f"\n[4] cleanup: marking done + deleting #{ticket_id}")
            mark_done(ticket_id)
            delete_ticket(ticket_id)
            print(f"  cleaned up ticket #{ticket_id}")


def main() -> int:
    envelope = test_unit_route_shape()
    test_unit_relay_wake(envelope)
    if os.environ.get("LOOP_REVIEW_SKIP_LIVE") == "1":
        print("\n✓ unit assertions passed (live E2E skipped by environment)")
    else:
        run_live(envelope)
        print("\n✓ loop/review assertions and live E2E passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"\n{error}", file=sys.stderr)
        raise SystemExit(1)
