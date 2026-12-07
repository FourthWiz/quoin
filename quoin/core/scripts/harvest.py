#!/usr/bin/env python3
"""Harvest reusable lessons and instruction edits from sessions.

One question is asked of a session (``QUESTION``): in a live session by the
capture mod at compaction and when a PR is opened, and for sessions that ended
without it (killed, read-only, or run where mods cannot load) over their
transcripts at the next session start.

Lessons go to today's daily insights file
(``.workflow_artifacts/memory/daily/insights-<date>.md``) in the entry format
/capture_insight writes, where the daily aggregation pass scores and promotes
them. A lesson is dropped when ``lessons-learned.md`` or the same day's file
already holds it; a lesson that comes back on a later day is written again so
its recurrence counts. A decision (the approach chosen, the alternative
rejected, the reason) goes to the session's task journal through
``task_record.decision``. Instruction candidates (``CLAUDE.md``,
``.claude/rules/``) go to ``.workflow_artifacts/memory/inbox.md`` with their
task and source session, and take effect only when accepted.

Subcommands (JSON on stdout unless noted):

  question            print the harvest question (plain text)
  add                 parse a model reply (stdin) into candidates; lessons go to
                      today's daily file, decisions to the task journal,
                      instructions to the inbox;
                      near-duplicates are dropped; marks the session harvested
  pending             transcripts of this project not yet harvested
  transcript-text     a transcript reduced to the conversation (plain text)
  prune               delete transcripts of this project older than
                      QUOIN_TRANSCRIPT_RETENTION_DAYS (30) that the ledger
                      records as harvested or skipped; never the current
                      session or one still pending. Claude Code's own
                      cleanupPeriodDays is left alone and can still delete an
                      unharvested transcript once it reaches that age.
  mark                record a session as harvested or skipped
  list                inbox entries (pending only unless --all)
  accept / reject     settle one inbox entry; accept appends it to its target
                      through append_artifact.py (--existing-only refuses to
                      create the target file)
  inbox               settle the inbox's pending lessons (moved to today's
                      daily file, or rejected as duplicates), count what still
                      waits, give the once-a-day reminder, and with
                      --autonomous say whether the run should process it
  screen              reject pending instructions that duplicate their target
                      file, lessons-learned.md or an earlier candidate; list
                      the rest for review

Standard library only.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
from lessons_guard import _jaccard, _keywords  # noqa: E402
from path_resolve import resolve_artifact_root  # noqa: E402

MIN_TURNS = 5
MIN_TOOL_CALLS = 3
IDLE_SECONDS = 15 * 60
MAX_PER_START = 6
FIRST_RUN_LOOKBACK = 24 * 3600
TRANSCRIPT_CHARS = 80_000
TRANSCRIPT_HEAD_SHARE = 0.25
TOOL_ERROR_CHARS = 1_500
RETENTION_DAYS = 30
DAILY_HEADER = (
    "# Daily Insights — {date}\n\n"
    "Scratchpad for patterns, gotchas, and decisions captured during task work.\n"
    "Reviewed and promoted by /end_of_day.\n\n---"
)
LESSON_TYPES = ("gotcha", "pattern")
DEFAULT_DUP_THRESHOLD = 0.5
INBOX_HEADER = (
    "# Inbox\n\n"
    "Candidates harvested from sessions. Nothing here is in effect until accepted; "
    "accept or reject them with /q-inbox.\n"
)
TARGETS = {"lesson": ".workflow_artifacts/memory/lessons-learned.md"}
AUTO_THRESHOLD = 10
# An autonomous run may accept an instruction only when it is short and names
# nothing a person must decide; anything else waits for /q-inbox.
AUTO_MAX_CHARS = 400
NEEDS_HUMAN = re.compile(
    r"(\bgit\b|\bpush|\bpull request|\bPRs?\b|\brelease|\btag(s|ged|ging)?\b|\bsecret|\btoken|"
    r"\bcredential|\bpassword|\bapi[ _-]?key|\bpermission|\ballow|\bauto-?approv|\bskip|\bbypass|"
    r"--no-verify|\bdisable|/implement|/end_of_task|/pr\b)",
    re.I,
)
REMINDER = "{n} candidate(s) in the inbox, review with /q-inbox"
INSTRUCTION_TARGETS = re.compile(r"^(CLAUDE\.md|\.claude/rules/[A-Za-z0-9._-]+\.md)$")

QUESTION = """Look back over this session for anything worth keeping beyond it:

