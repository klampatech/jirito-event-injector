"""
Instance ID gate (defense in depth against test-fixture noise).

Bug (2026-06-29): Playwright e2e tests created real tickets via the
browser UI flow (e.g., e2e.spec.mjs:73 "E2E UI Created Issue",
tests.spec.mjs:1943 "Issue A" / "Counter Issue"). The X-Jirito-Silent
header was set for direct API calls in helpers.mjs but NOT for
page-originated fetches. As a result, ticket.created events leaked
into the squad wiretap and Discord #operations received
"[JIRITO TRIAGE] #107: Issue A / Counter Issue" wakes for fixtures
no user asked us to triage.

Fix (this test):
  1. PRIMARY — playwright.config.mjs adds `use.extraHTTPHeaders =
     {'X-Jirito-Silent': '1'}` so the test backend's emitEvent()
     short-circuits and never writes a webhook_outbox row.
  2. BACKUP — server/webhooks.ts now stamps each event envelope with
     `instance_id` (= $JIRITO_INSTANCE_ID, default "prod"). The
     Playwright global setup sets JIRITO_INSTANCE_ID=test for the
     test backend proc. This injector's _handle_event drops events
     whose instance_id != self's (default "prod") at the wiretap
     gate with action="skipped_other_instance".

This test pins the BACKUP gate's invariants.

Invariants:
  1. envelope.instance_id != self.instance_id → event dropped,
     wiretapped as skipped_other_instance, NO inbox written.
  2. envelope.instance_id == self.instance_id → event passes through
     to wake_on / route pipeline as normal.
  3. envelope with NO instance_id (legacy jirito pre-2026-06-29) →
     event passes through. Backward-compat: don't silently break a
     deployment that hasn't redeployed the server yet.
  4. envelope.instance_id mismatch is logged with both observed and
     expected ids so an operator can audit cross-instance flow.
"""

import sys
import time
from pathlib import Path

# Make the plugin importable
sys.path.insert(0, str(Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()))

import importlib
import types

# Stub hermes modules so we can import the plugin class without the full
# runtime. Same trick as test_route_suppress_fyi_noise.py.
for mod_name in ("hermes_plugin", "hermes_plugins", "hermes.utils", "hermes"):
    if mod_name not in sys.modules:
        m = types.ModuleType(mod_name)
        m.__path__ = []
        sys.modules[mod_name] = m


class _StubContext:
    pass


sys.modules["hermes_plugin"].PluginContext = _StubContext

from plugin import JiritoEventInjector  # type: ignore


def make_plugin(instance_id="prod", **overrides):
    """Build a plugin instance with sane test defaults.

    Skips __init__'s runtime side effects (no redis pubsub, no logger).
    """
    p = JiritoEventInjector.__new__(JiritoEventInjector)
    p.cooldown_seconds = 2.0
    p.cooldown_bypass_types = {"ticket.review"}
    p.fyi_on_assigned = overrides.get("fyi_on_assigned", True)
    p.wake_on = {
        "ticket.review",
        "ticket.created",
        "ticket.updated",
        "ticket.moved",
        "ticket.commented",
        "ticket.assigned",
    }
    p.dedup_cache_size = 500
    from collections import deque
    import threading
    p._dedup = deque(maxlen=500)
    p._lock = threading.Lock()
    p._last_wake_ts = 0.0
    p._per_ticket_event_ts = {}
    p._per_ticket_lock = None
    p._ctx = None  # forces JSONL inbox fallback path (no in-process inject)
    p.review_completion_to_discord = False  # don't try to publish Discord fyi for tests
    # NEW 2026-07-02: synthesizer attributes. Set explicitly so the
    # test runs without going through __init__ (which would also start
    # the Redis listener and other side effects).
    p.synthesize_task_completed = False  # disabled for these tests
    p.synthesize_ttl_seconds = 3600.0
    p._active_dispatches = {}
    p.jirito_url = "http://localhost:3001"
    p.verify_ticket_exists = False
    p.verify_timeout_seconds = 1.0
    p.instance_id = instance_id
    # Inbox paths — real on-disk fallback so we can assert they were
    # NOT touched. Set BEFORE creating _inbox_file (which needs the path).
    import tempfile
    p.inbox_fallback_path = str(Path(tempfile.mkdtemp()) / "default.jsonl")
    p.agent_inbox_dir = str(Path(tempfile.mkdtemp()))
    # Use the real InboxFile so writes land on disk and tests can assert
    # file existence/path-touched behavior.
    from plugin import InboxFile  # type: ignore
    p._inbox_file = InboxFile(p.inbox_fallback_path)
    p.known_agents = {"elmo", "bert", "ernie", "grover"}
    # Don't actually call out to ticket-exists verifier.
    p.verify_ticket_exists = False
    # Capture wiretap calls without writing a real log file.
    p._wiretap_calls = []

    def _stub_wiretap(data, action="received", **extras):
        p._wiretap_calls.append({"action": action, "extras": extras, "data": data})

    p._wiretap = _stub_wiretap
    # Capture publish calls without hitting real Redis. JSONL is dead
    # in the post-Phase-7 path, so the canonical "wake pipeline ran"
    # signal is now a recorded publish, not a file write.
    p._publish_calls = []

    def _stub_publish(channel, envelope):
        p._publish_calls.append({"channel": channel, "envelope": envelope})

    p._publish = _stub_publish
    return p


