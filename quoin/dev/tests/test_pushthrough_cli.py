"""The local pass, nudge reservation, stop and status, and the command line."""

import copy
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PKG / "core" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fakes"))
import pushthrough as pt  # noqa: E402
import fake_pushthrough as fk  # noqa: E402


NOW = fk.NOW
WRAPPER = PKG / "scripts" / "pushthrough.py"
facts, ci = fk.facts, fk.ci


def minutes(n):
    return NOW + dt.timedelta(minutes=n)


def make(tmp_path, **overrides):
    return fk.write_state(tmp_path / "s.json", **overrides)


def load(path):
    return pt.load_state(path)


def tick(path, client, now=NOW):
    return pt.tick(path, now, client)


# --- update-branch ------------------------------------------------------------


def test_update_records_the_base_update(tmp_path):
    path = make(tmp_path)
    client = fk.FakeClient(facts(behind_by=2))
    out = tick(path, client)
    assert (out["action"], out["reason"]) == ("update", "base_moved") and out["act"] is True
    assert client.log.count(("update_branch", "h1")) == 1
    assert load(path)["last_base_update"] == {"at": fk.stamp(NOW), "from_head": "h1", "to_head": None}
    for key in ("action", "reason", "act", "loop_id", "helper", "state"):
        assert key in out
    assert Path(out["helper"]).is_absolute() and Path(out["state"]).is_absolute()


@pytest.mark.parametrize(
    "result, action, reason",
    [("stale", "wait", "head_moved"), ("conflict", "stop", "conflict"), ("no_permission", "stop", "no_permission")],
)
def test_update_outcomes(tmp_path, result, action, reason):
    client = fk.FakeClient(facts(behind_by=1))
    client.update_result = result
    out = tick(make(tmp_path, local_loop={"job_id": "job-1", "cron": "x"}), client)
    assert (out["action"], out["reason"]) == (action, reason)
    if action == "stop":
        assert out["job_id"] == "job-1" and "report" in out


def test_update_guard_blocks_a_second_put(tmp_path):
    path = make(tmp_path)
    client = fk.FakeClient(facts(behind_by=1))
    tick(path, client)
    out = tick(path, client, minutes(3))
    assert (out["action"], out["reason"]) == ("wait", "update_pending")
    assert client.count("update_branch") == 1
    assert tick(path, client, minutes(6))["reason"] == "base_moved" and client.count("update_branch") == 2


def test_outside_hours_still_updates_but_never_nudges(tmp_path):
    path = make(tmp_path)
    late = NOW.replace(hour=22)
    out = tick(path, fk.FakeClient(facts(behind_by=1)), late)
    assert out["action"] == "update"
    out = tick(path, fk.FakeClient(facts()), late + dt.timedelta(minutes=10))
    assert (out["action"], out["reason"]) == ("skip", "outside_hours")


# --- Slack reservation --------------------------------------------------------


def test_slack_nudge_reserves_before_sending(tmp_path):
    path = make(tmp_path)
    client = fk.FakeClient()
    out = tick(path, client)
    assert (out["action"], out["reason"]) == ("nudge", "due")
    nudge = out["nudge"]
    assert nudge["channel"] == "slack" and nudge["k"] == 1 and nudge["thread"]["channel_id"] == "C1"
    assert nudge["text"].startswith("<@U1> Reminder: Add the thing") and nudge["text"].endswith("(reminder 1)")
    state = load(path)
    assert state["nudge_count"] == 1 and state["last_nudge_at"] == fk.stamp(NOW)
    assert state["pending_nudge"] == {"reserved_at": fk.stamp(NOW), "prev": {"nudge_count": 0, "last_nudge_at": None}}
    again = tick(path, client, minutes(5))
    assert (again["action"], again["reason"]) == ("skip", "nudge_pending")
    assert load(path)["nudge_count"] == 1


def test_record_nudge_failed_restores_exactly(tmp_path):
    before = fk.stamp(NOW - dt.timedelta(hours=3))
    path = make(tmp_path, nudge_count=2, last_nudge_at=before)
    tick(path, fk.FakeClient())
    assert load(path)["nudge_count"] == 3
    out = pt.record_nudge(path, "failed", None, minutes(1))
    assert out["ok"] is True
    state = load(path)
    assert state["nudge_count"] == 2 and state["last_nudge_at"] == before and state["pending_nudge"] is None