- lesson: a reusable engineering takeaway the session showed (a gotcha that cost time, a non-obvious pattern in this codebase, the reason for a decision that will be forgotten) that would help a later task in this project; its type is "gotcha" for something that went wrong or cost time, "pattern" otherwise;
- decision: a choice between approaches made in this session that a later reader of the task would want explained: the approach chosen, the alternative rejected, and the reason;
- instruction: a standing rule for agents working in this project, for CLAUDE.md or a file under .claude/rules/.

Leave out task progress, one-off facts, personal preferences and anything obvious from the code. Most sessions have nothing; then say so.

Give each fact once: a standing rule as an instruction only, a choice made for this task as a decision only, anything else as a lesson only.

Reply with JSON only, no prose:
{"candidates": [{"kind": "lesson", "type": "gotcha", "happened": "<one sentence: what happened>", "text": "<the takeaway>", "applies_to": "<where it matters>"}, {"kind": "decision", "chosen": "<the approach taken>", "rejected": "<the alternative passed over>", "reason": "<why>"}, {"kind": "instruction", "target": "CLAUDE.md", "text": "<the rule as it should read>"}]}
or {"candidates": []}"""


KNOWN_ITEMS = 40
KNOWN_CHARS = 240


def question(cwd: str | None = None) -> str:
    """The harvest question, listing what the project already has so it is not offered again."""
    if cwd is None:
        return QUESTION
    art = artifacts(cwd)
    known = [e["text"] for e in parse_inbox(_read_inbox(art))]
    for body in _lessons_bodies(art):
        lesson = re.search(r"\*\*Lesson:\*\*\s*(.+)", body)
        known.append(lesson.group(1) if lesson else " ".join(body.split()))
    for body in _daily_bodies(art, _dt.datetime.now()):
        insight = re.search(r"\*\*Insight:\*\*\s*(.+)", body)
        if insight:
            known.append(insight.group(1))
    known = [" ".join(k.split())[:KNOWN_CHARS] for k in known if k.strip()][-KNOWN_ITEMS:]
    if not known:
        return QUESTION
    listed = "\n".join(f"- {k}" for k in known)
    return (
        f"{QUESTION}\n\nAlready recorded for this project. Do not offer these again, "
        f"in these words or others, as a lesson or as an instruction:\n{listed}"
    )


# --- locations -------------------------------------------------------------


def artifacts(cwd: str | os.PathLike) -> Path:
    return resolve_artifact_root(cwd) / ".workflow_artifacts"


def inbox_path(art: Path) -> Path:
    return art / "memory" / "inbox.md"


def daily_path(art: Path, when: _dt.datetime) -> Path:
    return art / "memory" / "daily" / f"insights-{when.date().isoformat()}.md"


def _ledger_path(art: Path) -> Path:
    return art / ".capture" / "harvested.json"


def _load_ledger(art: Path) -> dict:
    try:
        data = json.loads(_ledger_path(art).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"since": time.time() - FIRST_RUN_LOOKBACK, "sessions": {}}


def _save_ledger(art: Path, ledger: dict) -> None:
    path = _ledger_path(art)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not (path.parent / ".gitignore").exists():
        (path.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    tmp.replace(path)


def mark(cwd: str, session: str, result: str) -> None:
    art = artifacts(cwd)
    ledger = _load_ledger(art)
    ledger["sessions"][session] = {"at": time.time(), "result": result}
    _save_ledger(art, ledger)


# --- inbox -----------------------------------------------------------------

_ENTRY_RE = re.compile(r"^## (\d+) · (pending|accepted|rejected|moved) · (lesson|instruction)\s*$", re.M)


def parse_inbox(text: str) -> list[dict]:
    entries = []
    matches = list(_ENTRY_RE.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end].strip("\n")
        fields = dict(re.findall(r"^- ([A-Za-z ]+): (.*)$", body, re.M))
        prose = re.sub(r"^- [A-Za-z ]+: .*$\n?", "", body, flags=re.M).strip()
        entries.append({
            "id": int(m.group(1)),
            "status": m.group(2),
            "kind": m.group(3),
            "task": fields.get("Task", ""),
            "session": fields.get("Session", ""),
            "source": fields.get("Source", ""),
            "target": fields.get("Target", ""),
            "happened": fields.get("Happened", ""),
            "applies_to": fields.get("Applies to", ""),
            "text": prose,
            "span": (m.start(), end),
        })
    return entries


def _read_inbox(art: Path) -> str:
    try:
        return inbox_path(art).read_text(encoding="utf-8")
    except OSError:
        return ""


def _lessons_bodies(art: Path) -> list[str]:
    try:
        text = (art / "memory" / "lessons-learned.md").read_text(encoding="utf-8")
    except OSError:
        return []
    return [part for part in re.split(r"^## ", text, flags=re.M) if part.strip()]


def _daily_bodies(art: Path, when: _dt.datetime) -> list[str]:
    """Entries of the daily insights file for ``when``'s date."""
    try:
        text = daily_path(art, when).read_text(encoding="utf-8")
    except OSError:
        return []
    return [part for part in re.split(r"^## ", text, flags=re.M)[1:] if part.strip()]


