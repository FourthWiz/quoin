"""The pure decision function, nudge wording and change classification."""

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
facts, settings, history, ci = fk.facts, fk.settings, fk.history, fk.ci


def run(f=None, s=None, h=None, now=NOW):
    return pt.decide(f or facts(), s or settings(), h or history(), now)


def pair(d):
    return d["action"], d["reason"]


def test_each_row():
    assert pair(run(facts(stop_marker=True))) == ("noop", "already_stopped")
    assert pair(run(facts(pr={"state": "MERGED"}))) == ("stop", "goal_merged")
    assert pair(run(facts(pr={"state": "CLOSED"}))) == ("stop", "goal_closed")
    assert pair(run(facts(pr={"review_decision": "APPROVED"}))) == ("stop", "goal_approved")
    assert pair(run(s=settings(lifetime_end=fk.stamp(NOW)))) == ("stop", "lifetime")
    assert pair(run(facts(pr={"review_decision": "CHANGES_REQUESTED"}))) == ("stop", "changes_requested")
    assert pair(run(facts(pr={"is_draft": True}))) == ("stop", "draft")
    assert pair(run(facts(pr={"merge_state": "DIRTY"}))) == ("stop", "conflict")
    assert pair(run(facts(pr={"mergeable": "CONFLICTING"}))) == ("stop", "conflict")
    d = run(facts(ci=ci("failing", failing=["build", "lint"])))
    assert pair(d) == ("stop", "ci_failed") and d["detail"] == "build, lint"
    assert pair(run(facts(behind_by=2))) == ("update", "base_moved")
    assert pair(run(facts(ci=ci("pending", pending=["a"])))) == ("wait", "ci_pending")
    assert pair(run(facts(ci=ci("not_reported")))) == ("wait", "ci_pending")
    assert pair(run(facts(pr={"merge_state": "UNKNOWN"}))) == ("wait", "ci_pending")
    fresh = history(pending_nudge={"reserved_at": fk.stamp(NOW - dt.timedelta(minutes=5))})
    assert pair(run(h=fresh)) == ("skip", "nudge_pending")
    assert pair(run(h=history(nudge_count=8, last_nudge_at=fk.stamp(NOW - dt.timedelta(hours=2))))) == ("stop", "cap")
    assert pair(run(now=NOW.replace(hour=22))) == ("skip", "outside_hours")
    assert pair(run(h=history(nudge_count=1, last_nudge_at=fk.stamp(NOW - dt.timedelta(minutes=30))))) == ("skip", "interval")
    due = run()
    assert pair(due) == ("nudge", "due") and due["nudge"] == {"k": 1, "change": "first reminder"}


def test_act_flag_follows_action():
    assert run(facts(behind_by=1))["act"] is True
    assert run()["act"] is True
    assert run(facts(pr={"state": "MERGED"}))["act"] is True
    assert run(facts(ci=ci("pending")))["act"] is False
    assert run(now=NOW.replace(hour=22))["act"] is False
    assert run(facts(stop_marker=True))["act"] is False


def test_ordering_conflicts():
    assert pair(run(facts(pr={"review_decision": "APPROVED"}, behind_by=3))) == ("stop", "goal_approved")
    assert pair(run(facts(pr={"state": "MERGED"}), s=settings(lifetime_end=fk.stamp(NOW - dt.timedelta(days=1))))) == ("stop", "goal_merged")
    assert pair(run(facts(behind_by=2), now=NOW.replace(hour=22))) == ("update", "base_moved")
    assert pair(run(facts(behind_by=2, ci=ci("failing", failing=["x"])))) == ("stop", "ci_failed")
    assert pair(run(facts(pr={"merge_state": "BLOCKED"}, behind_by=3))) == ("update", "base_moved")
    assert pair(run(facts(pr={"merge_state": "BEHIND"}, behind_by=0))) == ("nudge", "due")
    assert pair(run(facts(stop_marker=True, pr={"state": "MERGED"}))) == ("noop", "already_stopped")


def test_cap_and_window_interplay():
    spent = history(nudge_count=8, last_nudge_at=fk.stamp(NOW.replace(hour=1)))
    late = NOW.replace(hour=22)
    assert pair(run(h=spent, now=late)) == ("skip", "outside_hours")
    assert pair(run(h=history(nudge_count=8, last_nudge_at=fk.stamp(NOW - dt.timedelta(minutes=10))))) == ("skip", "interval")
    assert pair(run(h=history(nudge_count=8, last_nudge_at=fk.stamp(NOW - dt.timedelta(hours=2))))) == ("stop", "cap")


def test_interval_boundaries_and_ninth_pass():
    exact = history(nudge_count=1, last_nudge_at=fk.stamp(NOW - dt.timedelta(minutes=60)))
    short = history(nudge_count=1, last_nudge_at=fk.stamp(NOW - dt.timedelta(minutes=59)))
    assert pair(run(h=exact)) == ("nudge", "due")
    assert pair(run(h=short)) == ("skip", "interval")
    sent_eight = history(nudge_count=8, last_nudge_at=fk.stamp(NOW - dt.timedelta(minutes=61)))
    assert pair(run(h=sent_eight)) == ("stop", "cap")


