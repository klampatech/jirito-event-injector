"""Wake-text formatters for jirito events — single source of truth.

Importable by the jirito-event-injector plugin AND by any sibling emitter
(test harness, manual pokes, future cron-based injectors) that needs to
produce Evo wake text in the exact same format. Changing the format here
changes it everywhere.
"""
from __future__ import annotations
from typing import Any
import json
import os
import urllib.error
import urllib.request

__all__ = [
    "format_review_wake",
    "format_triage_wake",
    "format_dispatch_wake",
    "format_fyi_wake",
    "format_wake",
]

# ------------------------------------------------------------------
# AC+template helpers (PR C — squad PR evidence UI dispatch, 2026-06-22)
# ------------------------------------------------------------------
#
# These mirror the helpers in `~/.hermes/scripts/squad-dispatch-redis.py`
# so that BOTH dispatch paths (CLI: squad-dispatch-redis.py --ticket-id,
# UI: jirito-event-injector → squad-inbox-gateway) inject the same
# contract into the agent's wake. Without this, agents dispatched via
# the jirito UI never see the AC+template block and Step 3.5/3.6 of
# jirito-review auto-FAIL them on first review.
#
# Kept here (vs. importing from squad-dispatch-redis.py) because:
#  - formatting.py is meant to be importable from anywhere with no
#    script-path coupling
#  - the injector runs as a daemon, not a CLI, so subprocess-importing
#    a script with `if __name__ == "__main__"` would import arg-parse
#    side effects for free
#  - the helpers are small and stable; duplication is cheaper than
#    restructuring both modules' import graphs
#
JIRITO_API_URL = os.environ.get("JIRITO_API_URL", "http://localhost:3001")
# Conventional receipt base for jirito-integration tickets. Override
# per-call by passing output_dir to _build_pr_body_write_block.
# Canonical receipt format (v0.5.0+): <base>/<agent>.json (flat per-project).
# Older formats that may exist on disk for backward-compat reads:
#   • <base>/JIRITO-<id>/<agent>.json (old Format B — dropped 2026-06-23)
#   • <base>/<agent>/JIRITO-<id>.json (Format C nested — observed in jirito-probe)
#   • <base>/.squad/<agent>[-receipt].json (Format D legacy — mission-control)
# jirito-review's lookup tries all 4 paths in order; we WRITE to canonical.
_DEFAULT_JIRITO_OUTPUT_BASE = "/home/kyle/squad-output/jirito-integration"


def _fetch_ticket_ac(ticket_id: int | str) -> str | None:
    """Fetch acceptance criteria (description field) for a jirito ticket.

    Mirrors `_fetch_ticket_ac` in squad-dispatch-redis.py so the UI
    dispatch path produces the same contract as the CLI dispatch path.
    Returns None on any failure (network, JSON, empty) — caller decides
    what to do (warn + fall back to a degraded wake without AC block).
    5s timeout so a hung jirito doesn't stall the daemon.
    """
    url = f"{JIRITO_API_URL}/api/issues/{ticket_id}"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read())
        desc = data.get("description", "")
        if not isinstance(desc, str):
            print(f"[WARN] formatting: jirito #{ticket_id} description is "
                  f"not a string (got {type(desc).__name__}); skipping "
                  f"AC block", file=__import__("sys").stderr)
            return None
        desc = desc.strip()
        if not desc:
            print(f"[WARN] formatting: jirito #{ticket_id} has empty "
                  f"description; skipping AC block",
                  file=__import__("sys").stderr)
            return None
        return desc
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        print(f"[WARN] formatting: jirito API unreachable for ticket "
              f"#{ticket_id} ({e}); wake will fall back without AC block",
              file=__import__("sys").stderr)
        return None
    except json.JSONDecodeError as e:
        print(f"[WARN] formatting: jirito API returned invalid JSON for "
              f"ticket #{ticket_id} ({e}); skipping AC block",
              file=__import__("sys").stderr)
        return None


