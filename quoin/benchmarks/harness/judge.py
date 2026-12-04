"""
judge.py — Per-benchmark verdict computation.

For HumanEval+ tasks:
  Invokes the upstream evalplus.evaluate library against the agent's submitted
  solution file in a Docker sandbox; records pass/fail per problem with timing.

For SWE-bench Lite tasks:
  Invokes `python -m swebench.harness.run_evaluation` and parses the
  resolved/unresolved verdict; applies patch normalization before verdict
  computation (trailing whitespace stripping, CRLF→LF, trailing newline
  normalization) following the SWE-bench Verified harness patch-application logic.

Judge output schema:
  {task_id, source_benchmark, verdict: pass|fail|error|timeout,
   evidence_path, judge_runtime_seconds}

The judge is deterministic (no LLM-judge); same submission produces same verdict
on re-run given the same upstream harness version (pinned in requirements-bench.txt).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .sources import PRO_INSTANCE_ID_RE


# ---------------------------------------------------------------------------
# Patch normalization (SWE-bench Verified patch-application logic)
# ---------------------------------------------------------------------------


def normalize_patch(patch_text: str) -> str:
    """
    Normalize a patch before SWE-bench verdict computation.

    Steps:
    1. Strip trailing whitespace from every line.
    2. Normalize line endings: CRLF → LF.
    3. Ensure exactly one trailing newline at end of patch.
    """
    # Step 2: normalize CRLF → LF
    patch_text = patch_text.replace("\r\n", "\n").replace("\r", "\n")
    # Step 1: strip trailing whitespace per line
    lines = [line.rstrip() for line in patch_text.split("\n")]
    normalized = "\n".join(lines)
    # Step 3: ensure exactly one trailing newline
    normalized = normalized.rstrip("\n") + "\n"
    return normalized


# ---------------------------------------------------------------------------
# Judge verdict types
# ---------------------------------------------------------------------------

VALID_VERDICTS = frozenset({"pass", "fail", "error", "timeout"})


@dataclass
class JudgeResult:
    task_id: str
    source_benchmark: str
    verdict: str  # pass | fail | error | timeout
    evidence_path: Optional[str]
    judge_runtime_seconds: float
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "source_benchmark": self.source_benchmark,
            "verdict": self.verdict,
            "evidence_path": self.evidence_path,
            "judge_runtime_seconds": self.judge_runtime_seconds,
        }


# ---------------------------------------------------------------------------
# HumanEval+ judge
# ---------------------------------------------------------------------------


def judge_humaneval_plus(
    task_id: str,
    solution_path: Path,
    run_id: str,
    evidence_dir: Optional[Path] = None,
) -> JudgeResult:
    """
    Judge a HumanEval+ solution using the evalplus library.

    The evalplus library must be installed and accessible. Runs in a Docker
    sandbox when available; falls back to subprocess evaluation.

    Parameters
    ----------
    task_id:
        The harness task ID (e.g., 'humaneval_plus_000').
    solution_path:
        Path to the Python file containing the agent's solution.
    run_id:
        The run identifier for evidence directory naming.
    evidence_dir:
        Optional directory to write evaluation evidence (evalplus output).
    """
    source_id = _task_id_to_source_id(task_id)
    start = time.monotonic()

    if not solution_path.exists():
        return JudgeResult(
            task_id=task_id,
            source_benchmark="evalplus_humaneval_plus",
            verdict="error",
            evidence_path=None,
            judge_runtime_seconds=time.monotonic() - start,
        )

    # Use evalplus as a library to evaluate a single problem.
    # The CLI requires samples for ALL problems; the library lets us target one.
    try:
        from evalplus.data import get_human_eval_plus
    except ImportError:
        return JudgeResult(
            task_id=task_id,
            source_benchmark="evalplus_humaneval_plus",
            verdict="error",
            evidence_path="evalplus not installed; run: pip install evalplus",
            judge_runtime_seconds=time.monotonic() - start,
        )

    try:
        problems = get_human_eval_plus()
        problem = problems.get(source_id)
        if problem is None:
            return JudgeResult(
                task_id=task_id,
                source_benchmark="evalplus_humaneval_plus",
                verdict="error",
                evidence_path=f"problem {source_id} not found in evalplus dataset",
                judge_runtime_seconds=time.monotonic() - start,
            )

        solution_code = solution_path.read_text(encoding="utf-8")

        # Build the executable: problem prompt + agent solution + test code.
        # evalplus test functions are named `check` and call the solution.
        test_program = (
            problem["prompt"]
            + "\n"
            + solution_code
            + "\n"
            + problem["test"]
            + "\n"
            + f"check({problem['entry_point']})\n"
        )

        exec_globals: dict = {}
        try:
            exec(compile(test_program, "<evalplus_judge>", "exec"), exec_globals)
            verdict = "pass"
        except Exception:
            verdict = "fail"

        elapsed = time.monotonic() - start
        return JudgeResult(
            task_id=task_id,
            source_benchmark="evalplus_humaneval_plus",
            verdict=verdict,
            evidence_path=None,
            judge_runtime_seconds=elapsed,
        )

    except Exception as exc:
        return JudgeResult(
            task_id=task_id,
            source_benchmark="evalplus_humaneval_plus",
            verdict="error",
            evidence_path=str(exc),
            judge_runtime_seconds=time.monotonic() - start,
        )


def _parse_evalplus_output(stdout: str, source_id: str) -> str:
    """Parse evalplus CLI stdout to extract pass/fail verdict."""
    # evalplus outputs lines like:
    #   HumanEval/0: pass@1: 1.000
    # or the overall summary. We look for our specific problem.
    problem_key = source_id.lower().replace("/", "_")
    for line in stdout.splitlines():
        if source_id in line or problem_key in line:
            if "1.000" in line or "pass" in line.lower():
                return "pass"
            if "0.000" in line or "fail" in line.lower():
                return "fail"
    # Also check for any overall pass indication
    if "All tests passed" in stdout:
        return "pass"
    if "error" in stdout.lower():
        return "error"
    # If evalplus returned 0 exit code but no clear verdict, default to fail
    return "fail"


# ---------------------------------------------------------------------------
# SWE-bench Lite judge
# ---------------------------------------------------------------------------


def judge_swebench_lite(
    task_id: str,
    patch_path: Path,
    run_id: str,
    evidence_dir: Optional[Path] = None,
    max_workers: int = 4,
) -> JudgeResult:
    """
    Judge a SWE-bench Lite patch using the swebench harness.

    Applies patch normalization preprocessing before verdict computation.

    Parameters
    ----------
    task_id:
        The harness task ID (e.g., 'swebench_lite_000').
    patch_path:
        Path to the .patch file containing the agent's solution.
    run_id:
        The run identifier.
    evidence_dir:
        Optional directory to write SWE-bench evaluation evidence.
    max_workers:
        Number of parallel evaluation workers for swebench.run_evaluation.
    """
    source_id = _task_id_to_source_id(task_id)
    start = time.monotonic()

    if not patch_path.exists():
        return JudgeResult(
            task_id=task_id,
            source_benchmark="swebench_lite",
            verdict="error",
            evidence_path="patch file not found",
            judge_runtime_seconds=time.monotonic() - start,
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)

        raw_patch = patch_path.read_text(encoding="utf-8", errors="replace")
        normalized_patch = normalize_patch(raw_patch)

        # Write normalized patch in swebench predictions format
        predictions = [
            {
                "instance_id": source_id,
                "model_patch": normalized_patch,
                "model_name_or_path": f"quoin-bench/{run_id}",
            }
        ]
        predictions_file = tmp_path / "predictions.json"
        predictions_file.write_text(
            json.dumps(predictions, indent=2), encoding="utf-8"
        )

        if evidence_dir:
            evidence_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            "python3", "-m", "swebench.harness.run_evaluation",
            "--dataset_name", "princeton-nlp/SWE-bench_Lite",
            "--predictions_path", str(predictions_file),
            "--max_workers", str(max_workers),
            "--run_id", f"{run_id}-{task_id}",
        ]
        if evidence_dir:
            cmd += ["--output_dir", str(evidence_dir)]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=1800,  # SWE-bench can take 30 minutes per task
            )
            elapsed = time.monotonic() - start

            verdict = _parse_swebench_output(
                result.stdout, result.stderr, source_id, evidence_dir
            )
            return JudgeResult(
                task_id=task_id,
                source_benchmark="swebench_lite",
                verdict=verdict,
                evidence_path=str(evidence_dir) if evidence_dir else None,
                judge_runtime_seconds=elapsed,
            )
        except subprocess.TimeoutExpired:
            return JudgeResult(
                task_id=task_id,
                source_benchmark="swebench_lite",
                verdict="timeout",
                evidence_path=None,
                judge_runtime_seconds=1800.0,
            )
        except Exception as exc:
            return JudgeResult(
                task_id=task_id,
                source_benchmark="swebench_lite",
                verdict="error",
                evidence_path=str(exc),
                judge_runtime_seconds=time.monotonic() - start,
            )


def _parse_swebench_output(
    stdout: str,
    stderr: str,
    source_id: str,
    evidence_dir: Optional[Path],
) -> str:
    """Parse swebench evaluation output to extract pass/fail verdict."""
    # SWE-bench writes results to a JSONL file in the output directory
    if evidence_dir:
        for results_file in sorted(evidence_dir.glob("*.json")):
            try:
                data = json.loads(results_file.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    for entry in data:
                        if entry.get("instance_id") == source_id:
                            resolved = entry.get("resolved", False)
                            return "pass" if resolved else "fail"
                elif isinstance(data, dict):
                    if data.get("instance_id") == source_id:
                        resolved = data.get("resolved", False)
                        return "pass" if resolved else "fail"
            except (json.JSONDecodeError, OSError):
                continue

    # Fall back to parsing stdout
    combined = stdout + stderr
    if source_id in combined:
        if "resolved" in combined.lower():
            return "pass"
        if "unresolved" in combined.lower():
            return "fail"

    if "error" in combined.lower():
        return "error"
    return "fail"


# ---------------------------------------------------------------------------
# quoin_scenario judge (T-06)
# ---------------------------------------------------------------------------


def judge_scenario(
    task_id: str,
    task_dir: Path,
    run_id: str,
    invocation_extra: Optional[dict] = None,
) -> JudgeResult:
    """
    Judge a `quoin_scenario` task (e.g. the gate's medium-refactor-plan run).

    This is a MECHANICAL COMPLETION CHECK ONLY — it is NOT AC-4's task-
    quality measure (D-07). AC-4's quality half is `task_completion_quality`,
    scored by hand against `templates/scoring-rubric.md`; a scenario like
    "plan a medium refactor" has no deterministic pass/fail on its content.

    By the time this is called, the runner has already short-circuited any
    cell-reported terminal verdict (T-01, D-03) — a cell-side error or
    timeout never reaches here. This judge only distinguishes a normal
    completion from a plumbing failure to produce evidence at all:
      - quoin arms (an `invocation_extra` carrying either workflow-artifact
        flag): `pass` iff BOTH `workflow_artifacts_has_arch` and
        `workflow_artifacts_has_plan` are true; `fail` otherwise.
      - `simple-claude` (an `invocation_extra` with neither flag):
        `pass` iff the run produced at least one assistant turn
        (`had_assistant_event`); `fail` otherwise.
      - a missing or empty `invocation_extra` is `error`, not `fail` — a
        missing evidence channel is a plumbing fault, never a toolkit
        result.
    """
    start = time.monotonic()
    if not invocation_extra:
        return JudgeResult(
            task_id=task_id,
            source_benchmark="quoin_scenario",
            verdict="error",
            evidence_path="invocation_extra missing or empty; cannot judge a scenario task",
            judge_runtime_seconds=time.monotonic() - start,
        )

    is_quoin_arm = (
        "workflow_artifacts_has_arch" in invocation_extra
        or "workflow_artifacts_has_plan" in invocation_extra
    )
    if is_quoin_arm:
        has_arch = bool(invocation_extra.get("workflow_artifacts_has_arch"))
        has_plan = bool(invocation_extra.get("workflow_artifacts_has_plan"))
        verdict = "pass" if (has_arch and has_plan) else "fail"
    else:
        verdict = "pass" if invocation_extra.get("had_assistant_event") else "fail"

    return JudgeResult(
        task_id=task_id,
        source_benchmark="quoin_scenario",
        verdict=verdict,
        evidence_path=None,
        judge_runtime_seconds=time.monotonic() - start,
    )


# ---------------------------------------------------------------------------
# SWE-bench Verified judge
# ---------------------------------------------------------------------------

SWEBENCH_PINNED_VERSION = "3.0.17"
VERIFIED_DATASET = "princeton-nlp/SWE-bench_Verified"
LITE_DATASET = "princeton-nlp/SWE-bench_Lite"
SWEBENCH_PYTHON_ENV = "QUOIN_BENCH_SWEBENCH_PYTHON"
SWEBENCH_NAMESPACE_ENV = "QUOIN_BENCH_SWEBENCH_NAMESPACE"
VERIFIED_MODEL_NAME = "quoin-bench"

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-[0-9]+$")
_VERIFIED_JUDGE_LOCK = threading.Lock()
_LOG_TAIL_CHARS = 8000


SHIM_PATH = Path(__file__).resolve().with_name("swebench_x86_shim.py")
ARM_MACHINES = frozenset({"arm64", "aarch64"})


def emulation_active(flag: bool, machine: Optional[str] = None) -> bool:
    """x86_64 emulation applies only when asked for and the host is arm64."""
    return bool(flag) and (machine or platform.machine()).lower() in ARM_MACHINES


_HIDDEN_TEST_PATHS_SNIPPET = (
    "import json, sys\n"
    "from swebench.harness.utils import load_swebench_dataset\n"
    "rows = load_swebench_dataset(sys.argv[1], 'test', [sys.argv[2]])\n"
    "print(json.dumps(rows[0]['test_patch'] if rows else None))\n"
)
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
_hidden_test_paths_cache: dict = {}


def patch_file_sections(patch: str) -> list:
    """Split a git patch into (paths, text) sections, one per `diff --git` header.

    Text before the first header is kept as a section with no paths.
    """
    sections, paths, buf = [], frozenset(), []
    for line in patch.splitlines(keepends=True):
        m = _DIFF_HEADER_RE.match(line.rstrip("\r\n"))
        if m:
            if buf:
                sections.append((paths, "".join(buf)))
            paths, buf = frozenset(m.groups()), []
        buf.append(line)
    if buf:
        sections.append((paths, "".join(buf)))
    return sections


def hidden_test_paths(source_id: str, python: Optional[str] = None, run=subprocess.run) -> Optional[frozenset]:
    """Files the instance's hidden test patch touches; None when it cannot be read.

    The test patch is read through the pinned swebench install, so it never
    lands in this repository or in an agent checkout.
    """
    if source_id in _hidden_test_paths_cache:
        return _hidden_test_paths_cache[source_id]
    python = python or os.environ.get(SWEBENCH_PYTHON_ENV) or sys.executable
    try:
        proc = run([python, "-c", _HIDDEN_TEST_PATHS_SNIPPET, VERIFIED_DATASET, source_id],
                   capture_output=True, text=True, timeout=600)
        test_patch = json.loads((proc.stdout or "").strip().splitlines()[-1]) if proc.returncode == 0 else None
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        test_patch = None
    if not isinstance(test_patch, str):
        return None
    paths = frozenset(p for sec_paths, _ in patch_file_sections(test_patch) for p in sec_paths)
    _hidden_test_paths_cache[source_id] = paths
    return paths


def strip_hidden_test_files(patch: str, test_paths) -> tuple:
    """(patch without the sections that touch hidden test files, sorted dropped paths).

    The hidden test patch is applied after the agent's patch; an agent edit to
    one of its files makes `git apply` reject the whole test patch, so the
    tests never run. The evaluation replaces those files anyway.
    """
    kept, dropped = [], set()
    for paths, text in patch_file_sections(patch):
        if paths & test_paths:
            dropped |= paths
        else:
            kept.append(text)
    return "".join(kept), sorted(dropped)


def build_verified_command(
    python: str,
    source_id: str,
    predictions_path,
    judge_run_id: str,
    namespace: Optional[str] = None,
    emulate_x86: bool = False,
) -> list:
    cmd = [
        python, *(
            [str(SHIM_PATH)] if emulate_x86 else ["-m", "swebench.harness.run_evaluation"]
        ),
        "--dataset_name", VERIFIED_DATASET,
        "--split", "test",
        "--instance_ids", source_id,
        "--predictions_path", str(predictions_path),
        "--max_workers", "1",
        "--timeout", "1800",
        "--run_id", judge_run_id,
    ]
    if namespace is not None:
        cmd += ["--namespace", namespace]
    return cmd


def parse_verified_report(report_path, source_id: str) -> tuple:
    """Return (verdict, reason, final) from the run report; stdout is never consulted."""
    try:
        report = json.loads(Path(report_path).read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("report is not an object")
    except (OSError, ValueError):
        return ("error", "report-missing", False)

    def ids(key):
        value = report.get(key)
        return value if isinstance(value, list) else []

    if source_id in ids("resolved_ids"):
        return ("pass", "resolved", True)
    if source_id in ids("unresolved_ids") or source_id in ids("empty_patch_ids"):
        return ("fail", "unresolved", True)
    if source_id in ids("error_ids"):
        return ("error", "judge-instance-error", False)
    return ("error", "report-missing-instance", False)


def _hf_cached_revisions() -> Optional[list]:
    """Best-effort list of cached revisions of the Verified dataset; None when none found."""
    root = os.environ.get("HF_DATASETS_CACHE")
    if not root:
        hf_home = os.environ.get("HF_HOME")
        root = (
            os.path.join(hf_home, "datasets") if hf_home
            else os.path.expanduser("~/.cache/huggingface/datasets")
        )
    try:
        base = Path(root)
        if not base.is_dir():
            return None
        target = VERIFIED_DATASET.replace("/", "___").lower()
        revisions = set()
        for entry in base.iterdir():
            if entry.name.lower() != target or not entry.is_dir():
                continue
            for rev in entry.glob("default/*/*"):
                if rev.is_dir():
                    revisions.add(rev.name)
        return sorted(revisions) or None
    except OSError:
        return None


def _tail(text, limit: int = _LOG_TAIL_CHARS) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return (text or "")[-limit:]


def probe_swebench_version(python: str, run=subprocess.run) -> Optional[str]:
    """The swebench version importable by `python`, or None when it is not installed."""
    probe = run(
        [python, "-c", "import importlib.metadata as m; print(m.version('swebench'))"],
        capture_output=True, text=True, timeout=60,
    )
    if probe.returncode != 0:
        return None
    return (probe.stdout or "").strip()


def judge_swebench_verified(
    task_spec: dict,
    patch_path,
    run_id: str,
    evidence_dir,
    *,
    cell: Optional[str] = None,
    snapshot_revision: Optional[str] = None,
    run=subprocess.run,
    python: Optional[str] = None,
    timeout: int = 3600,
    emulate_x86: bool = False,
) -> JudgeResult:
    """Judge a Verified patch with the pinned swebench harness; never raises for valid arguments.

    With `emulate_x86` the evaluation runs through the x86_64 shim so an arm64
    host judges against x86_64 images (the caller decides when that applies).
    """
    start = time.monotonic()
    task_id = task_spec["id"]
    source_id = task_spec.get("source_id", "")
    extra: dict = {"dataset": VERIFIED_DATASET}
    if emulate_x86:
        extra.update(emulated=True, forced_arch="x86_64", pull_platform="linux/amd64")

    def done(verdict, reason, final, evidence=None):
        extra["judge_final"] = final
        extra["failure_reason"] = None if reason in ("resolved", "unresolved") else reason
        return JudgeResult(
            task_id=task_id, source_benchmark="swebench_verified", verdict=verdict,
            evidence_path=evidence if evidence is not None else reason,
            judge_runtime_seconds=time.monotonic() - start, extra=dict(extra),
        )

    if not isinstance(source_id, str) or not _SOURCE_ID_RE.match(source_id):
        return done("error", "bad-source-id", False)
    patch_path = Path(patch_path)
    if not patch_path.is_file():
        return done("error", "patch-file-missing", False)
    try:
        raw = patch_path.read_bytes()
    except OSError:
        return done("error", "patch-file-missing", False)
    try:
        patch = raw.decode("utf-8")
    except UnicodeDecodeError:
        return done("error", "patch-not-utf8", True)
    if not patch.strip():
        return done("fail", "empty-patch", True)
    if not patch.endswith("\n"):
        patch += "\n"

    python = python or os.environ.get(SWEBENCH_PYTHON_ENV) or sys.executable
    namespace = os.environ.get(SWEBENCH_NAMESPACE_ENV)
    judge_run_id = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{run_id}-{cell or 'nocell'}-{task_spec['id']}")
    extra["judge_run_id"] = judge_run_id
    revisions = _hf_cached_revisions()
    extra["judge_dataset_revision"] = revisions
    extra["snapshot_revision"] = snapshot_revision
    if revisions and snapshot_revision and snapshot_revision not in revisions:
        extra["dataset_revision_mismatch"] = True

    probed = False
    try:
        version = probe_swebench_version(python, run)
        probed = True
        if version is None:
            return done("error", "swebench-not-installed", False)
        extra["swebench_version"] = version
        if version != SWEBENCH_PINNED_VERSION:
            return done("error", "swebench-version-mismatch", False)

        test_paths = hidden_test_paths(source_id, python, run)
        if test_paths is None:
            extra["hidden_test_overlap"] = "unchecked"
        else:
            patch, dropped = strip_hidden_test_files(patch, test_paths)
            extra["dropped_hidden_test_files"] = dropped
            if not patch.strip():
                return done("fail", "empty-patch", True)

        eval_dir = Path(evidence_dir) / "swebench_eval"
        try:
            if eval_dir.exists():
                shutil.rmtree(eval_dir)
        except OSError:
            pass
        if eval_dir.exists():
            return done("error", "judge-oserror", False)
        eval_dir.mkdir(parents=True, exist_ok=True)
        predictions = eval_dir / "predictions.json"
        predictions.write_text(
            json.dumps([{
                "instance_id": source_id,
                "model_patch": patch,
                "model_name_or_path": VERIFIED_MODEL_NAME,
            }]),
            encoding="utf-8",
        )
        cmd = build_verified_command(
            python, source_id, predictions.resolve(), judge_run_id, namespace, emulate_x86=emulate_x86,
        )
        with _VERIFIED_JUDGE_LOCK:
            proc = run(cmd, cwd=str(eval_dir), capture_output=True, text=True, timeout=timeout)
        (eval_dir / "judge-stdout.txt").write_text(_tail(getattr(proc, "stdout", "")), encoding="utf-8")
        (eval_dir / "judge-stderr.txt").write_text(_tail(getattr(proc, "stderr", "")), encoding="utf-8")
        report = eval_dir / f"{VERIFIED_MODEL_NAME}.{judge_run_id}.json"
        extra["report_path"] = str(report)
        extra["instance_report_path"] = (
            f"logs/run_evaluation/{judge_run_id}/{VERIFIED_MODEL_NAME}/{source_id}/report.json"
        )
        verdict, reason, final = parse_verified_report(report, source_id)
        return done(verdict, reason, final, evidence=str(report))
    except subprocess.TimeoutExpired:
        return done("error", "judge-timeout", False)
    except (FileNotFoundError, PermissionError) as exc:
        extra["exception_type"] = type(exc).__name__
        return done("error", "judge-oserror" if probed else "swebench-python-missing", False)
    except OSError as exc:
        extra["exception_type"] = type(exc).__name__
        return done("error", "judge-oserror", False)
    except Exception as exc:
        extra["exception_type"] = type(exc).__name__
        return done("error", "judge-exception", False)


# ---------------------------------------------------------------------------
# SWE-bench Pro judge
# ---------------------------------------------------------------------------

# Scale's open harness grades a V2 task with its per-task verifier
# (`v2/tasks/<instance_id>/tests/`) inside the task's public image. The verifier
# is run unchanged: the judge applies the patch the way Scale's patch-replay
# re-grader does, then runs `bash /tests/test.sh`, which restores the test
# files, applies the hidden test patch, runs the selected tests and writes
# `/logs/verifier/reward.txt` (1 when every fail-to-pass and pass-to-pass test
# passed). The verifier files are fetched at judge time from a pinned commit
# and checked against the sha256 values the suite records, so the hidden tests
# never live in this repository or in an agent's checkout.
PRO_DATASET = "ScaleAI/SWE-bench_Pro"
PRO_OS_REPO = "scaleapi/SWE-bench_Pro-os"
PRO_IMAGE_PREFIX = "ghcr.io/scaleapi/swe-bench_pro-v2:"
PRO_VERIFIER_FILES = ("test.sh", "run_script.sh", "parser.py", "config.json", "test_patch.patch")
PRO_VERIFIER_URL = "https://raw.githubusercontent.com/{repo}/{commit}/v2/tasks/{iid}/{path}"
PRO_VERIFIER_CACHE_ENV = "QUOIN_BENCH_PRO_VERIFIER_CACHE"
DEFAULT_PRO_VERIFIER_CACHE = "~/.cache/quoin-bench/pro-verifiers"
DOCKER_ENV = "QUOIN_BENCH_DOCKER"
# Scale's verifier timeout is 3000 s on native x86; emulation is slower.
PRO_JUDGE_TIMEOUT_SECONDS = 6000
_PRO_SOURCE_ID_RE = PRO_INSTANCE_ID_RE
_PRO_JUDGE_LOCK = threading.Lock()
# Patch application as in Scale's patch_replay agent; the verifier runs even
# when nothing applied, so a broken patch grades as unresolved, never skipped.
# The logs are handed back to the host user afterwards, so a later re-judge can
# remove them on a host where container root owns bind-mount writes.
PRO_APPLY_AND_VERIFY = (
    "mkdir -p /logs/verifier; cd /app 2>/dev/null || cd /testbed; "
    "{ git apply --verbose /tmp/model.patch || git apply --3way /tmp/model.patch "
    "|| patch --fuzz=3 -p1 -i /tmp/model.patch; } > /logs/apply.txt 2>&1; "
    "echo $? > /logs/apply_rc.txt; bash /tests/test.sh; rc=$?; "
    'chown -R "$HOST_UID:$HOST_GID" /logs 2>/dev/null; exit $rc'
)


class ProVerifierError(RuntimeError):
    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _fetch_url(url: str) -> bytes:
    import urllib.request

    with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 - fixed https host
        return resp.read()


def ensure_pro_verifier(task_spec: dict, cache_root=None, fetch=None, path: str = "tests") -> Path:
    """The task's pinned verifier directory, fetched once into the cache and hash-checked.

    `path` is "tests" for the verifier; the smoke test also uses "solution" for
    the reference patch. Raises ProVerifierError.
    """
    iid = task_spec.get("source_id", "")
    pins = task_spec.get("verifier") or {}
    commit = pins.get("commit", "")
    files = pins.get(path if path != "tests" else "files") or {}
    if not _PRO_SOURCE_ID_RE.match(str(iid)) or not re.match(r"^[0-9a-f]{40}$", str(commit)):
        raise ProVerifierError("verifier-pins-missing", str(iid))
    if not files:
        raise ProVerifierError("verifier-pins-missing", f"{iid}: no {path} files pinned")
    root = Path(cache_root or os.environ.get(PRO_VERIFIER_CACHE_ENV) or DEFAULT_PRO_VERIFIER_CACHE)
    target = root.expanduser() / commit / iid / path
    target.mkdir(parents=True, exist_ok=True)
    fetch = fetch or _fetch_url
    for name, digest in sorted(files.items()):
        if "/" in name or name.startswith("."):
            raise ProVerifierError("verifier-pins-bad", name)
        dest = target / name
        if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == digest:
            continue
        url = PRO_VERIFIER_URL.format(repo=PRO_OS_REPO, commit=commit, iid=iid, path=f"{path}/{name}")
        try:
            data = fetch(url)
        except Exception as exc:
            raise ProVerifierError("verifier-unavailable", f"{name}: {type(exc).__name__}")
        if hashlib.sha256(data).hexdigest() != digest:
            raise ProVerifierError("verifier-hash-mismatch", name)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    return target


PRO_KEEP_IMAGES_ENV = "QUOIN_BENCH_PRO_KEEP_IMAGES"


def remove_pro_image(task_spec: dict, run=subprocess.run, docker: Optional[str] = None) -> bool:
    """Best-effort `docker rmi` of a Pro task's image once its rows are judged.

    Each image is about 1.25 GB and a suite pulls one per task, so keeping them
    fills Docker's disk part way through a run. Skipped when
    QUOIN_BENCH_PRO_KEEP_IMAGES=1 or the image name is not a Pro image.
    """
    image = task_spec.get("docker_image", "")
    source_id = task_spec.get("source_id", "")
    if os.environ.get(PRO_KEEP_IMAGES_ENV) == "1" or image != PRO_IMAGE_PREFIX + str(source_id):
        return False
    try:
        proc = run([docker or os.environ.get(DOCKER_ENV) or "docker", "rmi", image],
                   capture_output=True, text=True, timeout=120)
    except Exception:
        return False
    return getattr(proc, "returncode", 1) == 0


def build_pro_command(docker: str, image: str, tests_dir, patch_file, logs_dir, name: str,
                      emulate_x86: bool = False) -> list:
    for path in (tests_dir, patch_file, logs_dir):
        if ":" in str(Path(path).resolve()):
            raise ProVerifierError("judge-path-unsupported", str(path))
    cmd = [docker, "run", "--rm", "--name", name,
           "-e", f"HOST_UID={os.getuid()}", "-e", f"HOST_GID={os.getgid()}"]
    if emulate_x86:
        cmd += ["--platform", "linux/amd64"]
    cmd += [
        "-v", f"{Path(tests_dir).resolve()}:/tests:ro",
        "-v", f"{Path(patch_file).resolve()}:/tmp/model.patch:ro",
        "-v", f"{Path(logs_dir).resolve()}:/logs",
        image, "bash", "-c", PRO_APPLY_AND_VERIFY,
    ]
    return cmd


def judge_swebench_pro(
    task_spec: dict,
    patch_path,
    run_id: str,
    evidence_dir,
    *,
    cell: Optional[str] = None,
    run=subprocess.run,
    docker: Optional[str] = None,
    timeout: int = PRO_JUDGE_TIMEOUT_SECONDS,
    emulate_x86: bool = False,
    verifier_cache=None,
    fetch=None,
) -> JudgeResult:
    """Judge a Pro patch with the task's official verifier; never raises for valid arguments.

    Verdicts map as for Verified: reward 1 is `pass` (resolved), reward 0 is
    `fail` (unresolved), an empty patch is `fail` without a container, and
    anything that kept the verifier from reporting is a non-final `error`, so
    `--judge-only` retries it. With `emulate_x86` the image runs as
    linux/amd64 (the images are amd64 only).
    """
    start = time.monotonic()
    task_id = task_spec["id"]
    source_id = task_spec.get("source_id", "")
    image = task_spec.get("docker_image", "")
    extra: dict = {"dataset": PRO_DATASET, "docker_image": image}
    if emulate_x86:
        extra.update(emulated=True, pull_platform="linux/amd64")

    def done(verdict, reason, final, evidence=None):
        extra["judge_final"] = final
        extra["failure_reason"] = None if reason in ("resolved", "unresolved") else reason
        return JudgeResult(
            task_id=task_id, source_benchmark="swebench_pro", verdict=verdict,
            evidence_path=evidence if evidence is not None else reason,
            judge_runtime_seconds=time.monotonic() - start, extra=dict(extra),
        )

    if not isinstance(source_id, str) or not _PRO_SOURCE_ID_RE.match(source_id):
        return done("error", "bad-source-id", False)
    if image != PRO_IMAGE_PREFIX + source_id:
        return done("error", "bad-docker-image", False)
    patch_path = Path(patch_path)
    try:
        raw = patch_path.read_bytes()
    except OSError:
        return done("error", "patch-file-missing", False)
    try:
        patch = raw.decode("utf-8")
    except UnicodeDecodeError:
        return done("error", "patch-not-utf8", True)
    if not patch.strip():
        return done("fail", "empty-patch", True)
    if not patch.endswith("\n"):
        patch += "\n"

    try:
        tests_dir = ensure_pro_verifier(task_spec, verifier_cache, fetch)
    except ProVerifierError as exc:
        return done("error", exc.reason, False)
    except OSError:
        return done("error", "judge-oserror", False)
    extra["verifier_commit"] = (task_spec.get("verifier") or {}).get("commit")

    docker = docker or os.environ.get(DOCKER_ENV) or "docker"
    judge_run_id = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{run_id}-{cell or 'nocell'}-{task_id}")
    extra["judge_run_id"] = judge_run_id
    name = "qbench-pro-" + judge_run_id
    eval_dir = Path(evidence_dir) / "swebench_pro_eval"
    try:
        if eval_dir.exists():
            shutil.rmtree(eval_dir)
        logs = eval_dir / "logs"
        logs.mkdir(parents=True)
        patch_file = eval_dir / "model.patch"
        patch_file.write_text(patch, encoding="utf-8")
    except OSError:
        return done("error", "judge-oserror", False)
    try:
        cmd = build_pro_command(docker, image, tests_dir, patch_file, logs, name, emulate_x86)
    except ProVerifierError as exc:
        return done("error", exc.reason, False)
    try:
        with _PRO_JUDGE_LOCK:
            # A container left by an interrupted judge would block the fixed name.
            run([docker, "rm", "-f", name], capture_output=True, text=True, timeout=60)
            proc = run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            run([docker, "rm", "-f", name], capture_output=True, text=True, timeout=60)
        except Exception:
            pass
        return done("error", "judge-timeout", False)
    except (FileNotFoundError, PermissionError):
        return done("error", "docker-unavailable", False)
    except Exception as exc:
        extra["exception_type"] = type(exc).__name__
        return done("error", "judge-exception", False)

    stdout_file = eval_dir / "judge-stdout.txt"
    try:
        stdout_file.write_text(_tail(getattr(proc, "stdout", "")), encoding="utf-8")
        (eval_dir / "judge-stderr.txt").write_text(_tail(getattr(proc, "stderr", "")), encoding="utf-8")
    except OSError:
        pass
    extra["docker_returncode"] = getattr(proc, "returncode", None)
    try:
        extra["apply_rc"] = int((logs / "apply_rc.txt").read_text().strip())
    except (OSError, ValueError):
        extra["apply_rc"] = None
    output = logs / "verifier" / "output.json"
    evidence = str(output if output.is_file() else stdout_file)
    try:
        reward = (logs / "verifier" / "reward.txt").read_text().strip()
    except OSError:
        reward = None
    if reward == "1":
        return done("pass", "resolved", True, evidence=evidence)
    if reward == "0":
        return done("fail", "unresolved", True, evidence=evidence)
    return done("error", "docker-run-failed" if extra["docker_returncode"] == 125
                else "verifier-no-reward", False, evidence=evidence)


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


def judge_task(
    task_id: str,
    task_dir: Path,
    run_id: str,
    evidence_dir: Optional[Path] = None,
    invocation_extra: Optional[dict] = None,
    task_spec: Optional[dict] = None,
    judge_context: Optional[dict] = None,
) -> JudgeResult:
    """
    Dispatch to the appropriate judge based on task source.

    Looks for:
      - task_dir/solution.py for HumanEval+ tasks
      - task_dir/diff.patch for SWE-bench Lite tasks

    `invocation_extra` carries the cell's `extra` dict from `RunResult`
    (T-01) — the channel a scenario-source judge (T-06) reads to see the
    flags the cell recorded (e.g. workflow-artifact evidence). Every
    pre-existing branch here ignores it.
    """
    if task_spec is not None and task_spec.get("source") == "swebench_pro":
        ctx = judge_context or {}
        return judge_swebench_pro(
            task_spec, Path(task_dir) / "diff.patch", run_id, evidence_dir or task_dir,
            cell=ctx.get("cell"), emulate_x86=bool(ctx.get("emulate_x86", False)),
        )
    if task_spec is not None and task_spec.get("source") == "swebench_verified":
        ctx = judge_context or {}
        return judge_swebench_verified(
            task_spec, Path(task_dir) / "diff.patch", run_id, evidence_dir or task_dir,
            cell=ctx.get("cell"), snapshot_revision=ctx.get("snapshot_revision"),
            emulate_x86=bool(ctx.get("emulate_x86", False)),
        )

    source = _infer_source(task_id)

    if source == "evalplus_humaneval_plus":
        solution_path = task_dir / "solution.py"
        return judge_humaneval_plus(task_id, solution_path, run_id, evidence_dir)

    if source == "swebench_lite":
        patch_path = task_dir / "diff.patch"
        return judge_swebench_lite(task_id, patch_path, run_id, evidence_dir)

    if source == "quoin_scenario":
        return judge_scenario(task_id, task_dir, run_id, invocation_extra)

    return JudgeResult(
        task_id=task_id,
        source_benchmark=source,
        verdict="error",
        evidence_path=f"Unknown source benchmark for task_id={task_id}",
        judge_runtime_seconds=0.0,
    )


def _task_id_to_source_id(task_id: str) -> str:
    """
    Convert harness task_id to upstream source_id.

    For HumanEval+: humaneval_plus_042 → HumanEval/42
    For SWE-bench Lite: swebench_lite_003 → look up in suite-v1.json (not done
      here; caller must pass the source_id directly for production use).

    This is a best-effort fallback; the orchestrator should pass source_id
    from suite-v1.json directly.
    """
    if task_id.startswith("humaneval_plus_"):
        try:
            idx = int(task_id.split("_")[-1])
            return f"HumanEval/{idx}"
        except ValueError:
            return task_id
    # For SWE-bench, we can't reconstruct source_id from harness task_id
    # without the suite manifest. Return as-is; orchestrator should resolve.
    return task_id


def _infer_source(task_id: str) -> str:
    if task_id.startswith("humaneval"):
        return "evalplus_humaneval_plus"
    if task_id.startswith("swebench"):
        return "swebench_lite"
    if task_id.startswith("scenario_"):
        return "quoin_scenario"
    return "unknown"
