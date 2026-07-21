#!/usr/bin/env python3
"""
jirito-event-injector/plugin.py

Subscribes to Redis channel jirito_events. Routes wake events to Evo's
inbox (default.jsonl) or the assignee's inbox ({agent}.jsonl) based on
payload.assignee. Wakes on:
  - ticket.review (any ticket) → Evo
  - ticket.created (unassigned) → Evo triage
  - ticket.created (assigned to elmo/bert/ernie/grover) → that agent + FYI to Evo
  - ticket.updated/moved/commented/assigned → assigned agent or Evo

Two delivery paths (in priority order):
  1. ctx.inject_message()  — if the plugin is loaded into a CLI process
                            and ctx is available (gateway-mode wake).
  2. JSONL inbox fallback — writes the wake to
                            ~/.hermes/inbox/{agent}.jsonl or
                            ~/.hermes/inbox/default.jsonl for the
                            squad-inbox-gateway poller to pick up and
                            inject. Works in standalone mode where ctx is
                            None, and as a belt-and-suspenders backup if
                            the ctx call fails.

Dedup by event_id (LRU deque, maxlen=500).  2s cooldown between wakes.
Dedup (500-entry cache and 2s window stay unchanged from v0.3.0).
Wiretaps every event to ~/.hermes/logs/jirito-event-injector-wiretap.log as JSON lines.

Supports standalone dev mode: python plugin.py --standalone
Supports gateway plugin mode: loaded by hermes gateway/CLI.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
import urllib.error
import urllib.request

# Bug pre-2026-06-16: when this plugin is loaded by the CLI's plugin loader
# (gateway/CLI mode), the loader imports `jirito-event-injector` as a package
# but does NOT add the plugin directory to sys.path. The bare
# `from formatting import …` below then fails with `No module named
# 'formatting'`. Standalone mode works (sys.path[0] is the script's dir).
# Fix: prepend the plugin directory to sys.path before the import. Works in
# both modes; idempotent; doesn't shadow any installed `formatting` package
# because the absolute path makes the entry unique.
_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

try:
    import redis
    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False

from formatting import (
    format_review_wake,
    format_triage_wake,
    format_dispatch_wake,
    format_fyi_wake,
)

# v2.0 Step 2 — loop:state:<ticket_id> writer. Loaded via file-loader
# (mirrors the pattern used by squad-dispatch-redis.py — avoids any
# pip-installed name conflict; the lib lives at
# ~/.hermes/scripts/lib/squad_loop_state.py and is read-only at runtime).
try:
    import importlib.util as _importlib_util
    _SCRIPTS_DIR = os.path.expanduser("~/.hermes/scripts")
    _squad_loop_state_spec = _importlib_util.spec_from_file_location(
        "squad_loop_state",
        os.path.join(_SCRIPTS_DIR, "lib", "squad_loop_state.py"),
    )
    _squad_loop_state_mod = _importlib_util.module_from_spec(_squad_loop_state_spec)
    _squad_loop_state_spec.loader.exec_module(_squad_loop_state_mod)
    write_loop_state = _squad_loop_state_mod.write_loop_state
    LOOP_STATE_LIB_AVAILABLE = True
except Exception as _loop_state_import_err:
    # Don't crash the plugin on lib-load failure — log + fall through.
    # Dispatchers should still see the inbox path fire; loop_state
    # writes just won't happen (wiretap of the failure is logged).
    LOOP_STATE_LIB_AVAILABLE = False
    logger.warning(
        "[jirito-injector] Could not load squad_loop_state lib: %s",
        _loop_state_import_err,
    )
    def write_loop_state(*_args, **_kwargs):  # type: ignore[no-redef]
        return False

logger = logging.getLogger(__name__)

WIRETAP_LOG = os.path.expanduser("~/.hermes/logs/jirito-event-injector-wiretap.log")
WIRETAP_ROTATE_BYTES = 10 * 1024 * 1024  # 10 MB
DEFAULT_INBOX_PATH = os.path.expanduser("~/.hermes/inbox/default.jsonl")


class InboxFile:
    """Append-only wake inbox — written by the producer, read by the
    squad-inbox-gateway poller in the agent's CLI process.

    Mirrors the InboxFile class in squad-agent-inbox so the two producers
    format entries identically and the consumer is shared.

    Entry shape (consumed by squad-inbox-gateway/__init__.py:_poll_inbox):
      {
        "id":         <event_id>,
        "from":       "jirito-event-injector",
        "timestamp":  <iso8601>,
        "channel":    "jirito_events",
        "payload": {
          "task_id":     <event_id>,
          "instructions": <formatted wake text from formatting.py>,
          "event_type":  <event_type>,
          "priority":    "normal",
          "reply_to":    "squad/events"
        }
      }
    """

    def __init__(self, path: str = DEFAULT_INBOX_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("[jirito-injector] InboxFile: using %s", self.path)

    def write_event(
        self,
        path: str,
        event_id: str,
        wake_text: str,
        event_type: str,
        source: str = "jirito-event-injector",
    ) -> bool:
        """Append a wake event as a JSONL line to the given path. Returns True on success."""
        resolved = str(Path(path).expanduser())
        entry = {
            "id": event_id,
            "from": source,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "channel": "jirito_events",
            "payload": {
                "task_id": event_id,
                "instructions": wake_text,
                "event_type": event_type,
                "priority": "normal",
                "reply_to": "squad/events",
            },
        }
        resolved_path = Path(resolved)
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            try:
                with open(resolved_path, "a") as f:
                    f.write(json.dumps(entry) + "\n")
                logger.info(
                    "[jirito-injector] Queued %s wake to inbox: %s",
                    event_type, resolved,
                )
                return True
            except Exception as exc:
                logger.warning("[jirito-injector] InboxFile write to %s failed: %s", resolved, exc)
                return False


class JiritoEventInjector:
    """
    Subscribes to jirito_events on Redis. Routes wake events based on
    event_type and payload.assignee:

      ticket.review (any assignee)              → Evo (default.jsonl)
      ticket.created (no assignee)               → Evo triage (default.jsonl)
      ticket.created (assignee = elmo/bert/ernie/grover) → that agent + FYI to Evo
      ticket.created (assignee = kyle/other)     → Evo FYI (default.jsonl)
      ticket.updated/moved/commented/assigned
        → assignee = elmo/bert/ernie/grover      → that agent's inbox
        → assignee = kyle/empty                  → Evo FYI (default.jsonl)

    Wake delivery uses two paths in order:
      1. ctx.inject_message() — direct in-process injection (CLI mode).
      2. JSONL inbox fallback — for standalone mode or as backup.

    Thread-safe: Redis listener runs in a background thread.
    """

    def __init__(self, config: Optional[dict] = None):
        self.config = config or {}
        self.redis_host = self.config.get("redis_host", "localhost")
        self.redis_port = self.config.get("redis_port", 6379)
        self.channels = self.config.get("channels", ["jirito_events"])
        self.wake_on: set = set(
            self.config.get(
                "wake_on",
                [
                    "ticket.review",
                    "ticket.created",
                    "ticket.updated",
                    "ticket.moved",
                    "ticket.commented",
                    "ticket.assigned",
                ],
            )
        )
        self.cooldown_seconds: float = float(self.config.get("wake_cooldown_seconds", 2.0))
        self.cooldown_bypass_types: set = set(
            self.config.get("cooldown_bypass_types", ["ticket.review"])
        )
        dedup_maxlen: int = int(self.config.get("dedup_cache_size", 500))
        self._dedup: deque = deque(maxlen=dedup_maxlen)
        self._last_wake_ts: float = 0.0
        # Per-(ticket_id, event_type) dedup window — see _is_per_ticket_dup.
        # Maps (ticket_id, event_type) -> last-seen monotonic timestamp.
        self._per_ticket_event_ts: dict = {}
        self.jirito_url = self.config.get("jirito_url", "http://localhost:3001")
        self.verify_ticket_exists = bool(self.config.get("verify_ticket_exists", True))
        self.verify_timeout_seconds = float(self.config.get("verify_timeout_seconds", 1.0))
        # JSONL inbox fallback — path is configurable so tests can override,
        # but defaults to ~/.hermes/inbox/default.jsonl (consumed by
        # squad-inbox-gateway running in the default-profile CLI process).
        self.inbox_fallback_path = os.path.expanduser(
            self.config.get("inbox_fallback_path", DEFAULT_INBOX_PATH)
        )
        self._inbox_file = InboxFile(path=self.inbox_fallback_path)
        self._ctx = None
        # v2.0 Step 7b Phase F: lazy Redis EventBus. Loaded on first use
        # so a stale Redis config doesn't break the plugin init path.
        # The bus module lives at ~/.hermes/scripts/redis-event-bus.py
        # (hyphenated filename → load via importlib).
        self._bus = None
        # `_publish` is the seam between the dispatch loop and Redis.
        # In production, `_get_bus()` returns an EventBus and `_publish`
        # wraps `bus.publish_to`. Unit tests override `_publish` to a
        # stub that captures calls without hitting real Redis — same
        # pattern as `_wiretap` override.
        self._publish = self._default_publish
        self.running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

        # v0.4.0: routing config
        self.agent_inbox_dir = os.path.expanduser(
            self.config.get("agent_inbox_dir", "~/.hermes/inbox")
        )
        self.known_agents = set(
            self.config.get("known_agents", ["elmo", "bert", "ernie", "grover"])
        )
        self.fyi_on_assigned = bool(self.config.get("fyi_on_assigned", True))
        # Synthesize a Discord "completion" message when a ticket moves
        # to review and is assigned to a known agent. Bug fix 2026-06-18:
        # agents don't reliably publish task.completed when they finish
        # work, so Discord used to stay silent after a real PR was
        # opened. With this on, the injector posts a clear
        # "✅ [agent] completed #N — title — PR: <url>" message so the
        # user always sees the completion in Discord without depending on
        # agent behavior.
        self.review_completion_to_discord = bool(
            self.config.get("review_completion_to_discord", True)
        )
        # NEW 2026-07-02: synthesize task.completed on the agent's behalf
        # when the injector sees a previously-dispatched ticket reach
        # terminal status (ticket.review for Path A, ticket.moved→done
        # for Path B). Closes the loop with squad-inbox-gateway so its
        # _active_task_id is cleared even when the agent forgets to
        # publish — without this, the gateway stays stuck on the
        # finished task until the 1800s hard-cliff clears it. Mirrors
        # the review_completion_to_discord pattern above but for the
        # gateway's active state instead of Discord visibility.
        self.synthesize_task_completed = bool(
            self.config.get("synthesize_task_completed", True)
        )
        # NEW 2026-07-02: TTL for the (ticket_id → task_id, agent) mapping
        # used by the synthesizer. 3600s = 1hr, longer than any
        # realistic dispatch → completion window. After expiry the
        # mapping is dropped and the agent's own task.completed (if
        # any) is the only signal — that's the safe default because
        # the agent's emit doesn't need our mapping.
        self.synthesize_ttl_seconds: float = float(
            self.config.get("synthesize_ttl_seconds", 3600.0)
        )
        # NEW 2026-07-02: the (ticket_id → _DispatchRecord) mapping used
        # by the synthesizer. Records are added when the injector
        # dispatches a wake to an agent's inbox (ticket.created +
        # known agent) and consumed (deleted) when the synthesizer
        # fires. Lazy TTL eviction: expired records are dropped on
        # every read, not via a background thread.
        self._active_dispatches: dict = {}
        # Identity gate. Default "prod" matches the default in
        # server/webhooks.ts; override per-profile to attach a separate
        # injector to a staging/test jirito. Wiretap-logged as
        # action="skipped_other_instance" so it's visible in audit.
        # 2026-06-29 hardening: defense in depth behind
        # X-Jirito-Silent in the Playwright `use.extraHTTPHeaders`
        # config — if the header ever misses (a future test that
        # overrides `use.extraHTTPHeaders`, a Playwright version
        # change, etc.) the event still doesn't reach the squad.
        self.instance_id = str(self.config.get("instance_id", "prod"))

    # ── agent inbox path (kept for Step 8 cleanup; unused post-Phase-7) ────

    def _agent_inbox_path(self, agent_name: str) -> str:
        """Return the JSONL inbox path for an agent. Filename is {agent}.jsonl.

        Unused after the Phase-7 rewrite (no JSONL writes happen in the
        post-Phase-7 path). Kept on disk for the Step 8 deletion gate so
        tests and any still-cached references don't AttributeError.
        """
        return os.path.join(self.agent_inbox_dir, f"{agent_name}.jsonl")

    # ── redis bus (lazy loader) ─────────────────────────────────────────────

    def _get_bus(self):
        """Return the Redis EventBus, loading the module lazily on first use.

        The bus module lives at ~/.hermes/scripts/redis-event-bus.py
        (hyphenated filename → spec_from_file_location). Loading is
        idempotent across multiple _handle_event calls — only the first
        call pays the import cost.

        Uses getattr for `_bus` so unit tests that build the plugin via
        __new__() (bypassing __init__) don't AttributeError — they get
        a fresh EventBus instance per call, which is fine for tests.
        """
        if getattr(self, "_bus", None) is None:
            import importlib.util as _importlib_util
            _bus_path = os.path.expanduser("~/.hermes/scripts/redis-event-bus.py")
            _bus_spec = _importlib_util.spec_from_file_location(
                "redis_event_bus", _bus_path
            )
            _bus_mod = _importlib_util.module_from_spec(_bus_spec)
            _bus_spec.loader.exec_module(_bus_mod)
            self._bus = _bus_mod.EventBus(
                host=os.environ.get(
                    "REDIS_HOST",
                    getattr(self, "redis_host", "localhost"),
                ),
                port=int(os.environ.get(
                    "REDIS_PORT",
                    getattr(self, "redis_port", 6379),
                )),
            )
        return self._bus

    def _default_publish(self, channel: str, envelope: dict) -> None:
        """Production publish seam: routes through the Redis EventBus.

        Wrapped so tests can swap in a capturing stub via assignment to
        `self._publish` (same pattern as `_wiretap`).
        """
        self._get_bus().publish_to(channel, envelope)

    # ── envelope builders ───────────────────────────────────────────────────

    def _build_task_envelope(
        self, agent: str, payload: dict, event_id: str, dispatch_kind: str
    ) -> dict:
        """Build the Phase-5 task envelope for squad/agent/<agent>.

        Shape matches `squad-dispatch-redis.py:squad_dispatch` so the
        in-process `squad-agent-inbox` plugin consumes the envelope
        without any consumer-side changes. The `task_id` is the
        injector's own event_id (the jirito event_id) — that becomes
        the correlation handle in `squad-loop-driver-wiretap.log`.
        """
        if dispatch_kind in ("DISPATCH", "REASSIGNED"):
            instructions = format_dispatch_wake(payload)
        elif dispatch_kind == "TRIAGE":
            instructions = format_triage_wake(payload)
        else:
            instructions = format_fyi_wake(payload, dispatch_kind)
        return {
            "type": "task",
            "id": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "from": "jirito-event-injector",
            "to": agent,
            "channel": f"squad/agent/{agent}",
            "payload": {
                "task_id": event_id,
                "ticket_id": payload.get("id"),
                "assignee": payload.get("assignee"),
                "dispatch_kind": dispatch_kind,
                "instructions": instructions,
                "priority": "normal",
                "reply_to": "squad/events",
            },
        }

    def _build_loop_review_envelope(
        self, payload: dict, event_id: str, data: dict
    ) -> dict:
        """Build the canonical task envelope for the Evo review loop.

        ``loop/review`` is the routing signal for review wakes. Keep the
        envelope's task shape aligned with the agent-dispatch envelope so
        downstream consumers can inspect the same payload fields without
        having to understand the old ``fyi_review`` event shape.
        """
        return {
            "type": "task",
            "id": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "from": "jirito-event-injector",
            "to": "evo",
            "channel": "loop/review",
            "payload": {
                "task_id": event_id,
                "ticket_id": payload.get("id"),
                "assignee": payload.get("assignee"),
                "dispatch_kind": "DISPATCH",
                "instructions": format_review_wake(payload),
                "priority": "normal",
                "reply_to": "squad/events",
                "source_event": data.get("event_type"),
            },
        }

    def _build_event_envelope(
        self, agent: str, payload: dict, event_id: str, dispatch_kind: str, data: dict
    ) -> dict:
        """Build the Phase-5 event envelope for squad/events (FYI / triage).

        Shape matches `redis_event_bus.publish_event` so squad-relay
        (which subscribes squad/events) and squad-loop-driver consume
        the envelope without consumer-side changes. The `event` field
        names what happened (e.g. "triage", "fyi_assigned") so downstream
        consumers can route on intent.
        """
        if dispatch_kind == "TRIAGE":
            instructions = format_triage_wake(payload)
            event_name = "triage"
        elif dispatch_kind == "FYI_ASSIGNED":
            instructions = format_fyi_wake(payload, f"dispatched to {payload.get('assignee') or 'unknown'}")
            event_name = "fyi_assigned"
        elif dispatch_kind == "FYI_REVIEW":
            instructions = format_review_wake(payload)
            event_name = "fyi_review"
        else:
            instructions = format_fyi_wake(payload, dispatch_kind)
            event_name = "fyi"
        return {
            "type": "event",
            "id": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "from": "jirito-event-injector",
            "to": agent,
            "event": event_name,
            "payload": {
                "task_id": event_id,
                "ticket_id": payload.get("id"),
                "assignee": payload.get("assignee"),
                "dispatch_kind": dispatch_kind,
                "instructions": instructions,
                "source_event": data.get("event_type"),
            },
            "publish_to_discord": False,
        }

    # ── routing ─────────────────────────────────────────────────────────────

    def _route_event(
        self, event_type: str, payload: dict, event_id: str, data: dict
    ) -> list[dict]:
        """Decide which channels should receive this event.

        Returns a list of route dicts, one per Redis publish. Each route
        has shape::

            {
                "channel":     <str>,        # Redis channel to publish to
                "event_type":  <str>,        # envelope-level event type label
                "envelope":    <dict>,       # the JSON envelope to publish
                "fyi":         <bool>,       # True if this is a FYI route
                "wake_text":   <str>,        # for Discord-fyi side effect
            }

        Downstream `_handle_event` dispatches each route via
        `EventBus.publish_to(channel, envelope)`. JSONL writes are
        DEAD in the post-Phase-7 path — the spec row
        "Does NOT write JSONL" is now literal, not aspirational.

        FYI / triage routes go to `squad/events` (squad-relay already
        subscribes it and wakes Evo on Discord). Review routes use the
        dedicated `loop/review` channel so the relay and loop consumers
        can distinguish a review request from ordinary FYI traffic.
        """
        assignee = payload.get("assignee", "")
        routes: list[dict] = []

        if event_type == "ticket.review":
            # §2.3: review requests use the dedicated Evo wake channel.
            # The task envelope is intentionally not marked as an FYI;
            # loop/review's subscribers own the wake side effect.
            envelope = self._build_loop_review_envelope(payload, event_id, data)
            routes.append({
                "channel": "loop/review",
                "event_type": "loop.review",
                "envelope": envelope,
                "fyi": False,
                "wake_text": envelope["payload"]["instructions"],
            })
            self._wiretap(data, action="routed_review")
        elif event_type == "ticket.created":
            if not assignee:
                # Unassigned → triage to Evo on squad/events (plan §2.1(b)).
                envelope = self._build_event_envelope(
                    "evo", payload, event_id, "TRIAGE", data
                )
                routes.append({
                    "channel": "squad/events",
                    "event_type": "triage",
                    "envelope": envelope,
                    "fyi": True,
                    "wake_text": envelope["payload"]["instructions"],
                })
                self._wiretap(data, action="routed_triage")
            elif assignee in self.known_agents:
                # v2.0 Step 2: write loop:state:<ticket_id> HASH first
                # (best-effort; never blocks routing on Redis failure).
                write_loop_state(
                    ticket_id=payload.get("id"),
                    project_key=payload.get("project_key")
                    or payload.get("projectId", ""),
                    assignee=assignee,
                    task_id=data.get("event_id"),
                )
                envelope = self._build_task_envelope(
                    assignee, payload, event_id, "DISPATCH"
                )
                routes.append({
                    "channel": f"squad/agent/{assignee}",
                    "event_type": "task",
                    "envelope": envelope,
                    "fyi": False,
                })
                self._wiretap(data, action="routed_dispatch", assignee=assignee)
                if self.fyi_on_assigned:
                    fyi_env = self._build_event_envelope(
                        "evo", payload, event_id, "FYI_ASSIGNED", data
                    )
                    routes.append({
                        "channel": "squad/events",
                        "event_type": "task_fyi",
                        "envelope": fyi_env,
                        "fyi": True,
                        "wake_text": fyi_env["payload"]["instructions"],
                    })
                    self._wiretap(data, action="routed_fyi", assignee=assignee)
            else:
                # Assigned to kyle or unknown human → Evo FYI.
                envelope = self._build_event_envelope(
                    "evo", payload, event_id, "FYI_ASSIGNED", data
                )
                routes.append({
                    "channel": "squad/events",
                    "event_type": "task_fyi",
                    "envelope": envelope,
                    "fyi": True,
                    "wake_text": envelope["payload"]["instructions"],
                })
                self._wiretap(data, action="routed_to_evo")
        elif event_type == "ticket.assigned":
            # Mid-flight reassignment is a real re-engagement.
            if assignee in self.known_agents:
                write_loop_state(
                    ticket_id=payload.get("id"),
                    project_key=payload.get("project_key")
                    or payload.get("projectId", ""),
                    assignee=assignee,
                    task_id=data.get("event_id"),
                )
                envelope = self._build_task_envelope(
                    assignee, payload, event_id, "REASSIGNED"
                )
                routes.append({
                    "channel": f"squad/agent/{assignee}",
                    "event_type": "task",
                    "envelope": envelope,
                    "fyi": False,
                })
                self._wiretap(
                    data, action="routed_to_agent", assignee=assignee,
                    sub_action=event_type,
                )
                if self.fyi_on_assigned:
                    fyi_env = self._build_event_envelope(
                        "evo", payload, event_id, "FYI_ASSIGNED", data
                    )
                    routes.append({
                        "channel": "squad/events",
                        "event_type": "task_fyi",
                        "envelope": fyi_env,
                        "fyi": True,
                        "wake_text": fyi_env["payload"]["instructions"],
                    })
                    self._wiretap(data, action="routed_fyi", assignee=assignee)
            else:
                envelope = self._build_event_envelope(
                    "evo", payload, event_id, "FYI_ASSIGNED", data
                )
                routes.append({
                    "channel": "squad/events",
                    "event_type": "task_fyi",
                    "envelope": envelope,
                    "fyi": True,
                    "wake_text": envelope["payload"]["instructions"],
                })
                self._wiretap(data, action="routed_fyi", sub_action=event_type)
        elif event_type in ("ticket.updated", "ticket.moved", "ticket.commented"):
            # FYI noise — wiretap only, NO publish, NO JSONL write.
            self._wiretap(data, action="suppressed_fyi_noise")
        else:
            self._wiretap(data, action="skipped_wake_type")

        return routes

    # ── format helpers ──────────────────────────────────────────────────────

    def _format_wake_for_event(self, event_type: str, payload: dict) -> str:
        """Return formatted wake text for the event, or '' if unsupported."""
        if event_type == "ticket.created":
            if payload.get("assignee"):
                return format_dispatch_wake(payload)
            return format_triage_wake(payload)
        if event_type == "ticket.review":
            return format_review_wake(payload)
        if event_type in ("ticket.updated", "ticket.moved", "ticket.commented", "ticket.assigned"):
            action = {
                "ticket.updated": "updated",
                "ticket.moved": "moved",
                "ticket.commented": "commented on",
                "ticket.assigned": "reassigned",
            }[event_type]
            return format_fyi_wake(payload, action)
        return ""

    # ── wiretap ──────────────────────────────────────────────────────────────

    def _wiretap(self, data: dict, action: str = "received", **extras) -> None:
        """Append a JSONL line to the wiretap log with the given action and any extras."""
        try:
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "action": action,
                "event_id": data.get("event_id"),
                "event_type": data.get("event_type"),
                "timestamp": data.get("timestamp"),
                "source": data.get("source"),
                "payload": data.get("payload"),
                **extras,
            }
            path = Path(WIRETAP_LOG)

            if path.exists() and path.stat().st_size > WIRETAP_ROTATE_BYTES:
                rot = path.with_suffix(".log.old")
                if rot.exists():
                    rot.unlink()
                path.rename(rot)
                logger.info("[jirito-injector] Wiretap rotated → %s", rot)

            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as fh:
                fh.write(json.dumps(entry) + "\n")
        except Exception as exc:
            logger.warning("[jirito-injector] Wiretap write failed: %s", exc)

    # ── cooldown & dedup ──────────────────────────────────────────────────────

    def _is_dedup_or_cooldown(self, event_id: str, event_type: str = "") -> bool:
        """Return True if this event_id is a duplicate or cooldown hasn't elapsed.

        Event types listed in `cooldown_bypass_types` skip the cooldown gate
        (but still apply dedup). Used to prevent jirito's bridge from
        dropping semantically-important events that arrive in the same
        millisecond as a sibling event (e.g. ticket.moved + ticket.review
        on a "move to review" action). See plugin.yaml for the full rationale.
        """
        now = time.monotonic()
        with self._lock:
            if event_id in self._dedup:
                return True
            self._dedup.append(event_id)
            if event_type in self.cooldown_bypass_types:
                return False
            if now - self._last_wake_ts < self.cooldown_seconds:
                return True
            self._last_wake_ts = now
            return False

    # ── per-(ticket, event_type) dedup window ───────────────────────────────

    def _is_per_ticket_dup(
        self, ticket_id, event_type: str, window_seconds: float = 5.0
    ) -> bool:
        """Return True if (ticket_id, event_type) fired within `window_seconds`.

        Defense in depth for event bursts on a single ticket — e.g., a ticket
        that bounces `inprogress → review → inprogress` in 200ms fires three
        separate ticket.moved events with three distinct event_ids. The
        global dedup/cooldown in `_is_dedup_or_cooldown` only catches the
        same event_id within 2s, so three different event_ids pass through.

        2026-06-25: added after observing duplicate-looking wakes for ticket
        #101 which had two distinct ticket.moved events within 2 minutes
        (different event_ids, so they both passed dedup). Even with the
        routing fix that suppresses FYI noise from the assignee inbox, this
        guard catches any future burst scenario.

        Window is intentionally short (5s default) — the goal is to suppress
        bursts, not to suppress legitimate spaced-out events.
        """
        now = time.monotonic()
        key = (str(ticket_id), event_type)
        # Bound the dict so it doesn't grow unbounded under sustained load.
        # 1000 entries is plenty for 5s windows on a low-traffic board.
        if len(self._per_ticket_event_ts) > 1000:
            self._per_ticket_event_ts.clear()
        last = self._per_ticket_event_ts.get(key)
        self._per_ticket_event_ts[key] = now
        if last is None:
            return False
        return (now - last) < window_seconds

    # ── ticket-exists guard ─────────────────────────────────────────────────

    def _ticket_exists(self, issue_id) -> bool:
        """Verify the ticket resolves against the jirito server. Used as a guard
        before injecting a wake — drops fake/spoof/unknown ticket IDs.

        Returns True on 200, False on 404 or non-integer ID.
        Network errors (jirito down) fall through True so the wake is not blocked
        by infrastructure outages — the dedup/cooldown/wake_on gates still apply.
        """
        if not self.verify_ticket_exists:
            return True
        try:
            issue_id_int = int(issue_id)
        except (TypeError, ValueError):
            return False
        try:
            req = urllib.request.Request(f"{self.jirito_url}/api/issues/{issue_id_int}")
            with urllib.request.urlopen(req, timeout=self.verify_timeout_seconds) as resp:
                return resp.status == 200
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            # 5xx or other HTTP error — let the wake through
            return True
        except (urllib.error.URLError, OSError, TimeoutError):
            # Network problem (jirito down, DNS, timeout) — be conservative
            return True

    # ── event handler ────────────────────────────────────────────────────────

    def _handle_event(self, channel: str, data: dict) -> None:
        """Process one event: wiretap always, wake conditionally via routing."""
        event_type = data.get("event_type", "")
        event_id = data.get("event_id", "")
        payload = data.get("payload", {})

        # Wiretap: received
        self._wiretap(data, action="received")

        # ── instance_id gate ───────────────────────────────────────────
        # Drop events from jirito instances we don't own. Defense in
        # depth for the X-Jirito-Silent header that Playwright tests
        # should set: if a test ever forgets the header (or runs
        # outside Playwright's `use.extraHTTPHeaders`, e.g. a raw
        # `fetch` from the page context), the event still won't wake
        # the squad because its instance_id != ours. Wiretapped as
        # `skipped_other_instance` so an operator can audit how many
        # cross-instance events are being filtered.
        #
        # Compatible with old producers: when the envelope has no
        # `instance_id` (legacy jirito builds pre-2026-06-29), accept
        # the event — the silent-header path on the server will have
        # already filtered most fixtures, and we'd rather wake the
        # user than silently break a long-running deployment that
        # hasn't redeployed the server.
        envelope_instance = data.get("instance_id")
        if envelope_instance is not None and envelope_instance != self.instance_id:
            self._wiretap(
                data,
                action="skipped_other_instance",
                envelope_instance=envelope_instance,
                expected_instance=self.instance_id,
            )
            return
        # ─────────────────────────────────────────────────────────────

        # Check wake_on list
        if event_type not in self.wake_on:
            self._wiretap(data, action="skipped_wake_type")
            return

        # Ticket-exists guard (unchanged from v0.2.0)
        if not self._ticket_exists(payload.get("id")):
            self._wiretap(data, action="skipped_unknown_ticket")
            return

        # Dedup + cooldown gate (ticket.review bypasses cooldown per
        # cooldown_bypass_types — see plugin.yaml for the rationale)
        if self._is_dedup_or_cooldown(event_id, event_type):
            self._wiretap(data, action="skipped_dedup_or_cooldown")
            return

        # Per-(ticket, event_type) burst guard — distinct from the global
        # dedup above. Catches a scenario where the same ticket generates
        # N events of the same type with N distinct event_ids in quick
        # succession (e.g., a UI drag-drop bouncing a ticket between
        # columns). The global dedup only catches same-event-id replays.
        # 5s window is short enough not to suppress legitimately spaced
        # events; long enough to coalesce a real burst.
        ticket_id = payload.get("id")
        if ticket_id and self._is_per_ticket_dup(ticket_id, event_type):
            self._wiretap(data, action="skipped_per_ticket_burst")
            return

        # NEW 2026-07-02: synthesize task.completed on the agent's behalf
        # for terminal-status events on previously-dispatched tickets.
        # Fires BEFORE the routing decision so it still triggers for
        # ticket.moved events that the routing layer suppresses as
        # FYI noise. The mapping check is the gating factor: if we
        # never dispatched this ticket, nothing happens.
        if self.synthesize_task_completed:
            self._maybe_synthesize_completion(payload, event_id, event_type)

        # v2.0 Step 7b Phase F: route → publish to Redis. JSONL write
        # is DEAD in this path (per plan §2.2). The `ctx.inject_message`
        # branch is also gone — it's been dead since Step 5 dropped the
        # in-process plugin registration of jirito-event-injector in the
        # CLI process. The plugin runs in standalone mode only.
        routes = self._route_event(event_type, payload, event_id, data)
        if not routes:
            return

        # Record (ticket_id → task_id, agent) for the synthesizer. Only
        # meaningful for real dispatches (FYI publishes don't track
        # active state). ticket.assigned re-engagements also record so
        # the synthesizer can fire when the reassigned ticket completes.
        if (
            self.synthesize_task_completed
            and event_type in ("ticket.created", "ticket.assigned")
            and payload.get("assignee") in self.known_agents
        ):
            self._record_dispatch(
                ticket_id=payload.get("id"),
                event_id=event_id,
                agent=payload.get("assignee"),
            )

        # Publish each route to its target channel. The publish is
        # best-effort at the wiretap level — if Redis is down, we
        # surface a loud wiretap + Discord failure alert instead of
        # silently falling back to JSONL.
        #
        # We call `self._publish(channel, envelope)` rather than
        # `bus.publish_to(...)` directly so unit tests can swap in a
        # stub that captures calls without hitting real Redis. The
        # default `_publish` (set in __init__) wraps `_get_bus()`.
        for route in routes:
            target_channel = route["channel"]
            envelope = route["envelope"]
            try:
                self._publish(target_channel, envelope)
                self._wiretap(
                    data,
                    action="published_to_redis",
                    channel=target_channel,
                    envelope_type=route["event_type"],
                )
            except Exception as e:
                # Loud wiretap so an operator sees the gap immediately.
                # NO JSONL fallback — spec says JSONL is dead; a silent
                # fallback here would re-introduce the very bug Step 8
                # is meant to close. Discord alert for genuine dispatch
                # failures (skip FYI route failures — operator can read
                # the wiretap, and Discord-flooding on transient blips
                # is worse than the gap).
                self._wiretap(
                    data,
                    action="redis_publish_failed",
                    channel=target_channel,
                    error=str(e),
                )
                if (
                    not route.get("fyi")
                    and self._ctx is None
                    and not _discord_fyi_disabled()
                ):
                    self._send_discord_fyi(
                        f"⚠️ DISPATCH FAILED: {envelope['payload'].get('instructions', '')[:1500]}",
                        event_id, event_type, target_channel,
                    )

        # Discord FYI side-effect for standalone mode. squad-relay
        # subscribes squad/events and posts to Discord when it sees
        # our envelopes — but the relay wiretap has been silent since
        # 2026-07-10 (separate squad-relay bug), so we keep this as a
        # belt-and-suspenders path so Evo still sees FYIs in Discord
        # even when the relay is broken.
        for route in routes:
            if (
                route.get("fyi")
                and self._ctx is None
                and not _discord_fyi_disabled()
            ):
                self._send_discord_fyi(
                    route["wake_text"], event_id, event_type, route["channel"],
                )

        # Synthesized completion message — fires for ticket.review
        # events on agent-assigned tickets so Discord always shows
        # "agent X finished ticket Y → PR Z" without depending on the
        # agent publishing task.completed.
        if (
            self.review_completion_to_discord
            and event_type == "ticket.review"
            and payload.get("assignee") in self.known_agents
        ):
            self._send_discord_completion(
                payload, event_id, event_type, "squad/events",
            )

    # ── Discord FYI delivery (standalone) ─────────────────────────────────

    # Module-level cache of the last Discord 4xx code so we don't keep
    # retrying if the bot token is wrong (4xx won't recover by retrying).
    _discord_fyi_blocked_until: float = 0.0
    _discord_fyi_blocked_reason: str = ""

    def _send_discord_fyi(
        self, text: str, event_id: str, event_type: str, path: str
    ) -> None:
        """Post the formatted FYI to the Discord home channel.

        Fire-and-forget: any error is logged to the wiretap and swallowed.
        The persistent record lives in the InboxFile write above — Discord
        is just the real-time notification path.

        If we recently got a 4xx (bad token, missing perms), we skip
        further attempts for an hour so the log doesn't flood. 5xx and
        network errors don't trip the breaker — they're retried.
        """
        now = time.monotonic()
        if now < self._discord_fyi_blocked_until:
            return

        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        channel = os.environ.get("DISCORD_HOME_CHANNEL", "")
        if not token or not channel:
            # Not configured — log once, then stay quiet. Most users won't
            # have both env vars set if they're not running a Discord
            # bot, so this is the common case for non-Evo installs.
            self._discord_fyi_blocked_until = now + 3600
            self._discord_fyi_blocked_reason = "DISCORD_BOT_TOKEN or DISCORD_HOME_CHANNEL not set"
            return

        url = f"https://discord.com/api/v10/channels/{channel}/messages"
        body = json.dumps({"content": text[:1900]}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
                "User-Agent": "jirito-event-injector/0.4.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    self._wiretap(
                        {"event_id": event_id, "event_type": event_type, "payload": {}},
                        action="discord_fyi_sent",
                        path=path,
                        status=resp.status,
                    )
                else:
                    self._wiretap(
                        {"event_id": event_id, "event_type": event_type, "payload": {}},
                        action="discord_fyi_http_error",
                        path=path,
                        status=resp.status,
                    )
        except urllib.error.HTTPError as e:
            # 4xx: bad token, missing scope, channel not found. Don't retry.
            if 400 <= e.code < 500:
                self._discord_fyi_blocked_until = now + 3600
                self._discord_fyi_blocked_reason = f"HTTP {e.code}: {e.reason}"
                self._wiretap(
                    {"event_id": event_id, "event_type": event_type, "payload": {}},
                    action="discord_fyi_blocked",
                    path=path,
                    status=e.code,
                    reason=str(e.reason),
                )
            else:
                # 5xx — transient, log and let next event retry.
                self._wiretap(
                    {"event_id": event_id, "event_type": event_type, "payload": {}},
                    action="discord_fyi_5xx",
                    path=path,
                    status=e.code,
                )
        except Exception as e:
            # Network / DNS / timeout — transient, don't block.
            self._wiretap(
                {"event_id": event_id, "event_type": event_type, "payload": {}},
                action="discord_fyi_network_error",
                path=path,
                error=str(e)[:200],
            )

    def _send_discord_completion(
        self, payload: dict, event_id: str, event_type: str, path: str
    ) -> None:
        """Synthesize and post a "task completed" message to Discord.

        Fires only for ticket.review events on agent-assigned tickets.
        Format: "✅ **[agent]** completed JIR-N — <title>\\nPR: <prUrl>".
        This fills the gap where the agent itself doesn't reliably
        publish a task.completed event to squad/events — the injector
        has the full ticket context here, so it can produce the same
        shape of message without depending on agent behavior.

        Same fire-and-forget + 4xx-breaker semantics as _send_discord_fyi.
        Bug fix 2026-06-18.
        """
        # Reuse the same breaker state as _send_discord_fyi so a bad
        # token blocks both paths.
        now = time.monotonic()
        if now < self._discord_fyi_blocked_until:
            return

        agent = payload.get("assignee", "")
        issue_id = payload.get("id", "?")
        title = payload.get("title", "(no title)")
        pr_url = payload.get("prUrl", "")
        key = payload.get("key", "PROJ")

        if pr_url:
            text = (
                f"✅ **[{agent}]** completed {key}-{issue_id} — {title}\n"
                f"PR: {pr_url}"
            )
        else:
            text = (
                f"✅ **[{agent}]** completed {key}-{issue_id} — {title}\n"
                f"PR: (none — agent moved to review without setting prUrl)"
            )

        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        channel = os.environ.get("DISCORD_HOME_CHANNEL", "")
        if not token or not channel:
            self._discord_fyi_blocked_until = now + 3600
            self._discord_fyi_blocked_reason = "DISCORD_BOT_TOKEN or DISCORD_HOME_CHANNEL not set"
            return

        url = f"https://discord.com/api/v10/channels/{channel}/messages"
        body = json.dumps({"content": text[:1900]}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
                "User-Agent": "jirito-event-injector/0.4.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    self._wiretap(
                        {"event_id": event_id, "event_type": event_type, "payload": {}},
                        action="discord_completion_sent",
                        path=path,
                        status=resp.status,
                        assignee=agent,
                        ticket=f"{key}-{issue_id}",
                    )
                else:
                    self._wiretap(
                        {"event_id": event_id, "event_type": event_type, "payload": {}},
                        action="discord_completion_http_error",
                        path=path,
                        status=resp.status,
                    )
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                self._discord_fyi_blocked_until = now + 3600
                self._discord_fyi_blocked_reason = f"HTTP {e.code}: {e.reason}"
                self._wiretap(
                    {"event_id": event_id, "event_type": event_type, "payload": {}},
                    action="discord_completion_blocked",
                    path=path,
                    status=e.code,
                    reason=str(e.reason),
                )
            else:
                self._wiretap(
                    {"event_id": event_id, "event_type": event_type, "payload": {}},
                    action="discord_completion_5xx",
                    path=path,
                    status=e.code,
                )
        except Exception as e:
            self._wiretap(
                {"event_id": event_id, "event_type": event_type, "payload": {}},
                action="discord_completion_network_error",
                path=path,
                error=str(e)[:200],
            )

    # ── task.completed synthesizer (NEW 2026-07-02) ────────────────────────
    # Closes the loop with squad-inbox-gateway so its _active_task_id is
    # cleared when the agent forgets to publish task.completed. Records
    # are added when we dispatch a wake to an agent's inbox; consumed
    # (deleted) when we see a terminal-status event for that ticket.
    # ──────────────────────────────────────────────────────────────────────

    _REDIS_BUS_SCRIPT = os.path.expanduser("~/.hermes/scripts/redis-event-bus.py")

    def _record_dispatch(
        self, ticket_id, event_id: str, agent: str
    ) -> None:
        """Record (ticket_id → task_id, agent) for the synthesizer.

        Called when we write a dispatch wake to an agent's inbox. The
        task_id IS the jirito event_id (the gateway uses the same
        value when injecting the wake into the agent process). Store
        the dispatch time so the synthesizer can apply TTL eviction
        on read.
        """
        if ticket_id is None or not event_id or not agent:
            return
        try:
            ticket_key = int(ticket_id)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._active_dispatches[ticket_key] = {
                "event_id": event_id,
                "agent": agent,
                "dispatched_at": time.monotonic(),
            }

    def _maybe_synthesize_completion(
        self, payload: dict, event_id: str, event_type: str
    ) -> None:
        """If this event is a terminal-status event for a previously-
        dispatched ticket, emit task.completed on the agent's behalf.

        Terminal events:
          - ticket.review — Path A: agent finished, pushed PR
          - ticket.moved with to=done — Path B: verify-only finished

        Lazy TTL eviction: expired records are dropped on every check,
        so the mapping dict doesn't grow unbounded under sustained load.
        """
        ticket_id = payload.get("id")
        if ticket_id is None:
            return
        try:
            ticket_key = int(ticket_id)
        except (TypeError, ValueError):
            return

        # Gate: only synthesize on terminal events.
        is_terminal = False
        if event_type == "ticket.review":
            is_terminal = True
        elif event_type == "ticket.moved":
            # ticket.moved payload has a `to` field with the destination status
            # (per jirito's event schema). We only fire on →done.
            to_status = payload.get("to", "")
            if to_status == "done":
                is_terminal = True
        if not is_terminal:
            return

        # Look up + lazy-evict expired records.
        now = time.monotonic()
        with self._lock:
            record = self._active_dispatches.get(ticket_key)
            if record is None:
                return
            if now - record["dispatched_at"] > self.synthesize_ttl_seconds:
                del self._active_dispatches[ticket_key]
                self._wiretap(
                    {
                        "event_id": event_id,
                        "event_type": event_type,
                        "payload": {"id": ticket_id},
                    },
                    action="synthesize_completion_expired",
                    ticket_id=ticket_id,
                    agent=record.get("agent"),
                )
                return
            # Consume: delete so we don't double-emit if we see another
            # terminal event for the same ticket (e.g., agent reopens
            # then re-closes). Single-use mapping.
            del self._active_dispatches[ticket_key]
            task_id = record["event_id"]
            agent = record["agent"]

        # Emit task.completed via redis-event-bus.py. Fire-and-forget;
        # errors are wiretapped. This is the same subprocess pattern
        # squad-inbox-gateway uses for its safety-net completion.
        self._emit_synthesized_completion(
            task_id=task_id,
            agent=agent,
            ticket_id=ticket_id,
            event_type=event_type,
            event_id=event_id,
        )

    def _emit_synthesized_completion(
        self,
        task_id: str,
        agent: str,
        ticket_id,
        event_type: str,
        event_id: str,
    ) -> None:
        """Spawn redis-event-bus.py emit-completed on behalf of the agent.

        Mirrors squad-inbox-gateway's _emit_safety_net_completion
        pattern. Fire-and-forget — errors are wiretapped but don't
        propagate. Uses subprocess with a short timeout (5s) to avoid
        blocking the event handler if redis-event-bus.py hangs.
        """
        if not os.path.exists(self._REDIS_BUS_SCRIPT):
            self._wiretap(
                {
                    "event_id": event_id,
                    "event_type": event_type,
                    "payload": {"id": ticket_id},
                },
                action="synthesize_completion_script_missing",
                task_id=task_id,
                agent=agent,
                path=self._REDIS_BUS_SCRIPT,
            )
            return
        summary = (
            f"synthesized by jirito-event-injector: {event_type} "
            f"on ticket {ticket_id}"
        )
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    self._REDIS_BUS_SCRIPT,
                    "emit-completed",
                    "--agent", agent,
                    "--task-id", task_id,
                    "--summary", summary,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                self._wiretap(
                    {
                        "event_id": event_id,
                        "event_type": event_type,
                        "payload": {"id": ticket_id},
                    },
                    action="synthesize_completion_emitted",
                    task_id=task_id,
                    agent=agent,
                    ticket_id=ticket_id,
                )
            else:
                self._wiretap(
                    {
                        "event_id": event_id,
                        "event_type": event_type,
                        "payload": {"id": ticket_id},
                    },
                    action="synthesize_completion_error",
                    task_id=task_id,
                    agent=agent,
                    ticket_id=ticket_id,
                    returncode=result.returncode,
                    stderr=(result.stderr or "")[:200],
                )
        except subprocess.TimeoutExpired:
            self._wiretap(
                {
                    "event_id": event_id,
                    "event_type": event_type,
                    "payload": {"id": ticket_id},
                },
                action="synthesize_completion_timeout",
                task_id=task_id,
                agent=agent,
                ticket_id=ticket_id,
            )
        except Exception as e:
            self._wiretap(
                {
                    "event_id": event_id,
                    "event_type": event_type,
                    "payload": {"id": ticket_id},
                },
                action="synthesize_completion_exception",
                task_id=task_id,
                agent=agent,
                ticket_id=ticket_id,
                error=str(e)[:200],
            )

    # ── Redis listener thread ────────────────────────────────────────────────

    def _listen(self) -> None:
        """Background thread: connect to Redis, subscribe, dispatch events."""
        if not REDIS_AVAILABLE:
            logger.error("[jirito-injector] redis package not available")
            return

        reconnect_delay = 5.0

        while self.running:
            try:
                r = redis.Redis(
                    host=self.redis_host,
                    port=self.redis_port,
                    decode_responses=True,
                    socket_connect_timeout=5,
                )
                r.ping()
                logger.info("[jirito-injector] Connected to Redis %s:%s", self.redis_host, self.redis_port)

                ps = r.pubsub()
                ps.subscribe(*self.channels)
                logger.info("[jirito-injector] Subscribed to %s", self.channels)

                # Reset reconnect delay on successful connection
                reconnect_delay = 5.0

                while self.running:
                    msg = ps.get_message(timeout=1.0)
                    if msg is None:
                        continue
                    if msg.get("type") == "message":
                        try:
                            parsed = json.loads(msg["data"])
                            self._handle_event(msg["channel"], parsed)
                        except json.JSONDecodeError:
                            logger.warning(
                                "[jirito-injector] Invalid JSON on %s: %s",
                                msg["channel"],
                                msg["data"][:80],
                            )

                ps.close()
                r.close()

            except redis.RedisError as exc:
                if not self.running:
                    break
                logger.warning("[jirito-injector] Redis error: %s — reconnecting in %.0fs", exc, reconnect_delay)
                time.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, 60.0)

            except Exception as exc:
                if not self.running:
                    break
                logger.warning("[jirito-injector] Unexpected error: %s — reconnecting in 5s", exc)
                time.sleep(5.0)

        logger.info("[jirito-injector] Listener stopped")

    # ── lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._listen, daemon=True, name="jirito-injector-listener")
        self._thread.start()
        logger.info("[jirito-injector] Started")

    def stop(self) -> None:
        self.running = False
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("[jirito-injector] Stopped")


# ── gateway plugin entry point ───────────────────────────────────────────────

_plugin_instance: Optional[JiritoEventInjector] = None


def register(ctx) -> None:
    """Gateway plugin entry point — called once when the gateway loads this plugin.

    2026-06-16: gateway-mode is a NO-OP. The jirito-event-injector runs
    as a standalone service (see jirito-event-injector.service) which
    is the sole producer of inboxes and Discord FYIs. Letting the
    plugin also run inside the gateway would (a) double-subscribe
    to Redis, (b) cause the standalone's lockfile check to refuse,
    and (c) spam the gateway log with `inject_message returned False`
    warnings because the gateway has no CLI reference. We deliberately
    return early here so the main gateway stays out of the event
    pipeline. The CLI profiles (elmo/bert/ernie/grover) still load
    this plugin via squad-inbox-gateway's caller chain — but the
    check below is CLI-safe because CLI processes have a live
    `_cli_ref`.
    """
    global _plugin_instance
    if _plugin_instance is not None:
        logger.warning("[jirito-injector] Already registered, skipping")
        return

    # Gateway-mode guard: in the main gateway, ctx._manager._cli_ref
    # is None (the gateway has no CLI to inject into). In a CLI
    # process, the CLI sets it via `get_plugin_manager()._cli_ref = self`
    # in cli.py.
    #
    # 2026-06-17 latent-bug note: the original check
    # `getattr(ctx, "_cli_ref", None) is None` looks for _cli_ref on the
    # PluginContext facade — but _cli_ref lives on the PluginManager
    # (ctx._manager._cli_ref). PluginContext only sets .manifest /
    # ._manager / ._llm. The old lookup therefore always returns None,
    # which made this guard always no-op in every in-process load —
    # including the squad CLIs (elmo/bert/ernie/grover).
    #
    # That happens to be the safer behavior for THIS plugin: the
    # standalone jirito-event-injector.service is the sole producer of
    # inboxes and Discord FYIs, and a second in-process Redis subscriber
    # in the CLI would (a) double-subscribe to Redis, (b) cause the
    # standalone's lockfile check to refuse, and (c) spam the CLI log
    # with duplicate writes. So the "always no-op by accident" result
    # matches the design intent ("let the standalone be the only
    # producer"). Fixing the lookup to `ctx._manager._cli_ref` would
    # make the plugin load in CLI mode, which is NOT what we want here.
    # Leave the bug in place; the jirito-event-injector has a different
    # contract than squad-inbox-gateway (see git blame for context).
    if ctx is not None and getattr(ctx, "_cli_ref", None) is None:
        logger.info(
            "[jirito-injector] Gateway mode detected (no CLI ref) — "
            "skipping in-process load. The standalone jirito-event-injector "
            "service handles all event delivery."
        )
        return

    if not YAML_AVAILABLE:
        logger.error("[jirito-injector] PyYAML is required but not installed — plugin will not start")
        return

    # Load config from plugin.yaml
    plugin_yaml = Path(__file__).parent / "plugin.yaml"
    config = {}
    if plugin_yaml.exists():
        with open(plugin_yaml) as fh:
            config = yaml.safe_load(fh).get("config", {})

    _plugin_instance = JiritoEventInjector(config=config)
    _plugin_instance._ctx = ctx

    ctx.register_hook("pre_llm_call", lambda *a, **kw: None)

    _plugin_instance.start()
    logger.info("[jirito-injector] Registered and started in CLI mode")


# ── standalone dev mode ────────────────────────────────────────────────────────

PLUGIN_LOCKFILE = "/tmp/jirito-event-injector-gateway-instance.lock"
DEV_FORCE_ENV = "JIRITO_INJECTOR_FORCE_STANDALONE"
DISCORD_FYI_ENV = "JIRITO_DISCORD_FYI"


def _discord_fyi_disabled() -> bool:
    """True if the operator has explicitly disabled Discord FYI delivery.

    Set ``JIRITO_DISCORD_FYI=false`` in the standalone service's env to
    silence the bot without removing the wiring. Default is enabled
    (we want FYIs to reach Evo).
    """
    val = os.environ.get(DISCORD_FYI_ENV, "").strip().lower()
    return val in ("0", "false", "no", "off", "disabled")


def _gateway_alive() -> bool:
    try:
        with open(PLUGIN_LOCKFILE) as fh:
            pid = int(fh.read().strip())
        os.kill(pid, 0)
        return True
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
        return False


def main() -> None:
    if _gateway_alive() and not os.environ.get(DEV_FORCE_ENV):
        sys.stderr.write(
            "[jirito-injector] Refusing standalone: gateway plugin is running "
            f"(lockfile {PLUGIN_LOCKFILE}).  Override with {DEV_FORCE_ENV}=1.\n"
        )
        sys.exit(2)

    import argparse
    logging.basicConfig(level=logging.INFO, format="[jirito-injector] %(message)s", stream=sys.stdout)
    parser = argparse.ArgumentParser(description="Jirito Event Injector (standalone mode)")
    parser.add_argument("--host", default=os.environ.get("REDIS_HOST", "localhost"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("REDIS_PORT", 6379)))
    parser.add_argument("--standalone", action="store_true", help="Run in standalone mode (default when called as script)")
    args = parser.parse_args()

    injector = JiritoEventInjector(config={"redis_host": args.host, "redis_port": args.port})
    print("[jirito-injector] Standalone mode — listening on Redis", flush=True)

    def signal_handler(signum, frame):
        injector.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    injector.start()
    try:
        while True:
            time.sleep(10)
    except KeyboardInterrupt:
        injector.stop()


if __name__ == "__main__":
    main()