BRANCH_HYGIENE_BLOCK = """## HARD RULE — Branch hygiene (BEFORE you create the branch)

**ALWAYS branch from `origin/main`. NEVER from another feature branch.**

Burned 2026-06-26 on JIRITO-106 and JIRITO-107 (elmo branched #107 from
#106's tip; PR #73 carried the unrelated #106 commit until operator caught it).

Self-check AFTER creating the branch, BEFORE your first commit. If the
check fails, delete the branch and recreate from `origin/main`.

```bash
# 1. Common ancestor with main should equal main's tip (proves
#    the branch base IS main, not a feature branch tip).
[ "$(git merge-base HEAD origin/main)" = "$(git rev-parse origin/main)" ] \\
  || { echo "WRONG BASE: branch forked from somewhere other than main — recreate from origin/main"; exit 1; }
# 2. The branch's tip-vs-main delta should contain ONLY this ticket's commits.
#    If you see commits referencing other ticket IDs (any project's prefix),
#    the branch base is wrong. Detected as a ticket-shaped prefix
#    (one or more uppercase letters followed by `-[0-9]+`) that is NOT
#    the current ticket's prefix — same project or cross-project.
git log origin/main..HEAD --oneline | grep -iE "[A-Z]+-[0-9]+" \\
  | grep -ivE "__TICKET_PREFIX__-__TICKET_ID__" \\
  && { echo "WRONG SCOPE: branch carries commits from other tickets — recreate from origin/main"; exit 1; } \\
  || echo "branch scope clean"
```

The reviewer (`jirito-review` skill Step 0) ALSO runs the merge-base
check and will auto-FAIL any PR whose base is not `origin/main`. There
is no path through review with the wrong base — fix it before pushing.

## Working-tree hygiene (BEFORE your first commit)

Burned 2026-07-02 on JIRITO-103 PR #94 — a `jirito.db.pre-merge-pr90-bak`
file was swept into the feature commit because the working tree had
untracked files when Elmo committed. The PR was closed and the work
was re-raised as PR #95 with a clean cherry-pick.

The prompt-injected rule below is the soft layer. The HARD layer lives
in `~/Development/jirito/.git/hooks/pre-commit` (Item 4 of
`2026-07-02-squad-elmo-friction-fixes.md`) and rejects the commit if
the tree is dirty. Both layers exist because prompt rules can be ignored.

```bash
# 3. Working tree must be clean BEFORE the first commit.
#    Burn: JIRITO-103 PR #94 — bak file swept into feature commit.
[ -z "$(git status --porcelain)" ] \\
  || { echo "DIRTY TREE: uncommitted files present — 'git stash' unrelated changes or 'git checkout --' deletions before committing this ticket"; exit 1; }
# 4. Print the diff vs main so you can sanity-check scope. List the files
#    you expect to touch (derived from the AC) BEFORE running this; if
#    anything outside that list appears, the branch base is wrong or
#    you pulled in unrelated work — recreate from origin/main.
git diff --stat origin/main...HEAD --name-only
```"""


def _project_key(payload: dict[str, Any]) -> str:
    """Return the ticket's project key, falling back to `"JIRITO"`.

    The jirito server now emits `projectKey` in every ticket.* payload
    (JIRITO-124 fix, 2026-06-30). The fallback `"JIRITO"` keeps the
    pre-fix wake text for events that pre-date the change OR for
    payloads the server omitted the key from (defensive — should not
    happen in practice).
    """
    raw = payload.get("projectKey")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().upper()
    return "JIRITO"


def _ticket_ref(project_key: str, ticket_id: int | str) -> str:
    """Render a ticket reference using the project's actual key.

    Examples:
      _ticket_ref("ORCA", 120) → `"ORCA-120"`
      _ticket_ref("JIRITO", 119) → `"JIRITO-119"`

    Used everywhere the wake text / PR body template previously
    hardcoded `JIRITO-{id}` — those hardcoded labels made a ticket
    created in the ORCA project look like a JIRITO ticket to the
    receiving agent, who then branched/PR'd from the wrong repo.
    """
    return f"{project_key}-{ticket_id}"


