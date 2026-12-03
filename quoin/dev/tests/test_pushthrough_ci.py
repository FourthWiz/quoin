"""Check reduction: buckets, required-ness, grace window and the required-checks parser."""

import copy
import datetime as dt
import sys
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PKG / "core" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fakes"))
import pushthrough as pt  # noqa: E402
import fake_pushthrough as fk  # noqa: E402


NOW = fk.NOW


def run(name, status="COMPLETED", conclusion="SUCCESS", **extra):
    item = {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}
    item.update(extra)
    return item


def ctx(name, state):
    return {"__typename": "StatusContext", "context": name, "state": state}


@pytest.mark.parametrize(
    "item, bucket",
    [
        (run("a", conclusion="SUCCESS"), "pass"),
        (run("a", conclusion="NEUTRAL"), "pass"),
        (run("a", conclusion="SKIPPED"), "pass"),
        (run("a", conclusion="FAILURE"), "fail"),
        (run("a", conclusion="TIMED_OUT"), "fail"),
        (run("a", conclusion="ACTION_REQUIRED"), "fail"),
        (run("a", conclusion="STARTUP_FAILURE"), "fail"),
        (run("a", conclusion="CANCELLED"), "cancel"),
        (run("a", conclusion="STALE"), "pending"),
        (run("a", conclusion=""), "pending"),
        (run("a", conclusion="WHATEVER"), "pending"),
        (run("a", status="IN_PROGRESS", conclusion=""), "pending"),
        (run("a", status="QUEUED", conclusion=""), "pending"),
        (ctx("a", "SUCCESS"), "pass"),
        (ctx("a", "FAILURE"), "fail"),
        (ctx("a", "ERROR"), "fail"),
        (ctx("a", "PENDING"), "pending"),
        (ctx("a", "EXPECTED"), "pending"),
        (ctx("a", "SOMETHING_NEW"), "pending"),
    ],
)
def test_bucket_of(item, bucket):
    assert pt.bucket_of(item) == bucket


def test_check_name_by_type():
    assert pt.check_name(run("build")) == "build"
    assert pt.check_name(ctx("legacy/ci", "SUCCESS")) == "legacy/ci"


def reduce(rollup, required, grace=None, now=NOW):
    return pt.reduce_ci(rollup, required, grace, now)


def test_required_failure_fails_and_non_required_does_not():
    rollup = [run("build", conclusion="FAILURE"), run("lint", conclusion="FAILURE")]
    got = reduce(rollup, ["build"])
    assert got["state"] == "failing" and got["failing"] == ["build"]
    assert got["non_required_failing"] == ["lint"]
    only_optional = reduce(rollup, ["other"], None)
    assert only_optional["state"] == "pending"  # required "other" not reported
    green = reduce([run("build"), run("lint", conclusion="FAILURE")], ["build"])
    assert green["state"] == "green" and green["non_required_failing"] == ["lint"]


def test_cancelled_counts_only_when_required():
    rollup = [run("build"), run("e2e", conclusion="CANCELLED")]
    assert reduce(rollup, ["build"])["state"] == "green"
    assert reduce(rollup, ["build", "e2e"])["state"] == "failing"


def test_required_name_absent_from_rollup_is_pending():
    got = reduce([run("build")], ["build", "deploy"])
    assert got["state"] == "pending" and got["pending"] == ["deploy"]


def test_duplicate_name_worst_entry_wins():
    # a required check that has restarted can appear twice: a finished run and a fresh one
    rollup = [run("build"), run("build", status="IN_PROGRESS", conclusion="")]
    assert reduce(rollup, ["build"])["state"] == "pending"
    rollup = [run("build"), run("build", conclusion="FAILURE")]
    assert reduce(rollup, ["build"])["state"] == "failing"


def test_zero_checks_grace_window():
    recent = NOW - dt.timedelta(minutes=5)
    old = NOW - dt.timedelta(minutes=15)
    assert reduce([], [], recent)["state"] == "not_reported"
    assert reduce([], [], old)["state"] == "none"
    assert reduce([], [], None)["state"] == "none"


def test_required_modes():
    unknown = reduce([run("a", conclusion="FAILURE")], None)
    assert unknown["required_mode"] == "all_unknown" and unknown["state"] == "failing"
    none_defined = reduce([run("a", conclusion="FAILURE")], [])
    assert none_defined["required_mode"] == "all_none_defined" and none_defined["state"] == "failing"
    listed = reduce([run("a")], ["a"])
    assert listed["required_mode"] == "listed"


def test_earliest_started_at_uses_pending_required_checks_only():
    rollup = [
        run("a", status="IN_PROGRESS", conclusion="", startedAt="2026-12-07T04:00:00Z"),
        run("b", status="IN_PROGRESS", conclusion="", startedAt="2026-12-07T02:00:00Z"),
        run("c", status="COMPLETED", startedAt="2026-12-06T01:00:00Z"),
    ]
    got = reduce(rollup, ["a", "c"])
    assert got["earliest_started_at"] == "2026-12-07T04:00:00Z"


def test_zero_time_started_at_is_missing():
    rollup = [run("a", status="QUEUED", conclusion="", startedAt="0001-01-01T00:00:00Z")]
    assert reduce(rollup, ["a"])["earliest_started_at"] is None
    assert pt.parse_iso("0001-01-01T00:00:00Z") is None


def test_no_started_at_gives_none():
    assert reduce([run("a", status="QUEUED", conclusion="")], ["a"])["earliest_started_at"] is None


REAL_NONE = "No required checks reported on the 'feat/x' branch"


@pytest.mark.parametrize(
    "rc, out, err, expected",
    [
        (0, '[{"name":"build","state":"SUCCESS","bucket":"pass"}]', "", ["build"]),
        (8, '[{"name":"build","state":"PENDING","bucket":"pending"}]', "", ["build"]),
        (1, "", REAL_NONE + "\n", []),
        (1, "", REAL_NONE.lower(), []),
        (1, "", "HTTP 401: Bad credentials", None),
        (0, "not json", "", None),
        (8, "garbage", "", None),
        (0, '{"name": "x"}', "", None),
    ],
)
def test_parse_required_checks(rc, out, err, expected):
    assert pt.parse_required_checks(rc, out, err) == expected


@pytest.mark.parametrize(
    "rc, out, err, expected",
    [
        (1, '[{"name":"build","state":"FAILURE","bucket":"fail"}]', "", ["build"]),
        (1, "", "no checks reported on the 'feat/x' branch", []),
        (0, "", "no checks reported on the 'feat/x' branch", None),
        (1, "[]", "", []),
    ],
)
def test_parse_required_checks_reads_json_whatever_the_exit_code(rc, out, err, expected):
    assert pt.parse_required_checks(rc, out, err) == expected