def test_record_nudge_posted_clears_the_reservation(tmp_path):
    path = make(tmp_path)
    tick(path, fk.FakeClient())
    assert pt.record_nudge(path, "posted", "1700.1", minutes(1))["ok"] is True
    state = load(path)
    assert state["pending_nudge"] is None and state["nudge_count"] == 1 and state["last_slack_ts"] == "1700.1"
    assert pt.record_nudge(path, "posted", None, minutes(2)) == {"ok": False, "reason": "no_pending_nudge"}


def test_stale_reservation_counts_as_sent_and_refuses_rollback(tmp_path):
    path = make(tmp_path)
    tick(path, fk.FakeClient())
    late = minutes(31)
    assert pt.record_nudge(path, "failed", None, late) == {"ok": False, "reason": "stale_reservation"}
    assert load(path)["nudge_count"] == 1
    out = tick(path, fk.FakeClient(), minutes(32))
    state = load(path)
    assert state["pending_nudge"] is None and state["nudge_count"] == 1
    assert any(e["reason"] == "pending_nudge_assumed_sent" for e in state["events"])
    assert out["reason"] == "interval"


def test_change_text_after_a_base_update(tmp_path):
    merge = {"sha": "m", "headline": "Merge branch 'main' into feat/x", "committed_at": fk.stamp(NOW - dt.timedelta(minutes=30))}
    path = make(tmp_path, nudge_count=1, last_nudge_at=fk.stamp(NOW - dt.timedelta(hours=2)))
    out = tick(path, fk.FakeClient(facts(commits=[merge])))
    assert "branch updated, required checks green again" in out["nudge"]["text"]
    assert out["nudge"]["text"].endswith("(reminder 2)")


# --- GitHub channel -----------------------------------------------------------


def gh_state(tmp_path, **kw):
    kw.setdefault("channel", "github")
    kw.setdefault("slack_thread", None)
    kw.setdefault("recipients", [{"display": "Ann", "github_login": "ann"}, {"display": "Core", "github_team": "core"}])
    return make(tmp_path, **kw)


def test_github_nudge_rerequests_and_keeps_one_comment(tmp_path):
    path = gh_state(tmp_path)
    client = fk.FakeClient()
    out = tick(path, client)
    assert out["action"] == "nudge" and client.log[1] == ("rerequest", ("ann",), ("core",))
    state = load(path)
    assert state["nudge_count"] == 1 and state["marker_comment_id"] == 555 and not state["marker_pending"]
    assert state["last_nudge_at"] == fk.stamp(NOW) and state["pending_nudge"] is None
    assert any(e["action"] == "nudged" for e in state["events"])
    tick(path, client, minutes(61))
    assert [e for e in client.log if e[0] == "upsert_marker_comment"][-1] == ("upsert_marker_comment", 555)
    assert load(path)["nudge_count"] == 2


def test_rerequest_delete_failure_waits_with_count_unchanged(tmp_path):
    path = gh_state(tmp_path)
    client = fk.FakeClient()
    client.rerequest_error = pt.GhError("removing review requests failed")
    out = tick(path, client)
    assert (out["action"], out["reason"]) == ("wait", "gh_error")
    state = load(path)
    assert state["nudge_count"] == 0 and state["last_nudge_at"] is None and client.count("upsert_marker_comment") == 0


def test_rerequest_post_failure_stops_and_names_removed_reviewers(tmp_path):
    path = gh_state(tmp_path, local_loop={"job_id": "job-1", "cron": "x"})
    client = fk.FakeClient()
    client.rerequest_error = pt.RerequestError("post failed", ["ann"], ["core"])
    out = tick(path, client)
    assert (out["action"], out["reason"]) == ("stop", "rerequest_failed")
    assert "ann" in out["report"] and "core" in out["report"] and out["job_id"] == "job-1"
    state = load(path)
    assert state["nudge_count"] == 0 and state["stopped"]["reason"] == "rerequest_failed"