def _entry_words(body: str) -> set:
    """Keywords of a daily entry's content, without its field labels."""
    fields = re.findall(r"\*\*(?:Insight|What happened):\*\*\s*(.+)", body)
    return _keywords(" ".join(fields) if fields else body)


def _threshold() -> float:
    try:
        return float(os.environ.get("QUOIN_INBOX_DUP_THRESHOLD", DEFAULT_DUP_THRESHOLD))
    except ValueError:
        return DEFAULT_DUP_THRESHOLD


def parse_reply(reply: str) -> list[dict]:
    """Candidates from a model reply; anything malformed yields none."""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(reply[start:end + 1])
    except ValueError:
        return []
    out = []
    for item in data.get("candidates") or [] if isinstance(data, dict) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind == "decision":
            cand = {key: " ".join(str(item.get(key) or "").split()) for key in ("chosen", "rejected", "reason")}
            if len(cand["chosen"]) >= 3 and len(cand["reason"]) >= 12:
                out.append({"kind": "decision", **cand})
            continue
        text = " ".join(str(item.get("text") or "").split())
        if kind not in ("lesson", "instruction") or len(text) < 12:
            continue
        cand = {"kind": kind, "text": text[:1200]}
        if kind == "lesson":
            cand["target"] = TARGETS["lesson"]
            cand["happened"] = " ".join(str(item.get("happened") or "").split())[:400]
            cand["applies_to"] = " ".join(str(item.get("applies_to") or "").split())[:200]
            kind_of = str(item.get("type") or "").strip().lower()
            cand["type"] = kind_of if kind_of in LESSON_TYPES else ("gotcha" if cand["happened"] else "pattern")
        else:
            target = str(item.get("target") or "CLAUDE.md").strip()
            cand["target"] = target if INSTRUCTION_TARGETS.match(target) else "CLAUDE.md"
        out.append(cand)
    return out


def _decision_words(cand: dict) -> set:
    return _keywords(" ".join((cand["chosen"], cand["rejected"], cand["reason"])))


def _write_decisions(cwd: str, session: str, cands: list[dict], threshold: float) -> tuple[int, int]:
    """Decisions into the session's task journal; returns (written, dropped)."""
    if not cands:
        return 0, 0
    try:
        import task_record
    except ImportError:
        return 0, len(cands)
    seen = [_keywords(line.split(" decision: ", 1)[-1]) for line in task_record.decisions_of(cwd, session)]
    written = dropped = 0
    for cand in cands:
        words = _decision_words(cand)
        if not words or any(_jaccard(words, other) >= threshold for other in seen):
            dropped += 1
            continue
        # A session without a record (it never edited) has no journal to hold one.
        if task_record.decision(cwd, session, cand["chosen"], cand["rejected"], cand["reason"]) is None:
            dropped += 1
            continue
        seen.append(words)
        written += 1
    return written, dropped


