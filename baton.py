"""
Takeover: Nemotron carries on while Claude is out, against tests Claude left behind.

The problem this solves. Claude's context or usage budget runs out mid-task, and
the work stops until the budget comes back. handoff.py already preserved the
*knowledge* across that boundary -- a brief out, a brief in. What it never did was
preserve the *momentum*.

    Claude runs out  ->  Nemotron works the queue  ->  Claude returns and reviews

The baton is that queue. Claude writes it before running out, the Stop hook hands
it to Nemotron, delegate.py does each task, and the existing work log carries the
results back into Claude's next session for review. Nothing new is needed for the
return leg: delegate.py already calls record_work(), and inject() already reports
it under "Work done while you were away".

## Why every task must carry a failing test

delegate.py refuses to run against a passing suite, and that restriction is load
bearing rather than inconvenient. Unattended edits need a definition of done that
the model cannot talk its way past. A failing test is that definition: the patch
is kept only if that test goes green and nothing else goes red, and reverted
otherwise.

So the discipline is: Claude writes the test, Nemotron makes it pass. Claude
still chooses what "correct" means even while it is away, which is the only
version of unattended delegation that is honest about the risk. `arm` enforces it
-- a task whose test already passes is refused at arming time, while someone is
still here to fix it, rather than discovered at 3am with nobody watching.

## What this deliberately does not do

Nemotron does not pick its own work, touch any file but the one named per task,
or decide that a task is done. Those three limits are what make an unattended
loop reviewable instead of something you have to audit line by line.

    python baton.py arm --task "..." --file path --test "cmd"   # queue one
    python baton.py status                                      # what is queued
    python baton.py run                                         # work it (hook)
    python baton.py disarm                                      # clear it
"""

from __future__ import annotations

import argparse
import difflib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handoff import STORE, load_config, project_allowed, slug  # noqa: E402

HERE = Path(__file__).resolve().parent
DELEGATE = HERE / "delegate.py"

# A queue longer than this has stopped being a handover and become an
# unsupervised rewrite. The cap is a blast-radius limit, not a performance one.
MAX_TASKS = 8


def baton_path(project: str) -> Path:
    return STORE / f"{slug(project)}.baton.json"


def diff_dir(project: str) -> Path:
    return STORE / "baton" / slug(project)


def load_baton(project: str) -> dict:
    path = baton_path(project)
    if not path.exists():
        return {"armed": False, "tasks": [], "project": project}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"armed": False, "tasks": [], "project": project}


def save_baton(project: str, baton: dict) -> None:
    STORE.mkdir(parents=True, exist_ok=True)
    baton_path(project).write_text(
        json.dumps(baton, indent=2, ensure_ascii=False), encoding="utf-8")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_local(url: str | None) -> bool:
    return bool(url) and url.startswith(("http://127.0.0.1", "http://localhost"))


def test_passes(command: str, project: Path) -> tuple[bool, str]:
    """Run the gate command. Its exit code is the whole verdict."""
    try:
        proc = subprocess.run(command, cwd=str(project), shell=True,
                              capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return False, "(timed out after 900 s)"
    except OSError as exc:
        return False, f"(could not run: {exc})"
    return proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]


# ----------------------------------------------------------------------- arm --
def cmd_arm(args) -> int:
    project = Path(args.project).resolve()
    if not (project / args.file).exists():
        print(f"  {args.file} does not exist under {project}")
        return 1

    baton = load_baton(str(project))
    if len(baton["tasks"]) >= MAX_TASKS:
        print(f"  the queue already holds {MAX_TASKS} tasks, which is the cap")
        return 1

    # The precondition the whole design rests on. Check it now, while someone is
    # still here to react to it.
    passing, output = test_passes(args.test, project)
    if passing:
        print(f"  refusing: `{args.test}` already passes, so it cannot define done.\n"
              f"  Write the failing test first -- choosing what correct means is\n"
              f"  the part that must not be delegated.")
        return 1

    baton["tasks"].append({
        "task": args.task,
        "file": args.file,
        "test": args.test,
        "why": args.why,
        "queued_at": now(),
        "state": "pending",
    })
    baton["armed"] = True
    baton["project"] = str(project)
    save_baton(str(project), baton)

    print(f"  queued ({len(baton['tasks'])}/{MAX_TASKS}): {args.task}")
    print(f"    file  {args.file}")
    print(f"    gate  {args.test}   (failing now, as required)")
    print(f"    tail  {(output.strip().splitlines() or ['(no output)'])[-1]}")
    return 0


