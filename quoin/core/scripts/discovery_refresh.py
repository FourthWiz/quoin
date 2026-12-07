#!/usr/bin/env python3
"""discovery_refresh.py - refresh stale discovery memory in the background.

The capture session-start hook starts this script detached, so the session
never waits for it. When discovery is stale (older than
QUOIN_DISCOVERY_STALE_DAYS, default 7, or a discovery-dirty marker exists) it
runs `/q:discover` in a headless `claude -p` session in the project root.
/discover rescans every repository while the dirty marker exists and deletes
the marker when all scans succeed, so a structural commit is picked up by the
next session.

Usage
  python3 discovery_refresh.py --project-root DIR [--dry-run]

Nothing runs when:
  - QUOIN_DISCOVERY_REFRESH_DISABLE=1 (the master off switch);
  - QUOIN_RUN_PROFILE is a benchmark profile (bench-lean, bench-memory), so
    benchmark costs stay comparable;
  - the session is itself a refresh session (QUOIN_DISCOVERY_REFRESH_CHILD=1);
  - discovery is fresh, or was never run (an absent index is left to an
    explicit /discover or /init_workflow);
  - another refresh holds the project's lock;
  - the `claude` command is not on PATH.

One refresh at a time per project: the refresh holds an exclusive flock on
.workflow_artifacts/memory/discovery-refresh.lock for its whole run, which the
kernel drops when the process ends. Output of the refresh session goes to
.workflow_artifacts/memory/discovery-refresh.log; the last decision (ran or
why it skipped) goes to discovery-refresh.last.

The refresh session runs unattended, so its tools are narrowed to what
/discover needs: reads, writes under .workflow_artifacts/, and git, python3
and a few read-only shell commands; no web access. Its spend is capped by
QUOIN_DISCOVERY_REFRESH_BUDGET_USD (default 5).

Prints one line saying what it did and exits 0; exit 2 is reserved for bad
arguments.
"""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

DISABLE_ENV = "QUOIN_DISCOVERY_REFRESH_DISABLE"
CHILD_ENV = "QUOIN_DISCOVERY_REFRESH_CHILD"
PROFILE_ENV = "QUOIN_RUN_PROFILE"
BENCH_PROFILES = ("bench-lean", "bench-memory")
LOCK_NAME = "discovery-refresh.lock"
LOG_NAME = "discovery-refresh.log"
HEADLESS_ENV = "QUOIN_HEADLESS_CHILD"
BUDGET_ENV = "QUOIN_DISCOVERY_REFRESH_BUDGET_USD"
DEFAULT_BUDGET_USD = "5"
LAST_NAME = "discovery-refresh.last"
PROMPT = "/q:discover [no-redispatch] [autonomous]"
ALLOWED_TOOLS = (
    "Read", "Glob", "Grep", "Agent", "Skill",
    "Write(.workflow_artifacts/**)", "Edit(.workflow_artifacts/**)",
    "Bash(git:*)", "Bash(python3:*)", "Bash(mkdir:*)", "Bash(ls:*)",
    "Bash(find:*)", "Bash(wc:*)", "Bash(cat:*)", "Bash(head:*)",
)
DISALLOWED_TOOLS = ("WebFetch", "WebSearch")
SESSION_TIMEOUT_S = 2 * 3600


def _staleness_module():
    path = Path(__file__).resolve().parent / "discovery_staleness.py"
    spec = importlib.util.spec_from_file_location("_quoin_refresh_discovery_staleness", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def skip_reason(project_root: Path, env: dict | None = None) -> str | None:
    """Return why no refresh should run, or None when discovery needs one."""
    env = os.environ if env is None else env
    if env.get(DISABLE_ENV) == "1":
        return f"disabled ({DISABLE_ENV}=1)"
    if env.get(PROFILE_ENV, "") in BENCH_PROFILES:
        return f"benchmark profile {env.get(PROFILE_ENV)}"
    if env.get(CHILD_ENV) == "1":
        return "inside a refresh session"
    verdict = _staleness_module().staleness_report(project_root)["verdict"]
    if verdict != "stale":
        return f"discovery {verdict}"
    return None


def acquire_lock(lock: Path):
    """Take the project's refresh lock; None while another refresh holds it.

    The returned handle keeps the lock until it is closed or the process ends.
    """
    lock.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock, "a", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def run_refresh(project_root: Path, memory: Path) -> int:
    budget = os.environ.get(BUDGET_ENV) or DEFAULT_BUDGET_USD
    argv = [
        "claude", "-p", PROMPT,
        "--allowedTools", *ALLOWED_TOOLS,
        "--disallowedTools", *DISALLOWED_TOOLS,
        "--max-budget-usd", budget,
        "--output-format", "json",
    ]
    env = dict(os.environ)
    env[CHILD_ENV] = "1"
    env[HEADLESS_ENV] = "1"
    with open(memory / LOG_NAME, "w", encoding="utf-8") as log:
        log.write(f"started {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
        log.flush()
        try:
            proc = subprocess.run(
                argv, cwd=project_root, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, timeout=SESSION_TIMEOUT_S,
            )
            code = proc.returncode
        except subprocess.TimeoutExpired:
            code = 124
        log.write(f"\nexit {code}\n")
    return code


def _report(memory: Path, line: str) -> None:
    print(line)
    try:
        if memory.is_dir():
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            (memory / LAST_NAME).write_text(f"{stamp} {line}\n", encoding="utf-8")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--dry-run", action="store_true", help="say what would happen, run nothing")
    args = parser.parse_args(argv)
    project_root = Path(args.project_root).resolve()
    memory = project_root / ".workflow_artifacts" / "memory"

    reason = skip_reason(project_root)
    if reason is None and shutil.which("claude") is None:
        reason = "claude not on PATH"
    if reason is not None:
        if args.dry_run:
            print(f"discovery-refresh: skipped ({reason})")
        else:
            _report(memory, f"discovery-refresh: skipped ({reason})")
        return 0
    if args.dry_run:
        print("discovery-refresh: would run")
        return 0
    handle = acquire_lock(memory / LOCK_NAME)
    if handle is None:
        _report(memory, "discovery-refresh: skipped (another refresh is running)")
        return 0
    try:
        code = run_refresh(project_root, memory)
    finally:
        handle.close()
    _report(memory, f"discovery-refresh: ran (exit {code})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