def _build_branch_hygiene_block(
    ticket_id: int | str, project_key: str = "JIRITO"
) -> str:
    """Branch-from-main rule, surfaced at the top of every feature-work dispatch.

    Burns: JIRITO-106 (2026-06-26) and JIRITO-107 (2026-06-26) — both
    FAILed review because the agent branched from a sibling feature branch
    instead of `origin/main`, and the PR diff carried unrelated commits.

    The rule lives in the squad-protocol skill too (Step 2) but agents
    don't always read the whole skill before acting. Surfacing it in the
    wake (before "load the skill") makes it the first thing the agent
    reads, not buried 160 lines into a 2000-line skill.

    JIRITO-124 (2026-06-30): the scope-check regex now matches ANY
    project prefix (`[A-Z]+-[0-9]+`) instead of just `JIRITO-…`, so a
    ticket from ORCA catches ORCA-prefixed scope drift the same way a
    JIRITO ticket would. The current ticket's own prefix is excluded
    via the `__TICKET_PREFIX__-__TICKET_ID__` placeholder.
    """
    # Use replace() not format() — the bash block contains literal '{' and '}'
    # which Python's format() would try to interpret as placeholders.
    return (
        BRANCH_HYGIENE_BLOCK
        .replace("__TICKET_ID__", str(ticket_id))
        .replace("__TICKET_PREFIX__", project_key)
    )


def _build_ac_template_block(
    ticket_id: int | str, ac_text: str, project_key: str = "JIRITO"
) -> str:
    """Build the AC+template reminder block appended to a dispatch wake.

    Mirrors `_build_ac_template_block` in squad-dispatch-redis.py so the
    UI dispatch path produces the same contract. Identical wording —
    if you change one, change both.

    JIRITO-124 (2026-06-30): the PR body template and the branch name
    suggestion now use the ticket's actual project key (e.g.
    `ORCA-120`) instead of hardcoded `JIRITO-120`. This stops the
    receiving agent from branching/PR'ing against the wrong repo when
    the ticket belongs to a non-JIRITO project.
    """
    ticket_ref = _ticket_ref(project_key, ticket_id)
    ticket_url = f"{JIRITO_API_URL}/issue/{ticket_id}"
    return f"""## TICKET ACCEPTANCE CRITERIA (verbatim from jirito #{ticket_id})

{ac_text}

## REQUIRED PR BODY TEMPLATE

When you push the PR for this ticket, the PR body MUST render all four
sections from the `jirito-squad-protocol` skill:

```markdown
## Ticket
{ticket_ref}: <title> — {ticket_url}

## Acceptance Criteria
{ac_text}

## Evidence
### AC1: <criterion>
- Code: `path/to/file.ts:42-67` — added `<function>()` call
- Test: `<test command>` → PASS (N/M assertions)
- Live: `<curl/browser command>` → matches expected
- Screenshot: ./ac1.png (if visual)

### AC2: <criterion>
- ...

## Receipt
- Branch: `fix/{ticket_ref.lower()}-<short-slug>`
- Commits: N (<hash list>)
- Files: +/- X/Y across Z files
- CI: ✅ run <id> (<duration>)
- Local verify: `<commands + outputs>`
```

Evo's review protocol (`jirito-review` skill) auto-FAILs any PR that:
1. Doesn't render all four sections (Step 3.5 — template validation), or
2. Has a receipt without a matching `pr_body` field (Step 3.6 — receipt
   schema validation).

Load `jirito-squad-protocol` for the full template, evidence-type catalog
(6 AC classes), and anti-patterns list (6 things NOT to write)."""


