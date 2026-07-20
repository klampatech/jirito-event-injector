#!/usr/bin/env python3
"""JIRITO-124 (2026-06-30) — Per-project ticket prefix in wake + PR text.

Burned scenario: ORCA-120 (a ticket created in the new ORCA project)
was rendered as `JIRITO-120` to the receiving squad agent because the
dispatch wake, the PR body template, and the branch hygiene scope
check all hardcoded `JIRITO-{id}`. The agent followed the template
and pushed a PR named `fix/jirito-120-…` to the jirito repo instead
of the ORCA repo. Root cause was the squash of multiple hardcoded
`JIRITO-` references in formatting.py.

Fix: emit `projectKey` from the server with every ticket.* event;
formatting.py now pulls that key and uses it everywhere a ticket
reference is rendered. This test pins both directions:
  - payload without projectKey → fallback to JIRITO (back-compat)
  - payload with projectKey=ORCA → renders ORCA-120 in every surface
"""
from __future__ import annotations
import sys
from pathlib import Path

sys.path.insert(0, str(Path("/home/kyle/.hermes/plugins/jirito-event-injector").resolve()))

from formatting import (  # type: ignore
    _project_key,
    _ticket_ref,
    _build_branch_hygiene_block,
    _build_ac_template_block,
    _build_contract_suffix,
    format_dispatch_wake,
    format_fyi_wake,
    format_review_wake,
    format_triage_wake,
)


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    print(f"  PASS: {msg}")


# ── 1. _project_key helper ─────────────────────────────────────────────
print("\n[1] _project_key pulls from payload + falls back to JIRITO")
assert_true(_project_key({}) == "JIRITO", "empty payload → JIRITO fallback")
assert_true(_project_key({"projectKey": "ORCA"}) == "ORCA", "projectKey=ORCA → ORCA")
assert_true(_project_key({"projectKey": "orca"}) == "ORCA", "lowercase orca → upper ORCA (normalize)")
assert_true(_project_key({"projectKey": "  JIRI  "}) == "JIRI", "whitespace stripped")
assert_true(_project_key({"projectKey": ""}) == "JIRITO", "empty string → fallback")
assert_true(_project_key({"projectKey": None}) == "JIRITO", "None → fallback")


# ── 2. _ticket_ref renders correctly ──────────────────────────────────
print("\n[2] _ticket_ref renders <KEY>-<id>")
assert_true(_ticket_ref("ORCA", 120) == "ORCA-120", "ORCA-120")
assert_true(_ticket_ref("JIRITO", 119) == "JIRITO-119", "JIRITO-119")
assert_true(_ticket_ref("PROJ", "1") == "PROJ-1", "string id still works")


# ── 3. _build_branch_hygiene_block uses the right prefix in scope check ─
print("\n[3] branch hygiene scope check uses project_key, not hardcoded JIRITO")
bh_orca = _build_branch_hygiene_block(120, "ORCA")
assert_true("ORCA-120" in bh_orca, "ORCA-120 in scope-exclusion line")
assert_true('"JIRITO-120"' not in bh_orca, "no JIRITO-120 in actual scope regex")

bh_jiri = _build_branch_hygiene_block(119, "JIRITO")
assert_true("JIRITO-119" in bh_jiri, "JIRITO-119 in scope-exclusion line")

# Default arg → backwards compat
bh_default = _build_branch_hygiene_block(107)
assert_true("JIRITO-107" in bh_default, "default project_key still renders JIRITO-107")


# ── 4. _build_ac_template_block uses ticket_ref, not hardcoded JIRITO ─
print("\n[4] PR body template uses the right project prefix")
ac_text = "- AC1: foo\n- AC2: bar"
ac_block = _build_ac_template_block(120, ac_text, "ORCA")
assert_true("ORCA-120: <title>" in ac_block, "PR body ticket line is ORCA-120")
assert_true("fix/orca-120-" in ac_block, "branch suggestion uses lowercase orca-120")
assert_true("JIRITO-120" not in ac_block, "no hardcoded JIRITO-120 reference")
# Backwards compat
ac_default = _build_ac_template_block(119, ac_text)
assert_true("JIRITO-119" in ac_default, "default project_key = JIRITO-119")


# ── 5. _build_contract_suffix uses project_key in degraded path too ─
print("\n[5] degraded contract suffix (when AC fetch fails) uses project_key")
# Pass a ticket_id that doesn't exist in the API — _fetch_ticket_ac
# will return None and the degraded path will run.
suffix = _build_contract_suffix("elmo", 999999, project_key="ORCA")
assert_true("ORCA-999999" in suffix, "degraded mention uses ORCA-999999")


# ── 6. format_dispatch_wake end-to-end with ORCA payload ──────────────
print("\n[6] format_dispatch_wake renders ORCA prefix end-to-end")
payload = {
    "id": 120,
    "title": "[Orca] Spike - Study the project",
    "assignee": "ernie",
    "description": "Study the Orca project and create a spec.",
    "projectKey": "ORCA",
    "labels": [],
}
wake = format_dispatch_wake(payload)
assert_true("ORCA-120" in wake, "wake mentions ORCA-120")
assert_true("fix/orca-120-" in wake, "wake branch suggestion uses orca-120")
assert_true("JIRITO-120" not in wake, "no JIRITO-120 anywhere in ORCA-ticket wake")
# The system-level "[JIRITO DISPATCH]" tag stays — that's the system
# name, not the project prefix.
assert_true("[JIRITO DISPATCH]" in wake, "system tag [JIRITO DISPATCH] preserved")


# ── 7. format_dispatch_wake backwards compat: no projectKey ────────────
print("\n[7] format_dispatch_wake falls back to JIRITO when projectKey is missing")
payload_no_key = {
    "id": 119,
    "title": "[Jirito] Foo",
    "assignee": "elmo",
    "description": "test",
}
wake_compat = format_dispatch_wake(payload_no_key)
assert_true("JIRITO-119" in wake_compat, "fallback renders JIRITO-119")
assert_true("ORCA-119" not in wake_compat, "no accidental ORCA injection")


# ── 8. format_fyi_wake (assigned handoff) uses project_key ─────────────
print("\n[8] format_fyi_wake('assigned') uses project_key for assigned handoff")
payload_assigned = {
    "id": 120,
    "title": "X",
    "assignee": "ernie",
    "actor": "ernie",
    "description": "Reassigned mid-flight for coverage.",
    "projectKey": "ORCA",
}
wake_fyi = format_fyi_wake(payload_assigned, action="assigned")
assert_true("ORCA-120" in wake_fyi, "FYI assigned uses ORCA-120")


# ── 9. format_review_wake / format_triage_wake live in the plugin
# (no projectKey needed — they prefix with [JIRITO REVIEW] / [JIRITO
# TRIAGE], which are system-level tags, not project prefixes)
print("\n[9] format_review_wake / format_triage_wake render without crashing")
try:
    review = format_review_wake({"id": 120, "title": "X", "prUrl": "https://example.com/pr/1"})
    triage = format_triage_wake({"id": 120, "title": "X", "description": "x"})
    assert_true("#120" in review and "#120" in triage, "review/triage wake emits ticket id")
except Exception as exc:
    raise AssertionError(f"review/triage raised: {exc}")


print("\n✅ All project-key invariants pass — ORCA tickets render ORCA-, not JIRITO-.")
