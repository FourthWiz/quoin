"""Shared builders and fakes for the push-through helper tests."""

import copy
import datetime as dt
import json

from pathlib import Path

NOW = dt.datetime(2026, 12, 7, 10, 0, tzinfo=dt.timezone.utc)  # a Monday


def at(**delta):
    return NOW + dt.timedelta(**delta)


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def ci(state="green", **extra):
    base = {
        "state": state,
        "failing": [],
        "pending": [],
        "non_required_failing": [],
        "required_mode": "listed",
        "earliest_started_at": None,
    }
    base.update(extra)
    return base


def facts(**overrides):
    pr = {
        "state": "OPEN",
        "is_draft": False,
        "review_decision": "",
        "merge_state": "BLOCKED",
        "mergeable": "MERGEABLE",
        "head_sha": "h1",
        "head_ref": "feat/x",
        "base_ref": "main",
        "title": "Add the thing",
        "url": "https://github.com/o/r/pull/7",
        "owner": "o",
        "repo": "r",
        "number": 7,
        "head_pushed_at": stamp(at(hours=-30)),
    }
    pr.update(overrides.pop("pr", {}))
    out = {
        "schema": 1,
        "pr": pr,
        "behind_by": 0,
        "ci": ci(),
        "commits": [],
        "stop_marker": False,
        "gh_error": None,
        "partial_error": [],
    }
    out.update(overrides)
    return out


def settings(**overrides):
    base = {
        "loop_id": "pt-1",
        "mode": "local",
        "channel": "slack",
        "window": {"days": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00", "tz": "UTC", "utc_offset_min": 0},
        "cap": 8,
        "interval_min": 60,
        "lifetime_end": stamp(at(days=7)),
    }
    base.update(overrides)
    return base


def history(**overrides):
    base = {"nudge_count": 0, "last_nudge_at": None, "pending_nudge": None, "ci_pending_since": None, "gh_error_streak": 0}
    base.update(overrides)
    return base


def state_dict(**overrides):
    base = {
        "schema": 1,
        "loop_id": "pt-20261207T090000Z-o-r-7",
        "pr": {
            "url": "https://github.com/o/r/pull/7",
            "owner": "o",
            "repo": "r",
            "number": 7,
            "head_ref": "feat/x",
            "base_ref": "main",
            "title": "Add the thing",
        },
        "repo_dir": ".",
        "mode": "local",
        "channel": "slack",
        "recipients": [{"display": "Ann", "slack_id": "U1", "github_login": "ann"}],
        "slack_thread": {"channel_id": "C1", "thread_ts": "1.2", "permalink": "https://x"},
        "self": {"slack_id": "UME", "github_login": "me"},
        "window": settings()["window"],
        "cap": 8,
        "interval_min": 60,
        "started_at": stamp(at(hours=-1)),
        "lifetime_end": stamp(at(days=7)),
        "owner_session": "sess-1",
        "local_loop": {"job_id": "job-1", "cron": "*/10 * * * *"},
        "cloud_schedule": None,
        "last_pass_at": stamp(at(minutes=-10)),
        "last_nudge_at": None,
        "nudge_count": 0,
        "pending_nudge": None,
        "last_head_sha": "h1",
        "last_base_update": None,
        "stopped": None,
        "events": [],
        "marker_comment_id": None,
        "marker_pending": False,
        "ci_pending_since": None,
        "gh_error_streak": 0,
    }
    base.update(overrides)
    return base


def write_state(path, **overrides):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state_dict(**overrides)), encoding="utf-8")
    return path


class FakeRunner:
    """Canned ``gh`` answers keyed by argv prefix; records every call."""

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls = []

    def add(self, prefix, rc=0, out="", err=""):
        self.routes.append((list(prefix), [(rc, out, err)]))

    def add_seq(self, prefix, answers):
        self.routes.append((list(prefix), list(answers)))

    def __call__(self, args, input_text=None, cwd=None, timeout=None):
        self.calls.append({"argv": list(args), "stdin": input_text, "cwd": cwd, "timeout": timeout})
        for prefix, answers in self.routes:
            head = list(args[: len(prefix)])
            if len(head) == len(prefix) and head[:-1] == prefix[:-1] and head[-1].startswith(prefix[-1]):
                return answers.pop(0) if len(answers) > 1 else answers[0]
        return 1, "", "no route for %s" % " ".join(args)

    def matching(self, *prefix):
        return [c for c in self.calls if c["argv"][: len(prefix)] == list(prefix)]


class FakeClient:
    """Scripted stand-in for GhClient used by the tick tests."""

    def __init__(self, pr_facts=None):
        self.script = pr_facts if pr_facts is not None else facts()
        self.log = []
        self.update_result = "ok"
        self.update_error = None
        self.rerequest_error = None
        self.upsert_errors = []
        self.comment_id = 555
        self.existing_comment = None
        self.bodies = []
        self.pending = None
        self.comments = []
        self.list_error = None
        self.login = "me"
        self.viewer = "me"
        self.viewer_error = False
        self.next_id = 900

    def _name(self, name, *args):
        self.log.append((name,) + args)

    def count(self, name):
        return sum(1 for entry in self.log if entry[0] == name)

    def pr_facts(self, owner, repo, number, now, last_base_update_at=None):
        import pushthrough as pt

        self._name("pr_facts")
        current = self.script.pop(0) if isinstance(self.script, list) and len(self.script) > 1 else (
            self.script[0] if isinstance(self.script, list) else self.script
        )
        if isinstance(current, Exception):
            raise current
        return copy.deepcopy(current)

    def update_branch(self, owner, repo, number, expected_head_sha):
        import pushthrough as pt

        self._name("update_branch", expected_head_sha)
        if self.update_error:
            raise pt.GhError(self.update_error)
        return {"result": self.update_result}

    def rerequest(self, owner, repo, number, users, teams, pending_users=None, pending_teams=None):
        self._name("rerequest", tuple(users), tuple(teams))
        self.pending = (pending_users, pending_teams)
        if self.rerequest_error:
            raise self.rerequest_error
        return {"removed": {"users": list(users), "teams": list(teams)}}

    def find_marker_comment(self, owner, repo, number, loop_id, login):
        self._name("find_marker_comment")
        return self.existing_comment

    def upsert_marker_comment(self, owner, repo, number, comment_id, body):
        import pushthrough as pt

        self._name("upsert_marker_comment", comment_id)
        self.bodies.append(body)
        if self.upsert_errors:
            err = self.upsert_errors.pop(0)
            if err:
                raise pt.GhError("comment write failed")
        written = comment_id or self.comment_id
        for comment in self.comments:
            if comment.get("id") == written:
                comment["body"] = body
                break
        else:
            self.comments.append({"id": written, "user": {"login": self.login}, "body": body})
        return written

    def list_issue_comments(self, owner, repo, number):
        import pushthrough as pt

        self._name("list_issue_comments")
        if self.list_error:
            raise pt.GhError(self.list_error)
        return copy.deepcopy(self.comments)

    def viewer_login(self):
        import pushthrough as pt

        if self.viewer_error:
            raise pt.GhError("no login")
        return self.viewer

    def repo_nwo(self):
        return "o/r"

    def pr_url_for_branch(self, branch):
        self._name("pr_url_for_branch", branch)
        return "https://github.com/o/r/pull/7"
