"""Tests for the squad_loop_state lib (v2.0 Step 2 verification gate #4).

The lib is `~/.hermes/scripts/lib/squad_loop_state.py`. We test:

  1. `build_loop_state()` shape — required keys, default values.
  2. `write_loop_state()` happy path — real Redis SET, returns True.
  3. `write_loop_state()` failure mode — fake Redis client that raises,
     returns False, never propagates.
  4. Wiretap-on-failure — when the write fails, a JSONL line lands in
     `~/.hermes/logs/squad-loop-state-wiretap.log` (monkeypatched to
     `tmp_path` so tests are hermetic).

Run modes:
  - Custom runner (today's pattern, used by all other tests in this
    plugin dir):  `python3 test_loop_state.py`
  - Pytest (if/when this dir's pytest infra is fixed): the test_*()
    functions are pytest-discoverable. See file-level note below.

Pytest note (2026-07-07, Step 2 implementation):
  The handoff originally specified `python3 -m pytest test_loop_state.py -v`
  but pytest 9 cannot collect tests from this directory. The plugin dir
  has an `__init__.py` (a re-export shim for the Hermes plugin loader);
  pytest treats this as a package and tries to import it during test
  collection, which fails with `ImportError: attempted relative import
  with no known parent package`. The pre-existing tests in this dir
  (`test_instance_id_gate.py`, `test_branch_hygiene_dispatch.py`, etc.)
  have the same issue and use the custom runner pattern.

  Fix is out of scope for Step 2 — pytest infra for this dir is a
  separate concern. The test is written in a hybrid style so it runs
  via the custom runner today AND would work under pytest once the
  collection issue is resolved (no monkeypatch/tmp_path usage; just
  raw `assert` statements).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Make the lib importable. The lib lives at
# ~/.hermes/scripts/lib/squad_loop_state.py and is pure-stdlib + redis.
LIB_PATH = Path("/home/kyle/.hermes/scripts/lib/squad_loop_state.py")
sys.path.insert(0, str(LIB_PATH.parent))

# Pre-import the module so tests can patch attributes on it.
import squad_loop_state as _sls  # noqa: E402


def assert_true(cond: bool, msg: str) -> None:
    """Local assert helper — matches the project's existing test pattern.

    Mirrors `assert_true` from test_branch_hygiene_dispatch.py and
    test_instance_id_gate.py. We use this instead of raw `assert` so
    failures print descriptive messages under both pytest and the
    custom runner.
    """
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    print(f"  PASS: {msg}")


# ─────────────────────────────────────────────────────────────────────
# Test 1: build_loop_state shape
# ─────────────────────────────────────────────────────────────────────


def test_build_loop_state_shape():
    """Verify the loop:state HASH value matches the plan §Step 2 spec."""
    print("\n[1] build_loop_state() produces the canonical shape")
    s = _sls.build_loop_state(
        ticket_id="42",
        project_key="jirito",
        assignee="elmo",
        task_id="uuid-abc",
    )
    required = {
        "ticket_id",
        "project_key",
        "assignee",
        "state",
        "dispatch_count",
        "task_id",
        "created_at",
        "updated_at",
    }
    assert_true(
        required.issubset(s.keys()),
        f"dict has all required keys (got {sorted(s.keys())})",
    )
    assert_true(s["state"] == "PENDING_DISPATCH", "state == PENDING_DISPATCH at write time")
    assert_true(s["dispatch_count"] == 0, "dispatch_count starts at 0")
    assert_true(s["ticket_id"] == "42", "ticket_id coerced to str")
    assert_true(s["project_key"] == "jirito", "project_key preserved")
    assert_true(s["assignee"] == "elmo", "assignee preserved")
    assert_true(s["task_id"] == "uuid-abc", "task_id preserved")
    assert_true(s["created_at"] == s["updated_at"], "created_at == updated_at at write time")
    assert_true(
        "T" in s["created_at"] and "+" in s["created_at"],
        "created_at is ISO8601 UTC with offset (looks like 2026-07-07T...+00:00)",
    )


def test_build_loop_state_int_ticket_id_coerced():
    """Jirito payloads sometimes send ticket_id as int — should coerce."""
    print("\n[1b] build_loop_state() coerces int ticket_id to str")
    s = _sls.build_loop_state(
        ticket_id=42,  # int, not str
        project_key="jirito",
        assignee="elmo",
        task_id="uuid-abc",
    )
    assert_true(
        s["ticket_id"] == "42",
        "int ticket_id coerced to str (Redis key shape consistency)",
    )


def test_build_loop_state_empty_project_key_ok():
    """Empty project_key is OK at write time — loop driver doesn't gate on it."""
    print("\n[1c] build_loop_state() accepts empty project_key")
    s = _sls.build_loop_state(
        ticket_id="42",
        project_key="",
        assignee="elmo",
        task_id="uuid-abc",
    )
    assert_true(s["project_key"] == "", "empty project_key preserved (not None)")


# ─────────────────────────────────────────────────────────────────────
# Test 2: write_loop_state happy path (real Redis)
# ─────────────────────────────────────────────────────────────────────


def test_write_loop_state_happy_path():
    """Verify the real Redis SET path works and produces valid JSON."""
    print("\n[2] write_loop_state() happy path (real Redis)")
    # Use a probe ticket id unlikely to collide with real state.
    probe_id = "99999-test-happy"
    ok = _sls.write_loop_state(
        ticket_id=probe_id,
        project_key="jirito",
        assignee="elmo",
        task_id="uuid-happy",
    )
    assert_true(ok is True, "write_loop_state returned True on success")
    # Verify Redis has the JSON
    import redis as _redis
    client = _redis.Redis.from_url(
        os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
        socket_timeout=1.0,
    )
    raw = client.get(f"loop:state:{probe_id}")
    assert_true(raw is not None, "Redis GET returned non-nil for the probe key")
    parsed = json.loads(raw)
    assert_true(
        parsed["state"] == "PENDING_DISPATCH",
        f"round-tripped state == PENDING_DISPATCH (got {parsed['state']})",
    )
    assert_true(
        parsed["ticket_id"] == probe_id,
        "round-tripped ticket_id matches the input",
    )
    # Cleanup
    client.delete(f"loop:state:{probe_id}")


