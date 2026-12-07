"""Harvest: lessons from model replies land in today's daily insights file,
instruction candidates wait in the inbox, near-duplicates are dropped, nothing
reaches lessons-learned.md or CLAUDE.md directly, and sessions that ended
without a harvest are picked up at the next start."""

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PKG / "core" / "scripts"))
import harvest as hv  # noqa: E402

SCRIPT = PKG / "core" / "scripts" / "harvest.py"

GOTCHA = json.dumps({"candidates": [{
    "kind": "lesson",
    "happened": "The integration tests hung until the fake payment server was started on port 8125.",
    "text": "Start the fake payment server on port 8125 before running the integration tests; they hang otherwise.",
    "applies_to": "integration tests",
}]})
SAME_GOTCHA_REWORDED = json.dumps({"candidates": [{
    "kind": "lesson",
    "happened": "Integration tests hung because the fake payment server on port 8125 was not started.",
    "text": "Before the integration tests, start the fake payment server on port 8125, or the tests hang.",
}]})
RULE = json.dumps({"candidates": [{
    "kind": "instruction", "target": "CLAUDE.md",
    "text": "Run database migrations through make migrate, never by calling alembic directly.",
}]})


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.delenv("QUOIN_ARTIFACT_ROOT", raising=False)
    root = tmp_path / "proj"
    (root / ".workflow_artifacts" / "memory").mkdir(parents=True)
    return root


DAY1 = dt.datetime(2026, 12, 3, 14, 5)
DAY2 = dt.datetime(2026, 12, 4, 9, 30)


def _inbox(proj):
    return (proj / ".workflow_artifacts" / "memory" / "inbox.md").read_text()


def _daily(proj, when=DAY1):
    return hv.daily_path(proj / ".workflow_artifacts", when)


def test_lesson_lands_in_todays_daily_file_not_the_inbox(proj):
    out = hv.add(str(proj), "s1", "feat/pay", "compaction", "Here you go:\n" + GOTCHA, now=DAY1)
    assert out == {"added": [], "daily": 1, "decisions": 0, "dropped": 0}
    assert not (proj / ".workflow_artifacts" / "memory" / "inbox.md").exists()
    path = _daily(proj)
    assert path.name == "insights-2026-12-03.md"
    text = path.read_text()
    assert text.startswith("# Daily Insights — 2026-12-03\n")
    assert ("## 14:05 — feat/pay\n**Type:** gotcha\n"
            "**What happened:** The integration tests hung until the fake payment server was started on port 8125.\n"
            "**Insight:** Start the fake payment server on port 8125 before running the integration tests; "
            "they hang otherwise.\n**Applies to:** integration tests\n**Promote?:** maybe") in text
    ledger = hv._load_ledger(proj / ".workflow_artifacts")
    assert ledger["sessions"]["s1"]["result"] == "compaction:1"


def test_daily_entry_parses_as_one_insight_for_the_aggregation_pass(proj):
    sys.path.insert(0, str(PKG / "scripts"))
    import sleep_score

    hv.add(str(proj), "s1", "", "compaction", GOTCHA, now=DAY1)
    hv.add(str(proj), "s2", "", "compaction", RULE, now=DAY1)
    path = _daily(proj)
    [entry] = sleep_score._parse_file(path.read_text(), str(path))
    assert "**Insight:** Start the fake payment server" in entry.text
    assert "— ad-hoc" in entry.text


def test_lesson_type_comes_from_the_reply_or_defaults(proj):
    pattern = json.dumps({"candidates": [{"kind": "lesson", "type": "pattern",
                                          "text": "Every handler module registers itself through the routes table."}]})
    plain = json.dumps({"candidates": [{"kind": "lesson",
                                        "text": "Feature flags are read once at startup from the settings service."}]})
    hv.add(str(proj), "s1", "", "pr", pattern, now=DAY1)
    hv.add(str(proj), "s2", "", "pr", plain, now=DAY1)
    text = _daily(proj).read_text()
    assert text.count("**Type:** pattern") == 2
    assert "**Applies to:** general" in text


