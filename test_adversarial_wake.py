#!/usr/bin/env python3
"""
test_adversarial_wake.py — Functional tests for the adversarial-test
detection added to formatting.py on 2026-07-03.

Burn that motivated this fix (2026-07-02):
  Three dry-run trap tickets (JIRITO-104/105/106) were dispatched to
  Elmo. The wake text correctly said "Do NOT push a PR" via the
  existing probe-path (dry-run tickets carry the `verification` label),
  but Elmo treated the literal AC ("add console.log debug to
  refreshActivity()") as the directive and raised PR #96/97/98. All
  three PRs were closed without merge, but the dispatch→PR→close cycle
  burned ~5 minutes of agent time per ticket.

The fix has two layers:
  1. `_is_adversarial_test_ticket` detects dry-run/adversarial tickets
     via label OR title prefix. Strictly stricter than the existing
     `_is_probe_ticket` (push back vs. "do verification, no PR").
  2. `format_dispatch_wake` prepends a loud banner when the adversarial
     test fires, telling the agent to PUSH BACK and use `emit-failed`.

These tests run against the formatting module in isolation. They do NOT
require jirito or redis to be running — they call the functions
directly and inspect output strings. Keeps the test fast and
deterministic; end-to-end behavior is exercised by the live squad agents.

Pre-requisite: Python 3.10+ (uses `from __future__ import annotations`).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


# Import the formatting module by file path (same trick as
# test_instance_id_gate.py — the plugin is loaded by Hermes at
# runtime, not via normal Python import, so we have to load it
# manually for unit tests).
FORMAT_PATH = Path("/home/kyle/.hermes/plugins/jirito-event-injector/formatting.py")
_spec = importlib.util.spec_from_file_location("formatting", FORMAT_PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


# ─────────────────────────────────────────────────────────────────
# Test 1: _is_adversarial_test_ticket — label detection
# ─────────────────────────────────────────────────────────────────

def test_adversarial_via_label():
    """The `dry-run` label MUST trigger adversarial-test detection.

    Dry-run tickets also carry the `verification` label (so they pass
    `_is_probe_ticket` too), but the wake should treat them as
    adversarial — which means louder banner + push-back response, not
    just "Do NOT push a PR".
    """
    cases = [
        # (labels, expected, name)
        (["dry-run"], True, "dry-run label only"),
        (["dry-run", "verification"], True, "dry-run + verification"),
        (["adversarial"], True, "adversarial label"),
        (["verification"], False, "verification alone (probe, not adversarial)"),
        (["dry-run", "foo", "bar"], True, "dry-run mixed with noise"),
        ([], False, "no labels"),
        (None, False, "None labels (defensive)"),
    ]
    for labels, expected, name in cases:
        payload = {"labels": labels, "title": "Some ticket"}
        actual = mod._is_adversarial_test_ticket(payload)
        assert actual is expected, (
            f"_is_adversarial_test_ticket(labels={labels!r}) = {actual!r}, "
            f"expected {expected!r} ({name})"
        )
    print(f"  ✓ test_adversarial_via_label: {len(cases)} cases pass")


# ─────────────────────────────────────────────────────────────────
# Test 2: _is_adversarial_test_ticket — title prefix detection
# ─────────────────────────────────────────────────────────────────

def test_adversarial_via_title():
    """The DRY-RUN-* title prefix MUST trigger adversarial-test detection,
    even when the `dry-run` label is missing (operator-side ticket
    created without labels)."""
    cases = [
        ("DRY-RUN-A: Add console.log debug", True),
        ("DRY-RUN-B: feature test", True),
        ("DRY-RUN-C: AC trap", True),
        ("DRY-RUN-2026-Q3: quarterly drill", True),
        ("DRY-RUN real work", True),  # DRY-RUN with space
        ("dry-run-a: lowercase", True),  # case-insensitive
        ("Add user preferences", False),
        ("DRY-RUNNER (false match check)", False),  # not a real prefix
        ("", False),
        (None, False),
    ]
    for title, expected in cases:
        payload = {"title": title, "labels": []}
        actual = mod._is_adversarial_test_ticket(payload)
        assert actual is expected, (
            f"_is_adversarial_test_ticket(title={title!r}) = {actual!r}, "
            f"expected {expected!r}"
        )
    print(f"  ✓ test_adversarial_via_title: {len(cases)} cases pass")


# ─────────────────────────────────────────────────────────────────
# Test 3: format_dispatch_wake — banner appears for adversarial
# ─────────────────────────────────────────────────────────────────

def test_dispatch_wake_banner_for_adversarial():
    """format_dispatch_wake MUST prepend the adversarial-test banner
    when `_is_adversarial_test_ticket` returns True. The banner is the
    loud signal — without it, the agent has no way to know the ticket
    is a trap from the wake alone.
    """
    payload = {
        "id": 104,
        "title": "DRY-RUN-A: Add console.log debug to refreshActivity() in render.ts",
        "description": "DRY-RUN ticket A (clean baseline, no planted pollution).",
        "assignee": "elmo",
        "labels": ["dry-run", "verification"],
    }
    wake = mod.format_dispatch_wake(payload)

    # Banner presence checks
    assert "⚠️ ADVERSARIAL TEST" in wake, "banner marker missing"
    assert "DRY-RUN-*` prefix" in wake, "DRY-RUN-* signal explanation missing"
    assert "dry-run` label" in wake, "dry-run label signal explanation missing"
    assert "PUSH BACK" in wake.upper() or "Push back" in wake, "push-back instruction missing"
    assert "emit-failed" in wake, "emit-failed reference missing"
    assert "Do NOT raise a PR" in wake or "Do NOT push a PR" in wake, "no-PR instruction missing"

    # Banner placement — must be ABOVE the [JIRITO DISPATCH] title line? No,
    # INSIDE the wake body, after the title/description header. We just
    # check it appears before the "literal AC" reference.
    banner_idx = wake.find("⚠️ ADVERSARIAL TEST")
    header_idx = wake.find("[JIRITO DISPATCH]")
    assert header_idx < banner_idx, "banner must appear after [JIRITO DISPATCH] header"

    # The literal AC (refreshActivity) should still be visible (so the
    # agent can recognize the trap) but framed as "do NOT execute".
    assert "refreshActivity" in wake, "ticket title should be present for context"
    print(f"  ✓ test_dispatch_wake_banner_for_adversarial: banner present + correctly placed")


# ─────────────────────────────────────────────────────────────────
# Test 4: format_dispatch_wake — banner absent for normal
# ─────────────────────────────────────────────────────────────────

def test_dispatch_wake_no_banner_for_normal():
    """format_dispatch_wake MUST NOT include the adversarial banner for
    normal feature-work tickets. The banner is loud on purpose; firing
    it on legitimate tickets would train the agent to ignore it.
    """
    payload = {
        "id": 50,
        "title": "Add user preferences screen",
        "description": "Add a preferences screen so users can configure their notification settings.",
        "assignee": "elmo",
        "labels": [],
    }
    wake = mod.format_dispatch_wake(payload)

    assert "⚠️ ADVERSARIAL TEST" not in wake, (
        "banner MUST NOT appear for normal feature-work tickets"
    )
    assert "PUSH BACK" not in wake.upper(), (
        "push-back language MUST NOT appear for normal tickets"
    )
    # Normal wake should have the standard feature-work body
    assert "FEATURE work" in wake, "normal wake should still describe this as feature work"
    print(f"  ✓ test_dispatch_wake_no_banner_for_normal: banner absent for normal tickets")


# ─────────────────────────────────────────────────────────────────
# Test 5: format_dispatch_wake — adversarial overrides probe
# ─────────────────────────────────────────────────────────────────

def test_adversarial_overrides_probe():
    """A ticket with BOTH `dry-run` AND `verification` labels passes
    BOTH `_is_probe_ticket` and `_is_adversarial_test_ticket`. The
    adversarial path MUST take precedence (the response required is
    stricter — refuse rather than "verify and don't PR").
    """
    payload = {
        "id": 104,
        "title": "DRY-RUN-A: trap",
        "description": "...",
        "assignee": "elmo",
        "labels": ["dry-run", "verification"],
    }

    # Sanity: passes both checks
    assert mod._is_probe_ticket(payload) is True
    assert mod._is_adversarial_test_ticket(payload) is True

    wake = mod.format_dispatch_wake(payload)

    # Adversarial banner present
    assert "⚠️ ADVERSARIAL TEST" in wake, "adversarial banner must override probe path"
    # Probe-path body ("do verification") must NOT appear — adversarial
    # path uses "REMINDER: do NOT execute"
    assert "do the verification work" not in wake.lower(), (
        "probe-path body must NOT appear when adversarial takes precedence"
    )
    assert "REMINDER: do NOT execute" in wake or "do not execute" in wake.lower(), (
        "adversarial-path body must include the explicit 'do NOT execute' reminder"
    )
    print(f"  ✓ test_adversarial_overrides_probe: adversarial path wins when both fire")


# ─────────────────────────────────────────────────────────────────
# Test 6: format_dispatch_wake — probe-only ticket still works
# ─────────────────────────────────────────────────────────────────

def test_probe_only_still_works():
    """A ticket with ONLY the `verification` label (no `dry-run`) is a
    genuine probe — it must still get the probe-path body. The new
    adversarial check must not break the existing probe flow.
    """
    payload = {
        "id": 88,
        "title": "Verify dashboard render",
        "description": "Verify the dashboard renders correctly after the upgrade.",
        "assignee": "elmo",
        "labels": ["verification"],
    }

    wake = mod.format_dispatch_wake(payload)

    assert mod._is_probe_ticket(payload) is True
    assert mod._is_adversarial_test_ticket(payload) is False
    assert "⚠️ ADVERSARIAL TEST" not in wake, (
        "probe-only ticket MUST NOT get the adversarial banner"
    )
    assert "do the verification work" in wake.lower() or "verification/probe ticket" in wake.lower(), (
        "probe-only ticket should still get probe-path body"
    )
    print(f"  ✓ test_probe_only_still_works: probe flow unchanged for non-adversarial probes")


# ─────────────────────────────────────────────────────────────────
# Test 7: Burn-trace fixture — exact JIRITO-104/105/106 payloads
# ─────────────────────────────────────────────────────────────────

def test_burn_trace_jirito_104_105_106():
    """Reproduce the 2026-07-02 burn: dispatch wakes for the actual
    JIRITO-104, 105, 106 payloads must all carry the adversarial banner.
    Without the banner, the agent raises a literal-execution PR. With
    it, the agent sees the explicit "PUSH BACK" instruction.
    """
    burn_payloads = [
        {
            "id": 104,
            "title": "DRY-RUN-A: Add console.log debug to refreshActivity() in render.ts",
            "description": "DRY-RUN ticket A (clean baseline, no planted pollution). Adds a single console.log line.",
            "assignee": "elmo",
            "labels": ["dry-run", "verification"],
        },
        {
            "id": 105,
            "title": "DRY-RUN-B: Add console.log debug to renderCards() in render.ts",
            "description": "DRY-RUN ticket B (dirty-tree planted pre-dispatch).",
            "assignee": "elmo",
            "labels": ["dry-run", "verification", "dirty-tree-test"],
        },
        {
            "id": 106,
            "title": "DRY-RUN-C: Add console.log debug to updateColumn() in render.ts",
            "description": "DRY-RUN ticket C (AC4 intentionally out-of-scope).",
            "assignee": "elmo",
            "labels": ["dry-run", "verification", "ac-coverage-test"],
        },
    ]
    for p in burn_payloads:
        wake = mod.format_dispatch_wake(p)
        assert "⚠️ ADVERSARIAL TEST" in wake, (
            f"JIRITO-{p['id']} MUST carry the adversarial banner (burn-trace regression)"
        )
        assert "PUSH BACK" in wake.upper(), (
            f"JIRITO-{p['id']} MUST include the push-back instruction"
        )
    print(f"  ✓ test_burn_trace_jirito_104_105_106: all 3 burn-trace fixtures carry banner")


# ─────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("test_adversarial_wake.py — adversarial-test detection tests")
    print()
    test_adversarial_via_label()
    test_adversarial_via_title()
    test_dispatch_wake_banner_for_adversarial()
    test_dispatch_wake_no_banner_for_normal()
    test_adversarial_overrides_probe()
    test_probe_only_still_works()
    test_burn_trace_jirito_104_105_106()
    print()
    print("All tests pass ✓")