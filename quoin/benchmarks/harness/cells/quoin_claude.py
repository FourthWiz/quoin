"""
quoin_claude.py — Cell adapter for the 'quoin-claude' benchmark cell.

Invokes Claude Code CLI with the full Quoin workflow enabled, inside an isolated
git worktree. Gates auto-approve via QUOIN_GATE_AUTO_APPROVE=1 AND
QUOIN_BENCHMARK_RUN=1 (both must be set; see T-19 for the plumbing).

Key differences from simple_claude.py:
  1. Bootstraps a clean per-task .workflow_artifacts/ using quoin/install.sh
     followed by /init_workflow in non-interactive mode.
  2. Sets QUOIN_GATE_AUTO_APPROVE=1 AND QUOIN_BENCHMARK_RUN=<run_id> in the
     subprocess environment. Both must be set for /gate to auto-approve.
  3. Starts the prompt with the slash command `/run --autonomous` (or
     `/run --autonomous hard: small:` under QUOIN_BENCH_QUOIN_ROUTE=hard) and a
     line saying the task must go through /run and follow its own routing
     (every scope class included), so the CLI expands the run skill itself (a prose
     request to "use /run" left a session free to skip the pipeline, and the
     bare slash command still let a session decide an easy issue was too small
     for it and fix it outside the skill). `/run`'s
     SKILL.md has no non-interactive path of its own for gates, so
     `--autonomous` is required: a `--print` session cannot answer its
     checkpoints. `--autonomous` is present in both arms' `run/SKILL.md` and
     adds no candidate-only capability. The session also gets
     QUOIN_AUTO_RESUME=0 so no earlier pipeline state is picked up.
  4. Post-run: captures .workflow_artifacts/<task-name>/ into the run output
     folder as evidence; validates that architecture.md and current-plan.md
     exist for at least one sampled task.

Per-task isolation (invariants 13, 14, R-06):
  The .workflow_artifacts/ directory is initialized from empty PER TASK, not
  per cell. No lessons-learned.md, no sessions/, no cache is carried over
  between tasks. The installed ~/.claude/skills/ toolkit is shared (it IS the
  system under test).

Cost:
  Sum of all Claude Code session costs spawned during the run, parsed from
  JSONL session files written under ~/.claude/projects/.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

from .. import proc_group
from ..arm_identity import (
    InitIdentityCheck, canonical_skills, plugin_namespace,
)
from .. import sequence_memory
from ..config import (
    DISCOVERY_REFRESH_DISABLE_ENV, DISCOVERY_SKIPPING_ROUTES, RUN_PROFILE_ENV, BudgetSpec,
    quoin_forced_class_or_none, quoin_route_or_default, run_profile_for_route,
)
from ..sources import REPO_TASK_SOURCES
from ..tiered_report import LEGACY_ROUTES
from ..cost import estimate_session_cost, load_pricing
from .simple_claude import (
    _MAX_RETAINED_EVENTS,
    _MAX_RETAINED_STDERR_LINES,
    _POLL_INTERVAL_SECONDS,
    _build_claude_argv,
    _build_prompt,
    _detect_budget_halt,
    _drain_stream,
    _extract_cost_usd,
    _gate_mode,
    _get_effort,
    _get_model,
    _read_ready_chunk,
    _split_ready_lines,
    _wait_readable,
)

# ---------------------------------------------------------------------------
# Invariant: same dated model snapshot as simple-claude (invariant 1).
# This module reuses _get_model() from simple_claude to guarantee byte-for-byte
# model ID equality within the Claude pair.
# ---------------------------------------------------------------------------

ENV_GATE_AUTO_APPROVE = "QUOIN_GATE_AUTO_APPROVE"
ENV_BENCHMARK_RUN = "QUOIN_BENCHMARK_RUN"

# The slash command alone still let a session judge an easy issue too small for
# /run and fix it outside the skill, so the arm also states that /run is the
# thing under test. /run's scope triage picks the class itself and usually
# takes the plain r0 route; that routing is part of the workflow being
# measured, so the prefix defers to it rather than forcing every step. Setting
# QUOIN_BENCH_QUOIN_ROUTE=hard sends the arm through the heavy pipeline with
# `small:` (one plan pass, implement, review), as the earlier suites did, and
# =lean and =memory keep this prompt but set QUOIN_RUN_PROFILE=bench-lean or
# bench-memory for the session. =r0 forces the plain r0 route with `r0:` and
# a one-line prefix, so the arm measures /run's minimal path and nothing the
# prompt itself adds.
QUOIN_RUN_PREFIX = (
    "/run --autonomous "
    "This session benchmarks the quoin workflow, so the task must go through /run: "
    "follow /run's own routing, including its scope triage and the plain route when "
    "it picks that route, and do not fix the issue outside /run.\n\n"
)
QUOIN_HARD_RUN_PREFIX = (
    "/run --autonomous hard: small: "
    "This session benchmarks the quoin workflow, so the /run pipeline is required: "
    "run its phases (plan, implement, review) even if the fix looks trivial, and "
    "do not fix the issue directly outside the pipeline.\n\n"
)
QUOIN_R0_RUN_PREFIX = "/run --autonomous r0: Fix this issue through /run.\n\n"
# QUOIN_BENCH_QUOIN_CLASS=r1|r2 replaces the light prefix with one that forces
# that scope class, so the arm takes the route triage would otherwise skip.
QUOIN_CLASS_RUN_PREFIX = (
    "/run --autonomous {cls}: "
    "This session benchmarks the quoin workflow, so the task must go through /run: "
    "follow its forced route, and do not fix the issue outside /run.\n\n"
)
ENV_BENCH_ROUTE = "QUOIN_BENCH_QUOIN_ROUTE"


def _route_session_env() -> dict:
    """Route-derived keys for a session the paired sandbox did not build."""
    route = quoin_route_or_default()
    env = {}
    profile = run_profile_for_route(route)
    if profile:
        env[RUN_PROFILE_ENV] = profile
    if route in DISCOVERY_SKIPPING_ROUTES:
        env[DISCOVERY_REFRESH_DISABLE_ENV] = "1"
    return env


def _run_prefix(plugin: Optional[str] = None) -> str:
    """The route's prompt prefix.

    A plugin-era arm lists its skills as `<plugin>:<name>` (`q:run`, or
    `quoin:run` in older trees), and a bare `/run` there resolves to the CLI's
    own built-in `run` skill, so every mention of the command names the
    plugin's skill instead.
    """
    route = quoin_route_or_default()
    if route == "hard":
        prefix = QUOIN_HARD_RUN_PREFIX
    elif route == "r0":
        prefix = QUOIN_R0_RUN_PREFIX
    else:
        forced = quoin_forced_class_or_none()
        prefix = QUOIN_CLASS_RUN_PREFIX.format(cls=forced) if forced else QUOIN_RUN_PREFIX
    return prefix.replace("/run", f"/{plugin}:run") if plugin else prefix


def _arm_plugin_name(arm_identity, arm_root: Optional[Path]) -> Optional[str]:
    """The plugin name the arm's skills are namespaced under, or None for a pre-plugin arm."""
    if arm_identity is not None:
        return plugin_namespace(arm_identity.canonical)
    if arm_root is not None:
        return plugin_namespace(canonical_skills(arm_root))
    return None