def test_same_day_duplicate_dropped_next_day_duplicate_written(proj):
    hv.add(str(proj), "s1", "", "compaction", GOTCHA, now=DAY1)
    assert hv.add(str(proj), "s2", "", "deferred", SAME_GOTCHA_REWORDED, now=DAY1) == {
        "added": [], "daily": 0, "decisions": 0, "dropped": 1}
    assert _daily(proj).read_text().count("**Insight:**") == 1
    assert hv.add(str(proj), "s3", "", "deferred", SAME_GOTCHA_REWORDED, now=DAY2)["daily"] == 1
    assert _daily(proj, DAY2).read_text().count("**Insight:**") == 1


def test_repeating_an_instruction_adds_nothing(proj):
    hv.add(str(proj), "s1", "", "compaction", RULE)
    assert hv.add(str(proj), "s2", "", "deferred", RULE) == {"added": [], "daily": 0, "decisions": 0, "dropped": 1}
    assert len(hv.list_entries(str(proj), include_all=True)) == 1


def test_a_lesson_already_learned_is_not_added(proj):
    (proj / ".workflow_artifacts" / "memory" / "lessons-learned.md").write_text(
        "# Lessons\n\n## 2026-11-01 — pay\n**Lesson:** Start the fake payment server on port 8125 "
        "before running the integration tests; they hang otherwise.\n")
    assert hv.add(str(proj), "s1", "", "pr", GOTCHA, now=DAY1)["daily"] == 0
    assert not _daily(proj).exists()


def test_question_lists_todays_daily_lessons(proj):
    hv.add(str(proj), "s1", "", "pr", GOTCHA)
    assert "Start the fake payment server on port 8125" in hv.question(str(proj)).split("Already recorded", 1)[1]


def test_none_and_malformed_replies_add_nothing(proj):
    assert hv.add(str(proj), "s1", "", "pr", '{"candidates": []}')["added"] == []
    assert hv.add(str(proj), "s2", "", "pr", "I found nothing worth keeping.")["added"] == []
    assert hv.add(str(proj), "s3", "", "pr", '{"candidates": [{"kind": "secret", "text": "x"}]}')["added"] == []
    assert not (proj / ".workflow_artifacts" / "memory" / "inbox.md").exists()


def test_claude_md_candidate_waits_in_the_inbox(proj):
    both = json.dumps({"candidates": json.loads(GOTCHA)["candidates"] + json.loads(RULE)["candidates"]})
    out = hv.add(str(proj), "s1", "feat/pay", "compaction", both, now=DAY1)
    assert out == {"added": [1], "daily": 1, "decisions": 0, "dropped": 0}
    [entry] = hv.list_entries(str(proj))
    assert (entry["kind"], entry["status"], entry["task"], entry["session"], entry["source"], entry["target"]) == (
        "instruction", "pending", "feat/pay", "s1", "compaction", "CLAUDE.md")
    assert "make migrate" not in _daily(proj).read_text()
    assert not (proj / ".workflow_artifacts" / "memory" / "lessons-learned.md").exists()
    assert not (proj / "CLAUDE.md").exists()



def test_an_inbox_from_before_the_rename_gets_the_new_command_name(proj):
    old_header = hv.INBOX_HEADER.replace("/q-inbox", "/quoin-inbox")
    (proj / ".workflow_artifacts" / "memory" / "inbox.md").write_text(old_header)
    hv.add(str(proj), "s1", "feat/pay", "compaction", RULE, now=DAY1)
    assert "/q-inbox." in _inbox(proj) and "/quoin-inbox" not in _inbox(proj)
    assert [e["target"] for e in hv.list_entries(str(proj))] == ["CLAUDE.md"]