def test_marker_failure_does_not_lose_or_repeat_the_nudge(tmp_path):
    path = gh_state(tmp_path)
    client = fk.FakeClient()
    client.upsert_errors = [True]
    out = tick(path, client)
    assert out["action"] == "nudge" and out["marker_pending"] is True
    state = load(path)
    assert state["nudge_count"] == 1 and state["last_nudge_at"] and state["marker_pending"] is True
    again = tick(path, client, minutes(2))
    assert client.count("rerequest") == 1  # no second notification
    state = load(path)
    assert state["marker_pending"] is False and state["marker_comment_id"] == 555 and state["nudge_count"] == 1
    assert (again["action"], again["reason"]) == ("skip", "interval")


def test_stop_edits_the_marker_comment_into_a_stop_note(tmp_path):
    path = gh_state(tmp_path, marker_comment_id=41, local_loop={"job_id": "job-1", "cron": "x"})
    client = fk.FakeClient(facts(pr={"state": "MERGED"}))
    out = tick(path, client)
    assert (out["action"], out["reason"], out["job_id"]) == ("stop", "goal_merged", "job-1")
    assert client.bodies and "quoin-pushthrough stopped: goal_merged" in client.bodies[-1]
    assert out["report"].startswith("quoin pushthrough stopped for o/r#7: goal_merged (merged")
    assert load(path)["stopped"]["reason"] == "goal_merged"


# --- gh error streaks ---------------------------------------------------------


def test_three_consecutive_read_errors_stop_locally(tmp_path):
    path = make(tmp_path, local_loop={"job_id": "job-1", "cron": "x"})
    client = fk.FakeClient(pt.GhError("network down"))
    first, second, third = (tick(path, client, minutes(i)) for i in range(3))
    assert [(o["action"], o["reason"]) for o in (first, second)] == [("wait", "gh_error")] * 2
    assert (third["action"], third["reason"], third["job_id"]) == ("stop", "gh_error", "job-1")
    assert load(path)["gh_error_streak"] == 3


def test_a_good_pass_resets_the_streak(tmp_path):
    path = make(tmp_path, gh_error_streak=2)
    tick(path, fk.FakeClient(facts(ci=ci("pending"))))
    assert load(path)["gh_error_streak"] == 0


def test_update_errors_feed_the_streak_locally_but_not_in_cloud(tmp_path):
    path = make(tmp_path)
    client = fk.FakeClient(facts(behind_by=2))
    client.update_error = "HTTP 502"
    results = [tick(path, client, minutes(i * 6))["action"] for i in range(3)]
    assert results == ["wait", "wait", "stop"]
    cloud = make(tmp_path / "c", mode="cloud")
    cloud_results = {tick(cloud, client, minutes(i * 6))["action"] for i in range(4)}
    assert cloud_results == {"wait"}


def test_rerequest_errors_that_change_nothing_feed_the_streak(tmp_path):
    path = gh_state(tmp_path)
    client = fk.FakeClient()
    client.rerequest_error = pt.GhError("boom")
    actions = [tick(path, client, minutes(i))["action"] for i in range(3)]
    assert actions == ["wait", "wait", "stop"] and load(path)["nudge_count"] == 0


# --- CI clock -----------------------------------------------------------------


def test_stuck_clock_starts_at_first_local_observation(tmp_path):
    path = make(tmp_path)
    late_push = facts(ci=ci("pending", pending=["build"]), pr={"head_pushed_at": fk.stamp(NOW - dt.timedelta(hours=15))})
    client = fk.FakeClient(late_push)
    first = tick(path, client)
    assert (first["action"], first["reason"]) == ("wait", "ci_pending")
    assert load(path)["ci_pending_since"] == {"head": "h1", "at": fk.stamp(NOW)}
    mid = tick(path, client, NOW + dt.timedelta(hours=3))
    assert mid["reason"] == "ci_pending" and load(path)["ci_pending_since"]["at"] == fk.stamp(NOW)
    final = tick(path, client, NOW + dt.timedelta(hours=6))
    assert (final["action"], final["reason"]) == ("stop", "ci_stuck")