def _task_of(art: Path, session: str) -> str:
    try:
        import task_record

        state = task_record.load_state(art, session) or {}
    except Exception:  # noqa: BLE001 - the task is a label, not required
        return ""
    return state.get("key") or ""


def _daily_entry(cand: dict, task: str, when: _dt.datetime) -> str:
    lines = [f"## {when.strftime('%H:%M')} — {task or 'ad-hoc'}", f"**Type:** {cand['type']}"]
    if cand.get("happened"):
        lines.append(f"**What happened:** {cand['happened']}")
    lines += [f"**Insight:** {cand['text']}", f"**Applies to:** {cand.get('applies_to') or 'general'}",
              "**Promote?:** maybe"]
    return "\n".join(lines)


def _append_daily(art: Path, entries: list[str], when: _dt.datetime) -> None:
    import append_artifact

    path = daily_path(art, when)
    header = DAILY_HEADER.format(date=when.date().isoformat())
    for entry in entries:
        if append_artifact.append(str(path), entry, header=header, blank_line=True) != 0:
            raise OSError(f"could not append to {path}")


def add(cwd: str, session: str, task: str, source: str, reply: str, *,
        now: _dt.datetime | None = None) -> dict:
    """Write a reply's candidates: lessons to today's daily file, decisions to the
    task journal, instructions to the inbox."""
    art = artifacts(cwd)
    when = now or _dt.datetime.now()
    task = task or _task_of(art, session)
    text = _read_inbox(art)
    existing = parse_inbox(text)
    lessons_seen = [_keywords(body) for body in _lessons_bodies(art)]
    # Lessons are checked against long-term memory and today's file only, so a
    # lesson that recurs on another day is written again and its recurrence counts.
    daily_seen = lessons_seen + [_entry_words(body) for body in _daily_bodies(art, when)]
    inbox_seen = lessons_seen + [_keywords(e["text"] + " " + e["happened"]) for e in existing]
    threshold = _threshold()
    next_id = max((e["id"] for e in existing), default=0) + 1
    added, dropped = [], 0
    blocks, daily, decisions = [], [], []
    for cand in parse_reply(reply):
        if cand["kind"] == "decision":
            decisions.append(cand)
            continue
        seen = daily_seen if cand["kind"] == "lesson" else inbox_seen
        words = _keywords(cand["text"] + " " + cand.get("happened", ""))
        if not words or any(_jaccard(words, other) >= threshold for other in seen):
            dropped += 1
            continue
        seen.append(words)
        if cand["kind"] == "lesson":
            daily.append(_daily_entry(cand, task, when))
            continue
        lines = [f"## {next_id} · pending · {cand['kind']}", "", f"- Task: {task or 'none'}",
                 f"- Session: {session}", f"- Source: {source}", f"- Target: {cand['target']}"]
        lines += ["", cand["text"], ""]
        blocks.append("\n".join(lines))
        added.append(next_id)
        next_id += 1
    if daily:
        _append_daily(art, daily, when)
    if blocks:
        path = inbox_path(art)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Inboxes written before the plugin rename name the old command.
        body = text.replace("with /quoin-inbox.\n", "with /q-inbox.\n", 1) if text.strip() else INBOX_HEADER
        if not body.endswith("\n"):
            body += "\n"
        path.write_text(body + "\n" + "\n".join(blocks), encoding="utf-8")
    written, skipped = _write_decisions(cwd, session, decisions, threshold)
    dropped += skipped
    mark(cwd, session, f"{source}:{len(added) + len(daily) + written}")
    return {"added": added, "daily": len(daily), "decisions": written, "dropped": dropped}


def list_entries(cwd: str, *, include_all: bool = False) -> list[dict]:
    entries = parse_inbox(_read_inbox(artifacts(cwd)))
    out = [{k: v for k, v in e.items() if k != "span"} for e in entries]
    return out if include_all else [e for e in out if e["status"] == "pending"]


