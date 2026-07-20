"""
Smoke test for the duplicate-dispatch bug (2026-06-24).

Bug: format_fyi_wake was promoting ticket.moved→review to DISPATCH
format via `is_review = to_status == "review"`. The comment in the
code says the natural flow (todo → inprogress → review → done) should
use the thin FYI form, but the `is_review` check contradicts that and
causes the same agent who just moved the ticket to review to receive
a SECOND "DISPATCH" wake. From the agent's POV that looks like a
duplicate dispatch for the same ticket.

True re-engagement is only "REOPEN" (from done). That case still
promotes to DISPATCH so a different agent (or the same agent coming
back later) gets full context.

Invariants pinned:
  1. ticket.moved (any natural-flow move: inprogress→review, todo→inprogress,
     etc.) → thin "[JIRITO FYI]" form, NOT "[JIRITO DISPATCH]".
  2. ticket.moved REOPEN (done → inprogress/todo/review) → still uses
     "[JIRITO DISPATCH]" with full context (title + description).
  3. ticket.assigned (mid-flight reassignment) → still "[JIRITO DISPATCH]"
     with full context (regression — unchanged).
  4. ticket.commented / updated → still "[JIRITO FYI]" (regression —
     unchanged from v0.4.2 fix).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()))

from formatting import format_fyi_wake  # type: ignore


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        print(f"  FAIL: {msg}")
        sys.exit(1)
    print(f"  PASS: {msg}")


# --- Case 1: ticket.moved inprogress→review (natural flow) ---
# The agent themselves moved the ticket. Should be FYI, NOT DISPATCH.
print("Case 1: ticket.moved inprogress→review (natural flow)")
payload = {
    "id": "104",
    "title": "[Jirito] Refreshing still wipes certain UI elements",
    "actor": "elmo",
    "description": "Persist comments and currentView across page refreshes.",
    "from": "inprogress",
    "to": "review",
    "assignee": "elmo",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO FYI]"), "natural-flow inprogress→review is FYI (NOT DISPATCH)")
assert_true('elmo' in wake, "actor (elmo) is in wake")
assert_true('#104' in wake, "issue id is in wake")
assert_true('jirito show 104' in wake, "jirito show hint is present")

# --- Case 2: ticket.moved todo→inprogress (natural flow, no description) ---
# No description, plain FYI.
print("\nCase 2: ticket.moved todo→inprogress (natural flow, no description)")
payload = {
    "id": "104",
    "title": "[Jirito] Refreshing still wipes certain UI elements",
    "actor": "elmo",
    "from": "todo",
    "to": "inprogress",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text:\n---\n{wake}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO FYI]"), "natural-flow todo→inprogress is FYI")
assert_true('elmo' in wake, "actor (elmo) is in wake")
assert_true('#104' in wake, "issue id is in wake")

# --- Case 3: ticket.moved done→inprogress (REOPEN — should still be DISPATCH) ---
# True re-engagement. Different agent (or same agent returning later).
# Needs full context. KEEP DISPATCH framing.
print("\nCase 3: ticket.moved done→inprogress (REOPEN — should still be DISPATCH)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert on default columns",
    "actor": "kyle",
    "description": "Reopening: the persistence fix was incomplete on sprint 2 tickets.",
    "from": "done",
    "to": "inprogress",
    "assignee": "elmo",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO DISPATCH]"), "REOPEN (done→inprogress) still uses DISPATCH framing")
assert_true('REOPENED' in wake.upper() or 'reopen' in wake.lower(), "wake says REOPEN so the agent knows it's a re-engagement")
assert_true('kyle' in wake, "actor (kyle) is in wake")
assert_true('#101' in wake, "issue id is in wake")

# --- Case 4: ticket.moved done→review (REOPEN — should still be DISPATCH) ---
# Reopen with target=review. Edge case: same agent may have moved it to
# done earlier and now someone is re-engaging via review.
print("\nCase 4: ticket.moved done→review (REOPEN)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert on default columns",
    "actor": "kyle",
    "description": "Need a second look at the persistence fix.",
    "from": "done",
    "to": "review",
    "assignee": "elmo",
}
wake = format_fyi_wake(payload, action="moved")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true(wake.startswith("[JIRITO DISPATCH]"), "REOPEN (done→review) still uses DISPATCH framing")
assert_true('REOPEN' in wake.upper() or 'sent to review' in wake.lower(), "wake says REOPEN or 'sent to review'")

# --- Case 5: ticket.assigned mid-flight (regression — must still work) ---
# Different from ticket.moved. Reassignment is always a re-engagement.
print("\nCase 5: ticket.assigned mid-flight (regression)")
payload = {
    "id": "101",
    "title": "[Jirito] Custom colors revert on default columns",
    "actor": "bert",
    "description": "Taking this over from elmo.",
    "assignee": "bert",
}
wake = format_fyi_wake(payload, action="assigned")
print(f"  wake text (first 400 chars):\n---\n{wake[:400]}\n---")
assert_true('Not actioning' not in wake, 'no "Not actioning" boilerplate')
assert_true(wake.startswith("[JIRITO DISPATCH]"), "ticket.assigned still uses DISPATCH framing")
assert_true('bert' in wake, "actor (bert) is in wake")
assert_true('#101' in wake, "issue id is in wake")

# --- Case 6: ticket.commented from kyle with preview (regression) ---
# Commented events with preview still produce FYI.
print("\nCase 6: ticket.commented from kyle with preview (regression)")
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

print("\n✅ All 6 cases pass — format_fyi_wake correctly distinguishes natural-flow from REOPEN.")