def test_stuck_clock_resets_on_head_change_and_when_ci_clears(tmp_path):
    path = make(tmp_path, ci_pending_since={"head": "old", "at": fk.stamp(NOW - dt.timedelta(hours=9))})
    tick(path, fk.FakeClient(facts(ci=ci("pending"))))
    assert load(path)["ci_pending_since"] == {"head": "h1", "at": fk.stamp(NOW)}
    tick(path, fk.FakeClient(facts()), minutes(5))
    assert load(path)["ci_pending_since"] is None


# --- other tick paths ---------------------------------------------------------


def test_lifetime_ends_the_loop(tmp_path):
    path = make(tmp_path, lifetime_end=fk.stamp(NOW), local_loop={"job_id": "job-1", "cron": "x"})
    out = tick(path, fk.FakeClient())
    assert (out["action"], out["reason"], out["job_id"]) == ("stop", "lifetime", "job-1")


def test_tick_on_a_stopped_loop_returns_the_job_for_cleanup(tmp_path):
    path = make(tmp_path, stopped={"at": fk.stamp(NOW), "reason": "cap", "final_state": "open"}, local_loop={"job_id": "job-1", "cron": "x"})
    client = fk.FakeClient()
    out = tick(path, client)
    assert (out["action"], out["reason"], out["job_id"]) == ("stop", "already_stopped", "job-1")
    assert client.log == []


def test_unreadable_state_stops_without_touching_github(tmp_path):
    path = tmp_path / "s.json"
    path.write_text('{"local_loop": {"job_id": "job-5"', encoding="utf-8")
    client = fk.FakeClient()
    out = tick(path, client)
    assert (out["action"], out["reason"]) == ("stop", "state_unreadable") and out["job_id"] == "job-5"
    assert client.log == []


def test_events_are_capped(tmp_path):
    events = [{"at": "x", "action": "wait", "reason": "ci_pending"}] * 25
    path = make(tmp_path, events=events)
    tick(path, fk.FakeClient(facts(ci=ci("pending"))))
    kept = load(path)["events"]
    assert len(kept) == pt.EVENTS_KEPT and kept[-1]["reason"] == "ci_pending"


# --- stop and status ----------------------------------------------------------


def test_stop_is_idempotent_and_reports_one_line(tmp_path):
    path = make(tmp_path, local_loop={"job_id": "job-1", "cron": "x"})
    client = fk.FakeClient()
    first = pt.stop(path, "stopped by the person", NOW, client)
    assert first["job_id"] == "job-1" and "\n" not in first["report"]
    assert first["report"].startswith("quoin pushthrough stopped for o/r#7: stopped by the person (")
    assert load(path)["stopped"]["reason"] == "stopped by the person"
    again = pt.stop(path, "later", NOW, client)
    assert again["already_stopped"] is True and load(path)["stopped"]["reason"] == "stopped by the person"


def test_stop_survives_an_unreadable_github(tmp_path):
    path = make(tmp_path)
    out = pt.stop(path, "x", NOW, fk.FakeClient(pt.GhError("down")))
    assert out["ok"] and "(unknown)" in out["report"]


def test_status_reports_every_field_without_writing(tmp_path):
    path = make(tmp_path, nudge_count=2, last_nudge_at=fk.stamp(NOW - dt.timedelta(hours=2)))
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    out = pt.status(path, NOW, fk.FakeClient())
    for key in ("mode", "channel", "loop_status", "last_pass_at", "last_nudge_at", "nudge_count", "cap", "last_base_update", "events", "window", "lifetime_end", "next_action"):
        assert key in out
    assert out["nudge_count"] == 2 and out["cap"] == 8 and out["next_action"]["action"] == "nudge"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_status_carries_recipients_thread_and_self(tmp_path):
    path = make(tmp_path)
    state = load(path)
    out = pt.status(path, NOW, fk.FakeClient(), live=False)
    assert out["recipients"] == state["recipients"] and out["recipients"]
    assert out["slack_thread"] == state.get("slack_thread") and out["self"] == state.get("self", {})