def test_envelope_other_instance_dropped():
    """Invariant 1: instance_id mismatch → drop."""
    p = make_plugin(instance_id="prod")
    data = {
        "event_type": "ticket.created",
        "event_id": "11111111-1111-1111-1111-111111111111",
        "instance_id": "test",  # from the Playwright test backend
        "payload": {
            "id": 107,
            "title": "Issue A",
            "assignee": "",
            "description": "",
        },
    }
    p._handle_event("jirito_events", data)

    # Wiretap call 1 should be "received" — every event gets that.
    # Then no further action (no routing, no inbox write).
    actions = [c["action"] for c in p._wiretap_calls]
    assert actions == ["received", "skipped_other_instance"], (
        f"expected [received, skipped_other_instance], got {actions}"
    )
    # Audit extras on the dropped call should expose both ids so an
    # operator can tell what came in vs what was expected.
    dropped = p._wiretap_calls[1]
    assert dropped["extras"].get("envelope_instance") == "test"
    assert dropped["extras"].get("expected_instance") == "prod"
    # No inbox file created/touched.
    assert not Path(p.inbox_fallback_path).exists(), (
        f"unexpected inbox write: {p.inbox_fallback_path}"
    )


def test_envelope_matching_instance_passes():
    """Invariant 2: instance_id matches → wake pipeline runs."""
    p = make_plugin(instance_id="prod")
    data = {
        "event_type": "ticket.created",
        "event_id": "22222222-2222-2222-2222-222222222222",
        "instance_id": "prod",  # from the live jirito.service
        "payload": {
            "id": 999,
            "title": "Real ticket",
            "assignee": "",
            "description": "",
        },
    }
    p._handle_event("jirito_events", data)
    actions = [c["action"] for c in p._wiretap_calls]
    # Pass through gate, hit wake_on check (which IS in wake_on), no
    # ticket-exists guard (we disabled it for tests), no dedup hit
    # (fresh event_id), no per-ticket burst (fresh ticket). Then
    # routed_triage (no assignee) and published_to_redis (post-Phase-7).
    assert "skipped_other_instance" not in actions, (
        "matching instance should NOT be dropped"
    )
    assert "routed_triage" in actions, (
        f"ticket.created with no assignee should route to Evo; got {actions}"
    )
    # Inbox file SHOULD NOT exist anymore — JSONL is dead in the
    # post-Phase-7 path. The canonical signal is now a published_to_redis
    # wiretap action + a recorded publish call.
    assert not Path(p.inbox_fallback_path).exists(), (
        f"unexpected JSONL write (post-Phase-7): {p.inbox_fallback_path}"
    )
    assert "published_to_redis" in actions, (
        f"expected published_to_redis wiretap action; got {actions}"
    )
    assert len(p._publish_calls) >= 1, (
        f"expected at least 1 publish to squad/events; got {p._publish_calls}"
    )
    assert p._publish_calls[0]["channel"] == "squad/events", (
        f"unassigned triage should publish to squad/events; got {p._publish_calls[0]}"
    )


