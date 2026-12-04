"""Time and window handling, the state file, PR discovery, liveness, init and restart."""

import copy
import datetime as dt
import json
import os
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


# --- time primitives ----------------------------------------------------------


def test_parse_iso_forms():
    z = pt.parse_iso("2026-12-07T10:00:00Z")
    assert z == NOW
    assert pt.parse_iso("2026-12-07T12:00:00+02:00") == NOW
    assert pt.parse_iso("2026-12-07T10:00:00") == NOW
    assert pt.parse_iso(None) is None and pt.parse_iso("nonsense") is None
    assert pt.iso(NOW) == "2026-12-07T10:00:00Z"


@pytest.mark.parametrize(
    "spec, days, start, end",
    [
        ("Mon-Fri 09:00-18:00", [1, 2, 3, 4, 5], "09:00", "18:00"),
        ("Mon,Wed,Fri 08:30-17:00", [1, 3, 5], "08:30", "17:00"),
        ("sat-sun 10:00-12:00", [6, 7], "10:00", "12:00"),
        ("MON 9:00-10:00", [1], "09:00", "10:00"),
    ],
)
def test_parse_window_good(spec, days, start, end):
    assert pt.parse_window(spec) == {"days": days, "start": start, "end": end}


@pytest.mark.parametrize("spec", ["", "Mon-Fri", "Funday 09:00-18:00", "Mon-Fri 18:00-09:00", "Mon-Fri 09:00-09:00", "Fri-Mon 09:00-18:00", "Mon 25:00-26:00"])
def test_parse_window_bad(spec):
    with pytest.raises(ValueError):
        pt.parse_window(spec)