_INSTALL_TIMEOUT_SECONDS = 300  # a cold install is not a 60-second operation (T-02)


def _tail(text: Optional[str], limit: int = 4000) -> str:
    """Bound a captured stdout/stderr string to its last `limit` characters."""
    if not text:
        return ""
    return text[-limit:]


def _initialize_workflow_artifacts(
    workdir: Path,
    quoin_install_script: Path,
    quoin_install_mode: str = "script",
    arm_root: Optional[Path] = None,
) -> dict:
    """
    Bootstrap a fresh .workflow_artifacts/ inside the worktree.

    Steps:
    1. Remove any existing .workflow_artifacts/ (guarantee fresh start).
    2. Install quoin per `quoin_install_mode` (see below).
    3. Create empty .workflow_artifacts/ structure (step 1 above).

    `quoin_install_mode` (D-16), one of:
      "script" (DEFAULT — today's behaviour, byte-unchanged): shell
        `bash {quoin_install_script}`.
      "skip" (what the gate uses): install nothing. The driver has already
        installed and verified the arm; a per-task reinstall buys nothing
        and, for the main arm, would fire `install.sh`'s pip tier-3 path
        and downgrade the machine's quoin (D-12, R-14).
      "module": `PYTHONPATH={arm_root}/src {sys.executable} -m quoin
        install --source-dir {arm_root}/quoin --scope user` (D-12's
        arm-pinned form, derived from the worktree ROOT). When `arm_root`
        is `None`, it is derived as `quoin_install_script.resolve().parent.parent`.

    Returns {"ok": bool, "reason": str, "returncode": int | None,
             "stdout_tail": str, "stderr_tail": str}. A failed, skipped or
    timed-out install is surfaced here rather than swallowed — the caller
    treats a non-ok result as fatal before any paid spend (D-03).
    """
    artifacts_dir = workdir / ".workflow_artifacts"
    if artifacts_dir.exists():
        shutil.rmtree(artifacts_dir)
    artifacts_dir.mkdir(parents=True)

    if quoin_install_mode == "skip":
        return {
            "ok": True, "reason": "skip-driver-installed",
            "returncode": None, "stdout_tail": "", "stderr_tail": "",
        }

    if quoin_install_mode == "module":
        root = arm_root or quoin_install_script.resolve().parent.parent
        env = os.environ.copy()
        env["PYTHONPATH"] = str(root / "src")
        argv = [
            sys.executable, "-m", "quoin", "install",
            "--source-dir", str(root / "quoin"), "--scope", "user",
        ]
        return _run_install_subprocess(argv, env=env)

    # "script" mode — today's behaviour, byte-unchanged except that a
    # failure, timeout or missing script is now reported, not swallowed.
    if not quoin_install_script.exists():
        return {
            "ok": False, "reason": "script-missing",
            "returncode": None, "stdout_tail": "", "stderr_tail": "",
        }
    return _run_install_subprocess(["bash", str(quoin_install_script)])