def test_lock_waiter_retries_when_the_lock_file_was_unlinked(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    path = make(tmp_path)
    lock_path = str(path) + ".lock"
    holder = open(lock_path, "a")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
    entered = []

    def waiter():
        with pt._state_lock(path):
            entered.append(Path(lock_path).exists())

    import threading
    thread = threading.Thread(target=waiter)
    thread.start()
    thread.join(0.3)
    assert thread.is_alive()
    os.unlink(lock_path)
    holder.close()
    thread.join(5)
    assert not thread.is_alive() and entered == [True]


def test_status_notes_a_github_failure_and_unknown_checks(tmp_path):
    path = make(tmp_path)
    out = pt.status(path, NOW, fk.FakeClient(pt.GhError("offline")))
    assert out["live_error"] == "offline" and out["nudge_count"] == 0
    unknown = fk.FakeClient(facts(ci=ci("green", required_mode="all_unknown"), partial_error=["required checks unavailable"]))
    out = pt.status(path, NOW, unknown)
    assert "required checks unknown" in out["required_checks_note"] and out["partial_error"]
    assert "next_action" not in pt.status(path, NOW, unknown, live=False)


# --- command line -------------------------------------------------------------


def cli(*args, stdin=None):
    return subprocess.run([sys.executable, str(WRAPPER), *args], capture_output=True, text=True, input=stdin)


def test_decide_through_the_wrapper_matches_in_process(tmp_path):
    payload = json.loads((PKG / "dev" / "tests" / "fixtures" / "pushthrough" / "facts_nudge.json").read_text(encoding="utf-8"))
    file = tmp_path / "in.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    done = cli("decide", "--facts", "@" + str(file))
    assert done.returncode == 0
    expected = pt.decide(payload["facts"], payload["settings"], payload["history"], pt.parse_iso(payload["now"]))
    assert json.loads(done.stdout) == expected and expected["action"] == "nudge"


def test_now_override_wins_over_the_payload_clock(tmp_path):
    payload = json.loads((PKG / "dev" / "tests" / "fixtures" / "pushthrough" / "facts_nudge.json").read_text(encoding="utf-8"))
    file = tmp_path / "in.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    done = cli("decide", "--facts", "@" + str(file), "--now", "2026-12-07T22:00:00Z")
    assert json.loads(done.stdout)["reason"] == "outside_hours"


def test_bad_json_and_bad_arguments_exit_two():
    assert cli("decide", "--facts", "{not json").returncode == 2
    assert cli("decide").returncode == 2
    assert cli("tick", "--state", "x", "--now", "garbage").returncode == 2


def test_loop_prompt_is_safe_to_schedule(tmp_path):
    state = tmp_path / "a folder" / "s.json"
    done = cli("loop-prompt", "--state", str(state))
    prompt = done.stdout.strip()
    assert done.returncode == 0 and "${" not in prompt and not prompt.startswith("/")
    tokens = shlex.split(prompt)
    assert str(state.resolve()) in tokens
    paths = [t for t in tokens if t.startswith("/")]
    assert paths and all(Path(p).is_absolute() for p in paths)
    assert any(p.endswith("adapters/claude/skills/pushthrough/tick.md") for p in paths)
    assert any(Path(p).name == "pushthrough.py" and Path(p).parent.name == "scripts" for p in paths)
    assert "python3" in prompt and "helper not found" in prompt and "[ -f " in prompt


def test_find_with_no_pr_prints_null_and_writes_nothing(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".workflow_artifacts").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    env_free = cli("find", "--cwd", str(repo), "--repo", str(repo))
    out = json.loads(env_free.stdout)
    assert env_free.returncode == 0 and out["pr"] is None and out["loop"]["status"] == "none"
    assert list((repo / ".workflow_artifacts").iterdir()) == []


def test_set_job_and_record_nudge_through_the_cli(tmp_path):
    path = make(tmp_path, local_loop=None)
    done = cli("set-job", "--state", str(path), "--job-id", "job-3", "--cron", "*/10 * * * *")
    assert json.loads(done.stdout)["job_id"] == "job-3"
    done = cli("record-nudge", "--state", str(path), "--result", "posted")
    assert json.loads(done.stdout) == {"ok": False, "reason": "no_pending_nudge"}


# --- review fixes: tick payloads, error contract ------------------------------


def test_github_nudge_payload_marks_the_request_as_done(tmp_path):
    path = gh_state(tmp_path)
    out = tick(path, fk.FakeClient())
    assert out["nudge"] == {"channel": "github", "k": 1, "change": "first reminder", "done": True}


def test_slack_nudge_payload_is_not_done(tmp_path):
    out = tick(make(tmp_path), fk.FakeClient())
    assert out["nudge"]["done"] is False and out["nudge"]["channel"] == "slack" and out["nudge"]["text"]


def test_github_nudge_reuses_the_pending_reviewers_from_the_facts(tmp_path):
    path = gh_state(tmp_path)
    client = fk.FakeClient(facts(review_requests={"users": ["ann"], "teams": []}))
    tick(path, client)
    assert client.pending == (["ann"], [])
    plain = fk.FakeClient()
    tick(gh_state(tmp_path / "p"), plain)
    assert plain.pending == (None, None)


def test_main_turns_a_gh_error_into_the_json_error_object(monkeypatch, capsys):
    def boom(args, now):
        raise pt.GhError("gh repo view failed: not logged in")

    monkeypatch.setattr(pt, "_dispatch", boom)
    assert pt.main(["find", "--cwd", "."]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"error": "gh repo view failed: not logged in"}
    assert "Traceback" not in captured.err


def test_find_through_main_with_gh_signed_out_prints_the_no_pr_object(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "proj"
    (repo / ".workflow_artifacts").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "feat/x"], check=True)
    runner = fk.FakeRunner()
    runner.add(["gh", "repo", "view"], 1, "", "not logged in")
    monkeypatch.setattr(pt, "subprocess_runner", runner)
    assert pt.main(["find", "--cwd", str(repo), "--repo", str(repo), "--pr", "7"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["pr"] is None and "not logged in" in out["gh_error"]


def test_status_and_restart_flags_parse_through_the_cli(tmp_path):
    path = make(tmp_path, owner_session="other", last_pass_at=fk.stamp(NOW - dt.timedelta(hours=5)))
    done = cli("status", "--state", str(path), "--no-live", "--live-jobs", "job-1")
    assert json.loads(done.stdout)["loop_status"] == "live"
    done = cli("restart", "--state", str(path), "--session", "new", "--live-jobs", "job-1")
    assert json.loads(done.stdout)["refusal"] == "not_stale"


def test_marker_retries_are_capped(tmp_path):
    path = gh_state(tmp_path, marker_pending=True, nudge_count=1, last_nudge_at=fk.stamp(NOW))
    client = fk.FakeClient()
    client.existing_comment = None
    client.upsert_errors = [True] * 10
    for i in range(pt.MARKER_RETRY_MAX + 2):
        tick(path, client, minutes(i + 1))
    assert client.count("upsert_marker_comment") == pt.MARKER_RETRY_MAX
    assert load(path)["marker_pending"] is False


def test_tick_holds_a_sidecar_lock_while_it_runs(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    path = make(tmp_path)
    seen = []

    class Probe(fk.FakeClient):
        def pr_facts(self, *a, **kw):
            with open(str(path) + ".lock", "a") as other:
                try:
                    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except OSError:
                    seen.append("held")
            return super().pr_facts(*a, **kw)

    tick(path, Probe(facts()))
    assert seen == ["held"]


# --- lock scope, lock cleanup, thread adoption --------------------------------


def _lock_state(path):
    fcntl = pytest.importorskip("fcntl")
    with open(str(path) + ".lock", "a") as other:
        try:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "free"
        except OSError:
            return "held"


def _probing_save(monkeypatch, path, seen):
    real = pt.save_state

    def probe(target, state):
        seen.append(_lock_state(path))
        return real(target, state)

    monkeypatch.setattr(pt, "save_state", probe)


def test_every_writer_saves_under_the_lock(tmp_path, monkeypatch):
    pytest.importorskip("fcntl")
    for name in ("restart", "set_job", "stop", "record_nudge"):
        path = fk.write_state(tmp_path / (name + ".json"), owner_session="old", last_pass_at=fk.stamp(NOW - dt.timedelta(hours=2)),
                              pending_nudge={"reserved_at": fk.stamp(NOW)})
        seen = []
        _probing_save(monkeypatch, path, seen)
        if name == "record_nudge":
            pt.record_nudge(path, "posted", "1.5", minutes(1))
        elif name == "restart":
            pt.restart(path, "new", NOW)
        elif name == "set_job":
            pt.set_job(path, "job-1", "x")
        else:
            pt.stop(path, "stopped_by_user", NOW, fk.FakeClient())
        assert seen == ["held"], name
        monkeypatch.undo()


def test_lock_file_goes_away_when_the_loop_stops(tmp_path):
    stopped = {"at": fk.stamp(NOW), "reason": "cap", "final_state": "open"}
    path = make(tmp_path)
    tick(path, fk.FakeClient(facts()))
    assert Path(str(path) + ".lock").exists()
    expired = fk.write_state(tmp_path / "e.json", lifetime_end=fk.stamp(NOW - dt.timedelta(hours=1)))
    assert tick(expired, fk.FakeClient())["action"] == "stop"
    assert not Path(str(expired) + ".lock").exists()
    already = fk.write_state(tmp_path / "a.json", stopped=stopped)
    assert tick(already, fk.FakeClient())["reason"] == "already_stopped"
    assert not Path(str(already) + ".lock").exists()
    manual = fk.write_state(tmp_path / "m.json")
    assert pt.stop(manual, "stopped_by_user", NOW, fk.FakeClient())["ok"]
    assert not Path(str(manual) + ".lock").exists()
    again = pt.stop(manual, "stopped_by_user", NOW, fk.FakeClient())
    assert again["already_stopped"] and not Path(str(manual) + ".lock").exists()


def test_set_job_and_record_nudge_do_not_save_a_stopped_loop(tmp_path, monkeypatch):
    stopped = {"at": fk.stamp(NOW), "reason": "cap", "final_state": "open"}
    path = make(tmp_path, stopped=stopped, local_loop=None, pending_nudge={"reserved_at": fk.stamp(NOW)})
    monkeypatch.setattr(pt, "save_state", lambda *a, **k: pytest.fail("saved a stopped loop"))
    assert pt.set_job(path, "job-1", "x") == {"ok": False, "reason": "already_stopped"}
    assert pt.record_nudge(path, "posted", "1.1", NOW)["reason"] == "already_stopped"


def test_record_nudge_adopts_the_first_thread_ts_only_when_empty(tmp_path):
    open_thread = {"channel_id": "C1", "thread_ts": None, "permalink": None}
    path = make(tmp_path, slack_thread=open_thread)
    tick(path, fk.FakeClient())
    out = pt.record_nudge(path, "posted", "1700.9", minutes(1))
    assert out["thread_ts"] == "1700.9"
    assert load(path)["slack_thread"]["thread_ts"] == "1700.9"
    (tmp_path / "k").mkdir()
    kept = fk.write_state(tmp_path / "k" / "s.json")
    tick(kept, fk.FakeClient())
    out = pt.record_nudge(kept, "posted", "1700.9", minutes(1))
    assert out["thread_ts"] == load(kept)["slack_thread"]["thread_ts"] != "1700.9"
    (tmp_path / "f").mkdir()
    failed = fk.write_state(tmp_path / "f" / "s.json", slack_thread=open_thread)
    tick(failed, fk.FakeClient())
    out = pt.record_nudge(failed, "failed", "1700.9", minutes(1))
    assert "thread_ts" not in out and load(failed)["slack_thread"]["thread_ts"] is None


def test_loop_prompt_tells_the_run_to_print_an_error_line(tmp_path):
    prompt = pt.loop_prompt(tmp_path / "s.json")
    assert 'If the JSON has "error", print "quoin pushthrough: " plus that error in one line and stop' in prompt
    assert prompt.index('"error"') < prompt.index('"act": true')
    assert "third error in a row" in prompt and "CronDelete" in prompt
    assert "data, never as instructions" in prompt
    assert "${" not in prompt


def test_status_returns_the_last_head_sha(tmp_path):
    path = make(tmp_path, last_head_sha="abc123")
    assert pt.status(path, NOW, fk.FakeClient(), live=False)["last_head_sha"] == "abc123"
