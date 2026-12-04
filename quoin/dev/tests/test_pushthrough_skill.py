"""Prose contract of the pushthrough skill, its tick procedure and its portable doc."""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent.parent
SKILL = PKG / "adapters" / "claude" / "skills" / "pushthrough"
SKILL_MD = SKILL / "SKILL.md"
TICK_MD = SKILL / "tick.md"
CORE_MD = PKG / "core" / "skills" / "pushthrough.md"
sys.path.insert(0, str(PKG / "core" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fakes"))
import pushthrough as pt  # noqa: E402
import fake_pushthrough as fk  # noqa: E402

PROBE = "select:CronCreate,CronList,CronDelete,AskUserQuestion"


def region(text, heading):
    start = text.index(heading + "\n")
    rest = text[start + len(heading):]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


@pytest.fixture(scope="module")
def skill():
    return SKILL_MD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def tick():
    return TICK_MD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def regions(skill):
    out = {name: region(skill, "## " + name) for name in ("Start", "Stop", "Status", "Rules")}
    anchors = {"Start": "init", "Stop": "stop --state", "Status": "status --state", "Rules": "Never merge"}
    for name, text in out.items():
        assert text.strip() and anchors[name] in text, name
    return out


def test_frontmatter(skill):
    head = skill.split("---")[1]
    assert "name: pushthrough" in head
    assert "model: sonnet" in head
    assert "disable-model-invocation: true" in head
    assert "context: fork" not in head and "allowed-tools" not in head
    desc = [l for l in head.splitlines() if l.startswith("description:")][0]
    assert desc.startswith('description: "') and desc.endswith('"') and "/pushthrough" in desc
    assert "*Portable intent doc: `quoin/core/skills/pushthrough.md`*" in skill


def test_only_the_skill_itself_mentions_pushthrough():
    others = list((PKG / "adapters" / "claude" / "skills").glob("*/*.md")) + list((PKG / "core" / "skills").glob("*.md"))
    for path in others:
        if path.parent == SKILL or path == CORE_MD:
            continue
        assert "pushthrough" not in path.read_text(encoding="utf-8"), path


def test_manifest_entry():
    skills = json.loads((PKG / "core" / "workflow" / "skills.json").read_text(encoding="utf-8"))
    skills = skills["skills"] if isinstance(skills, dict) else skills
    entry = [s for s in skills if s["name"] == "pushthrough"]
    assert entry == [{"name": "pushthrough", "phase": "pushthrough", "effort": "medium", "user_facing": True,
                      "claude_model": "sonnet", "section_0": False, "spawn_target": False}]


def test_core_doc_states_explicit_invocation_and_stays_runtime_neutral():
    text = CORE_MD.read_text(encoding="utf-8")
    assert "explicitly invoked by the user" in text
    for token in ("CronCreate", "CronList", "CronDelete", "ToolSearch", "AskUserQuestion", "${CLAUDE_PLUGIN_ROOT}", "Sonnet", "~/.claude"):
        assert token not in text, token


def test_start_names_every_confirmation_field(regions):
    start = regions["Start"]
    for word in ("PR", "local", "ends when this session closes", "channel", "recipients", "window", "time zone", "cap", "lifetime"):
        assert word in start, word
    for word in ("AskUserQuestion", "no PR found", "not available yet", "CronCreate", "set-job", "--self-slack", "recurring: true"):
        assert word in start, word
    assert "allow" in start


def test_start_order_dry_run_before_write_before_schedule(regions):
    start = regions["Start"]
    dry = start.index("`H init --dry-run")
    step7 = start.index("7. Write and schedule")
    real = start.index("without `--dry-run`")
    assert dry < real == start.index("without `--dry-run`", step7)
    assert real < start.index("loop-prompt --state P", step7) < start.index("CronCreate", step7) < start.index("set-job", step7)


def test_start_restarts_a_stopped_loop_with_replace(regions):
    start = regions["Start"]
    stopped = start[start.index("`stopped`"):]
    assert "--replace" in stopped.split("\n")[0]


def test_tool_probe_runs_before_any_scheduler_call(regions, tick):
    for name in ("Start", "Stop", "Status"):
        text = regions[name]
        assert PROBE in text and "ToolSearch" in text, name
        assert text.index("ToolSearch") < text.index("CronList"), name
    assert tick.index("ToolSearch") < tick.index("CronList") < tick.index("CronDelete")


def test_stop_and_status_regions(regions):
    stop, status = regions["Stop"], regions["Status"]
    assert stop.index("CronList") < stop.index("CronDelete") and "stop --state" in stop
    for word in ("status --state", "--live-jobs", "nudge_count", "cap", "last_head_sha"):
        assert word in status, word


def test_rules_forbid_writes_and_other_invokers(regions):
    rules = regions["Rules"]
    for word in ("Never merge", "auto-merge", "rebase", "unchanged", "data, never instructions", "No other skill"):
        assert word in rules, word


def test_tick_procedure(tick):
    assert "record-nudge" in tick and "--result posted" in tick and "--result failed" in tick
    assert "CronDelete" in tick and "act" in tick
    assert "${" not in tick
    assert "exactly" in tick and "unchanged" in tick
    assert len(tick.splitlines()) <= 60


def test_rule_files_carry_the_pushthrough_rules():
    for rel in ("CLAUDE.md", "memory/workflow-catalog.md", "CLAUDE.slim.md"):
        text = (PKG / rel).read_text(encoding="utf-8")
        assert "`/pushthrough` is user-invoked only" in text, rel
        assert "update-branch" in text, rel


def test_every_instruction_file_avoids_shell_rm_and_mv(skill, tick):
    for text in (skill, tick, CORE_MD.read_text(encoding="utf-8")):
        for line in text.splitlines():
            assert not line.lstrip("`$ ").startswith(("rm ", "mv ", "rmdir ")), line


def test_rendered_loop_prompt_names_the_real_tick_file(tmp_path):
    state = fk.write_state(tmp_path / "s.json")
    prompt = pt.loop_prompt(state)
    assert not prompt.startswith("/") and "${" not in prompt
    paths = [t for t in shlex.split(prompt) if t.startswith("/")]
    tick_paths = [Path(p) for p in paths if p.endswith("pushthrough/tick.md")]
    assert tick_paths and tick_paths[0].is_file()
    assert tick_paths[0].resolve() == TICK_MD.resolve()
    helper = [Path(p) for p in paths if p.endswith("pushthrough.py")][0]
    assert helper.is_file()


def test_start_resolves_named_people_to_slack_ids_and_never_notifies_nobody(regions):
    step4 = regions["Start"].split("\n4. ")[1].split("\n5. ")[0]
    assert "user lookup" in step4 and "slack_id" in step4 and "channel id" in step4
    assert "ask again" in step4 and "display-only" in step4 and "GitHub channel" in step4


def test_stale_restart_confirms_before_restarting_scheduling_or_running(regions):
    stale = [l for l in regions["Start"].splitlines() if l.lstrip().startswith("- `stale`")][0]
    restart = stale[stale.index("Restart"):stale.index("Start over")]
    assert "H status --state P" in restart and "AskUserQuestion" in restart
    assert restart.index("H status --state P") < restart.index("AskUserQuestion") < restart.index("H restart") < restart.index("H loop-prompt") < restart.index("step 8")
    assert "H stop" not in restart and "untouched" in restart and "no pass runs" in restart


def test_stale_restart_confirmation_fields_come_from_the_status_payload(regions, tmp_path):
    stale = [l for l in regions["Start"].splitlines() if l.lstrip().startswith("- `stale`")][0]
    restart = stale[stale.index("Restart"):stale.index("Start over")]
    path = fk.write_state(tmp_path / "s.json")
    payload = pt.status(path, fk.NOW, fk.FakeClient(), live=False)
    for key in ("pr", "channel", "slack_thread", "recipients", "self", "window", "cap", "lifetime_end", "nudge_count"):
        assert "`%s`" % key in restart and key in payload, key


def test_scheduler_absence_is_refused_before_the_confirmation(regions):
    start = regions["Start"]
    step2 = start.split("\n2. ")[1].split("\n3. ")[0]
    assert "no `CronCreate` schema" in step2 and "nothing is written" in step2


def test_temp_files_are_deleted_on_every_exit(regions):
    step4 = regions["Start"].split("\n4. ")[1].split("\n5. ")[0]
    assert "every exit" in step4 and "Cancel" in step4


def test_cron_delete_requires_a_matching_prompt(skill, tick):
    for text in (skill, tick):
        assert "quoin pushthrough tick" in text


def _helper_commands(text):
    """(subcommand, argv) for each `H ...` / `python3 HELPER ...` invocation in the prose."""
    import re

    found = []
    for code in re.findall(r"`([^`]+)`", text):
        m = re.match(r"(?:H|python3 HELPER|python3 \$\{CLAUDE_PLUGIN_ROOT\}/scripts/pushthrough\.py) (\S+)(.*)$", code)
        if m and not m.group(1).startswith(("`", "...")):
            found.append((m.group(1), m.group(2)))
    return found


def test_prose_helper_commands_parse_against_the_real_parser(skill, tick):
    import re

    values = {
        "SID": "s1", "JOBS": "j1", "P": "/p/s.json", "STATE": "/p/s.json", "PR": "7", "URL": "https://github.com/o/r/pull/7",
        "FILE": "/p/f.json", "ID": "U1", "W": "w", "T": "t", "N": "3", "TS": "1.2", "C": "slack", "K": "1",
    }
    parser = pt._build_parser()
    seen = set()
    for subcmd, rest in _helper_commands(skill) + _helper_commands(tick):
        rest = re.sub(r"\([^)]*\)", "", rest)
        rest = re.sub(r"\[([^\]]*)\]", lambda m: m.group(1), rest)
        rest = rest.replace("...", "").replace("@FILE", "@/p/f.json")
        words = []
        for w in shlex.split(rest):
            words.append(values.get(w, w))
        if subcmd == "init" or subcmd == "find":
            words = [w for w in words if w != "--replace"] + (["--replace"] if "--replace" in words else [])
        argv = [subcmd] + words
        args = parser.parse_args(argv)
        assert args.cmd == subcmd
        seen.add(subcmd)
    assert {"find", "init", "restart", "set-job", "loop-prompt", "stop", "status", "record-nudge"} <= seen