def test_envelope_missing_instance_accepted():
    """Invariant 3: legacy envelope without instance_id is accepted."""
    # Backward compat: a jirito server build from before 2026-06-29
    # won't set instance_id at all. The injector's default
    # instance_id is "prod" and the check is `!= self.instance_id`.
    # Passing None as expected_instance == None (legacy events) means
    # the envelope field is missing → don't drop, let through.
    p = make_plugin(instance_id="prod")
    data = {
        "event_type": "ticket.created",
        "event_id": "33333333-3333-3333-3333-333333333333",
        # NOTE: no `instance_id` key — legacy envelope.
        "payload": {
            "id": 998,
            "title": "Legacy ticket",
            "assignee": "",
            "description": "",
        },
    }
    p._handle_event("jirito_events", data)
    actions = [c["action"] for c in p._wiretap_calls]
    assert "skipped_other_instance" not in actions, (
        "legacy envelopes (no instance_id) MUST NOT be dropped; "
        "this is backward-compat for jirito builds pre-2026-06-29"
    )
    assert "routed_triage" in actions, (
        f"legacy ticket.created should still route to Evo; got {actions}"
    )


def test_staging_injector_only_listens_for_staging():
    """Invariant 4: a non-prod injector only hears non-prod events.

    Sanity check the symmetry: if you spin up a separate Hermes
    profile with instance_id="staging", that injector should drop
    "prod" events (and vice-versa).
    """
    p = make_plugin(instance_id="staging")
    data = {
        "event_type": "ticket.created",
        "event_id": "44444444-4444-4444-4444-444444444444",
        "instance_id": "prod",
        "payload": {"id": 100, "title": "Prod ticket", "assignee": "", "description": ""},
    }
    p._handle_event("jirito_events", data)
    actions = [c["action"] for c in p._wiretap_calls]
    assert "skipped_other_instance" in actions, (
        "staging injector must drop prod envelopes"
    )
    assert "routed_triage" not in actions, (
        "staging injector must NOT route prod tickets to Evo's inbox"
    )


def test_test_instance_does_not_create_phantom_wakes():
    """The end-to-end scenario: test backend fires ticket.created,
    prod injector silently filters it.

    Reproduces the 2026-06-29 incident (#107: Issue A, Counter
    Issue) at the unit level. Without the gate, this would write to
    inbox_fallback_path. With the gate, it doesn't.
    """
    import json
    p = make_plugin(instance_id="prod")
    for title in ("Issue A", "Counter Issue", "Issue in second project", "Duplicate Title"):
        data = {
            "event_type": "ticket.created",
            "event_id": f"aabbccdd-{title[:4]}-0000-0000-000000000000",
            "instance_id": "test",
            "payload": {
                "id": 107,
                "title": title,
                "assignee": "",
                "description": "",
            },
        }
        p._handle_event("jirito_events", data)

    actions = [c["action"] for c in p._wiretap_calls]
    # No `routed_triage` for any of the four test events.
    assert actions.count("routed_triage") == 0, (
        f"prod injector must not route test-instance events; got {actions}"
    )
    # Every test event was dropped with skipped_other_instance.
    assert actions.count("skipped_other_instance") == 4, (
        f"expected 4 dropped events (one per title), got {actions.count('skipped_other_instance')}"
    )
    # No inbox file should exist — the prod injector was silent for
    # these test events.
    assert not Path(p.inbox_fallback_path).exists(), (
        "test events leaked into prod inbox — instance_id gate is broken"
    )


if __name__ == "__main__":
    # Run all four invariants + the regression scenario. Print pass/fail.
    failures = 0
    tests = [
        test_envelope_other_instance_dropped,
        test_envelope_matching_instance_passes,
        test_envelope_missing_instance_accepted,
        test_staging_injector_only_listens_for_staging,
        test_test_instance_does_not_create_phantom_wakes,
    ]
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            print(f"FAIL  {t.__name__}: {e}")
            failures += 1
    if failures:
        print(f"\n{failures} test(s) failed")
        sys.exit(1)
    print(f"\nAll {len(tests)} invariants passed.")