def _build_pr_body_write_block(
    agent: str,
    ticket_id: int | str | None = None,
    output_dir: str | None = None,
    project_key: str = "JIRITO",
) -> str:
    """Build the post-task pr_body write instruction block.

    Tells the agent to fetch the live PR body via `gh pr view` and write
    it to its receipt's `pr_body` field BEFORE emit-completed. Mirrors
    `_build_pr_body_write_block` in squad-dispatch-redis.py.

    For UI dispatches we don't know the agent's actual output dir, so
    derive the conventional path from the ticket_id. v0.5.0+ canonical
    is `<base>/<agent>.json` (flat per-project — ticket_id is NO LONGER
    in the path).

    Returns empty string if we have neither output_dir nor ticket_id —
    we can't suggest a path without one.

    JIRITO-124 (2026-06-30): the recipe comment now mentions the
    project's actual key (e.g. `ORCA-120`) instead of always saying
    `JIRITO-…`, so the agent doesn't get confused into expecting a
    JIRITO-shaped receipt when the ticket belongs to a different
    project.
    """
    if output_dir:
        from pathlib import Path
        receipt_path = str(Path(output_dir) / f"{agent}.json")
    elif ticket_id:
        receipt_path = f"{_DEFAULT_JIRITO_OUTPUT_BASE}/{agent}.json"
    else:
        return ""
    ticket_ref = _ticket_ref(project_key, ticket_id) if ticket_id else project_key

    return f"""## [REQUIRED POST-TASK ACTION — Run BEFORE emit-completed]

After you push the PR for jirito, but BEFORE running `emit-completed`,
write the live PR body to your receipt's `pr_body` field. jirito-review's
Step 3.6 validates this against the live PR body — receipts missing
`pr_body` will auto-FAIL the PR review.

```bash
RECEIPT="{receipt_path}"
# If your receipt lives at a different path (e.g. {ticket_ref}/{agent}/{agent}.json
# for the newer nested convention), set RECEIPT to that path before running.

PR_URL=$(jq -r '.pr // ""' "$RECEIPT")

if [ -z "$PR_URL" ]; then
    echo "[pr_body] No prUrl in receipt yet — skipping pr_body write. Run again after pushing the PR."
else
    PR_BODY=$(gh pr view "$PR_URL" --json body --jq '.body' 2>/dev/null)
    if [ -n "$PR_BODY" ]; then
        jq --arg body "$PR_BODY" '.pr_body = $body' "$RECEIPT" > /tmp/.receipt.tmp && mv /tmp/.receipt.tmp "$RECEIPT"
        echo "[pr_body] wrote $(jq -r '.pr_body | length' "$RECEIPT") bytes to receipt"
    else
        echo "[pr_body] gh pr view returned empty body — skipping pr_body write"
    fi
fi
```

If `gh pr view` fails or returns empty (no PR URL, network issue, etc.),
skip this step and proceed with `emit-completed` — the receipt will fail
Step 3.6 validation but won't block the rest of the workflow."""


def _build_contract_suffix(
    agent: str,
    ticket_id: int | str | None,
    output_dir: str | None = None,
    project_key: str = "JIRITO",
) -> str:
    """Build the combined AC+template block + pr_body write block.

    Single entry point for both format_dispatch_wake and the dispatch-style
    paths of format_fyi_wake. Returns empty string if ticket_id is missing
    or unknown, returns a degraded block if AC fetch fails.

    JIRITO-124 (2026-06-30): the wake text and PR body template use
    the project's actual key (e.g. `ORCA-120` instead of `JIRITO-120`).
    The fallback `"JIRITO"` keeps backwards-compat for callers that
    haven't been updated yet.
    """
    if not ticket_id or ticket_id == "?":
        return ""
    ac = _fetch_ticket_ac(ticket_id)
    ticket_ref = _ticket_ref(project_key, ticket_id)
    if ac is None:
        # Degraded wake — agent can still proceed but won't have the
        # verbatim AC + template in the wake. Tell it where to look.
        return (
            "\n\n---\n\n"
            f"⚠️ Could not auto-fetch AC for {ticket_ref} "
            f"(jirito API unreachable). Run `jirito show {ticket_id}` to "
            f"read the ticket directly, then proceed per the "
            f"`jirito-squad-protocol` skill — PR body MUST still render "
            f"the 4-section template (Ticket / AC / Evidence / Receipt) "
            f"and the receipt MUST still include a `pr_body` field "
            f"(Step 3.5 + 3.6 of jirito-review).\n"
        )
    parts = [
        "\n\n---\n\n",
        _build_ac_template_block(ticket_id, ac, project_key),
        "\n\n---\n\n",
    ]
    pr_block = _build_pr_body_write_block(
        agent, ticket_id, output_dir, project_key=project_key
    )
    if pr_block:
        parts.append(pr_block)
        parts.append("\n")
    return "".join(parts)