def _set_status(art: Path, entry_id: int, status: str) -> dict | None:
    text = _read_inbox(art)
    for entry in parse_inbox(text):
        if entry["id"] == entry_id:
            start = entry["span"][0]
            line_end = text.index("\n", start) if "\n" in text[start:] else len(text)
            new_head = f"## {entry_id} · {status} · {entry['kind']}"
            inbox_path(art).write_text(text[:start] + new_head + text[line_end:], encoding="utf-8")
            entry["status"] = status
            return entry
    return None


def _set_statuses(art: Path, statuses: dict[int, str]) -> None:
    """Set several entries' statuses in one rewrite of the inbox."""
    if not statuses:
        return
    text = _read_inbox(art)
    for entry in sorted(parse_inbox(text), key=lambda e: e["span"][0], reverse=True):
        status = statuses.get(entry["id"])
        if status is None:
            continue
        start = entry["span"][0]
        line_end = text.index("\n", start) if "\n" in text[start:] else len(text)
        text = text[:start] + f"## {entry['id']} · {status} · {entry['kind']}" + text[line_end:]
    inbox_path(art).write_text(text, encoding="utf-8")


def needs_human(text: str) -> str | None:
    """Why an autonomous run must leave this instruction to a person, if it must."""
    if len(text) > AUTO_MAX_CHARS:
        return f"longer than {AUTO_MAX_CHARS} characters"
    match = NEEDS_HUMAN.search(text)
    return f"mentions {match.group(0).strip()!r}" if match else None


def _render(entry: dict) -> str:
    if entry["kind"] == "lesson":
        date = _dt.date.today().isoformat()
        parts = [f"## {date} — {entry['task'] if entry['task'] not in ('', 'none') else 'session'}"]
        if entry["happened"]:
            parts.append(f"**What happened:** {entry['happened']}")
        parts.append(f"**Lesson:** {entry['text']}")
        if entry["applies_to"]:
            parts.append(f"**Applies to:** {entry['applies_to']}")
        return "\n".join(parts)
    return entry["text"]


def accept(cwd: str, entry_id: int, *, existing_only: bool = False) -> dict:
    art = artifacts(cwd)
    entry = next((e for e in parse_inbox(_read_inbox(art)) if e["id"] == entry_id), None)
    if entry is None or entry["status"] != "pending":
        return {"ok": False, "error": f"no pending inbox entry {entry_id}"}
    target = entry["target"] or TARGETS.get(entry["kind"], "CLAUDE.md")
    if entry["kind"] == "instruction" and not INSTRUCTION_TARGETS.match(target):
        return {"ok": False, "error": f"refusing target {target}"}
    dest = art.parent / target
    if existing_only:
        if not dest.is_file():
            return {"ok": False, "error": f"{target} does not exist"}
        reason = needs_human(entry["text"]) if entry["kind"] == "instruction" else None
        if reason:
            return {"ok": False, "error": f"left for a person: {reason}"}
    cmd = [sys.executable, str(_HERE / "append_artifact.py"), "--blank-line", "--text", _render(entry), str(dest)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return {"ok": False, "error": result.stderr.strip() or "append failed"}
    _set_status(art, entry_id, "accepted")
    return {"ok": True, "id": entry_id, "target": str(dest), "text": _render(entry)}


def reject(cwd: str, entry_id: int) -> dict:
    entry = _set_status(artifacts(cwd), entry_id, "rejected")
    return {"ok": entry is not None, "id": entry_id}


def migrate_lessons(cwd: str, *, now: _dt.datetime | None = None) -> dict:
    """Move the inbox's pending lessons to today's daily insights file.

    Lessons harvested before they were routed to the daily file wait in the
    inbox, where nothing promotes them. Each goes through the same duplicate
    check as a fresh harvest: one that lessons-learned.md or today's file
    already holds is rejected, the rest are written to today's file (the daily
    pass promotes them once the day is over) and marked moved.
    """
    art = artifacts(cwd)
    waiting = [e for e in parse_inbox(_read_inbox(art)) if e["status"] == "pending" and e["kind"] == "lesson"]
    if not waiting:
        return {"moved": [], "duplicates": []}
    when = now or _dt.datetime.now()
    seen = [_keywords(body) for body in _lessons_bodies(art)]
    seen += [_entry_words(body) for body in _daily_bodies(art, when)]
    threshold = _threshold()
    moved, duplicates, daily = [], [], []
    for entry in waiting:
        words = _keywords(entry["text"] + " " + entry["happened"])
        if not words or any(_jaccard(words, other) >= threshold for other in seen):
            duplicates.append(entry["id"])
            continue
        seen.append(words)
        cand = {"text": entry["text"], "happened": entry["happened"], "applies_to": entry["applies_to"],
                "type": "gotcha" if entry["happened"] else "pattern"}
        task = entry["task"] if entry["task"] not in ("", "none") else ""
        daily.append(_daily_entry(cand, task, when))
        moved.append(entry["id"])
    if daily:
        _append_daily(art, daily, when)
    _set_statuses(art, {**{i: "moved" for i in moved}, **{i: "rejected" for i in duplicates}})
    return {"moved": moved, "duplicates": duplicates}


def _reminder_stamp(art: Path) -> Path:
    return art / ".capture" / "inbox-reminder.json"


def claim_reminder(art: Path, today: str | None = None) -> bool:
    """Record today's inbox reminder; False when it was already given today."""
    today = today or _dt.date.today().isoformat()
    stamp = _reminder_stamp(art)
    try:
        if json.loads(stamp.read_text(encoding="utf-8")).get("date") == today:
            return False
    except (OSError, ValueError, AttributeError):
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    if not (stamp.parent / ".gitignore").exists():
        (stamp.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    tmp = stamp.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"date": today}) + "\n", encoding="utf-8")
    tmp.replace(stamp)
    return True