def pending(**kw):
    return facts(ci=ci("pending", pending=["build"], **kw))


def test_ci_stuck_local_clock_runs_from_first_observation():
    def seen(delta, head="h1"):
        return history(ci_pending_since={"head": head, "at": fk.stamp(NOW - delta)})

    assert pair(run(pending(), h=seen(dt.timedelta(hours=5, minutes=59)))) == ("wait", "ci_pending")
    assert pair(run(pending(), h=seen(dt.timedelta(hours=6)))) == ("stop", "ci_stuck")
    assert pair(run(pending(), h=seen(dt.timedelta(hours=7), head="old"))) == ("wait", "ci_pending")


def test_ci_stuck_never_from_commit_time_on_first_sight():
    late_push = pending()
    late_push["pr"]["head_pushed_at"] = fk.stamp(NOW - dt.timedelta(hours=15))
    assert pair(run(late_push)) == ("wait", "ci_pending")


def test_ci_stuck_cloud_variants():
    cloud = settings(mode="cloud")
    six = fk.stamp(NOW - dt.timedelta(hours=6))
    assert pair(run(pending(earliest_started_at=six), s=cloud)) == ("stop", "ci_stuck")
    assert pair(run(pending(), s=cloud)) == ("wait", "ci_pending")
    carried = history(ci_pending_since={"head": "h1", "at": six})
    assert pair(run(pending(), s=cloud, h=carried)) == ("stop", "ci_stuck")


def test_gh_error_rules():
    broken = {"schema": 1, "pr": None, "gh_error": "boom", "stop_marker": False}
    assert pair(run(broken, h=history(gh_error_streak=2))) == ("stop", "gh_error")
    assert pair(run(broken, h=history(gh_error_streak=1))) == ("wait", "gh_error")
    assert pair(run(broken, s=settings(mode="cloud"), h=history(gh_error_streak=5))) == ("wait", "gh_error")
    gone = settings(lifetime_end=fk.stamp(NOW - dt.timedelta(hours=1)))
    assert pair(run(broken, s=gone)) == ("stop", "lifetime")
    assert pair(run(broken, s=settings(mode="cloud", lifetime_end=gone["lifetime_end"]))) == ("stop", "lifetime")


def test_compare_failure_only_blocks_rows_that_need_it():
    partial = {"behind_by": None, "partial_error": ["compare unavailable"]}
    assert pair(run(facts(pr={"state": "MERGED"}, **partial))) == ("stop", "goal_merged")
    assert pair(run(facts(pr={"review_decision": "APPROVED"}, **partial))) == ("stop", "goal_approved")
    assert pair(run(facts(**partial))) == ("wait", "gh_error")
    assert pair(run(facts(**partial), h=history(gh_error_streak=2))) == ("stop", "gh_error")
    assert pair(run(facts(ci=ci("failing", failing=["x"]), **partial))) == ("stop", "ci_failed")