# ─────────────────────────────────────────────────────────────────────
# Test 3: write_loop_state failure isolation
# ─────────────────────────────────────────────────────────────────────


class _BoomRedis:
    """Fake Redis client that raises on every operation.

    Used to verify write_loop_state() returns False on Redis failure
    instead of propagating the exception (per plan §Step 2 line 270).
    """

    def set(self, *args, **kwargs):
        raise ConnectionError("forced: simulated Redis stall")


def test_write_loop_state_returns_false_on_redis_failure(tmp_path=None):
    """Verify write_loop_state() returns False (not raises) when Redis fails.

    Caller is responsible for "if False → continue anyway" — the lib
    contract is "never raises, never blocks dispatch".
    """
    print("\n[3] write_loop_state() returns False on Redis failure (does not raise)")
    # Redirect the wiretap log to a hermetic tmp_path so we don't pollute
    # the real log file under test load.
    real_wiretap = _sls._WIRETAP_LOG
    if tmp_path is None:
        tmp_path = "/tmp/test-loop-state-failure"
    os.makedirs(tmp_path, exist_ok=True)
    hermetic_wiretap = os.path.join(tmp_path, "wiretap.log")
    _sls._WIRETAP_LOG = hermetic_wiretap

    try:
        ok = _sls.write_loop_state(
            ticket_id="42",
            project_key="jirito",
            assignee="elmo",
            task_id="uuid-fail",
            redis_client=_BoomRedis(),
        )
        assert_true(ok is False, "write_loop_state returned False (not raised)")
        # Verify wiretap got the failure entry
        assert_true(
            os.path.exists(hermetic_wiretap),
            f"wiretap file was created at {hermetic_wiretap}",
        )
        with open(hermetic_wiretap) as fh:
            lines = fh.readlines()
        assert_true(len(lines) >= 1, f"at least one wiretap line was written (got {len(lines)})")
        last = json.loads(lines[-1])
        assert_true(
            last["action"] == "loop_state_write_failed",
            f"wiretap action is 'loop_state_write_failed' (got {last['action']})",
        )
        assert_true(
            "ConnectionError" in last["payload"]["error"],
            f"wiretap captures the exception type (got {last['payload']['error'][:80]})",
        )
        assert_true(
            last["payload"]["ticket_id"] == "42",
            "wiretap captures the ticket_id for debugging",
        )
    finally:
        _sls._WIRETAP_LOG = real_wiretap


# ─────────────────────────────────────────────────────────────────────
# Test 4: write_loop_state does not raise on broken pipe / timeout
# ─────────────────────────────────────────────────────────────────────


class _TimeoutRedis:
    """Fake Redis client that simulates a stalled connection."""

    def set(self, *args, **kwargs):
        raise TimeoutError("simulated socket timeout")


def test_write_loop_state_does_not_propagate_timeout():
    """Verify socket timeouts don't propagate either."""
    print("\n[4] write_loop_state() returns False on socket timeout (does not raise)")
    ok = _sls.write_loop_state(
        ticket_id="42",
        project_key="jirito",
        assignee="elmo",
        task_id="uuid-timeout",
        redis_client=_TimeoutRedis(),
    )
    assert_true(ok is False, "write_loop_state returned False on TimeoutError")


# ─────────────────────────────────────────────────────────────────────
# Test 5: keys are namespaced correctly
# ─────────────────────────────────────────────────────────────────────


def test_redis_key_shape():
    """The Redis key is `loop:state:<ticket_id>` per plan §Step 2 line 291."""
    print("\n[5] write_loop_state() writes to the correct Redis key")
    probe_id = "99999-test-keyshape"
    ok = _sls.write_loop_state(
        ticket_id=probe_id,
        project_key="jirito",
        assignee="elmo",
        task_id="uuid-keyshape",
    )
    assert_true(ok is True, "write_loop_state succeeded")
    import redis as _redis
    client = _redis.Redis.from_url(
        os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
        socket_timeout=1.0,
    )
    # The key MUST be exactly `loop:state:<id>` — not `loop:state:42` for
    # some other id, not `loop:states:...` (typo).
    assert_true(
        client.exists(f"loop:state:{probe_id}") == 1,
        f"key 'loop:state:{probe_id}' exists in Redis",
    )
    client.delete(f"loop:state:{probe_id}")


# ─────────────────────────────────────────────────────────────────────
# Custom runner (matches project's existing test_* pattern)
# ─────────────────────────────────────────────────────────────────────


def main() -> int:
    """Run all tests and report pass/fail. Matches existing project style."""
    print("=== squad_loop_state lib — Step 2 verification gate #4 ===")
    tests = [
        test_build_loop_state_shape,
        test_build_loop_state_int_ticket_id_coerced,
        test_build_loop_state_empty_project_key_ok,
        test_write_loop_state_happy_path,
        test_write_loop_state_returns_false_on_redis_failure,
        test_write_loop_state_does_not_propagate_timeout,
        test_redis_key_shape,
    ]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            print(f"FAIL  {t.__name__}: {e}")
            failures += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
            failures += 1
    if failures:
        print(f"\n{failures} test(s) failed")
        return 1
    print(f"\n✅ All {len(tests)} invariants pass — Step 2 gate #4 OK.")
    return 0


if __name__ == "__main__":
    sys.exit(main())