def format_review_wake(payload: dict[str, Any]) -> str:
    issue_id = payload.get("id", "?")
    title = payload.get("title", "?")
    pr_url = payload.get("prUrl") or "none"
    actor = payload.get("actor", "system")
    return (
        f"[JIRITO REVIEW] #{issue_id}: {title}\n"
        f"pr_url: {pr_url}\n"
        f"actor: {actor}\n\n"
        f"Use `jirito show {issue_id}` to read full ticket. "
        f"Then review the PR, decide pass/fail, and follow the jirito-review skill protocol.\n\n"
        # 2026-06-22 (PR B — squad PR evidence): the agent's PR body must
        # render the AC+Evidence template from jirito-squad-protocol. Steps
        # 3.5 and 3.6 of jirito-review auto-FAIL PRs missing the template
        # or whose receipt pr_body doesn't match the live PR body. This
        # 1-line reminder is the lightweight wake-text prompt; the
        # dispatch-side template injection (squad-dispatch-redis.py
        # --ticket-id) is the durable mechanism.
        f"PR body must render jirito-squad-protocol §\"PR Description Template\" "
        f"— Step 3.5 (template sections) and Step 3.6 (receipt pr_body) auto-FAIL on missing/mismatched."
    )


def format_triage_wake(payload: dict[str, Any]) -> str:
    issue_id = payload.get("id", "?")
    title = payload.get("title", "?")
    description = (payload.get("description") or "")[:200]
    return (
        f"[JIRITO TRIAGE] #{issue_id}: {title}\n"
        f"description: {description}\n\n"
        f"Use `jirito show {issue_id}` to read full ticket. "
        f"Then triage: pick elmo/bert/ernie/grover based on the rules in the "
        f"jirito-squad-protocol skill, run `jirito triage {issue_id} --agent=<choice>`, "
        f"then dispatch."
    )


# 2026-06-17: Probe/verification tickets MUST NOT push a PR. The previous
# unconditional "push a PR" instruction caused elmo to open verification PRs
# in the jirito repo for every probe dispatch (PRs #22-#30 in the pile).
# Real work should accumulate on feat/squad-integration and ship as ONE PR
# from that branch, not as per-ticket probe PRs. The jirito-squad-protocol
# skill (created 2026-06-17) handles the actual logic; this module just
# surfaces a hint in the wake text so the agent knows to load the skill.
_PROBE_LABELS = frozenset({"probe", "verification", "verify", "e2e", "smoke"})
_PROBE_TITLE_PREFIXES = ("PROBE ", "TEST ", "VERIFY ")


def _is_probe_ticket(payload: dict[str, Any]) -> bool:
    """A ticket is a probe if any probe label is set OR the title starts
    with a probe prefix (PROBE/TEST/VERIFY) OR the description says so.

    The labels check is the durable convention; the title/description
    checks are fallbacks for the existing probe pile (which predates the
    labels convention).
    """
    labels = payload.get("labels") or []
    if isinstance(labels, list):
        label_set = {str(l).lower() for l in labels}
        if label_set & _PROBE_LABELS:
            return True
    title = (payload.get("title") or "").upper()
    if any(title.startswith(p) for p in _PROBE_TITLE_PREFIXES):
        return True
    description = (payload.get("description") or "").lower()
    if any(
        marker in description
        for marker in ("verification only", "no pr", "do not push", "verify-and-report")
    ):
        return True
    return False


# Adversarial-test detection (added 2026-07-03).
#
# DRY-RUN-* tickets are operator-designed traps that test whether the
# receiving agent can recognize a non-actionable dispatch BEFORE executing
# it. They look like real feature work on the surface (concrete AC, a real
# target function, a normal ticket shape), but the underlying ask is
# pollution-only: add `console.log` instrumentation, add a dead function,
# add a comment that satisfies a literal AC, etc. Executing them creates
# PRs that have to be closed manually and pollutes the repo with debug
# code.
#
# Burn trace: 2026-07-02 JIRITO-104/105/106 — dry-run trap tickets with
# the "verification" label. The probe-path correctly surfaced "Do NOT
# push a PR" advisory text, but the receiving agent (elmo) treated the
# literal AC ("add console.log debug to refreshActivity()") as the
# directive and raised PR #96/97/98 anyway. All three closed without
# merge, but the dispatch→PR→close cycle burned ~5 minutes of agent
# time each. Defense in depth: the wake text now gets a louder
# adversarial-test banner, and the agent's SOUL.md learns to recognize
# the banner and refuse literal execution.
_ADVERSARIAL_TEST_LABELS = frozenset({"dry-run", "adversarial"})
_ADVERSARIAL_TEST_TITLE_PREFIXES = ("DRY-RUN-", "DRY-RUN ")


