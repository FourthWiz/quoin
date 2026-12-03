"""The gh-backed client: fact mapping, update-branch, re-request and marker comments."""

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
REPO_DIR = "/work/checkout"

PR_VIEW = {
    "state": "OPEN",
    "isDraft": False,
    "reviewDecision": "",
    "mergeStateStatus": "BLOCKED",
    "mergeable": "MERGEABLE",
    "headRefOid": "abc123",
    "headRefName": "feat/x",
    "baseRefName": "main",
    "title": "Add the thing",
    "url": "https://github.com/o/r/pull/7",
    "number": 7,
    "commits": [
        {"oid": "c1", "messageHeadline": "start", "committedDate": "2026-12-07T08:00:00Z"},
        {"oid": "abc123", "messageHeadline": "Merge branch 'main' into feat/x", "committedDate": "2026-12-07T09:00:00Z"},
    ],
    "statusCheckRollup": [
        {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-12-07T08:05:00Z"},
        {"__typename": "StatusContext", "context": "legacy/ci", "state": "SUCCESS"},
    ],
}


def runner(view=PR_VIEW, compare=(0, "2\n", ""), checks=(0, '[{"name":"build","state":"SUCCESS","bucket":"pass"}]', "")):
    r = fk.FakeRunner()
    r.add(["gh", "pr", "view"], 0, json.dumps(view))
    r.add(["gh", "api", "repos/o/r/compare/"], *compare)
    r.add(["gh", "pr", "checks"], *checks)
    return r


def client(r):
    return pt.GhClient(r, REPO_DIR)


def test_pr_facts_maps_view_compare_and_checks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = runner()
    got = client(r).pr_facts("o", "r", 7, NOW)
    assert got["pr"]["head_sha"] == "abc123" and got["pr"]["merge_state"] == "BLOCKED"
    assert got["pr"]["review_decision"] == "" and got["pr"]["head_pushed_at"] == "2026-12-07T09:00:00Z"
    assert got["behind_by"] == 2 and got["partial_error"] == []
    assert got["ci"]["state"] == "green" and got["ci"]["required_mode"] == "listed"
    assert got["commits"][1] == {"sha": "abc123", "headline": "Merge branch 'main' into feat/x", "committed_at": "2026-12-07T09:00:00Z"}
    assert set(got) == set(pt.FACTS_SCHEMA)
    assert set(got["pr"]) == set(pt.FACTS_SCHEMA["pr"])
    assert r.calls and all(c["cwd"] == REPO_DIR for c in r.calls)


def test_compare_failure_keeps_the_facts():
    got = client(runner(compare=(1, "", "HTTP 500"))).pr_facts("o", "r", 7, NOW)
    assert got["behind_by"] is None and any("compare" in e for e in got["partial_error"])
    assert got["pr"]["state"] == "OPEN"


def test_required_checks_failure_is_all_unknown_with_a_note():
    got = client(runner(checks=(1, "", "HTTP 401: Bad credentials"))).pr_facts("o", "r", 7, NOW)
    assert got["ci"]["required_mode"] == "all_unknown"
    assert got["partial_error"] == ["required checks unavailable"]


def test_no_required_checks_is_not_an_error():
    real = "No required checks reported on the 'feat/x' branch"
    got = client(runner(checks=(1, "", real))).pr_facts("o", "r", 7, NOW)
    assert got["ci"]["required_mode"] == "all_none_defined" and got["partial_error"] == []


def test_pending_exit_code_is_not_an_error():
    pending = '[{"name":"build","state":"PENDING","bucket":"pending"}]'
    got = client(runner(checks=(8, pending, ""))).pr_facts("o", "r", 7, NOW)
    assert got["partial_error"] == [] and got["ci"]["required_mode"] == "listed"


def test_pr_view_failure_raises():
    r = fk.FakeRunner()
    r.add(["gh", "pr", "view"], 1, "", "GraphQL: Could not resolve to a PullRequest\nmore")
    with pytest.raises(pt.GhError) as exc:
        client(r).pr_facts("o", "r", 7, NOW)
    assert "Could not resolve" in str(exc.value) and "more" not in str(exc.value)


def test_slashed_base_ref_stays_a_path():
    view = dict(PR_VIEW, baseRefName="release/1.0")
    r = runner(view=view)
    client(r).pr_facts("o", "r", 7, NOW)
    assert r.matching("gh", "api")[0]["argv"][2] == "repos/o/r/compare/release/1.0...abc123"


def test_zero_time_commit_date_is_ignored():
    view = dict(PR_VIEW, commits=[{"oid": "c", "messageHeadline": "x", "committedDate": "0001-01-01T00:00:00Z"}])
    assert client(runner(view=view)).pr_facts("o", "r", 7, NOW)["pr"]["head_pushed_at"] is None


def test_update_branch_sends_expected_head_and_maps_errors():
    ok = fk.FakeRunner()
    ok.add(["gh", "api"], 0, "{}")
    assert client(ok).update_branch("o", "r", 7, "abc123") == {"result": "ok"}
    call = ok.calls[0]
    assert json.loads(call["stdin"]) == {"expected_head_sha": "abc123"}
    assert call["argv"][:4] == ["gh", "api", "-X", "PUT"] and call["argv"][4] == "repos/o/r/pulls/7/update-branch"
    cases = {
        "HTTP 422: expected head sha didn't match the current head": "stale",
        "HTTP 422: merge conflict between base and head": "conflict",
        "HTTP 403: Resource not accessible by integration": "no_permission",
        "HTTP 403: must have push access to this repository": "no_permission",
    }
    for message, expected in cases.items():
        r = fk.FakeRunner()
        r.add(["gh", "api"], 1, "", message)
        assert client(r).update_branch("o", "r", 7, "x") == {"result": expected}, message
    r = fk.FakeRunner()
    r.add(["gh", "api"], 1, "", "HTTP 502 bad gateway")
    with pytest.raises(pt.GhError):
        client(r).update_branch("o", "r", 7, "x")


def bodies(r, method):
    return [json.loads(c["stdin"]) for c in r.calls if method in c["argv"]]


def test_rerequest_removes_pending_then_requests_all():
    r = fk.FakeRunner()
    r.add(["gh", "pr", "view"], 0, json.dumps({"reviewRequests": [{"login": "ann"}, {"slug": "core"}]}))
    r.add(["gh", "api"], 0, "{}")
    out = client(r).rerequest("o", "r", 7, ["ann", "bob"], ["core"])
    assert bodies(r, "DELETE") == [{"reviewers": ["ann"], "team_reviewers": ["core"]}]
    assert bodies(r, "POST") == [{"reviewers": ["ann", "bob"], "team_reviewers": ["core"]}]
    methods = [c["argv"][3] for c in r.calls if c["argv"][:2] == ["gh", "api"]]
    assert methods == ["DELETE", "POST"]
    assert out["removed"] == {"users": ["ann"], "teams": ["core"]}


def test_rerequest_skips_delete_when_nothing_is_pending():
    r = fk.FakeRunner()
    r.add(["gh", "pr", "view"], 0, json.dumps({"reviewRequests": []}))
    r.add(["gh", "api"], 0, "{}")
    client(r).rerequest("o", "r", 7, ["ann"], [])
    assert not bodies(r, "DELETE") and len(bodies(r, "POST")) == 1


def test_rerequest_delete_failure_stops_before_post():
    r = fk.FakeRunner()
    r.add(["gh", "api", "-X", "DELETE"], 1, "", "HTTP 500")
    with pytest.raises(pt.GhError) as exc:
        client(r).rerequest("o", "r", 7, ["ann"], [], ["ann"], [])
    assert not isinstance(exc.value, pt.RerequestError) and not bodies(r, "POST")


def test_rerequest_post_failing_twice_names_removed_reviewers():
    r = fk.FakeRunner()
    r.add(["gh", "api", "-X", "DELETE"], 0, "{}")
    r.add(["gh", "api", "-X", "POST"], 1, "", "HTTP 502")
    with pytest.raises(pt.RerequestError) as exc:
        client(r).rerequest("o", "r", 7, ["ann"], ["core"], ["ann"], ["core"])
    assert exc.value.removed_users == ["ann"] and exc.value.removed_teams == ["core"]
    assert len(bodies(r, "POST")) == 2


def test_rerequest_post_retry_can_succeed():
    r = fk.FakeRunner()
    r.add(["gh", "api", "-X", "DELETE"], 0, "{}")
    r.add_seq(["gh", "api", "-X", "POST"], [(1, "", "HTTP 502"), (0, "{}", "")])
    assert client(r).rerequest("o", "r", 7, ["ann"], [], ["ann"], [])["removed"]["users"] == ["ann"]
    assert len(bodies(r, "POST")) == 2


def comment(cid, login, loop_id, body_extra=""):
    marker = "<!-- quoin-pushthrough:state loop=%s count=2 last=2026-12-07T09:00:00Z -->" % loop_id
    return {"id": cid, "user": {"login": login}, "body": "text\n" + marker + body_extra}


def test_find_marker_comment_reads_paginated_lines_and_filters():
    page = [
        comment(1, "intruder", "pt-1"),
        comment(2, "me", "pt-other"),
        {"id": 3, "user": {"login": "me"}, "body": "no marker"},
        comment(4, "me", "pt-1"),
    ]
    out = "\n".join(json.dumps(c) for c in page) + "\n"
    r = fk.FakeRunner()
    r.add(["gh", "api", "--paginate"], 0, out)
    found = client(r).find_marker_comment("o", "r", 7, "pt-1", "me")
    assert found["id"] == 4
    assert client(r).find_marker_comment("o", "r", 7, "pt-zzz", "me") is None


def test_upsert_patches_with_id_and_posts_without():
    r = fk.FakeRunner()
    r.add(["gh", "api", "-X", "PATCH"], 0, "{}")
    r.add(["gh", "api", "-X", "POST"], 0, '{"id": 99}')
    c = client(r)
    assert c.upsert_marker_comment("o", "r", 7, 41, "body") == 41
    assert r.calls[0]["argv"][4] == "repos/o/r/issues/comments/41"
    assert c.upsert_marker_comment("o", "r", 7, None, "body") == 99
    assert r.calls[1]["argv"][4] == "repos/o/r/issues/7/comments"
    assert json.loads(r.calls[1]["stdin"]) == {"body": "body"}


def test_marker_bodies_round_trip():
    body = pt.marker_body("pt-1", 3, 8, "2026-12-07T09:00:00Z", "no changes, still waiting")
    assert body.splitlines()[0].startswith("quoin-pushthrough: reminder 3 of 8, last at 2026-12-07T09:00:00Z")
    assert pt.parse_state_marker(body) == {"loop_id": "pt-1", "count": 3, "last": "2026-12-07T09:00:00Z"}
    stop = pt.stop_note_body("pt-1", "goal_merged", "merged")
    assert "quoin-pushthrough stopped: goal_merged (merged)" in stop and pt.has_stop_marker(stop, "pt-1")
    assert not pt.has_stop_marker(body, "pt-1")
    assert pt.parse_state_marker("plain text") is None


def test_repo_nwo_and_viewer_login_run_in_the_checkout():
    r = fk.FakeRunner()
    r.add(["gh", "repo", "view"], 0, '{"nameWithOwner": "o/r"}')
    r.add(["gh", "api", "user"], 0, "me\n")
    c = client(r)
    assert c.repo_nwo() == "o/r" and c.viewer_login() == "me"
    assert all(call["cwd"] == REPO_DIR for call in r.calls)


def test_subprocess_runner_never_raises():
    rc, out, err = pt.subprocess_runner(["/definitely/not/a/binary"])
    assert rc == 127 and out == ""