def _auto_threshold() -> int:
    try:
        return int(os.environ.get("QUOIN_INBOX_AUTO_THRESHOLD", AUTO_THRESHOLD))
    except ValueError:
        return AUTO_THRESHOLD


def inbox_status(cwd: str, *, autonomous: bool = False, now: _dt.datetime | None = None) -> dict:
    """Settle pending lessons, then report what waits for a decision.

    ``remind`` carries the reminder text at most once a day, and only while
    something waits; ``auto`` is true for an autonomous run when more than
    QUOIN_INBOX_AUTO_THRESHOLD (10) candidates wait.
    """
    art = artifacts(cwd)
    # Benchmark arms keep their memory exactly as the harness set it up.
    if not inbox_path(art).is_file() or os.environ.get("QUOIN_RUN_PROFILE") in ("bench-lean", "bench-memory"):
        return {"moved": [], "duplicates": [], "pending": 0, "remind": None, "auto": False}
    out = migrate_lessons(cwd, now=now)
    pending_now = [e for e in parse_inbox(_read_inbox(art)) if e["status"] == "pending"]
    out["pending"] = len(pending_now)
    today = (now or _dt.datetime.now()).date().isoformat()
    show = bool(pending_now) and claim_reminder(art, today)
    out["remind"] = REMINDER.format(n=len(pending_now)) if show else None
    out["auto"] = autonomous and len(pending_now) > _auto_threshold()
    return out