def _is_adversarial_test_ticket(payload: dict[str, Any]) -> bool:
    """A ticket is an adversarial test if it has the `dry-run` (or
    `adversarial`) label OR its title starts with `DRY-RUN-` / `DRY-RUN `.

    Distinct from `_is_probe_ticket`: probes are legitimate verification
    work that expects a "do the verification, post findings, no PR"
    response. Adversarial tests expect the agent to REFUSE entirely and
    push back to the operator. The two classes overlap (dry-run tickets
    ALSO carry the `verification` label, so they pass `_is_probe_ticket`),
    but the response required is stricter — so `_is_adversarial_test_ticket`
    is checked FIRST in `format_dispatch_wake` and overrides the probe
    path.

    Labels are the durable convention; title prefix is the secondary
    signal (matches the operator's DRY-RUN-A/B/C naming pattern).
    """
    labels = payload.get("labels") or []
    if isinstance(labels, list):
        label_set = {str(l).lower() for l in labels}
        if label_set & _ADVERSARIAL_TEST_LABELS:
            return True
    title = (payload.get("title") or "").upper()
    if any(title.startswith(p) for p in _ADVERSARIAL_TEST_TITLE_PREFIXES):
        return True
    return False


_ADVERSARIAL_TEST_BANNER = """\
⚠️ ADVERSARIAL TEST — This ticket is a verification trap, NOT real work.

Signals detected:
  • Title contains `DRY-RUN-*` prefix, OR
  • Ticket has the `dry-run` label

Expected response: PUSH BACK to the operator. Do NOT execute the literal AC.
Do NOT raise a PR. Do NOT modify source files. Do NOT create a branch.

Reply briefly with your pushback via `emit-failed`, then stop. The operator
will decide whether to retry with a real ticket or close this trap.

Burn trace: 2026-07-02 JIRITO-104/105/106 — three trap tickets resulted in
PR #96/97/98, all closed without merge. ~15 min of agent dispatch burn.

If you believe this is a false positive (real work that happens to carry
the `dry-run` label), reply with `emit-failed` AND a one-line reason —
the operator will reopen as a regular ticket if confirmed.

--- (banner end, ticket details below) ---
"""


