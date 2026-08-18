"""
Tests for the takeover baton. No network, no delegation - the runner is stubbed.

What matters here is not "does Nemotron write good code". It is whether an
unattended loop can be trusted to stay inside its fence: that it stays quiet
unless armed, that it refuses a task whose test cannot define done, that it never
fires twice off one arming, and that it will not send an unlisted project's code
anywhere. Those are the properties that make it safe to leave running while
nobody is watching.

    python test_baton.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import baton

PASSED, FAILED = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASSED if condition else FAILED).append(name)
    print(f"  {'pass' if condition else 'FAIL'}  {name}" + (f"  -- {detail}" if detail and not condition else ""))


def project(store: Path) -> Path:
    """A tiny project with a genuinely failing gate."""
    work = Path(tempfile.mkdtemp())
    (work / "mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (work / "t.py").write_text(
        "from mod import add\n"
        "raise SystemExit(0 if add(2, 3) == 5 else 1)\n", encoding="utf-8")
    return work


def sandbox(fn):
    """Run with STORE pointed at a throwaway directory."""
    def wrapped():
        original = baton.STORE
        baton.STORE = Path(tempfile.mkdtemp())
        try:
            fn()
        finally:
            baton.STORE = original
    return wrapped


def arm(work: Path, task="fix add", file="mod.py", test="python t.py") -> tuple[int, str]:
    buf = io.StringIO()
    args = SimpleNamespace(project=str(work), task=task, file=file, test=test, why="")
    with redirect_stdout(buf):
        code = baton.cmd_arm(args)
    return code, buf.getvalue()


def run(work: Path, **over) -> tuple[int, str]:
    buf = io.StringIO()
    args = SimpleNamespace(project=str(work), base_url=None, model=None,
                           allow_unlisted=False, attempts=1, timeout=60)
    for k, v in over.items():
        setattr(args, k, v)
    with redirect_stdout(buf):
        code = baton.cmd_run(args)
    return code, buf.getvalue()


# --------------------------------------------------------------------- tests --
@sandbox
def test_quiet_unless_armed():
    work = project(baton.STORE)
    code, out = run(work)
    check("does nothing when no baton is armed", code == 0 and out.strip() == "",
          f"printed {out!r}")


@sandbox
def test_passing_gate_is_refused_at_arming():
    """The precondition that makes unattended work safe. Catch it while someone
    is still here, not at 3am."""
    work = project(baton.STORE)
    (work / "t.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    code, out = arm(work)
    check("refuses a task whose test already passes", code == 1 and "refusing" in out)
    check("nothing is queued by a refused arming",
          not baton.load_baton(str(work)).get("tasks"))


@sandbox
def test_failing_gate_is_accepted():
    work = project(baton.STORE)
    code, _ = arm(work)
    state = baton.load_baton(str(work))
    check("accepts a task whose test fails", code == 0)
    check("arming arms the baton", state.get("armed") is True)
    check("the task is queued pending", len(state["tasks"]) == 1
          and state["tasks"][0]["state"] == "pending")


@sandbox
def test_missing_file_is_refused():
    work = project(baton.STORE)
    code, out = arm(work, file="nope.py")
    check("refuses a task naming a file that does not exist",
          code == 1 and "does not exist" in out)


@sandbox
def test_queue_is_capped():
    work = project(baton.STORE)
    for _ in range(baton.MAX_TASKS):
        arm(work)
    code, out = arm(work)
    check(f"caps the queue at {baton.MAX_TASKS}", code == 1 and "cap" in out)


@sandbox
def test_unlisted_project_sends_nothing():
    """The allowlist is default-deny everywhere else; an unattended path is the
    last place to make an exception."""
    work = project(baton.STORE)
    arm(work)
    code, out = run(work)
    check("refuses to send an unlisted project offsite",
          code == 0 and "allowlist" in out)
    state = baton.load_baton(str(work))
    check("a refused run leaves the task pending, not failed",
          state["tasks"][0]["state"] == "pending")
    check("a refused run records why", "allowlist" in (state["last_run"] or {}).get("skipped", ""))


@sandbox
def test_local_endpoint_skips_the_allowlist():
    """A localhost endpoint keeps the code on this machine, so the disclosure
    risk the allowlist guards against does not apply."""
    work = project(baton.STORE)
    arm(work)
    calls = []
    original = baton.subprocess.run

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    baton.subprocess.run = fake_run
    try:
        run(work, base_url="http://127.0.0.1:11434/v1")
    finally:
        baton.subprocess.run = original
    check("a local endpoint proceeds without allowlisting", len(calls) == 1,
          f"{len(calls)} delegate call(s)")


@sandbox
def test_fires_once_per_arming():
    """A crash mid-run must not leave the baton armed to fire again."""
    work = project(baton.STORE)
    arm(work)
    original = baton.subprocess.run
    baton.subprocess.run = lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="")
    try:
        run(work, allow_unlisted=True)
        state = baton.load_baton(str(work))
        check("disarms itself after running", state.get("armed") is False)
        _, out = run(work, allow_unlisted=True)
        check("a second stop does not re-run the queue", out.strip() == "",
              f"printed {out!r}")
    finally:
        baton.subprocess.run = original


@sandbox
def test_disarm_clears():
    work = project(baton.STORE)
    arm(work)
    buf = io.StringIO()
    with redirect_stdout(buf):
        baton.cmd_disarm(SimpleNamespace(project=str(work)))
    state = baton.load_baton(str(work))
    check("disarm empties the queue", state["tasks"] == [] and state["armed"] is False)


@sandbox
def test_corrupt_baton_does_not_crash():
    work = project(baton.STORE)
    baton.STORE.mkdir(parents=True, exist_ok=True)
    baton.baton_path(str(work)).write_text("{not json", encoding="utf-8")
    state = baton.load_baton(str(work))
    check("a corrupt baton reads as disarmed rather than raising",
          state.get("armed") is False and state.get("tasks") == [])


@sandbox
def test_hook_survives_bad_input():
    """The hook must never block Claude from stopping."""
    original_stdin = sys.stdin
    for payload in ("", "not json", "{}", '{"cwd": null}'):
        sys.stdin = io.StringIO(payload)
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                code = baton.cmd_hook(SimpleNamespace(
                    project=".", base_url=None, model=None, allow_unlisted=False,
                    attempts=1, timeout=60))
        finally:
            sys.stdin = original_stdin
        if code != 0:
            check(f"hook exits 0 on input {payload!r}", False, f"exit {code}")
            return
    check("hook exits 0 on empty, malformed and null-cwd input", True)


@sandbox
def test_diff_is_kept_for_review():
    """Not every project is a git repo, so `git diff` on return may show nothing.
    The runner keeps its own copy or the work is unreviewable."""
    work = project(baton.STORE)
    arm(work)
    original = baton.subprocess.run

    def fake_run(cmd, **kwargs):
        (work / "mod.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    baton.subprocess.run = fake_run
    try:
        run(work, allow_unlisted=True)
    finally:
        baton.subprocess.run = original

    diffs = list(baton.diff_dir(str(work)).glob("*.diff"))
    check("keeps a diff of what changed", len(diffs) == 1, f"{len(diffs)} diff(s)")
    if diffs:
        body = diffs[0].read_text(encoding="utf-8")
        check("the diff shows the actual change",
              "-    return a - b" in body and "+    return a + b" in body)


def main() -> int:
    print("baton: the fence around unattended work\n")
    test_quiet_unless_armed()
    test_passing_gate_is_refused_at_arming()
    test_failing_gate_is_accepted()
    test_missing_file_is_refused()
    test_queue_is_capped()
    test_unlisted_project_sends_nothing()
    test_local_endpoint_skips_the_allowlist()
    test_fires_once_per_arming()
    test_disarm_clears()
    test_corrupt_baton_does_not_crash()
    test_hook_survives_bad_input()
    test_diff_is_kept_for_review()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