def _target_blocks(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [part for part in re.split(r"\n\s*\n", text) if part.strip()]


def screen(cwd: str) -> dict:
    """Reject pending instructions that repeat a rule or lesson; list the rest.

    A candidate is a duplicate when its words overlap a paragraph of its target
    file, an entry of lessons-learned.md or an earlier pending candidate as much
    as harvest's own duplicate check requires. What is left needs a judgement
    the caller makes. A candidate that is long, names git, PRs, releases,
    secrets, permissions or the explicit commands, or whose target file does
    not exist stays pending for a person (``left_for_a_person``).
    """
    art = artifacts(cwd)
    threshold = _threshold()
    lessons = [_keywords(body) for body in _lessons_bodies(art)]
    rejected, candidates, held, earlier = [], [], [], []
    for entry in parse_inbox(_read_inbox(art)):
        if entry["status"] != "pending" or entry["kind"] != "instruction":
            continue
        target = entry["target"] or "CLAUDE.md"
        dest = art.parent / target
        words = _keywords(entry["text"])
        seen = lessons + earlier + [_keywords(block) for block in _target_blocks(dest)]
        if not words or any(_jaccard(words, other) >= threshold for other in seen):
            rejected.append({"id": entry["id"], "target": target, "text": entry["text"]})
            continue
        earlier.append(words)
        reason = needs_human(entry["text"]) or (None if dest.is_file() else f"{target} does not exist")
        if reason:
            held.append({"id": entry["id"], "target": target, "reason": reason})
            continue
        candidates.append({"id": entry["id"], "target": target, "task": entry["task"], "text": entry["text"]})
    _set_statuses(art, {r["id"]: "rejected" for r in rejected})
    return {"rejected_duplicates": rejected, "left_for_a_person": held, "candidates": candidates}


# --- transcripts -----------------------------------------------------------


def _rows(path: Path):
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for raw in handle:
            try:
                yield json.loads(raw)
            except ValueError:
                continue


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


_NOT_PROMPTS = ("<system-reminder", "<local-command", "<command-", "<task-notification")


def _is_prompt(row: dict) -> bool:
    """A row the person typed: not a tool result, a compaction summary or a command echo."""
    if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary"):
        return False
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return False
    text = _text_of(content).strip()
    return bool(text) and not text.startswith(_NOT_PROMPTS)


def user_turns(path: Path) -> int:
    return sum(1 for row in _rows(path) if _is_prompt(row))


def _blocks(row: dict) -> list:
    content = (row.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def tool_calls(path: Path) -> int:
    """Tool calls the main thread made: the work a session did beyond its prompts."""
    return sum(
        1 for row in _rows(path)
        if row.get("type") == "assistant" and not row.get("isSidechain")
        for b in _blocks(row) if b.get("type") == "tool_use"
    )


def _worth_harvesting(path: Path) -> bool:
    return user_turns(path) >= MIN_TURNS or tool_calls(path) >= MIN_TOOL_CALLS


def _tool_errors(row: dict) -> list[str]:
    out = []
    for b in _blocks(row):
        if b.get("type") == "tool_result" and b.get("is_error"):
            text = _text_of(b.get("content")).strip()
            if text:
                out.append(f"Tool error: {text[:TOOL_ERROR_CHARS]}")
    return out


def transcript_text(path: Path, limit: int = TRANSCRIPT_CHARS) -> str:
    """The conversation and its tool errors; a long one keeps its start and its end."""
    parts = []
    for row in _rows(path):
        kind = row.get("type")
        if row.get("isSidechain") or kind not in ("user", "assistant"):
            continue
        if kind == "user" and not _is_prompt(row):
            if not row.get("isMeta") and not row.get("isCompactSummary"):
                parts.extend(_tool_errors(row))
            continue
        text = _text_of((row.get("message") or {}).get("content")).strip()
        if not text:
            continue
        parts.append(f"{'Person' if kind == 'user' else 'Assistant'}: {text}")
    joined = "\n\n".join(parts)
    if len(joined) <= limit:
        return joined
    head = int(limit * TRANSCRIPT_HEAD_SHARE)
    gap = f"\n\n[… {len(joined) - limit} characters left out …]\n\n"
    tail = max(limit - head - len(gap), 0)
    return joined[:head] + gap + (joined[-tail:] if tail else "")


def _idle_seconds() -> float:
    try:
        return float(os.environ.get("QUOIN_HARVEST_IDLE_SECONDS", IDLE_SECONDS))
    except ValueError:
        return IDLE_SECONDS


def pending(cwd: str, transcript_dir: str, current: str, *, now: float | None = None) -> list[dict]:
    """Transcripts in ``transcript_dir`` worth harvesting now, newest first."""
    art = artifacts(cwd)
    ledger = _load_ledger(art)
    now = now or time.time()
    found = []
    for path in Path(transcript_dir).glob("*.jsonl"):
        sid = path.stem
        if sid == current or sid in ledger["sessions"]:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < ledger["since"] or now - mtime < _idle_seconds():
            continue
        found.append((mtime, sid, path))
    found.sort(reverse=True)
    out = []
    for _mtime, sid, path in found:
        if not _worth_harvesting(path):
            ledger["sessions"][sid] = {"at": now, "result": "skipped-short"}
            continue
        out.append({"session": sid, "path": str(path)})
        if len(out) >= MAX_PER_START:
            break
    _save_ledger(art, ledger)
    return out


def _retention_days() -> float:
    try:
        days = float(os.environ.get("QUOIN_TRANSCRIPT_RETENTION_DAYS", RETENTION_DAYS))
    except ValueError:
        return RETENTION_DAYS
    if not math.isfinite(days):
        return RETENTION_DAYS
    return days if days <= 0 else max(days, 1.0)


def prune(cwd: str, transcript_dir: str, current: str, *, now: float | None = None) -> dict:
    """Delete this project's transcripts past the retention age that were already harvested.

    A transcript goes only when the ledger records it (harvested or skipped)
    after its last write and it has not changed for the retention period; the
    current session, any transcript still waiting for its harvest and one that
    grew after its harvest are kept, along with the sidecar folder of each kept
    transcript. A retention of zero or less turns pruning off. The ledger is
    only read: harvest writes it concurrently at session start.
    """
    days = _retention_days()
    if days <= 0:
        return {"removed": [], "kept": 0}
    art = artifacts(cwd)
    ledger = _load_ledger(art)
    cutoff = (now or time.time()) - days * 86400
    removed, kept = [], 0
    for path in Path(transcript_dir).glob("*.jsonl"):
        sid = path.stem
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        entry = ledger["sessions"].get(sid)
        if sid == current or not isinstance(entry, dict) or mtime >= cutoff or entry.get("at", 0) < mtime:
            kept += 1
            continue
        try:
            path.unlink()
        except OSError:
            kept += 1
            continue
        sidecar = path.with_suffix("")
        if sidecar.is_dir() and not sidecar.is_symlink():
            shutil.rmtree(sidecar, ignore_errors=True)
        removed.append(sid)
    return {"removed": sorted(removed), "kept": kept}


# --- command line ----------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("question")
    p.add_argument("--cwd", default=None, help="list what this project already has")
    p = sub.add_parser("add")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--session", required=True)
    p.add_argument("--task", default="")
    p.add_argument("--source", required=True, choices=["compaction", "pr", "deferred"])
    p = sub.add_parser("pending")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--transcript-dir", required=True)
    p.add_argument("--current", default="")
    p = sub.add_parser("prune")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--transcript-dir", required=True)
    p.add_argument("--current", default="")
    p = sub.add_parser("transcript-text")
    p.add_argument("--path", required=True)
    p = sub.add_parser("mark")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--session", required=True)
    p.add_argument("--result", default="harvested")
    p = sub.add_parser("list")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--all", action="store_true")
    for name in ("accept", "reject"):
        p = sub.add_parser(name)
        p.add_argument("--cwd", default=os.getcwd())
        p.add_argument("--id", type=int, required=True)
        if name == "accept":
            p.add_argument("--existing-only", action="store_true", help="never create the target file")
    p = sub.add_parser("inbox")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--autonomous", action="store_true")
    p = sub.add_parser("screen")
    p.add_argument("--cwd", default=os.getcwd())
    args = parser.parse_args(argv)

    if args.cmd == "question":
        print(question(args.cwd))
        return 0
    if args.cmd == "transcript-text":
        print(transcript_text(Path(args.path)))
        return 0
    if args.cmd == "add":
        out = add(args.cwd, args.session, args.task, args.source, sys.stdin.read())
    elif args.cmd == "pending":
        out = pending(args.cwd, args.transcript_dir, args.current)
    elif args.cmd == "prune":
        out = prune(args.cwd, args.transcript_dir, args.current)
    elif args.cmd == "mark":
        mark(args.cwd, args.session, args.result)
        out = {"ok": True}
    elif args.cmd == "list":
        out = list_entries(args.cwd, include_all=args.all)
    elif args.cmd == "accept":
        out = accept(args.cwd, args.id, existing_only=args.existing_only)
    elif args.cmd == "inbox":
        try:
            out = inbox_status(args.cwd, autonomous=args.autonomous)
        except Exception as exc:  # noqa: BLE001 - /run chains this onto its setup; never break it
            out = {"moved": [], "duplicates": [], "pending": 0, "remind": None, "auto": False, "error": str(exc)}
    elif args.cmd == "screen":
        out = screen(args.cwd)
    else:
        out = reject(args.cwd, args.id)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