# -------------------------------------------------------------------- status --
def cmd_status(args) -> int:
    project = Path(args.project).resolve()
    baton = load_baton(str(project))
    tasks = baton.get("tasks", [])
    if not tasks:
        print(f"  nothing queued for {project}")
        return 0
    print(f"  {'ARMED' if baton.get('armed') else 'disarmed'} - "
          f"{len(tasks)} task(s) for {project}")
    for i, t in enumerate(tasks, 1):
        print(f"    {i}. [{t.get('state', 'pending')}] {t['task']}")
        print(f"       {t['file']}   gated by   {t['test']}")
    last = baton.get("last_run")
    if last:
        print(f"  last run {last.get('at')}"
              + (f" -- {last['skipped']}" if last.get("skipped") else ""))
    return 0


# -------------------------------------------------------------------- disarm --
def cmd_disarm(args) -> int:
    project = Path(args.project).resolve()
    baton = load_baton(str(project))
    baton["armed"] = False
    baton["tasks"] = []
    save_baton(str(project), baton)
    print(f"  baton cleared for {project}")
    return 0


# ----------------------------------------------------------------------- run --
def cmd_run(args) -> int:
    project = Path(args.project).resolve()
    baton = load_baton(str(project))

    if not baton.get("armed"):
        return 0                     # the common case: Claude stopped normally
    if not any(t.get("state") == "pending" for t in baton["tasks"]):
        return 0

    config = load_config()
    going_offsite = not is_local(args.base_url or config.get("api_url"))
    if going_offsite and not project_allowed(str(project), config) and not args.allow_unlisted:
        # The same gate as everywhere else. An unattended path is the last place
        # to make an exception to it.
        note = (f"not run: {project.name} is not on the handoff allowlist, so its "
                f"code was not sent anywhere")
        print("  " + note)
        baton["armed"] = False
        baton["last_run"] = {"at": now(), "skipped": note}
        save_baton(str(project), baton)
        return 0

    # Disarm before working, not after: a crash mid-run must not leave the baton
    # armed to fire again on the next stop.
    baton["armed"] = False
    save_baton(str(project), baton)

    diffs = diff_dir(str(project))
    diffs.mkdir(parents=True, exist_ok=True)
    results = []

    for task in baton["tasks"]:
        if task.get("state") != "pending":
            continue
        target = project / task["file"]
        before = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""

        cmd = [sys.executable, str(DELEGATE),
               "--task", task["task"],
               "--file", task["file"],
               "--test", task["test"],
               "--project", str(project),
               "--attempts", str(args.attempts)]
        if args.base_url:
            cmd += ["--base-url", args.base_url]
        if args.model:
            cmd += ["--model", args.model]
        if args.allow_unlisted:
            cmd += ["--allow-unlisted"]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout)
            ok, output = proc.returncode == 0, proc.stdout + proc.stderr
        except subprocess.TimeoutExpired:
            ok, output = False, f"(delegate timed out after {args.timeout} s)"
        except OSError as exc:
            ok, output = False, f"(could not start delegate: {exc})"

        after = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
        diff = "".join(difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"a/{task['file']}", tofile=f"b/{task['file']}"))

        task["state"] = "done" if ok else "failed"
        task["ran_at"] = now()
        task["changed"] = bool(diff)

        # The diff is the review surface, and telling a reviewer to run
        # `git diff` assumes a git repo. The project you most want this for may
        # not be one, so keep our own copy regardless.
        if diff:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            path = diffs / f"{stamp}-{Path(task['file']).name}.diff"
            path.write_text(diff, encoding="utf-8")
            task["diff_file"] = str(path)

        results.append({"task": task["task"], "file": task["file"],
                        "ok": ok, "changed": bool(diff),
                        "tail": output[-2000:]})

    baton["last_run"] = {"at": now(), "results": results}
    save_baton(str(project), baton)

    kept = sum(1 for r in results if r["ok"] and r["changed"])
    print(f"  baton: {len(results)} task(s) attempted, {kept} test-gated patch(es) kept")
    return 0