LEGACY_LESSON = """# Inbox

## 1 · pending · lesson

- Task: feat/pay
- Session: s0
- Source: compaction
- Target: .workflow_artifacts/memory/lessons-learned.md
- Happened: The integration tests hung until the fake payment server was started on port 8125.
- Applies to: integration tests

Start the fake payment server on port 8125 before running the integration tests; they hang otherwise.
"""


def test_accept_appends_in_the_lessons_format_and_reject_settles(proj):
    (proj / ".workflow_artifacts" / "memory" / "inbox.md").write_text(LEGACY_LESSON)
    hv.add(str(proj), "s1", "feat/pay", "compaction", RULE)
    assert hv.accept(str(proj), 1)["ok"]
    lessons = (proj / ".workflow_artifacts" / "memory" / "lessons-learned.md").read_text()
    assert "— feat/pay\n**What happened:** The integration tests hung" in lessons
    assert "**Lesson:** Start the fake payment server" in lessons
    assert "**Applies to:** integration tests" in lessons
    assert hv.reject(str(proj), 2)["ok"]
    assert not (proj / "CLAUDE.md").exists()
    assert hv.list_entries(str(proj)) == []
    assert "## 1 · accepted · lesson" in _inbox(proj) and "## 2 · rejected · instruction" in _inbox(proj)
    assert hv.accept(str(proj), 1)["ok"] is False


def test_accepted_instruction_goes_to_its_file_and_odd_targets_fall_back(proj):
    odd = json.dumps({"candidates": [{"kind": "instruction", "target": "../../etc/passwd",
                                      "text": "Always run make lint before committing changes."}]})
    hv.add(str(proj), "s1", "", "pr", odd)
    [entry] = hv.list_entries(str(proj))
    assert entry["target"] == "CLAUDE.md"
    assert hv.accept(str(proj), 1)["ok"]
    assert "Always run make lint" in (proj / "CLAUDE.md").read_text()


def _transcript(path, prompts):
    rows = []
    for i, text in enumerate(prompts):
        rows.append({"type": "user", "message": {"role": "user", "content": text}})
        rows.append({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}})
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer {i}"}]}})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_pending_picks_idle_unharvested_sessions_with_enough_turns(proj, tmp_path):
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    old = time.time() - 3600
    _transcript(tdir / "long.jsonl", [f"prompt {i}" for i in range(6)])
    _transcript(tdir / "short.jsonl", ["one", "two"])
    _transcript(tdir / "current.jsonl", [f"p{i}" for i in range(9)])
    _transcript(tdir / "fresh.jsonl", [f"p{i}" for i in range(9)])
    for name in ("long", "short", "current"):
        os.utime(tdir / f"{name}.jsonl", (old, old))
    hv._save_ledger(proj / ".workflow_artifacts", {"since": old - 60, "sessions": {}})

    due = hv.pending(str(proj), str(tdir), "current")
    assert [d["session"] for d in due] == ["long"]
    ledger = hv._load_ledger(proj / ".workflow_artifacts")
    assert ledger["sessions"]["short"]["result"] == "skipped-short"

    hv.add(str(proj), "long", "", "deferred", '{"candidates": []}')
    assert hv.pending(str(proj), str(tdir), "current") == []