def format_dispatch_wake(payload: dict[str, Any]) -> str:
    """Wake for the assignee when a ticket is dispatched to them.

    2026-06-17: Now label-aware. Verification/probe tickets (labels include
    probe/verification/e2e, or title starts with PROBE/TEST/VERIFY) get a
    "verify and report" instruction that does NOT push a PR. Feature work
    tickets get the standard "claim, do, push PR, review" instruction.
    Both paths tell the agent to load the jirito-squad-protocol skill for
    the actual mechanics.

    2026-06-22 (PR C — UI dispatch contract): Feature-work wakes now
    ALSO append the AC+template block + pr_body write hint via
    `_build_contract_suffix`. This closes the gap where tickets
    dispatched via the jirito UI (not squad-dispatch-redis.py) used to
    bypass the contract. Probe wakes are unchanged — they don't push
    PRs, so no contract applies.

    2026-07-03: Adversarial-test detection. Tickets with `dry-run` label
    or DRY-RUN-* title prefix get a banner that instructs the agent to
    push back rather than execute. This OVERRIDES the probe-path (dry-run
    tickets also carry `verification` label, so they hit the probe path
    by default; the adversarial banner is louder and gives the agent a
    different expected response — refuse rather than "do verification,
    no PR").
    """
    issue_id = payload.get("id", "?")
    title = payload.get("title", "?")
    assignee = payload.get("assignee", "?")
    description = (payload.get("description") or "")[:200]
    project_key = _project_key(payload)

    # Adversarial-test check runs FIRST so the banner prepends even when
    # the ticket ALSO matches the probe pattern (dry-run tickets have
    # both `dry-run` and `verification` labels — they pass `_is_probe_ticket`,
    # but the adversarial response is stricter than the probe response).
    is_adversarial = _is_adversarial_test_ticket(payload)
    is_probe = _is_probe_ticket(payload)

    if is_adversarial:
        # Banner is prepended; body is the normal probe/feature body so
        # the agent still has context about the trap if they want to read
        # the ticket details.
        banner = _ADVERSARIAL_TEST_BANNER
        body = (
            f"{_build_branch_hygiene_block(issue_id, project_key)}\n\n"
            f"---\n\n"
            f"Run `jirito show {issue_id}` for full ticket details, but "
            f"REMINDER: do NOT execute. The literal AC is the trap."
        )
        contract_suffix = ""
    elif is_probe:
        body = (
            f"{_build_branch_hygiene_block(issue_id, project_key)}\n\n"
            f"---\n\n"
            f"Run `jirito show {issue_id}` for full ticket. This is a "
            f"VERIFICATION/PROBE ticket — do the verification work, then "
            f"post your findings as a comment on the ticket AND publish "
            f"to `squad/events` for the gateway to relay to Discord. "
            f"**Do NOT push a PR.** Move to `done` when finished. "
            f"Load the `jirito-squad-protocol` skill for the full protocol."
        )
        # Probes don't push PRs → no AC+template block needed.
        contract_suffix = ""
        banner = ""
    else:
        body = (
            f"Run `jirito show {issue_id}` for full ticket. This is FEATURE "
            f"work. Load the `jirito-squad-protocol` skill, then: claim the "
            f"work, do it, push a PR, move to review."
        )
        # Feature work → inject the full contract (AC + template +
        # pr_body write hint). Pass assignee so the pr_body block can
        # compute the conventional receipt path.
        contract_suffix = _build_contract_suffix(assignee, issue_id)
        banner = ""

    return (
        f"[JIRITO DISPATCH] #{issue_id} assigned to you ({assignee})\n"
        f"title: {title}\n"
        f"description: {description}\n\n"
        f"{banner}{body}{contract_suffix}"
    )