# ---------------------------------------------------------------------- hook --
def cmd_hook(args) -> int:
    """Stop-hook entry point. The event carries the project directory; the
    process working directory is not reliable here, so take it from the event.

    Exits 0 on every path. A takeover that blocks Claude from stopping would be
    a worse bug than a takeover that silently does not happen.
    """
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        return 0
    cwd = event.get("cwd") or str(Path.cwd())

    baton = load_baton(str(Path(cwd).resolve()))
    if not baton.get("armed"):
        return 0                     # overwhelmingly the common case

    # Detach. Working the queue can take half an hour, and a Stop hook that
    # blocks for half an hour means Claude appears to hang on exit. Spawn the
    # real run and return immediately; results land in the work log, which the
    # next session's brief reads.
    cmd = [sys.executable, str(Path(__file__).resolve()), "run", "--project", cwd,
           "--attempts", str(args.attempts), "--timeout", str(args.timeout)]
    if args.base_url:
        cmd += ["--base-url", args.base_url]
    if args.model:
        cmd += ["--model", args.model]
    if args.allow_unlisted:
        cmd += ["--allow-unlisted"]

    creation = 0
    if sys.platform == "win32":
        creation = getattr(subprocess, "DETACHED_PROCESS", 0) | \
                   getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    log = STORE / "baton" / f"{slug(cwd)}.log"
    log.parent.mkdir(parents=True, exist_ok=True)

    try:
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"\n=== baton fired {now()} for {cwd} ===\n")
            handle.flush()
            subprocess.Popen(cmd, stdout=handle, stderr=handle, stdin=subprocess.DEVNULL,
                             cwd=cwd, creationflags=creation, close_fds=True)
    except OSError as exc:
        print(f"  baton could not start: {exc}")
        return 0

    print(f"  baton: handed {sum(1 for t in baton['tasks'] if t.get('state') == 'pending')} "
          f"task(s) to Nemotron; results in the next session's brief")
    return 0


def main() -> int:
    # Windows hands this a cp1252 stdout, and a diff or test tail full of
    # non-ASCII would raise UnicodeEncodeError mid-run.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass

    parser = argparse.ArgumentParser(
        description="Hand the work to Nemotron while Claude is out.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("arm", help="queue a task for Nemotron")
    a.add_argument("--task", required=True)
    a.add_argument("--file", required=True, help="the one file Nemotron may change")
    a.add_argument("--test", required=True, help="failing command that defines done")
    a.add_argument("--why", default="", help="why this matters, for the reviewer")
    a.add_argument("--project", default=str(Path.cwd()))
    a.set_defaults(func=cmd_arm)

    s = sub.add_parser("status", help="show the queue")
    s.add_argument("--project", default=str(Path.cwd()))
    s.set_defaults(func=cmd_status)

    d = sub.add_parser("disarm", help="clear the queue")
    d.add_argument("--project", default=str(Path.cwd()))
    d.set_defaults(func=cmd_disarm)

    r = sub.add_parser("run", help="work the queue (called by the Stop hook)")
    r.add_argument("--project", default=str(Path.cwd()))
    r.add_argument("--base-url", default=None)
    r.add_argument("--model", default=None)
    r.add_argument("--allow-unlisted", action="store_true")
    r.add_argument("--attempts", type=int, default=3)
    r.add_argument("--timeout", type=int, default=1800)
    r.set_defaults(func=cmd_run)

    h = sub.add_parser("hook", help="Stop-hook entry point (reads the event on stdin)")
    h.add_argument("--base-url", default=None)
    h.add_argument("--model", default=None)
    h.add_argument("--allow-unlisted", action="store_true")
    h.add_argument("--attempts", type=int, default=3)
    h.add_argument("--timeout", type=int, default=1800)
    h.set_defaults(func=cmd_hook, project=str(Path.cwd()))

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