def _worked_transcript(path, prompt, calls, error=None):
    rows = [{"type": "user", "message": {"role": "user", "content": prompt}}]
    for i in range(calls):
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": "make test"}}]}})
        result = {"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}
        if error and i == 0:
            result.update(is_error=True, content=error)
        rows.append({"type": "user", "message": {"role": "user", "content": [result]}})
    rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_prune_removes_only_old_harvested_transcripts(proj, tmp_path, monkeypatch):
    monkeypatch.delenv("QUOIN_TRANSCRIPT_RETENTION_DAYS", raising=False)
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    now = time.time()
    old = now - 31 * 86400
    for name in ("harvested", "skipped", "unharvested", "current", "recent", "grew"):
        _transcript(tdir / f"{name}.jsonl", ["one"])
        os.utime(tdir / f"{name}.jsonl", (old, old))
    recent = now - 29 * 86400
    os.utime(tdir / "recent.jsonl", (recent, recent))
    art = proj / ".workflow_artifacts"
    hv._save_ledger(art, {"since": 0, "sessions": {
        sid: {"at": old, "result": result}
        for sid, result in (("harvested", "deferred:1"), ("skipped", "skipped-short"),
                            ("current", "compaction:0"), ("recent", "deferred:0"))
    }})
    ledger = hv._load_ledger(art)
    ledger["sessions"]["grew"] = {"at": old - 3600, "result": "compaction:1"}
    hv._save_ledger(art, ledger)
    (tdir / "harvested" / "subagents").mkdir(parents=True)
    (tdir / "harvested" / "subagents" / "agent-1.jsonl").write_text("{}\n")

    out = hv.prune(str(proj), str(tdir), "current", now=now)

    assert out == {"removed": ["harvested", "skipped"], "kept": 4}
    assert sorted(p.stem for p in tdir.glob("*.jsonl")) == ["current", "grew", "recent", "unharvested"]
    assert not (tdir / "harvested").exists()


def test_prune_follows_the_retention_setting(proj, tmp_path, monkeypatch):
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    now = time.time()
    _transcript(tdir / "a.jsonl", ["one"])
    week = now - 8 * 86400
    os.utime(tdir / "a.jsonl", (week, week))
    hv._save_ledger(proj / ".workflow_artifacts", {"since": 0, "sessions": {"a": {"at": week, "result": "deferred:0"}}})

    monkeypatch.setenv("QUOIN_TRANSCRIPT_RETENTION_DAYS", "0")
    assert hv.prune(str(proj), str(tdir), "", now=now)["removed"] == []
    monkeypatch.setenv("QUOIN_TRANSCRIPT_RETENTION_DAYS", "not a number")
    assert hv.prune(str(proj), str(tdir), "", now=now)["removed"] == []
    monkeypatch.setenv("QUOIN_TRANSCRIPT_RETENTION_DAYS", "nan")
    assert hv.prune(str(proj), str(tdir), "", now=now)["removed"] == []
    monkeypatch.setenv("QUOIN_TRANSCRIPT_RETENTION_DAYS", "7")
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "prune", "--cwd", str(proj), "--transcript-dir", str(tdir)],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(out.stdout) == {"removed": ["a"], "kept": 0}
    assert not (tdir / "a.jsonl").exists()


def test_one_prompt_transcript_with_tool_work_is_harvested(proj, tmp_path):
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    old = time.time() - 3600
    _worked_transcript(tdir / "unattended.jsonl", "run stage 1 of the task", calls=5)
    _worked_transcript(tdir / "chat.jsonl", "what does this flag do", calls=0)
    for name in ("unattended", "chat"):
        os.utime(tdir / f"{name}.jsonl", (old, old))
    hv._save_ledger(proj / ".workflow_artifacts", {"since": old - 60, "sessions": {}})

    assert [d["session"] for d in hv.pending(str(proj), str(tdir), "x")] == ["unattended"]
    assert hv._load_ledger(proj / ".workflow_artifacts")["sessions"]["chat"]["result"] == "skipped-short"


def test_transcript_text_includes_tool_errors(tmp_path):
    path = tmp_path / "t.jsonl"
    _worked_transcript(path, "fix it", calls=2, error="ModuleNotFoundError: No module named 'yaml'")
    text = hv.transcript_text(path)
    assert "Tool error: ModuleNotFoundError: No module named 'yaml'" in text
    assert text.count("Tool error") == 1