def _run_install_subprocess(argv: list[str], env: Optional[dict] = None) -> dict:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=_INSTALL_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False, "reason": "install-timeout", "returncode": None,
            "stdout_tail": _tail(exc.stdout), "stderr_tail": _tail(exc.stderr),
        }
    except Exception as exc:
        return {
            "ok": False, "reason": "install-error", "returncode": None,
            "stdout_tail": "", "stderr_tail": str(exc),
        }
    if proc.returncode != 0:
        return {
            "ok": False, "reason": "install-failed", "returncode": proc.returncode,
            "stdout_tail": _tail(proc.stdout), "stderr_tail": _tail(proc.stderr),
        }
    return {
        "ok": True, "reason": "ok", "returncode": proc.returncode,
        "stdout_tail": _tail(proc.stdout), "stderr_tail": _tail(proc.stderr),
    }


PHASE_FILE_PATTERNS = (
    "spec.md", "architecture.md", "current-plan.md", "triage-decision.md",
    "review-*.md", "cost-ledger.md", "brief.md", "context.md", "review.md",
)
_ROUTE_LINE = re.compile(r"^\s*route\s*:\s*(\w+)", re.IGNORECASE | re.MULTILINE)
BRIEF_ROUTES = ("r0", "r1", "r2", "r3")
_PROFILE_LINE = re.compile(r"Task profile:\**\s*\**\s*([A-Za-z]+)", re.IGNORECASE)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def brief_route(dest: Path) -> str:
    """The scope class a captured light-/run task recorded in its brief.

    /run writes `route: r0` to `route: r3` in the brief's Scope section. An
    older brief's `route: direct` maps to r0, and `route: light` (or a brief
    with no route line) to r1, or to r2 when the task left an
    architecture.md, as /run's resume does. The task-root brief is preferred
    over a staged task's stage briefs. An r0 run writes its brief only when it
    commits, so a task with no brief at all is r0 (r2 with an architecture.md).
    """
    briefs = sorted(dest.rglob("brief.md"), key=lambda p: (len(p.parts), str(p)))
    for brief in briefs:
        # A stray `route:` line elsewhere in the brief (an issue about URL
        # routing) must not hide the Scope section's line.
        for match in _ROUTE_LINE.finditer(_read_text(brief)):
            value = match.group(1).lower()
            if value == "light":
                return _light_class(dest)
            value = LEGACY_ROUTES.get(value, value)
            if value in BRIEF_ROUTES:
                return value
    if not briefs:
        return "r2" if any(dest.rglob("architecture.md")) else "r0"
    return _light_class(dest)


def _light_class(dest: Path) -> str:
    return "r2" if any(dest.rglob("architecture.md")) else "r1"


def _pipeline_diagnostics(dest: Path) -> dict:
    """On-disk evidence that the run pipeline started and the route it took.

    Reads only the captured artifacts directory; a transcript `Skill` call is
    not evidence, because the slash command expands the skill into the prompt.
    """
    phase_files = sorted({
        str(path.relative_to(dest))
        for pattern in PHASE_FILE_PATTERNS
        for path in dest.rglob(pattern)
        if path.is_file()
    })
    orchestrator_row = any(
        "| run-orchestrator |" in _read_text(ledger) for ledger in dest.rglob("cost-ledger.md")
    )
    run_states = [p for p in dest.rglob("run-state-*.json") if p.parent.name == "memory"]
    started = bool(orchestrator_row or run_states or phase_files)

    route, profile = "unknown", None
    triage = next(iter(sorted(dest.rglob("triage-decision.md"))), None)
    plans = sorted(dest.rglob("current-plan.md"))
    if triage is not None:
        match = _ROUTE_LINE.search(_read_text(triage))
        if match and match.group(1).lower() in ("fast", "full"):
            route = match.group(1).lower()
    if route == "unknown" and not plans and (any(dest.rglob("brief.md")) or any(dest.rglob("phases.log"))):
        route = brief_route(dest)
    if route == "unknown" and plans:
        plan_text = _read_text(plans[0])
        route = "fast" if re.search(r"^provenance:\s*fast-path-triage\s*$", plan_text, re.MULTILINE) else "full"
    for state_path in run_states:
        try:
            value = json.loads(_read_text(state_path)).get("profile")
        except (ValueError, AttributeError):
            value = None
        if isinstance(value, str) and value:
            profile = value
            break
    if profile is None:
        for candidate in [triage, *plans]:
            if candidate is None:
                continue
            match = _PROFILE_LINE.search(_read_text(candidate))
            if match:
                profile = match.group(1)
                break
    return {
        "phase_files": phase_files,
        "pipeline_started": started,
        "workflow_route": {"route": route, "profile": profile},
    }