def window(**kw):
    base = {"days": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00", "tz": "UTC", "utc_offset_min": 0}
    base.update(kw)
    return base


def utc(day, hh, mm=0):
    return dt.datetime(2026, 12, day, hh, mm, tzinfo=dt.timezone.utc)


def test_in_window_boundaries():
    assert not pt.in_window(utc(7, 8, 59), window())
    assert pt.in_window(utc(7, 9, 0), window())
    assert pt.in_window(utc(7, 17, 59), window())
    assert not pt.in_window(utc(7, 18, 0), window())
    assert not pt.in_window(utc(12, 10), window())  # Saturday


def test_in_window_without_zoneinfo_uses_the_offset(monkeypatch):
    monkeypatch.setattr(pt, "_ZoneInfo", None)
    plus2 = window(tz="UTC+02:00", utc_offset_min=120)
    assert pt.in_window(utc(7, 7, 0), plus2)  # 09:00 local
    assert not pt.in_window(utc(7, 6, 59), plus2)
    assert pt.in_window(utc(7, 15, 59), plus2) and not pt.in_window(utc(7, 16, 0), plus2)
    named = window(tz="Europe/Berlin", utc_offset_min=60)
    assert pt.in_window(utc(7, 8, 0), named)  # DST-blind: stored offset applies


def test_resolve_tz_fixed_offsets_and_missing_zoneinfo(monkeypatch):
    assert pt.resolve_tz("UTC+02:00", NOW) == {"tz": "UTC+02:00", "utc_offset_min": 120, "zoneinfo": False}
    assert pt.resolve_tz("UTC-05:30", NOW)["utc_offset_min"] == -330
    assert pt.resolve_tz("UTC", NOW)["utc_offset_min"] == 0
    monkeypatch.setattr(pt, "_ZoneInfo", None)
    with pytest.raises(ValueError, match="needs Python 3.9"):
        pt.resolve_tz("Europe/Berlin", NOW)
    local = pt.resolve_tz(None, NOW)
    assert local["zoneinfo"] is False and isinstance(local["utc_offset_min"], int)


@pytest.mark.skipif(pt._ZoneInfo is None, reason="zoneinfo needs Python 3.9+")
def test_resolve_tz_named_zone_uses_the_given_clock():
    try:
        winter = pt.resolve_tz("Europe/Berlin", NOW)
    except ValueError:
        pytest.skip("no tz database on this machine")
    assert winter["utc_offset_min"] == 60 and winter["zoneinfo"] is True
    summer = pt.resolve_tz("Europe/Berlin", dt.datetime(2026, 7, 1, 10, tzinfo=dt.timezone.utc))
    assert summer["utc_offset_min"] == 120
    assert pt.in_window(utc(7, 8, 0), window(tz="Europe/Berlin", utc_offset_min=60))  # 09:00 Berlin
    with pytest.raises(ValueError):
        pt.resolve_tz("Not/AZone", NOW)


# --- state file ---------------------------------------------------------------


def test_save_is_atomic_and_leaves_no_temp(tmp_path):
    path = tmp_path / "deep" / "pushthrough.json"
    pt.save_state(path, fk.state_dict())
    assert pt.load_state(path)["loop_id"].startswith("pt-")
    assert [p.name for p in path.parent.iterdir()] == ["pushthrough.json"]


def test_crash_between_write_and_replace_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "pushthrough.json"
    pt.save_state(path, fk.state_dict(nudge_count=1))

    def boom(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr(pt.os, "replace", boom)
    with pytest.raises(OSError):
        pt.save_state(path, fk.state_dict(nudge_count=2))
    assert pt.load_state(path)["nudge_count"] == 1


def test_corrupt_and_wrong_schema_raise(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(pt.StateError):
        pt.load_state(bad)
    bad.write_text(json.dumps({"schema": 99}), encoding="utf-8")
    with pytest.raises(pt.StateError):
        pt.load_state(bad)
    with pytest.raises(pt.StateError):
        pt.load_state(tmp_path / "missing.json")


@pytest.mark.parametrize(
    "ref, default, expected",
    [
        ("https://github.com/o/r/pull/7", None, ("o", "r", 7)),
        ("o/r#7", None, ("o", "r", 7)),
        ("7", "o/r", ("o", "r", 7)),
        ("#7", "o/r", ("o", "r", 7)),
    ],
)
def test_parse_pr_ref(ref, default, expected):
    assert pt.parse_pr_ref(ref, default) == expected


def test_parse_pr_ref_errors():
    with pytest.raises(ValueError):
        pt.parse_pr_ref("7")
    with pytest.raises(ValueError):
        pt.parse_pr_ref("garbage")


def test_state_path_locations(tmp_path):
    assert pt.state_path(tmp_path / "a", "/t/task", "o", "r", 7) == Path("/t/task/pushthrough.json")
    assert pt.state_path(tmp_path / "a", None, "o", "r", 7) == tmp_path / "a" / ".pushthrough" / "o__r__7.json"


# --- discovery, liveness, init --------------------------------------------------


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("QUOIN_ARTIFACT_ROOT", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".workflow_artifacts").mkdir()
    git(root, "init", "-q", "-b", "feat/x")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
    return root


def brief(proj, prs="proj=https://github.com/o/r/pull/7"):
    folder = proj / ".workflow_artifacts" / "feat-x"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "brief.md").write_text(
        "# feat x\n\n- Task: feat/x\n- Status: review\n- Branch: feat/x\n- Sessions: s1\n- Repositories: proj\n- PRs: %s\n" % prs,
        encoding="utf-8",
    )
    return folder


def test_find_uses_the_task_pr_and_reports_no_loop(proj):
    folder = brief(proj)
    out = pt.find(str(proj), str(proj), None, "s1", [], NOW, fk.FakeClient())
    assert out["pr"]["number"] == 7 and out["task"]["key"] == "feat/x"
    assert out["loop"]["status"] == "none" and out["state_path"] == str(folder / "pushthrough.json")


def test_find_basename_mismatch_falls_back_to_gh(proj):
    brief(proj, prs="other=https://github.com/o/r/pull/99")
    client = fk.FakeClient()
    out = pt.find(str(proj), str(proj), None, "s1", [], NOW, client)
    assert out["pr"]["number"] == 7 and client.count("pr_url_for_branch") == 1


def test_find_with_no_pr_creates_nothing(proj):
    class NoPr(fk.FakeClient):
        def pr_url_for_branch(self, branch):
            return None

    before = sorted(p for p in proj.rglob("*") if ".git" not in p.parts)
    out = pt.find(str(proj), str(proj), None, "s1", [], NOW, NoPr())
    assert out["pr"] is None and out["reason"] == "no PR found"
    assert sorted(p for p in proj.rglob("*") if ".git" not in p.parts) == before


def test_find_explicit_ref_without_task_uses_the_hidden_folder(proj):
    out = pt.find(str(proj), str(proj), "o/r#7", None, [], NOW, fk.FakeClient())
    assert out["task"] is None
    assert out["state_path"] == str(proj / ".workflow_artifacts" / ".pushthrough" / "o__r__7.json")


def test_find_gh_lookups_run_in_the_checkout_not_the_process_cwd(proj, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    runner = fk.FakeRunner()
    runner.add(["gh", "repo", "view"], 0, '{"nameWithOwner": "o/r"}')
    runner.add(["gh", "pr", "view", "feat/x"], 0, '{"url": "https://github.com/o/r/pull/7"}')
    client = pt.GhClient(runner, str(proj))
    assert pt.find(str(proj), str(proj), None, None, [], NOW, client)["pr"]["number"] == 7
    assert pt.find(str(proj), str(proj), "7", None, [], NOW, client)["pr"]["number"] == 7
    assert runner.calls and all(call["cwd"] == str(proj) for call in runner.calls)
    assert ["gh", "pr", "view", "feat/x", "--repo", "o/r", "--json", "url"] == runner.matching("gh", "pr", "view")[0]["argv"]


def test_liveness_matrix(proj):
    folder = brief(proj)
    path = folder / "pushthrough.json"

    def status(session="s1", live=(), **overrides):
        fk.write_state(path, **overrides)
        return pt.find(str(proj), str(proj), None, session, list(live), NOW, fk.FakeClient())["loop"]["status"]

    old = fk.stamp(NOW - dt.timedelta(hours=5))
    assert status(live=["job-1"], last_pass_at=old, owner_session="other") == "live"
    assert status(owner_session="other") == "stale"
    assert status(owner_session="s1", last_pass_at=fk.stamp(NOW - dt.timedelta(minutes=31))) == "stale"
    assert status(owner_session="s1", last_pass_at=fk.stamp(NOW - dt.timedelta(minutes=29))) == "live"
    assert status(stopped={"at": old, "reason": "goal_merged", "final_state": "merged"}) == "stopped"


def test_corrupt_state_still_yields_the_job_id(proj):
    folder = brief(proj)
    (folder / "pushthrough.json").write_text('{"loop_id": "x", "local_loop": {"job_id": "job-77", ', encoding="utf-8")
    loop = pt.find(str(proj), str(proj), None, "s1", [], NOW, fk.FakeClient())["loop"]
    assert loop["status"] == "corrupt" and loop["job_id"] == "job-77" and loop["error"]


def do_init(proj, client=None, **kw):
    args = dict(
        pr_ref="o/r#7",
        mode="local",
        channel="slack",
        recipients=[{"display": "Ann", "slack_id": "U1"}, {"display": "Me", "slack_id": "UME"}],
        now=NOW,
        client=client or fk.FakeClient(),
        cwd=str(proj),
        repo_dir=str(proj),
        slack_thread={"channel_id": "C1", "thread_ts": "1.2", "permalink": "https://x"},
        self_slack="UME",
        self_github="me",
        session="s1",
    )
    args.update(kw)
    return pt.init(**args)


def test_init_success_payload_and_state(proj):
    out = do_init(proj, window="Mon,Wed 08:00-12:00", tz="UTC+02:00", cap=3, interval_min=30, lifetime_days=2)
    assert out["ok"] is True
    for key in ("pr", "mode", "channel", "recipients", "thread", "window", "tz", "dst_blind", "cap", "interval_min", "lifetime_end", "state_path", "loop_id", "required_checks_note"):
        assert key in out
    assert out["window"]["days"] == [1, 3] and out["window"]["tz"] == "UTC+02:00" and out["window"]["utc_offset_min"] == 120
    assert out["dst_blind"] is True and out["cap"] == 3 and out["interval_min"] == 30
    assert out["lifetime_end"] == "2026-12-09T10:00:00Z"
    assert [r["display"] for r in out["recipients"]] == ["Ann"]  # the person is not a recipient
    assert out["loop_id"] == "pt-20261207T100000Z-o-r-7"
    assert out["required_checks_note"] is None
    state = pt.load_state(out["state_path"])
    assert state["repo_dir"] == str(proj) and state["owner_session"] == "s1" and state["stopped"] is None


def test_init_notes_unknown_required_checks(proj):
    unknown = fk.facts(ci=fk.ci("green", required_mode="all_unknown"))
    out = do_init(proj, fk.FakeClient(unknown))
    assert "required checks unknown" in out["required_checks_note"]


@pytest.mark.parametrize(
    "client_facts, code",
    [
        (fk.facts(pr={"state": "MERGED"}), "goal_already_met"),
        (fk.facts(pr={"state": "CLOSED"}), "goal_already_met"),
        (fk.facts(pr={"review_decision": "APPROVED"}), "goal_already_met"),
        (fk.facts(pr={"is_draft": True}), "draft"),
        (fk.facts(ci=fk.ci("failing", failing=["build"])), "ci_failing"),
        (pt.GhError("boom"), "gh_error"),
    ],
)
def test_init_refusals_from_pr_state(proj, client_facts, code):
    out = do_init(proj, fk.FakeClient(client_facts))
    assert out["ok"] is False and out["refusal"] == code
    assert not (proj / ".workflow_artifacts" / ".pushthrough").exists()


@pytest.mark.parametrize(
    "kw",
    [
        {"window": "Mon-Fri 18:00-09:00"},
        {"tz": "Not/AZone"},
        {"cap": 0},
        {"interval_min": 0},
        {"lifetime_days": 0},
        {"slack_thread": None},
        {"recipients": []},
        {"recipients": [{"display": "Me", "slack_id": "UME"}]},
    ],
)
def test_init_bad_options(proj, kw):
    out = do_init(proj, **kw)
    assert out["ok"] is False and out["refusal"] == "bad_option"


def test_init_refuses_live_and_stale_loops(proj):
    fk.write_state(proj / ".workflow_artifacts" / ".pushthrough" / "o__r__7.json", owner_session="s1")
    live = do_init(proj)
    assert live["refusal"] == "active_loop"
    stale = do_init(proj, session="other")
    assert stale["refusal"] == "stale_loop" and "restart" in stale["message"]
    assert do_init(proj, session="other", replace=True)["ok"] is True


def test_restart_keeps_counts_and_replaces_the_session(tmp_path):
    path = fk.write_state(tmp_path / "s.json", owner_session="old", nudge_count=3, last_nudge_at=fk.stamp(NOW - dt.timedelta(hours=3)),
                          last_pass_at=fk.stamp(NOW - dt.timedelta(hours=2)), pending_nudge={"reserved_at": fk.stamp(NOW)})
    out = pt.restart(path, "new", NOW)
    assert out["ok"] and out["nudge_count"] == 3
    state = pt.load_state(path)
    assert state["owner_session"] == "new" and state["local_loop"] is None and state["pending_nudge"] is None
    assert state["loop_id"] == fk.state_dict()["loop_id"] and state["last_nudge_at"]


def test_restart_refuses_a_live_loop(tmp_path):
    path = fk.write_state(tmp_path / "s.json", owner_session="s1")
    assert pt.restart(path, "s1", NOW)["refusal"] == "not_stale"
    assert pt.load_state(path)["local_loop"] is not None


def test_set_job_records_the_loop(tmp_path):
    path = fk.write_state(tmp_path / "s.json", local_loop=None)
    pt.set_job(path, "job-9", "*/10 * * * *")
    assert pt.load_state(path)["local_loop"] == {"job_id": "job-9", "cron": "*/10 * * * *"}


# --- discovery failures, liveness inputs, init guards, state hardening ----------


def failing_gh():
    runner = fk.FakeRunner()
    runner.add(["gh", "repo", "view"], 1, "", "gh: To get started with GitHub CLI, please run: gh auth login")
    return pt.GhClient(runner, None)


def test_find_reports_a_failing_repo_lookup_as_no_pr(proj):
    out = pt.find(str(proj), str(proj), None, None, [], NOW, failing_gh())
    assert out["pr"] is None and out["reason"] == "no PR found" and "gh auth login" in out["gh_error"]
    assert out["loop"] == {"status": "none"} and out["state_path"] is None
    assert not (proj / ".workflow_artifacts" / ".pushthrough").exists()


def test_find_with_a_bare_number_and_a_failing_lookup_returns_data(proj):
    out = pt.find(str(proj), str(proj), "7", None, [], NOW, failing_gh())
    assert out["pr"] is None and "gh repo view failed" in out["gh_error"]


def test_init_refuses_no_pr_with_the_gh_error(proj):
    out = do_init(proj, failing_gh(), pr_ref=None)
    assert out["ok"] is False and out["refusal"] == "no_pr" and "gh auth login" in out["gh_error"]


def test_status_and_restart_honour_session_and_live_jobs(tmp_path):
    path = make_state(tmp_path, owner_session="other", last_pass_at=fk.stamp(NOW - dt.timedelta(hours=5)))
    assert pt.status(path, NOW, fk.FakeClient(), live=False)["loop_status"] == "stale"
    assert pt.status(path, NOW, fk.FakeClient(), live=False, live_jobs=["job-1"])["loop_status"] == "live"
    fresh = make_state(tmp_path / "f", owner_session="s1")
    assert pt.status(fresh, NOW, fk.FakeClient(), live=False, session="s1")["loop_status"] == "live"
    assert pt.restart(path, "new", NOW, live_jobs=["job-1"])["refusal"] == "not_stale"
    assert pt.restart(path, "new", NOW, live_jobs=[])["ok"] is True


def make_state(tmp_path, **overrides):
    return fk.write_state(tmp_path / "s.json", **overrides)


def test_github_channel_needs_someone_to_request(proj):
    out = do_init(proj, channel="github", slack_thread=None, recipients=[{"display": "Ann", "slack_id": "U1"}])
    assert out["ok"] is False and out["refusal"] == "bad_option" and "github_login" in out["message"]
    ok = do_init(proj, channel="github", slack_thread=None, recipients=[{"display": "Core", "github_team": "core"}])
    assert ok["ok"] is True


def test_github_channel_needs_a_known_login(proj):
    class NoLogin(fk.FakeClient):
        def viewer_login(self):
            raise pt.GhError("signed out")

    out = do_init(proj, NoLogin(), channel="github", slack_thread=None, self_github=None,
                  recipients=[{"display": "Ann", "github_login": "ann"}])
    assert out["ok"] is False and out["refusal"] == "bad_option" and "login" in out["message"]
    assert do_init(proj, NoLogin(), self_github=None)["ok"] is True  # Slack does not need it


def test_init_validates_slack_ids(proj):
    out = do_init(proj, recipients=[{"display": "Eve", "slack_id": "<!channel>"}])
    assert out["ok"] is False and out["refusal"] == "bad_option" and "Slack id" in out["message"]


def test_init_refuses_slack_recipients_without_a_slack_id(proj):
    out = do_init(proj, recipients=[{"display": "channel"}])
    assert out["ok"] is False and out["refusal"] == "bad_option" and "Slack user id" in out["message"]


@pytest.mark.parametrize(
    "ref",
    ["https://github.com/../r/pull/7", "o/../r#7", "./r#7", "o/r%2e#7", "o/r?x#7", "https://github.com/o/%2e%2e/pull/7"],
)
def test_parse_pr_ref_rejects_odd_owner_and_repo(ref):
    with pytest.raises(ValueError):
        pt.parse_pr_ref(ref)
    with pytest.raises(ValueError):
        pt.parse_pr_ref("7", "o/..")


def test_load_state_rejects_fields_that_could_redirect_writes(tmp_path):
    def attempt(**overrides):
        path = fk.write_state(tmp_path / "s.json", **overrides)
        return pt.load_state(path)

    assert attempt(marker_comment_id=41)["marker_comment_id"] == 41
    bad_pr = dict(fk.state_dict()["pr"], owner="../x")
    for overrides in ({"marker_comment_id": "41/../x"}, {"marker_comment_id": True}, {"pr": bad_pr},
                      {"pr": dict(fk.state_dict()["pr"], number="7")}, {"repo_dir": 5}):
        with pytest.raises(pt.StateError):
            attempt(**overrides)


def test_save_uses_a_private_temp_and_syncs_before_replacing(tmp_path, monkeypatch):
    path = tmp_path / "pushthrough.json"
    stale = tmp_path / "pushthrough.json.tmp"
    stale.write_text("another writer", encoding="utf-8")
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(pt.os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    pt.save_state(path, fk.state_dict())
    assert synced and stale.read_text(encoding="utf-8") == "another writer"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pushthrough.json", "pushthrough.json.tmp"]


def test_a_failed_save_removes_its_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "pushthrough.json"
    monkeypatch.setattr(pt.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        pt.save_state(path, fk.state_dict())
    assert list(tmp_path.iterdir()) == []


def test_load_state_rejects_odd_loop_id_and_slack_thread(tmp_path):
    for overrides in ({"loop_id": "x --> <!-- y"}, {"loop_id": None}, {"slack_thread": "C1"},
                      {"slack_thread": {"channel_id": 5}}):
        with pytest.raises(pt.StateError):
            pt.load_state(fk.write_state(tmp_path / "s.json", **overrides))
    assert pt.load_state(fk.write_state(tmp_path / "s.json", slack_thread=None))["slack_thread"] is None


# --- dry run, restart over a stopped loop, argument typing ---------------------


def test_init_dry_run_writes_nothing_and_still_refuses(proj):
    out = do_init(proj, dry_run=True)
    assert out["ok"] is True and out["dry_run"] is True
    assert not (proj / ".workflow_artifacts" / ".pushthrough").exists()
    assert list((proj / ".workflow_artifacts").rglob("*.lock")) == []
    assert do_init(proj, dry_run=True, channel="mail")["refusal"] == "bad_option"
    assert do_init(proj, fk.FakeClient(fk.facts(pr={"is_draft": True})), dry_run=True)["refusal"] == "draft"
    fk.write_state(proj / ".workflow_artifacts" / ".pushthrough" / "o__r__7.json", owner_session="s1")
    assert do_init(proj, dry_run=True)["refusal"] == "active_loop"


@pytest.mark.parametrize("client_facts, code", [
    (fk.facts(ci=fk.ci("failing", failing=["build"])), "ci_failing"),
    (fk.facts(pr={"state": "MERGED"}), "goal_already_met"),
])
def test_init_dry_run_keeps_the_pr_refusals(proj, client_facts, code):
    assert do_init(proj, fk.FakeClient(client_facts), dry_run=True)["refusal"] == code


def test_a_stopped_loop_needs_replace_and_dry_run_writes_nothing(proj):
    path = proj / ".workflow_artifacts" / ".pushthrough" / "o__r__7.json"
    fk.write_state(path, stopped={"at": fk.stamp(NOW), "reason": "cap", "final_state": "open"})
    before = path.read_text(encoding="utf-8")
    assert do_init(proj)["refusal"] == "stale_loop"
    out = do_init(proj, dry_run=True, replace=True)
    assert out["ok"] is True and path.read_text(encoding="utf-8") == before
    assert do_init(proj, replace=True)["ok"] is True


def test_find_reports_the_stop_reason_of_a_stopped_loop(proj):
    path = proj / ".workflow_artifacts" / ".pushthrough" / "o__r__7.json"
    stopped = {"at": fk.stamp(NOW), "reason": "cap", "final_state": "open"}
    fk.write_state(path, stopped=stopped)
    loop = pt.find(str(proj), str(proj), "o/r#7", "s1", [], NOW, fk.FakeClient())["loop"]
    assert loop["status"] == "stopped" and loop["stopped"] == stopped


def test_init_creates_the_state_folder_before_locking(proj):
    out = do_init(proj)
    assert out["ok"] and (proj / ".workflow_artifacts" / ".pushthrough" / "o__r__7.json.lock").exists()


@pytest.mark.parametrize("key", ["thread_ts", "channel_id", "permalink"])
def test_init_refuses_a_non_string_thread_field(proj, key):
    thread = {"channel_id": "C1", "thread_ts": "1.2", "permalink": "https://x"}
    thread[key] = 1700.5
    assert do_init(proj, slack_thread=thread)["refusal"] == "bad_option"


def test_init_cli_reads_json_arguments_from_files(proj, tmp_path, monkeypatch):
    recipients = tmp_path / "r.json"
    recipients.write_text(json.dumps([{"display": "O'Neil", "slack_id": "U1"}]), encoding="utf-8")
    thread = tmp_path / "t.json"
    thread.write_text(json.dumps({"channel_id": "C1", "thread_ts": "1.2", "permalink": "https://x"}), encoding="utf-8")
    monkeypatch.setattr(pt, "_client_for", lambda *a, **k: fk.FakeClient())
    args = pt._build_parser().parse_args([
        "init", "--pr", "o/r#7", "--mode", "local", "--channel", "slack", "--recipients", "@" + str(recipients),
        "--slack-thread", "@" + str(thread), "--cwd", str(proj), "--repo", str(proj), "--dry-run", "--session", "s1",
    ])
    out = pt._dispatch(args, NOW)
    assert out["ok"] is True and out["dry_run"] is True and out["recipients"][0]["display"] == "O'Neil"
