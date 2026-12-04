"""The quoin arm starts the pipeline with a slash command, and its on-disk evidence is recorded."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "fakes"))
from fake_claude import make_fake_claude, read_log  # noqa: E402
from test_cell_paired_params import INIT, RESULT, _invoke, _session_env  # noqa: E402

from quoin.benchmarks.harness.cells import quoin_claude, simple_claude  # noqa: E402
from quoin.benchmarks.harness.cells.simple_claude import _build_prompt  # noqa: E402

TASK = {"id": "t1", "source": "swebench_verified", "source_id": "org__repo-1",
        "description": "Fix it.", "repo": "org/repo", "base_commit": "0" * 40}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("QUOIN_BENCHMARK_GATE", raising=False)
    monkeypatch.setattr(
        quoin_claude, "_initialize_workflow_artifacts",
        lambda *a, **k: {"ok": True, "reason": None, "returncode": 0},
    )


def _argv_of(cell, tmp_path, cap):
    bin_dir = make_fake_claude(tmp_path, {"steps": [{"emit": INIT}, {"emit": RESULT}]})
    _invoke(cell, tmp_path, bin_dir, cap=cap, session_env=_session_env(bin_dir))
    return read_log(bin_dir)[0]["argv"]


def test_quoin_prompt_is_the_run_slash_command_plus_the_base_prompt(tmp_path):
    argv = _argv_of(quoin_claude, tmp_path, 5.5)
    base = _build_prompt(TASK)
    assert argv[-1] == quoin_claude.QUOIN_RUN_PREFIX + base
    assert argv[-1].startswith("/run --autonomous This session")
    assert "follow /run's own routing" in argv[-1]
    assert "scope triage" in argv[-1] and "plain route" in argv[-1]
    assert "do not fix the issue outside /run" in argv[-1]
    assert "even if the fix looks trivial" not in argv[-1]
    assert argv[-1].endswith(base)
    assert "Use /run --autonomous end-to-end" not in argv[-1]


def test_quoin_prefix_carries_no_run_control_tokens():
    # /run strips these from anywhere in its input; the prefix must not add any.
    body = quoin_claude.QUOIN_RUN_PREFIX[len("/run --autonomous "):]
    for token in ("hard:", "small:", "fast:", "strict:", "medium:", "large:", "max_rounds:", "--resume", "[",
                  "direct:", "light:", "parallel:"):
        assert token not in body


def test_route_env_selects_heavy_pipeline_prefix(monkeypatch):
    monkeypatch.delenv(quoin_claude.ENV_BENCH_ROUTE, raising=False)
    assert quoin_claude._run_prefix() == quoin_claude.QUOIN_RUN_PREFIX
    monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, "hard")
    assert quoin_claude._run_prefix() == quoin_claude.QUOIN_HARD_RUN_PREFIX
    assert quoin_claude._run_prefix().startswith("/run --autonomous hard: small: ")


def test_plugin_arm_names_the_plugin_run_skill_on_every_route(monkeypatch):
    # In a plugin-era arm a bare /run is the CLI's own built-in `run` skill.
    for route in (None, "hard", "r0", "lean"):
        if route is None:
            monkeypatch.delenv(quoin_claude.ENV_BENCH_ROUTE, raising=False)
        else:
            monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, route)
        legacy = quoin_claude._run_prefix()
        plugin = quoin_claude._run_prefix(plugin="q")
        assert plugin.startswith("/q:run --autonomous ")
        assert "/run" not in plugin
        assert plugin.replace("/q:run", "/run") == legacy
        # An older arm named its plugin `quoin`.
        assert quoin_claude._run_prefix(plugin="quoin").replace("/quoin:run", "/run") == legacy


def test_plugin_arm_identity_selects_the_plugin_prompt(tmp_path):
    from quoin.benchmarks.harness import arm_identity as ai

    canonical = ("q:run",)
    identity = ai.ArmIdentity(mode=ai.QUOIN_REQUIRED, config_dir=None, canonical=canonical,
                              distinctive=ai.distinctive_quoin_skills(canonical),
                              arm_config_mode="symmetric")
    init = dict(INIT, skills=["run", "q:run"])
    bin_dir = make_fake_claude(tmp_path, {"steps": [{"emit": init}, {"emit": RESULT}]})
    _invoke(quoin_claude, tmp_path, bin_dir, cap=5.5, session_env=_session_env(bin_dir),
            arm_identity=identity)
    prompt = read_log(bin_dir)[0]["argv"][-1]
    assert prompt.startswith("/q:run --autonomous This session")
    assert prompt.endswith(_build_prompt(TASK))


def test_r0_route_forces_the_plain_r0_route_with_a_short_prompt(monkeypatch):
    monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, "r0")
    assert quoin_claude._run_prefix() == quoin_claude.QUOIN_R0_RUN_PREFIX
    assert quoin_claude._run_prefix().startswith("/run --autonomous r0: ")
    assert len(quoin_claude.QUOIN_R0_RUN_PREFIX) < len(quoin_claude.QUOIN_RUN_PREFIX) / 3
    # Outside the paired sandbox the cell sets the same profile and banner switch.
    assert quoin_claude._route_session_env() == {
        "QUOIN_RUN_PROFILE": "bench-lean", "QUOIN_DISCOVERY_REFRESH_DISABLE": "1"}
    monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, "memory")
    assert quoin_claude._route_session_env() == {"QUOIN_RUN_PROFILE": "bench-memory"}


def test_lean_route_keeps_light_prompt_and_rejects_unknown_routes(monkeypatch):
    from quoin.benchmarks.harness.config import quoin_route

    monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, "Lean")
    assert quoin_claude._run_prefix() == quoin_claude.QUOIN_RUN_PREFIX
    assert quoin_route() == "lean"
    assert quoin_route({quoin_claude.ENV_BENCH_ROUTE: "r0"}) == "r0"
    monkeypatch.delenv(quoin_claude.ENV_BENCH_ROUTE)
    assert quoin_route() == "default"
    with pytest.raises(ValueError):
        quoin_route({quoin_claude.ENV_BENCH_ROUTE: "fast"})


def test_forced_class_tags_the_light_prefix_and_rejects_fixed_routes(monkeypatch):
    from quoin.benchmarks.harness.config import QUOIN_CLASS_ENV, quoin_forced_class

    monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, "memory")
    monkeypatch.setenv(QUOIN_CLASS_ENV, "R2")
    assert quoin_claude._run_prefix().startswith("/run --autonomous r2: ")
    assert "triage" not in quoin_claude._run_prefix()
    # The class changes only the prompt, not the session profile.
    assert quoin_claude._route_session_env() == {"QUOIN_RUN_PROFILE": "bench-memory"}
    assert quoin_forced_class({quoin_claude.ENV_BENCH_ROUTE: "lean", QUOIN_CLASS_ENV: "r1"}) == "r1"
    assert quoin_forced_class({quoin_claude.ENV_BENCH_ROUTE: "lean"}) is None
    for bad in ({QUOIN_CLASS_ENV: "r3"}, {quoin_claude.ENV_BENCH_ROUTE: "hard", QUOIN_CLASS_ENV: "r2"},
                {quoin_claude.ENV_BENCH_ROUTE: "r0", QUOIN_CLASS_ENV: "r2"}):
        with pytest.raises(ValueError):
            quoin_forced_class(bad)
    monkeypatch.setenv(quoin_claude.ENV_BENCH_ROUTE, "r0")
    assert quoin_claude._run_prefix() == quoin_claude.QUOIN_R0_RUN_PREFIX


def test_light_run_detected_from_brief(tmp_path):
    task = tmp_path / "fix-thing"
    task.mkdir()
    (task / "brief.md").write_text("# fix-thing\n", encoding="utf-8")
    got = quoin_claude._pipeline_diagnostics(tmp_path)
    assert got["pipeline_started"] is True
    assert got["workflow_route"]["route"] == "r1"


def test_plain_prompt_is_unchanged(tmp_path):
    argv = _argv_of(simple_claude, tmp_path, 5.5)
    assert argv[-1] == _build_prompt(TASK)


def _cap_forms(cap):
    forms = {str(cap), "%g" % cap, "%.2f" % cap}
    if float(cap).is_integer():
        forms.add(str(int(cap)))
    return forms | {"$" + f for f in forms}


@pytest.mark.parametrize("cap", [5.5, 70.0])
@pytest.mark.parametrize("cell", [simple_claude, quoin_claude], ids=["plain", "quoin"])
def test_prompts_never_state_the_cap_but_the_flag_is_armed(cell, cap, tmp_path):
    argv = _argv_of(cell, tmp_path, cap)
    prompt = argv[-1]
    for form in _cap_forms(cap):
        pattern = r"(?<![\w.])" + re.escape(form) + r"(?![\w.])"
        assert not re.search(pattern, prompt), form
    assert "--max-budget-usd" in argv


# -- on-disk pipeline evidence ----------------------------------------------------


def _tree(tmp_path, files):
    work = tmp_path / "work"
    for name, text in files.items():
        path = work / ".workflow_artifacts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return work


def _capture(tmp_path, files):
    work = _tree(tmp_path, files) if files is not None else tmp_path / "work"
    work.mkdir(exist_ok=True)
    return quoin_claude._capture_workflow_artifacts(work, tmp_path / "out", "t1")


def test_empty_tree_has_no_pipeline_evidence(tmp_path):
    got = _capture(tmp_path, None)
    assert got["pipeline_started"] is False
    assert got["workflow_route"] == {"route": "unknown", "profile": None}
    assert got["phase_files"] == []


def test_orchestrator_ledger_row_alone_marks_the_pipeline_started(tmp_path):
    got = _capture(tmp_path, {"task/cost-ledger.md": "u | d | run-orchestrator | opus | x | n | 1\n"})
    assert got["pipeline_started"] is True
    assert got["has_current_plan_md"] is False
    assert got["phase_files"] == ["task/cost-ledger.md"]
    assert got["workflow_route"]["route"] == "unknown"


def test_brief_without_a_route_line_counts_as_the_plan(tmp_path):
    got = _capture(tmp_path, {"task/brief.md": "# task\n## Goal\nfix it\n"})
    assert got["has_current_plan_md"] is True
    assert got["pipeline_started"] is True
    assert got["workflow_route"]["route"] == "r1"


def test_r0_brief_is_the_r0_route_and_a_valid_plan(tmp_path):
    got = _capture(tmp_path, {"task/brief.md": (
        "# task\n## Request\nfix it\n## Scope\nroute: r0\nsignal: none\n"
        "## Verification\npytest tests/test_x.py — pass\n"
    )})
    assert got["has_current_plan_md"] is True
    assert got["workflow_route"] == {"route": "r0", "profile": None}


def test_stray_route_line_before_the_scope_section_is_ignored(tmp_path):
    got = _capture(tmp_path, {"task/brief.md": (
        "# task\n## Request\nfix the resolver\nroute: api_view\n## Scope\nroute: r1\nsignal: public API\n"
    )})
    assert got["workflow_route"]["route"] == "r1"


def test_reclassified_brief_reads_as_its_final_class(tmp_path):
    got = _capture(tmp_path, {"task/brief.md": (
        "# task\n## Scope\nroute: r1\nsignal: none\nescalated: r0 → r1 — touches auth\n"
    )})
    assert got["workflow_route"]["route"] == "r1"


def test_legacy_size_routes_map_to_their_class(tmp_path):
    direct = _capture(tmp_path / "d", {"task/brief.md": "# task\n## Size\nroute: direct\nreason: x\n"})
    light = _capture(tmp_path / "l", {"task/brief.md": "# task\n## Size\nroute: light\nreason: x\n"})
    assert direct["workflow_route"]["route"] == "r0"
    assert light["workflow_route"]["route"] == "r1"
    staged = _capture(tmp_path / "s", {"task/brief.md": "# task\n## Size\nroute: light\nreason: x\n",
                                       "task/architecture.md": "# task — stages\n",
                                       "task/stage-1/brief.md": "# stage\nroute: r0\n"})
    assert staged["workflow_route"]["route"] == "r2"


def test_task_root_brief_route_wins_over_stage_briefs(tmp_path):
    got = _capture(tmp_path, {
        "task/brief.md": "# task\n## Scope\nroute: r2\n",
        "task/stage-1/brief.md": "# stage\nroute: r0\n",
    })
    assert got["workflow_route"]["route"] == "r2"


def test_fast_stub_plan_is_the_fast_route(tmp_path):
    got = _capture(tmp_path, {"task/current-plan.md": "---\nprovenance: fast-path-triage\n---\nplan\n"})
    assert got["workflow_route"]["route"] == "fast"
    assert got["has_current_plan_md"] is True


def test_triage_decision_names_the_route_and_profile(tmp_path):
    got = _capture(tmp_path, {
        "task/triage-decision.md": "route: full\nTask profile: Medium\n",
        "task/current-plan.md": "plan\n",
    })
    assert got["workflow_route"] == {"route": "full", "profile": "Medium"}


def test_a_plan_without_a_fast_marker_is_the_full_route(tmp_path):
    got = _capture(tmp_path, {"task/current-plan.md": "plan\n"})
    assert got["workflow_route"]["route"] == "full"


def test_run_state_file_marks_started_and_gives_profile(tmp_path):
    got = _capture(tmp_path, {"memory/run-state-task.json": json.dumps({"profile": "Small"})})
    assert got["pipeline_started"] is True
    assert got["workflow_route"]["profile"] == "Small"


def test_diagnostics_land_in_the_cell_result(tmp_path):
    bin_dir = make_fake_claude(tmp_path, {"steps": [{"emit": INIT}, {"emit": RESULT}]})
    result = _invoke(quoin_claude, tmp_path, bin_dir, session_env=_session_env(bin_dir),
                     run_output_dir=tmp_path / "evidence")
    assert result["extra"]["workflow_pipeline_started"] is False
    assert result["extra"]["workflow_route"]["route"] == "unknown"
    assert result["extra"]["workflow_artifacts_phase_files"] == []


def test_failed_evidence_copy_is_not_reported_as_a_missing_plan(tmp_path, monkeypatch):
    work = _tree(tmp_path, {"task/current-plan.md": "plan\n"})

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(quoin_claude.shutil, "copytree", boom)
    got = quoin_claude._capture_workflow_artifacts(work, tmp_path / "out", "t1")
    assert got["captured"] is False
    assert got["copy_failed"] is True


def test_r0_run_without_a_brief_reads_as_r0_with_a_plan(tmp_path):
    # An r0 run writes its brief only when it commits; one that stopped
    # earlier leaves only its phase markers.
    got = _capture(tmp_path, {"task/phases.log": "2026-11-17T10:00:00.000Z setup\n"})
    assert got["workflow_route"]["route"] == "r0"
    assert got["has_current_plan_md"] is True