def test_raw_checks_equal_reduced_ci():
    rollup = [{"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "FAILURE"}]
    reduced = pt.reduce_ci(rollup, ["build"], None, NOW)
    base = facts()
    base.pop("ci")
    raw = dict(copy.deepcopy(base), checks=rollup, required=["build"])
    assert run(raw) == run(dict(copy.deepcopy(base), ci=reduced))
    assert pair(run(raw)) == ("stop", "ci_failed")


def test_decide_leaves_inputs_untouched():
    f, s, h = facts(behind_by=1), settings(), history(nudge_count=2)
    before = copy.deepcopy((f, s, h))
    run(f, s, h)
    assert (f, s, h) == before


def test_rules_cover_every_emitted_reason():
    emitted = {
        "already_stopped", "goal_merged", "goal_closed", "goal_approved", "lifetime", "gh_error",
        "changes_requested", "draft", "conflict", "ci_failed", "base_moved", "ci_pending", "ci_stuck",
        "nudge_pending", "cap", "outside_hours", "interval", "due",
    }
    in_rules = {reason for _row, _cond, _action, reason in pt.RULES}
    assert emitted <= in_rules
    assert in_rules <= set(pt.REASONS)
    for tick_only in ("head_moved", "update_pending", "rerequest_failed", "no_permission", "state_unreadable"):
        assert tick_only in pt.REASONS and tick_only not in in_rules


# --- nudge text ---------------------------------------------------------------

PR = {"title": "Add the thing", "url": "https://github.com/o/r/pull/7", "owner": "o", "repo": "r", "number": 7}
ANN = [{"display": "Ann", "slack_id": "U1"}, {"display": "Bob"}]


def test_text_names_pr_and_mentions():
    text = pt.nudge_text(PR, ANN, "first reminder", 1, "slack")
    assert text.startswith("<@U1> @Bob Reminder: Add the thing (o/r#7 https://github.com/o/r/pull/7): first reminder.")
    assert text.endswith("Waiting for your review. (reminder 1)")


def test_github_channel_has_no_mentions():
    assert pt.nudge_text(PR, ANN, "first reminder", 1, "github").startswith("Reminder: ")


def test_text_is_one_line_and_truncates_title():
    pr = dict(PR, title="first\nsecond\t\tthird\r\nfourth")
    assert "\n" not in pt.nudge_text(pr, ANN, "x", 2, "slack")
    long_pr = dict(PR, title="t" * 500)
    text = pt.nudge_text(long_pr, ANN, "no changes, still waiting", 4, "slack")
    assert len(text) <= pt.NUDGE_MAX_CHARS and text.endswith("(reminder 4)") and "…" in text


@pytest.mark.parametrize("k", [1, 2, 9, 12])
def test_reminder_round_trip(k):
    assert pt.parse_reminder_k(pt.nudge_text(dict(PR, title="x" * 400), ANN, "c", k, "slack")) == k
    assert pt.parse_reminder_k("nothing here") is None


def test_self_is_filtered_by_init_not_by_text():
    # nudge_text prints whoever it is given; init removes the person from the list
    assert "<@UME>" in pt.nudge_text(PR, [{"display": "Me", "slack_id": "UME"}], "c", 2, "slack")


COMMITS = [
    {"sha": "a", "headline": "Merge branch 'main' into feat/x", "committed_at": "2026-12-07T09:30:00Z"},
]


def test_change_classes():
    last = "2026-12-07T09:00:00Z"
    green = ci()
    assert pt.classify_change([], "main", None, 1, green) == "first reminder"
    assert pt.classify_change(COMMITS, "main", last, 2, green) == "branch updated, required checks green again"
    other = [{"sha": "b", "headline": "fix typo", "committed_at": "2026-12-07T09:30:00Z"}]
    assert pt.classify_change(other, "main", last, 2, green) == "new commits pushed, required checks green"
    assert pt.classify_change(COMMITS, "main", "2026-12-07T09:45:00Z", 2, green) == "no changes, still waiting"


def test_merge_headline_with_remote_and_regex_base():
    commit = [{"sha": "c", "headline": "Merge branch 'release/1.0' of github.com/x/y into feat", "committed_at": "2026-12-07T09:30:00Z"}]
    assert pt.classify_change(commit, "release/1.0", "2026-12-07T09:00:00Z", 2, ci()).startswith("branch updated")
    dotted = [{"sha": "c", "headline": "Merge branch 'a.b' into f", "committed_at": "2026-12-07T09:30:00Z"}]
    assert pt.classify_change(dotted, "axb", "2026-12-07T09:00:00Z", 2, ci()).startswith("new commits")


def test_ci_none_drops_the_checks_clause():
    last = "2026-12-07T09:00:00Z"
    none = ci("none")
    assert pt.classify_change(COMMITS, "main", last, 2, none) == "branch updated"
    other = [{"sha": "b", "headline": "fix", "committed_at": "2026-12-07T09:30:00Z"}]
    assert pt.classify_change(other, "main", last, 2, none) == "new commits pushed"
    for case in (pt.classify_change(COMMITS, "main", last, 2, ci()), pt.classify_change(other, "main", last, 2, none)):
        assert "CI green" not in case


def test_slack_text_escapes_control_sequences_in_title_and_names():
    pr = dict(PR, title="<!channel> see <https://x|docs> & more")
    text = pt.nudge_text(pr, [{"display": "<!here>"}], "c", 1, "slack")
    assert "<!channel>" not in text and "<https://x|docs>" not in text and "<!here>" not in text
    assert "&lt;!channel&gt; see &lt;https://x|docs&gt; &amp; more" in text and "@&lt;!here&gt;" in text
    assert pt.nudge_text(pr, ANN, "c", 1, "github").count("<!channel>") == 1


def test_escaped_title_truncation_never_cuts_an_entity():
    pr = dict(PR, title="<" * 200)
    for k in range(1, 12):
        text = pt.nudge_text(pr, ANN, "no changes, still waiting", k, "slack")
        assert len(text) <= pt.NUDGE_MAX_CHARS and "&l…" not in text and "&…" not in text and "&lt…" not in text


def test_a_malformed_slack_id_is_not_rendered_as_a_mention():
    text = pt.nudge_text(PR, [{"display": "Eve", "slack_id": "!channel"}], "c", 1, "slack")
    assert "<@" not in text and "@Eve" in text


def test_failing_check_with_unknown_required_set_and_no_compare_waits_instead_of_stopping():
    unknown = ci("failing", failing=["optional-lint"], required_mode="all_unknown")
    d = run(facts(behind_by=None, ci=unknown, partial_error=["compare unavailable: gh timed out"]))
    assert pair(d) == ("wait", "gh_error")
    assert pair(run(facts(behind_by=0, ci=unknown))) == ("stop", "ci_failed")
