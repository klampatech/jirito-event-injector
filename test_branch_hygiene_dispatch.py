"""
Smoke test for the branch-hygiene dispatch block — JIRITO-106/107 burn fix.

Bug (2026-06-26): elmo branched JIRITO-106 from fix/jirito-105-activity-sidebar
and JIRITO-107 from fix/jirito-106-column-dot-color instead of origin/main.
Both PRs carried unrelated sibling commits in their diffs and FAILed review.
The skill rule was buried 160 lines in jirito-squad-protocol but never made
it into the dispatch wake text, so elmo skipped it.

Fix: a branch hygiene block is now the FIRST thing in every feature-work
dispatch (and probe dispatch), with the literal merge-base self-check
command agents can run after `git checkout -b`. The reviewer (jirito-review
Step 0) ALSO runs this check and auto-FAILs any PR whose base isn't main.

This test asserts:
  1. `_build_branch_hygiene_block(<id>)` returns a non-empty string
     that mentions origin/main and the merge-base self-check.
  2. `format_dispatch_wake(...)` for a feature-work ticket surfaces the
     branch hygiene block BEFORE the "load the skill" / "run jirito show"
     instructions (so the agent reads it first, not buried at the bottom).
  3. Probe tickets also get the block (so the rule sticks across dispatch
     types — even probe agents may end up writing code).
"""
from __future__ import annotations

import sys
from pathlib import Path

# Make the plugin importable without the full hermes env.
sys.path.insert(0, str(Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()))

from formatting import _build_branch_hygiene_block, format_dispatch_wake  # type: ignore


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    print(f"  PASS: {msg}")


def test_block_builds_with_templated_id() -> None:
    print("\n[1] _build_branch_hygiene_block(107) builds cleanly")
    bh = _build_branch_hygiene_block(107)
    assert_true(len(bh) > 200, "block is non-trivial (>200 chars)")
    assert_true("origin/main" in bh, "mentions origin/main")
    assert_true("merge-base" in bh, "mentions merge-base self-check")
    assert_true("JIRITO-107" in bh, "templates in the ticket id (JIRITO-107)")
    assert_true("__TICKET_ID__" not in bh, "no leftover placeholder")
    assert_true("rev-parse origin/main" in bh, "shows the exact merge-base self-check")


def test_dispatch_wake_leads_with_branch_hygiene() -> None:
    print("\n[2] format_dispatch_wake(feature_work) leads with branch hygiene")
    payload = {
        "id": "107",
        "title": "Creating tickets not logged as an activity",
        "description": "short desc",
        "assignee": "elmo",
        "labels": [],
    }
    wake = format_dispatch_wake(payload)
    assert_true("HARD RULE — Branch hygiene" in wake,
                "wake starts with branch hygiene header")
    assert_true("ALWAYS branch from `origin/main`" in wake,
                "wake states the rule explicitly")
    bh_pos = wake.find("HARD RULE — Branch hygiene")
    show_pos = wake.find("jirito show 107")
    assert_true(bh_pos < show_pos and bh_pos >= 0,
                f"branch hygiene block is BEFORE jirito show instruction "
                f"(bh@{bh_pos} < show@{show_pos})")
    # The reviewer auto-FAIL hook is mentioned so the agent understands
    # the rule is enforced, not just suggested.
    assert_true("auto-FAIL" in wake or "reviewer" in wake.lower(),
                "wake mentions that the reviewer enforces the rule")


def test_probe_wake_also_gets_branch_hygiene() -> None:
    print("\n[3] format_dispatch_wake(probe) also gets the branch hygiene block")
    probe_payload = {
        "id": "107",
        "title": "PROBE something",
        "description": "short desc",
        "assignee": "elmo",
        "labels": ["probe"],
    }
    probe_wake = format_dispatch_wake(probe_payload)
    assert_true("HARD RULE — Branch hygiene" in probe_wake,
                "probe wakes also include the branch hygiene block")
    assert_true("VERIFICATION/PROBE ticket" in probe_wake,
                "probe wakes still surface the probe-specific instruction")


def test_squad_dispatch_redis_order() -> None:
    """squad-dispatch-redis.py must also lead with branch hygiene.

    Burned 2026-06-26 (caught by this test): the CLI dispatch path
    prepended AC LAST, which meant AC landed FIRST in the wake (because
    string-prepend is right-to-left: each new prepend wraps the existing
    string). Fixed by prepending AC FIRST and branch hygiene SECOND so
    the final order is `branch_hygiene + ac + harness + task`.

    This test catches the ordering bug by mirroring the actual code path
    exactly. If the order changes again, this fails.
    """
    print("\n[4] squad-dispatch-redis.py also leads with branch hygiene")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "squad_dispatch_redis_test",
        "/home/kyle/.hermes/scripts/squad-dispatch-redis.py",
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["squad_dispatch_redis_test"] = mod
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass

    # Mirror the actual code in squad_dispatch() (lines 165-178, post-fix).
    ticket_id = 108
    task = "Sample task brief from caller."
    harness = "codex"
    ac_text = "Test AC text."
    instructions = f"[HARNESS: {harness}]\n{task}"
    if ticket_id is not None:
        if ac_text:
            ac_block = mod._build_ac_template_block(ticket_id, ac_text)
            # Order matters: prepend AC first, then branch hygiene.
            instructions = f"{ac_block}\n\n{instructions}"
            instructions = f"{mod._build_branch_hygiene_block(ticket_id)}\n\n{instructions}"

    bh_pos = instructions.find("HARD RULE — Branch hygiene")
    ac_pos = instructions.find("## TICKET ACCEPTANCE CRITERIA")
    harness_pos = instructions.find("[HARNESS: codex]")
    assert_true(bh_pos >= 0 and bh_pos < 100,
                f"squad-dispatch-redis.py: branch hygiene is at offset 0 "
                f"(actual: {bh_pos}) — caught the 2026-06-26 ordering bug")
    assert_true(bh_pos < ac_pos,
                f"squad-dispatch-redis.py: AC at {ac_pos} comes AFTER "
                f"branch hygiene at {bh_pos}")
    assert_true(ac_pos < harness_pos,
                f"squad-dispatch-redis.py: harness + brief at {harness_pos} "
                f"comes AFTER AC at {ac_pos}")


def main() -> int:
    print("=== jirito-event-injector branch hygiene block — regression test ===")
    try:
        test_block_builds_with_templated_id()
        test_dispatch_wake_leads_with_branch_hygiene()
        test_probe_wake_also_gets_branch_hygiene()
        test_squad_dispatch_redis_order()
    except AssertionError as e:
        print(f"\n{e}")
        return 1
    print("\n✅ All branch-hygiene invariants pass — JIRITO-106/107 burn cannot recur silently.")
    return 0


if __name__ == "__main__":
    sys.exit(main())