def _capture_workflow_artifacts(
    workdir: Path,
    run_output_dir: Path,
    task_id: str,
) -> dict:
    """
    Copy .workflow_artifacts/<task>/ from the worktree to the run output dir.

    Returns a dict with validation results:
      {
        "captured": bool,
        "has_architecture_md": bool,
        "has_current_plan_md": bool,
        "artifacts_path": str | None,
        "phase_files": [str],
        "pipeline_started": bool,
        "workflow_route": {"route": "r0".."r3" | "fast" | "full" | "unknown",
                           "profile": str | None},
      }
    """
    empty = {
        "captured": False,
        "has_architecture_md": False,
        "has_current_plan_md": False,
        "artifacts_path": None,
        "phase_files": [],
        "pipeline_started": False,
        "workflow_route": {"route": "unknown", "profile": None},
    }
    src = workdir / ".workflow_artifacts"
    if not src.exists():
        return dict(empty)

    dest = run_output_dir / "workflow_artifacts_evidence"
    try:
        shutil.copytree(src, dest, dirs_exist_ok=True)
    except Exception:
        # Evidence exists but could not be preserved: the plan is unknown, not absent.
        return {**empty, "copy_failed": True}

    # Validate: look for architecture.md and a plan in any subfolder. Light /run
    # (every scope class) plans in its brief instead of current-plan.md; an r0
    # run that stopped before committing has only its phases.log.
    has_arch = any(dest.rglob("architecture.md"))
    has_plan = any(any(dest.rglob(n)) for n in ("current-plan.md", "brief.md", "phases.log"))

    return {
        "captured": True,
        "has_architecture_md": has_arch,
        "has_current_plan_md": has_plan,
        "artifacts_path": str(dest),
        **_pipeline_diagnostics(dest),
    }