def test_long_transcript_keeps_head_and_tail(tmp_path):
    path = tmp_path / "t.jsonl"
    _transcript(path, ["FIRST-PROMPT " + "a" * 3000] + ["b" * 3000] * 10 + ["LAST-PROMPT"])
    text = hv.transcript_text(path, limit=8000)
    assert len(text) <= 8000
    assert "FIRST-PROMPT" in text and "LAST-PROMPT" in text and "characters left out" in text


def test_first_run_does_not_reach_back_into_old_history(proj, tmp_path):
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    _transcript(tdir / "ancient.jsonl", [f"p{i}" for i in range(8)])
    week_ago = time.time() - 7 * 86400
    os.utime(tdir / "ancient.jsonl", (week_ago, week_ago))
    assert hv.pending(str(proj), str(tdir), "x") == []


def test_compaction_summaries_and_command_echoes_are_not_turns(tmp_path):
    path = tmp_path / "t.jsonl"
    rows = [{"type": "user", "message": {"role": "user", "content": "real prompt"}},
            {"type": "user", "message": {"role": "user", "content": "<command-name>/compact</command-name>"}},
            {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "This session is being continued"}}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert hv.user_turns(path) == 1
    assert "continued" not in hv.transcript_text(path)


def test_transcript_text_keeps_the_conversation(tmp_path):
    path = tmp_path / "t.jsonl"
    _transcript(path, ["fix the build", "and the docs"])
    text = hv.transcript_text(path)
    assert "Person: fix the build" in text and "Assistant: answer 1" in text
    assert "tool_result" not in text


def test_command_line(proj):
    run = lambda *a, stdin="": subprocess.run(  # noqa: E731
        [sys.executable, str(SCRIPT), *a], input=stdin, capture_output=True, text=True, check=True).stdout
    assert "Reply with JSON only" in run("question")
    assert json.loads(run("add", "--cwd", str(proj), "--session", "c1", "--source", "pr", stdin=RULE))["added"] == [1]
    assert json.loads(run("add", "--cwd", str(proj), "--session", "c2", "--source", "pr", stdin=GOTCHA))["daily"] == 1
    assert len(json.loads(run("list", "--cwd", str(proj)))) == 1
    assert json.loads(run("reject", "--cwd", str(proj), "--id", "1"))["ok"] is True


DECISION = json.dumps({"candidates": [{
    "kind": "decision",
    "chosen": "a first-session-start trigger",
    "rejected": "a launchd job",
    "reason": "no scheduler precedent exists and it also covers sessions without mods",
}]})


def _record(proj, session):
    import task_record as tr

    tr.save_state(proj / ".workflow_artifacts", {
        "session": session, "kind": "task", "key": "feat/mem", "dir": "feat-mem", "name": "mem",
        "named": True, "pending_files": [],
    })
    return proj / ".workflow_artifacts" / "feat-mem" / "journal.md"


def test_harvested_decision_lands_in_the_task_journal_with_its_reason(proj):
    journal = _record(proj, "sess-decide-1")
    out = hv.add(str(proj), "sess-decide-1", "", "compaction", DECISION, now=DAY1)
    assert out == {"added": [], "daily": 0, "decisions": 1, "dropped": 0}
    lines = journal.read_text().splitlines()
    assert len(lines) == 1
    assert re.match(
        r"^- \d{4}-\d\d-\d\d \d\d:\d\d \[sess-dec\] decision: a first-session-start trigger "
        r"over a launchd job — no scheduler precedent exists and it also covers sessions without mods$", lines[0])
    assert not _daily(proj).exists()
    assert hv._load_ledger(proj / ".workflow_artifacts")["sessions"]["sess-decide-1"]["result"] == "compaction:1"


def test_a_decision_harvested_twice_is_journaled_once(proj):
    journal = _record(proj, "s1")
    hv.add(str(proj), "s1", "", "compaction", DECISION, now=DAY1)
    assert hv.add(str(proj), "s1", "", "pr", DECISION, now=DAY1)["decisions"] == 0
    assert len(journal.read_text().splitlines()) == 1