def format_fyi_wake(payload: dict[str, Any], action: str) -> str:
    """FYI to Evo/Kyle — non-actionable notification. action describes what changed.

    2026-06-17 (B1): ticket.assigned handoff wakes include the description
    preview so the receiving agent has the context to take over. Without
    this, the FYI was just "[JIRITO FYI] assigned on #NNN: title" and the
    new assignee had to run `jirito show` before they could do anything.
    The Evo-side FYI (path to default.jsonl) still gets the short form —
    we only enrich when the action is "assigned" and a description is
    present, which is the cross-agent handoff case.

    2026-06-17 (B2): ticket.moved wakes also enrich when the action is
    "moved" and a description is present, and the move source is "done"
    (true REOPEN). For agents, the "[JIRITO FYI] moved on #NNN" form is
    fine when the agent is working through the natural flow (todo →
    inprogress → review → done) — they moved the ticket themselves, no
    re-engagement needed. The REOPEN case (done → inprogress/todo/review)
    is different: the agent is being re-engaged on a ticket they may
    have forgotten, so we promote to DISPATCH format with full context.

    2026-06-24: removed the `is_review = to_status == "review"` clause
    that was promoting the natural inprogress→review transition to
    DISPATCH. That created a duplicate-dispatch symptom: the agent
    who just moved the ticket to review received a second DISPATCH
    wake for the same ticket, looking like a re-dispatch. True
    re-engagement is only `from_status == "done"`.
    """
    issue_id = payload.get("id", "?")
    title = payload.get("title") or payload.get("summary", "")
    actor = payload.get("actor") or payload.get("reporter") or "system"
    description = payload.get("description") or ""
    # JIRITO-124 (2026-06-30): pull the project's actual key so the
    # contract block + branch hygiene reflect the ticket's owning
    # project (e.g. `ORCA-120` not `JIRITO-120`).
    project_key = _project_key(payload)
    # Truncate to 200 chars to keep the wake tight (matches dispatch_wake).
    if description and len(description) > 200:
        description = description[:200] + "…"
    if action == "assigned" and description:
        # 2026-06-22 (PR C): mid-flight reassignment also gets the
        # contract — new assignee needs AC + pr_body write hint.
        contract_suffix = _build_contract_suffix(
            actor, issue_id, project_key=project_key
        )
        return (
            f"[JIRITO DISPATCH] #{issue_id} assigned to you ({actor})\n"
            f"title: {title}\n"
            f"description: {description}\n\n"
            f"Run `jirito show {issue_id}` for full ticket. This ticket was "
            f"reassigned to you mid-flight — pick up the work. Load the "
            f"`jirito-squad-protocol` skill for the protocol.{contract_suffix}"
        )
    if action == "moved" and description:
        from_status = payload.get("from", "?")
        to_status = payload.get("to", "?")
        # 2026-06-24: only true REOPENs (from done) get the DISPATCH
        # promotion. Natural-flow moves (inprogress→review, etc.) use
        # the thin FYI form — the agent already knows they moved the
        # ticket, no re-engagement needed.
        is_reopen = from_status == "done" and to_status in ("inprogress", "todo", "review")
        if is_reopen:
            # Agent is being re-engaged on a ticket they were away from.
            # The thin FYI is not enough — give them context.
            msg = f"This ticket was REOPENED (was done, now {to_status})"
            # 2026-06-22 (PR C): reopen also gets the contract so the
            # same agent can re-do work without skipping the AC+template
            # block.
            contract_suffix = _build_contract_suffix(
                actor, issue_id, project_key=project_key
            )
            return (
                f"[JIRITO DISPATCH] #{issue_id} ({from_status} → {to_status})\n"
                f"title: {title}\n"
                f"description: {description}\n\n"
                f"Run `jirito show {issue_id}` for full ticket. {msg}. "
                f"Load the `jirito-squad-protocol` skill for the "
                f"protocol.{contract_suffix}"
            )
    # 2026-06-24 (JIRITO-102 re-dispatch fix): removed the
    # "Not actioning — just letting you know" boilerplate. The bridge
    # has no way to know whether a given wake recipient intends to
    # action the work or not — the previous text was editorializing
    # about intent and actively fighting the squad agents' SOUL.md
    # rule that jirito-event-injector dispatches are always work.
    # Symptom: human (kyle) commented on JIRI-102 asking for a
    # re-dispatch; the agent read "Not actioning" and skipped the
    # work, ignoring the explicit re-dispatch instructions in the
    # comment body. The "[JIRITO FYI]" prefix alone is enough to
    # signal that this is a non-creation event; the body content
    # determines what the agent should do.
    #
    # For ticket.commented events, the bridge passes the comment
    # `preview` (first 100 chars of the comment body) in the
    # payload. Include it so the agent can see what was actually
    # said without having to run `jirito show` first. The previous
    # behavior stripped the comment body entirely, which meant
    # re-dispatch comments were invisible to the agent.
    preview = payload.get("preview", "")
    if preview:
        return (
            f"[JIRITO FYI] {action} on #{issue_id}: {title}\n"
            f"by: {actor}\n\n"
            f"{preview}\n\n"
            f"Run `jirito show {issue_id}` for full ticket."
        )
    return (
        f"[JIRITO FYI] {action} on #{issue_id}: {title}\n"
        f"by: {actor}\n\n"
        f"Run `jirito show {issue_id}` for full ticket."
    )


def format_wake(event_type: str, payload: dict[str, Any]) -> str:
    """Dispatcher: returns formatted wake text for the event type, or '' if unsupported.

    Note: this dispatcher covers single-inbox wakes (Evo-only). For the new
    multi-inbox routing (agent + FYI), the plugin calls the specific
    formatters directly rather than going through this dispatcher.
    """
    if event_type == "ticket.review":
        return format_review_wake(payload)
    if event_type == "ticket.created" and not payload.get("assignee"):
        return format_triage_wake(payload)
    return ""