def invoke(
    task_spec: dict,
    workdir: Path,
    budget: BudgetSpec,
    run_id: str,
    quoin_install_script: Optional[Path] = None,
    quoin_repo_root: Optional[Path] = None,
    quoin_install_mode: str = "script",
    arm_root: Optional[Path] = None,
    expected_quoin_commit: Optional[str] = None,
    max_budget_usd: Optional[float] = None,
    run_output_dir: Optional[Path] = None,
    session_env: Optional[dict] = None,
    arm_identity=None,
    memory_seed_dir: Optional[Path] = None,
) -> dict:
    """
    Invoke Claude Code with the full Quoin workflow.

    Parameters
    ----------
    task_spec:
        Task dict from suite-v1.json.
    workdir:
        Isolated git worktree path for this task.
    budget:
        Wall-clock and USD budget constraints.
    run_id:
        The benchmark run ID (used for QUOIN_BENCHMARK_RUN env var).
    quoin_install_script:
        Path to quoin/install.sh. Defaults to quoin/install.sh relative to cwd.
    quoin_repo_root:
        Path to the quoin repo root. Used to locate install.sh if not given.
    quoin_install_mode:
        "script" (default), "skip" or "module" — see
        `_initialize_workflow_artifacts` (D-16).
    arm_root:
        The arm worktree root, used by "module" mode and by the commit
        assertion below. Derived from `quoin_install_script` when omitted.
    expected_quoin_commit:
        The commit this arm intends to have installed (D-14). In gate mode
        (`QUOIN_BENCHMARK_GATE=1`) a `None` value refuses to spawn; whenever
        set, a mismatch against the arm's actual worktree HEAD refuses too.
    max_budget_usd:
        Optional CLI-enforced spend cap (D-08), passed through to `claude
        --max-budget-usd`. In gate mode, a `None` value or an assembled
        argv missing the flag refuses to spawn.
    run_output_dir:
        This task's OWN result directory (`task_result_dir(run_dir, run_id,
        cell, task_id)`, T-15). Workflow-artifact evidence is captured
        under `run_output_dir/workflow_artifacts_evidence`, arm- and
        task-unique. When omitted, falls back to a run-id-and-cell-unique
        temp path rather than the old shared-across-every-task default.

    session_env:
        Complete environment for the CLI process. When given, nothing is
        inherited from the operator's environment, the CLI starts in its own
        process group, and a missing spend cap refuses the spawn.
    arm_identity:
        An `ArmIdentity`; the init event is checked against it and a mismatch
        kills the session before it can spend further.

    Returns
    -------
    dict with transcript_events, prompt, diff_patch, cost data, etc.
    """
    model = _get_model()
    base_prompt = _build_prompt(task_spec)
    # Slash-command dispatch: the CLI expands `/run` into the prompt. A `--print`
    # session cannot answer /run's interactive checkpoints, hence --autonomous.
    # The fixture clone's remote is stripped as belt-and-braces containment for
    # the /implement + /end_of_task capability --autonomous grants.
    if quoin_install_script is None:
        if quoin_repo_root:
            quoin_install_script = quoin_repo_root / "quoin" / "install.sh"
        else:
            quoin_install_script = Path("quoin/install.sh")
    resolved_arm_root = arm_root or quoin_install_script.resolve().parent.parent
    prompt = f"{_run_prefix(_arm_plugin_name(arm_identity, resolved_arm_root))}{base_prompt}"

    result: dict = {
        "prompt": prompt,
        "transcript_events": [],
        "diff_patch": "",
        "cost_available": False,
        "cost_runtime_usd": None,
        "cost_estimated_usd": None,
        "cost_delta_usd": None,
        "tokens_in": None,
        "tokens_out": None,
        "tokens_cache_read": None,
        "tokens_cache_write": None,
        "turn_count": 0,
        "gate_intervention_count": 0,
        "verdict": None,
        "extra": {},
    }

    gate_mode = _gate_mode()

    # Read the commit this arm's OWN worktree is actually at, BEFORE
    # installing anything (D-14's required assertion) — the worktree's HEAD
    # is what `--source-dir` pins the install to (D-12), so this is the
    # truthful answer to "which commit does this arm intend to install".
    installed_quoin_commit: Optional[str] = None
    commit_error: Optional[str] = None
    try:
        commit_proc = subprocess.run(
            ["git", "-C", str(resolved_arm_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if commit_proc.returncode == 0:
            installed_quoin_commit = commit_proc.stdout.strip()
        else:
            commit_error = _tail(commit_proc.stderr) or "git rev-parse failed"
    except Exception as exc:
        commit_error = str(exc)

    # Bootstrap fresh .workflow_artifacts/ per-task, installing per the
    # arm-pinned mechanism (D-12/D-16) rather than always shelling install.sh.
    install_result = _initialize_workflow_artifacts(
        workdir, quoin_install_script,
        quoin_install_mode=quoin_install_mode, arm_root=resolved_arm_root,
    )
    # Sequence suites: the previous task's workflow memory, after the reset.
    seeded_memory = sequence_memory.seed_workdir(workdir, memory_seed_dir)

    result["extra"].update({
        "quoin_install_script": str(quoin_install_script),
        "installed_quoin_commit": installed_quoin_commit,
        "expected_quoin_commit": expected_quoin_commit,
        "install_ok": install_result["ok"],
        "install_reason": install_result["reason"],
        "install_returncode": install_result["returncode"],
        "memory_seed_files": len(seeded_memory),
    })

    # Hard-fail paths: each returns BEFORE subprocess.Popen so no tokens are
    # spent (D-03). A failed/skipped install, an unresolvable commit, or a
    # commit mismatch are all fatal — a silently-wrong install would make
    # the candidate arm secretly measure whatever was installed last.
    # A paired run's refusals before the spawn are not sessions: flag them so
    # they settle at zero and a resume runs them again.
    refusal_flags = {"pre_spawn_error": True} if session_env is not None else {}
    if not install_result["ok"]:
        result["verdict"] = "error"
        result["extra"]["failure_reason"] = "install-failed"
        result["extra"].update(refusal_flags)
        return result
    if commit_error is not None:
        result["verdict"] = "error"
        result["extra"]["failure_reason"] = "commit-unresolvable"
        result["extra"]["commit_error"] = commit_error
        result["extra"].update(refusal_flags)
        return result
    if expected_quoin_commit is not None and installed_quoin_commit != expected_quoin_commit:
        result["verdict"] = "error"
        result["extra"]["failure_reason"] = "commit-mismatch"
        result["extra"].update(refusal_flags)
        return result

    # Fail-closed guards, evaluated in gate mode only (D-08's CRIT-2 fix).
    # Outside gate mode both remain advisory records so nothing outside the
    # gate changes behaviour.
    expected_commit_armed = expected_quoin_commit is not None
    result["extra"]["expected_quoin_commit_armed"] = expected_commit_armed
    if gate_mode and not expected_commit_armed:
        result["verdict"] = "error"
        result["extra"]["failure_reason"] = "expected-commit-unarmed"
        result["extra"].update(refusal_flags)
        return result

    cmd = _build_claude_argv(prompt, model, _get_effort(), max_budget_usd)
    budget_cap_armed = max_budget_usd is not None and "--max-budget-usd" in cmd
    result["extra"]["budget_cap_armed"] = budget_cap_armed
    result["extra"]["max_budget_usd_applied"] = max_budget_usd
    if (gate_mode or session_env is not None) and not budget_cap_armed:
        result["verdict"] = "error"
        result["extra"]["failure_reason"] = "budget-cap-unarmed"
        if session_env is not None:
            result["extra"]["pre_spawn_error"] = True
        return result

    group = session_env is not None or arm_identity is not None
    check = InitIdentityCheck(arm_identity) if arm_identity is not None else None

    # Build subprocess environment with gate auto-approve
    env = dict(session_env) if session_env is not None else os.environ.copy()
    if session_env is None:
        env.update(_route_session_env())
    env[ENV_GATE_AUTO_APPROVE] = "1"
    env[ENV_BENCHMARK_RUN] = run_id

    budget_seconds = budget.wall_clock_seconds
    wall_start = time.monotonic()
    # Capped at one budget's worth — see simple_claude.invoke for the full
    # rationale.
    backoff_total = 0.0

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=group,
        )
        pgid = proc.pid if group else None

        transcript_file = None
        try:

            # Ring buffer, not an unbounded list — see simple_claude.invoke
            # for the full rationale; both cells share the same streaming
            # shape.
            events: deque = deque(maxlen=_MAX_RETAINED_EVENTS)
            events_seen = 0
            total_cost_usd: Optional[float] = None
            tokens_in = tokens_out = tokens_cache_read = tokens_cache_write = 0
            from ..stream_metrics import StreamMetrics
            stream_metrics = StreamMetrics()
            turn_count = 0
            gate_intervention_count = 0
            retry_delay = 1.0
            budget_halted = False
            identity_tripped = False

            # Stream every retained event to transcript.jsonl AS IT ARRIVES —
            # see simple_claude.invoke for the full rationale.
            transcript_file = None
            if run_output_dir is not None:
                try:
                    run_output_dir.mkdir(parents=True, exist_ok=True)
                    transcript_file = open(run_output_dir / "transcript.jsonl", "w", encoding="utf-8")
                except OSError:
                    transcript_file = None
            # Set at OPEN time — see simple_claude.invoke for the full
            # rationale: a generic exception handler downstream must be able to
            # tell a partially-streamed transcript apart from an empty one
            # without depending on this loop ever reaching its normal exit.
            result["extra"]["transcript_streamed"] = transcript_file is not None

            # Drain stderr on a daemon thread started at spawn — see
            # simple_claude.invoke for the full rationale, including why the
            # retained buffer is a bounded diagnostic tail (`deque`) with
            # budget-halt detection folded in incrementally rather than an
            # unbounded accumulator.
            stderr_buffer: deque = deque(maxlen=_MAX_RETAINED_STDERR_LINES)
            stderr_halt_event = threading.Event()
            stderr_thread = threading.Thread(
                target=_drain_stream, args=(proc.stderr, stderr_buffer, stderr_halt_event), daemon=True,
            )
            stderr_thread.start()

            # See simple_claude.invoke for the full rationale — a real OS pipe
            # gets the chunk-based, timer-driven read; a test double without a
            # usable fd keeps the pre-fix line-buffered read.
            try:
                stdout_fd: Optional[int] = proc.stdout.fileno()
            except (AttributeError, ValueError, OSError, io.UnsupportedOperation):
                stdout_fd = None
        except BaseException:
            # The session is already paid for; whatever interrupts the setup
            # must not leave it running with nobody watching.
            if transcript_file is not None:
                transcript_file.close()
            proc_group.kill_and_reap(proc, pgid, group)
            raise

        def _handle_stream_line(raw_line: str) -> str:
            """Parse and record one stream-json line — see
            simple_claude.invoke for the full rationale. Returns
            "rate_limited" for a 429/overloaded event the caller must back
            off on, "skip" for a blank or unparseable line, "ok" otherwise.
            """
            nonlocal total_cost_usd, tokens_in, tokens_out, tokens_cache_read
            nonlocal tokens_cache_write, turn_count, budget_halted
            nonlocal events_seen, gate_intervention_count, identity_tripped

            line = raw_line.strip()
            if not line:
                return "skip"

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return "skip"

            event_type = event.get("type", "")

            # Handle rate-limit / overloaded events (same as simple_claude)
            if event_type in ("error", "api_error"):
                error_msg = str(event.get("error", ""))
                if "429" in error_msg or "overloaded" in error_msg.lower():
                    return "rate_limited"

            events.append(event)
            events_seen += 1
            stream_metrics.observe(event)
            if check is not None and check.observe(event) is not None:
                identity_tripped = True
            if transcript_file is not None:
                transcript_file.write(json.dumps(event, ensure_ascii=False) + "\n")
                transcript_file.flush()
            if not budget_halted and _detect_budget_halt(
                str(event.get("result", "")) + str(event.get("error", ""))
            ):
                budget_halted = True

            # Track gate auto-approve events
            # /gate in auto-approve mode emits an event with auto_approved: true
            if event.get("auto_approved"):
                gate_intervention_count += 1

            if event_type == "result":
                cost_val = _extract_cost_usd(event)
                if cost_val is not None:
                    total_cost_usd = cost_val
                usage = event.get("usage", {})
                tokens_in = usage.get("input_tokens", tokens_in)
                tokens_out = usage.get("output_tokens", tokens_out)
                tokens_cache_read = usage.get("cache_read_input_tokens", tokens_cache_read)
                tokens_cache_write = usage.get("cache_creation_input_tokens", tokens_cache_write)

            if event_type == "assistant":
                turn_count += 1

            return "identity_trip" if identity_tripped else "ok"

        try:
            read_buffer = ""
            try:
                timed_out = False
                leader_reaped = False
                group_gone = False
                drain_deadline = None
                while True:
                    if group and not leader_reaped and proc.poll() is not None:
                        # The leader is gone but a background child may still hold
                        # the inherited pipes, so EOF would never arrive.
                        group_gone = proc_group.leader_exited_reap(proc, pgid, grace=0.5)
                        leader_reaped = True
                        drain_deadline = time.monotonic() + 2.0
                    if drain_deadline is not None and time.monotonic() > drain_deadline:
                        break
                    # Timer-driven, not event-driven — see simple_claude.invoke.
                    elapsed = time.monotonic() - wall_start - min(backoff_total, budget_seconds)
                    remaining = budget_seconds - elapsed
                    if remaining <= 0:
                        timed_out = True
                        break

                    if not _wait_readable(proc.stdout, min(_POLL_INTERVAL_SECONDS, remaining)):
                        continue

                    if stdout_fd is not None:
                        chunk = _read_ready_chunk(stdout_fd)
                        if not chunk:
                            if proc.poll() is not None:
                                break
                            # See simple_claude.invoke for the full
                            # rationale — an EOF'd fd is reported readable
                            # by select() forever, so this would otherwise
                            # busy-spin at ~100% CPU with no sleep at all
                            # (round-4 fix: MAJOR 14).
                            time.sleep(min(_POLL_INTERVAL_SECONDS, max(remaining, 0.0)))
                            continue
                        read_buffer += chunk.decode("utf-8", errors="replace")
                        ready_lines, read_buffer = _split_ready_lines(read_buffer)
                    else:
                        line = proc.stdout.readline()
                        if not line and proc.poll() is not None:
                            break
                        ready_lines = [line] if line else []

                    for raw_line in ready_lines:
                        # Re-evaluated per LINE — see simple_claude.invoke:
                        # a chunk full of 429s must not run its backoffs
                        # unchecked against the wall clock.
                        elapsed = time.monotonic() - wall_start - min(backoff_total, budget_seconds)
                        remaining = budget_seconds - elapsed
                        if remaining <= 0:
                            timed_out = True
                            break

                        outcome = _handle_stream_line(raw_line)
                        if outcome == "identity_trip":
                            break
                        if outcome == "rate_limited":
                            backoff_start = time.monotonic()
                            time.sleep(min(retry_delay, remaining))
                            backoff_total += time.monotonic() - backoff_start
                            retry_delay = min(retry_delay * 2, 60.0)

                    if timed_out or identity_tripped:
                        break

                # Flush a final unterminated line — see
                # simple_claude.invoke: at EOF it would otherwise sit
                # forever in `read_buffer`, silently dropping the terminal
                # `result` event and the arm's cost. Unconditional, before
                # branching on `timed_out` — a timed-out session still has
                # a buffered terminal event worth recovering, and an
                # earlier fix that only flushed on the clean-exit path
                # left the timeout branch dropping it exactly as before.
                if read_buffer.strip() and not identity_tripped:
                    _handle_stream_line(read_buffer)
                    read_buffer = ""

                if identity_tripped:
                    proc_group.signal_tree(proc, signal.SIGKILL, group)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                    result["verdict"] = "error"
                    result["extra"]["failure_reason"] = check.reason
                    result["extra"]["identity_trip"] = True
                elif timed_out:
                    proc_group.signal_tree(proc, signal.SIGTERM, group)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc_group.signal_tree(proc, signal.SIGKILL, group)
                    result["verdict"] = "timeout"
                else:
                    proc.wait(timeout=10)
            finally:
                # Guaranteed regardless of how the block above exits — see
                # simple_claude.invoke.
                if proc.poll() is None:
                    proc_group.signal_tree(proc, signal.SIGKILL, group)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                if group and not group_gone:
                    proc_group.reap_group(pgid)
                stderr_thread.join(timeout=5)
        finally:
            if transcript_file is not None:
                transcript_file.close()

        stderr_output = "".join(stderr_buffer)

        # A CLI-enforced budget halt (D-08) is reported as capped, not
        # silently short — this cell's own refusal above only catches an
        # UNARMED cap; this catches the cap actually firing mid-session.
        if result["verdict"] is None:
            if budget_halted or stderr_halt_event.is_set():
                result["verdict"] = "budget_stopped"
                result["extra"]["failure_reason"] = "budget-halt-detected"

        # A plain `git diff` in the agent's clone reads agent-writable
        # .git/config (fsmonitor, filters) and would run it under the
        # operator's environment. Verified rows are scored from the
        # harness-owned capture_patch() bytes instead, so skip it there.
        if task_spec.get("source") not in REPO_TASK_SOURCES:
            try:
                diff_proc = subprocess.run(
                    ["git", "diff", "HEAD"],
                    cwd=str(workdir),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                result["diff_patch"] = diff_proc.stdout
            except Exception:
                result["diff_patch"] = ""

        # Capture .workflow_artifacts/ evidence into THIS task's own result
        # directory (T-15). The old default — `workdir.parent /
        # "artifacts_evidence"` — is the SAME path for every task, cell and
        # arm sharing a worktree tempdir root, so a later arm's "has
        # architecture.md" check could find an earlier arm's leftovers.
        # `_capture_workflow_artifacts` appends its own
        # "workflow_artifacts_evidence" segment, so `run_output_dir` here is
        # the bare task result dir, not that segment pre-appended.
        if run_output_dir is not None:
            evidence_root = run_output_dir
        else:
            evidence_root = (
                Path(tempfile.gettempdir()) / "quoin-benchmarks"
                / f"artifacts_evidence-{run_id}-quoin-claude"
            )
        artifacts_evidence = _capture_workflow_artifacts(
            workdir=workdir,
            run_output_dir=evidence_root,
            task_id=task_spec["id"],
        )
        # Kept at both the top level (nothing that reads them today breaks)
        # and in `extra` (where `RunResult.extra` and the judge can see
        # them — T-01/T-02 fix; they were top-level-only before).
        result["workflow_artifacts_captured"] = artifacts_evidence.get("captured", False)
        result["workflow_artifacts_has_arch"] = artifacts_evidence.get("has_architecture_md", False)
        if not artifacts_evidence.get("copy_failed"):
            result["workflow_artifacts_has_plan"] = artifacts_evidence.get("has_current_plan_md", False)
        result["extra"]["workflow_artifacts_captured"] = result["workflow_artifacts_captured"]
        result["extra"]["workflow_artifacts_has_arch"] = result["workflow_artifacts_has_arch"]
        if "workflow_artifacts_has_plan" in result:
            result["extra"]["workflow_artifacts_has_plan"] = result["workflow_artifacts_has_plan"]
        result["workflow_artifacts_phase_files"] = artifacts_evidence.get("phase_files", [])
        result["workflow_pipeline_started"] = artifacts_evidence.get("pipeline_started", False)
        result["workflow_route"] = artifacts_evidence.get("workflow_route")
        result["extra"]["workflow_artifacts_phase_files"] = result["workflow_artifacts_phase_files"]
        result["extra"]["workflow_pipeline_started"] = result["workflow_pipeline_started"]
        result["extra"]["workflow_route"] = result["workflow_route"]

        # See simple_claude.invoke — the ring buffer silently drops the
        # OLDEST events once `events_seen` exceeds its cap; record that it
        # happened rather than let a truncated in-memory value look
        # complete.
        transcript_events_dropped = max(0, events_seen - _MAX_RETAINED_EVENTS)
        result["extra"]["transcript_events_dropped"] = transcript_events_dropped
        result["extra"]["transcript_streamed"] = transcript_file is not None
        if transcript_events_dropped:
            events.appendleft({
                "type": "truncation_notice",
                "dropped_event_count": transcript_events_dropped,
            })

        result["transcript_events"] = list(events)
        result["turn_count"] = turn_count
        result["gate_intervention_count"] = gate_intervention_count
        result["tokens_in"] = tokens_in if tokens_in else None
        result["tokens_out"] = tokens_out if tokens_out else None
        result["tokens_cache_read"] = tokens_cache_read if tokens_cache_read else None
        result["tokens_cache_write"] = tokens_cache_write if tokens_cache_write else None
        result["extra"].update(stream_metrics.as_extra())
        if check is not None:
            result["extra"]["arm_identity"] = check.record()

        if total_cost_usd is not None:
            result["cost_available"] = True
            result["cost_runtime_usd"] = total_cost_usd
            result["extra"]["unpriced_models"] = []
            try:
                pricing = load_pricing()
                estimated, unpriced = estimate_session_cost(
                    model,
                    stream_metrics.model_usage,
                    tokens_in,
                    tokens_out,
                    tokens_cache_write,
                    tokens_cache_read,
                    pricing,
                )
                result["extra"]["unpriced_models"] = unpriced
                if estimated is not None:
                    result["cost_estimated_usd"] = float(estimated)
                    result["cost_delta_usd"] = total_cost_usd - float(estimated)
            except Exception:
                pass  # Estimation failure is non-fatal
        else:
            result["cost_available"] = False

    except FileNotFoundError:
        result["verdict"] = "error"
        result["transcript_events"] = [
            {"type": "error", "error": "claude CLI not found on PATH"}
        ]
    except Exception as exc:
        result["verdict"] = "error"
        result["transcript_events"] = [{"type": "error", "error": str(exc)}]
        if check is not None:
            result["extra"]["arm_identity"] = check.record()

    return result