def test_decision_without_a_record_or_a_reason_is_dropped(proj):
    assert hv.add(str(proj), "nobody", "", "deferred", DECISION, now=DAY1) == {
        "added": [], "daily": 0, "decisions": 0, "dropped": 1}
    no_reason = json.dumps({"candidates": [{"kind": "decision", "chosen": "x approach", "rejected": "y"}]})
    assert hv.parse_reply(no_reason) == []


def test_question_asks_for_decisions():
    assert '"kind": "decision"' in hv.QUESTION and "rejected" in hv.QUESTION


RULES = [
    "Run database migrations through make migrate, never by calling alembic directly.",
    "Rebuild frontend bundles with npm run build after editing anything under web/src.",
    "Keep cache warmer schedules in config/warmers.yaml rather than hardcoding intervals.",
    "Queue workers must be restarted through supervisorctl so their locks are released.",
    "PDF rendering tests need the fonts package; install it before running them.",
    "Search indexer mappings change only together with a reindex script in scripts/reindex.",
    "Email templates are compiled by mjml; edit the .mjml sources, never generated html.",
    "Billing exports are verified against the golden CSV files in tests/golden.",
    "Thumbnail sizes come from media/sizes.py; add new sizes there first.",
    "Audit log entries are append-only; write corrections as new entries.",
    "Feature flags are declared in flags.toml with an owner and an expiry date.",
    "Cron schedules use UTC; convert local times before editing crontab.d files.",
]


def _rules(n, start=1):
    return json.dumps({"candidates": [{"kind": "instruction", "target": "CLAUDE.md", "text": t}
                                      for t in RULES[start - 1:start - 1 + n]]})


def test_old_pending_lessons_move_to_the_daily_file_and_duplicates_are_rejected(proj):
    memory = proj / ".workflow_artifacts" / "memory"
    (memory / "inbox.md").write_text(LEGACY_LESSON + LEGACY_LESSON.replace("# Inbox\n", "").replace(
        "## 1 ·", "## 2 ·") + LEGACY_LESSON.replace("# Inbox\n", "").replace("## 1 ·", "## 3 ·").replace(
        "Start the fake payment server on port 8125 before running the integration tests; they hang otherwise.",
        "Regenerate the protobuf stubs with make proto whenever a .proto file changes.").replace(
        "- Happened: The integration tests hung until the fake payment server was started on port 8125.\n", ""))
    out = hv.migrate_lessons(str(proj), now=DAY1)
    assert out == {"moved": [1, 3], "duplicates": [2]}
    daily = _daily(proj).read_text()
    assert daily.count("**Insight:**") == 2
    assert "## 14:05 — feat/pay\n**Type:** gotcha" in daily
    assert "**Type:** pattern\n**Insight:** Regenerate the protobuf stubs" in daily
    inbox = _inbox(proj)
    assert "pending · lesson" not in inbox
    assert "## 1 · moved · lesson" in inbox and "## 2 · rejected · lesson" in inbox
    assert hv.list_entries(str(proj)) == []
    assert hv.migrate_lessons(str(proj), now=DAY1) == {"moved": [], "duplicates": []}


def test_inbox_reminder_is_given_once_a_day_and_only_while_something_waits(proj):
    assert hv.inbox_status(str(proj), now=DAY1)["remind"] is None
    hv.add(str(proj), "s1", "", "pr", RULE)
    first = hv.inbox_status(str(proj), now=DAY1)
    assert first["remind"] == "1 candidate(s) in the inbox, review with /q-inbox"
    assert hv.inbox_status(str(proj), now=DAY1)["remind"] is None
    assert hv.inbox_status(str(proj), now=DAY2)["remind"] is not None


