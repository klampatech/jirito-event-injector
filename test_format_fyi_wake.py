"""
Smoke test for format_fyi_wake — JIRITO-102 re-dispatch fix.

Bug (2026-06-24): format_fyi_wake hardcoded "Not actioning — just letting
you know" in the wake text, so when a human (kyle) tried to re-dispatch
JIRI-102 via a ticket comment, the agent (elmo) read the literal
instruction and skipped the work, even though the new SOUL.md said
"jirito-event-injector dispatches are always work."

This test pins three invariants:
  1. The "Not actioning" boilerplate is gone from every FYI wake.
  2. When the payload has a `preview` field (commented events), the
     preview is included in the wake so the agent can see what was
     actually said.
  3. The format still produces a parseable wake (non-empty, starts with
     "[JIRITO FYI]") so downstream consumers (squad-inbox-gateway)
     don't break.
"""

import sys
from pathlib import Path

# Make the plugin importable without the full hermes env.
sys.path.insert(0, str(Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()))

from formatting import format_fyi_wake  # type: ignore


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        print(f"  FAIL: {msg}")
        sys.exit(1)
    print(f"  PASS: {msg}")


# --- Case 1: ticket.commented from kyle with preview ---
print("Case 1: ticket.commented from kyle with preview")
payload = {
    "id": "102",
    "title": "[Jirito] Add a PR icon on tickets",
    "actor": "kyle",
    "preview": "Re-dispatch please — JIRI-102 was wiped by the test cascade.",
}
wake = format_fyi_wake(payload, action="commented")
print(f"  wake text:\n---\n{wake}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true('Re-dispatch please' in wake, "preview is included in wake")
assert_true(wake.startswith("[JIRITO FYI]"), 'wake starts with "[JIRITO FYI]"')
assert_true('kyle' in wake, "actor (kyle) is in wake")
assert_true('#102' in wake, "issue id is in wake")
assert_true('jirito show 102' in wake, "jirito show hint is present")

# --- Case 2: ticket.updated from system, no preview ---
print("\nCase 2: ticket.updated from system, no preview")
payload = {
    "id": "102",
    "title": "[Jirito] Add a PR icon on tickets",
    "actor": "system",
}
wake = format_fyi_wake(payload, action="updated")
print(f"  wake text:\n---\n{wake}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO FYI]"), 'wake starts with "[JIRITO FYI]"')
assert_true('system' in wake, "actor (system) is in wake")
assert_true('#102' in wake, "issue id is in wake")
assert_true('jirito show 102' in wake, "jirito show hint is present")

# --- Case 3: ticket.assigned to elmo with description (regression — must still work) ---
print("\nCase 3: ticket.assigned to elmo with description (regression)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert on default columns",
    "actor": "elmo",
    "description": "Currently if i set a custom color for a default column...",
    "assignee": "elmo",
}
wake = format_fyi_wake(payload, action="assigned")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO DISPATCH]"), "assigned wake still uses DISPATCH framing")
assert_true('elmo' in wake, "actor (elmo) is in wake")
assert_true('#101' in wake, "issue id is in wake")

# --- Case 4: ticket.moved inprogress→review (natural flow) ---
# 2026-06-24 fix: natural-flow inprogress→review is FYI (NOT DISPATCH).
# The agent who just moved the ticket doesn't need a re-engagement
# wake. Real re-engagement is only REOPEN (done → *) which is Case 4b.
print("Case 4: ticket.moved inprogress→review (natural flow → FYI)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert on default columns",
    "actor": "elmo",
    "description": "Custom colors should persist between page refreshes.",
    "from": "inprogress",
    "to": "review",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO FYI]"), "natural-flow inprogress→review is FYI (not DISPATCH)")

# --- Case 4b: ticket.moved done→inprogress (REOPEN — should still be DISPATCH) ---
# Real re-engagement. Different from Case 4. KEEP DISPATCH framing.
print("\nCase 4b: ticket.moved done→inprogress (REOPEN — still DISPATCH)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert on default columns",
    "actor": "kyle",
    "description": "Reopening — the persistence fix was incomplete on sprint 2 tickets.",
    "from": "done",
    "to": "inprogress",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true(wake.startswith("[JIRITO DISPATCH]"), "REOPEN (done→inprogress) still uses DISPATCH framing")
assert_true('REOPENED' in wake, "wake says REOPEN so agent knows it's re-engagement")

# --- Case 5: ticket.moved NOT to review (regression — should be plain FYI now, no "Not actioning") ---
print("\nCase 5: ticket.moved within normal flow (no description)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert",
    "actor": "elmo",
    "from": "todo",
    "to": "inprogress",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text:\n---\n{wake}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate (even in plain FYI)')
assert_true(wake.startswith("[JIRITO FYI]"), "normal-flow moved still uses FYI framing")

print("\n✅ All 5 cases pass — format_fyi_wake is fixed.")