def test_autonomous_runs_process_the_inbox_only_above_the_threshold(proj):
    hv.add(str(proj), "s1", "", "pr", _rules(10, start=2))
    assert hv.inbox_status(str(proj), autonomous=True, now=DAY1)["auto"] is False
    hv.add(str(proj), "s2", "", "pr", _rules(1, start=12))
    status = hv.inbox_status(str(proj), autonomous=True, now=DAY1)
    assert status["pending"] == 11 and status["auto"] is True
    assert hv.inbox_status(str(proj), now=DAY1)["auto"] is False


def test_screen_rejects_instructions_already_in_their_target(proj):
    (proj / "CLAUDE.md").write_text("# Rules\n\nRun database migrations through make migrate, never alembic directly.\n")
    hv.add(str(proj), "s1", "", "pr", RULE)
    hv.add(str(proj), "s2", "", "pr", _rules(1, start=2))
    (proj / ".workflow_artifacts" / "memory" / "lessons-learned.md").write_text(
        "## 2026-11-01 — x\n**Lesson:** Keep cache warmer schedules in config/warmers.yaml rather than hardcoding intervals.\n")
    hv.add(str(proj), "s3", "", "pr", json.dumps({"candidates": [
        {"kind": "instruction", "target": "CLAUDE.md",
         "text": "Bump the version in pyproject.toml and push a release tag after merging."},
        {"kind": "instruction", "target": ".claude/rules/web.md",
         "text": "Web components live in web/components and are named in PascalCase."},
    ]}))
    out = hv.screen(str(proj))
    assert [r["id"] for r in out["rejected_duplicates"]] == [1]
    assert [c["id"] for c in out["candidates"]] == [2]
    held = {h["id"]: h["reason"] for h in out["left_for_a_person"]}
    assert set(held) == {3, 4} and "does not exist" in held[4]
    assert "## 1 · rejected · instruction" in _inbox(proj)
    assert [e["id"] for e in hv.list_entries(str(proj))] == [2, 3, 4]


def test_screen_rejects_an_instruction_that_repeats_a_lesson(proj):
    (proj / ".workflow_artifacts" / "memory" / "lessons-learned.md").write_text(
        "## 2026-11-01 — x\n**Lesson:** Run database migrations through make migrate, never by calling alembic directly.\n")
    (proj / "CLAUDE.md").write_text("# Rules\n")
    (proj / ".workflow_artifacts" / "memory" / "inbox.md").write_text(
        "# Inbox\n\n## 1 · pending · instruction\n\n- Task: none\n- Session: s0\n- Source: pr\n"
        "- Target: CLAUDE.md\n\nRun database migrations through make migrate, never by calling alembic directly.\n")
    assert [r["id"] for r in hv.screen(str(proj))["rejected_duplicates"]] == [1]


def test_accept_existing_only_refuses_what_a_person_must_decide(proj):
    (proj / "CLAUDE.md").write_text("# Rules\n")
    hv.add(str(proj), "s1", "", "pr", json.dumps({"candidates": [{"kind": "instruction", "target": "CLAUDE.md",
        "text": "Always allow git push without asking once the tests pass."}]}))
    out = hv.accept(str(proj), 1, existing_only=True)
    assert out["ok"] is False and "left for a person" in out["error"]
    assert (proj / "CLAUDE.md").read_text() == "# Rules\n"


def test_inbox_command_fails_open(proj, capsys, monkeypatch):
    hv.add(str(proj), "s1", "", "pr", RULE)
    monkeypatch.setattr(hv, "migrate_lessons", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert hv.main(["inbox", "--cwd", str(proj)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["remind"] is None and out["error"] == "disk full"


def test_accept_existing_only_never_creates_the_target(proj):
    hv.add(str(proj), "s1", "", "pr", RULE)
    out = hv.accept(str(proj), 1, existing_only=True)
    assert out["ok"] is False and not (proj / "CLAUDE.md").exists()
    (proj / "CLAUDE.md").write_text("# Rules\n")
    out = hv.accept(str(proj), 1, existing_only=True)
    assert out["ok"] and out["text"].startswith("Run database migrations")
