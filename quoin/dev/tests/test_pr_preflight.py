"""pr_preflight.py: the /pr pre-flight steps that must not stop for a question."""

import subprocess
import sys
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PKG / "core" / "scripts"))
import pr_preflight as pp  # noqa: E402

CHANGELOG_HEAD = "# Changelog\n\n## [Unreleased]\n\n"
RELEASED = "\n## [0.1.0]\n\n- First release (v0.1.0).\n"


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _write(repo, path, text):
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


def _commit(repo, msg, files):
    for path, text in files.items():
        _write(repo, path, text)
    _git(repo, "add", *files)
    _git(repo, "commit", "-q", "-m", msg)


def _about(v):
    return f'__version__ = "{v}"\n'


def _changelog(*entries):
    return CHANGELOG_HEAD + "".join(entries) + RELEASED


@pytest.fixture
def stale_branch(tmp_path):
    """The PR #384 scenario: main moved 0.108.0 -> 0.109.0 under a branch bumped to 0.108.1."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "checkout", "-q", "-b", "main")
    _commit(repo, "init", {
        "src/pkg/__about__.py": _about("0.108.0"),
        "CHANGELOG.md": _changelog(),
        "app.py": "x = 1\n",
    })
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", "-b", "fix")
    _commit(repo, "fix: judge", {
        "app.py": "x = 1\ny = 2\n",
        "CHANGELOG.md": _changelog("### Fixed\n\n- Judge fix (v0.108.1).\n"),
    })
    _commit(repo, "chore: bump version to 0.108.1", {"src/pkg/__about__.py": _about("0.108.1")})
    _git(repo, "push", "-q", "-u", "origin", "fix")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "feat: rename", {
        "src/pkg/__about__.py": _about("0.109.0"),
        "CHANGELOG.md": _changelog("### Changed\n\n- Renamed (v0.109.0).\n"),
        "other.py": "z = 3\n",
    })
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", "fix")
    _write(repo, "report.txt", "unrelated untracked report\n")
    return repo


def test_untracked_files_do_not_block_but_are_listed(stale_branch):
    result, code = pp.cmd_status(stale_branch)
    assert code == 0 and result["clean"] and result["untracked"] == ["report.txt"]
    _write(stale_branch, "app.py", "edited\n")
    result, code = pp.cmd_status(stale_branch)
    assert code == 1 and result["tracked"] == [" M app.py"]


def test_stale_branch_rebases_and_bumps_above_base_in_one_pass(stale_branch):
    result, code = pp.cmd_freshen(stale_branch, "main")
    assert code == 0 and result["action"] == "rebased" and result["behind"] == 1
    assert result["already_pushed"] and result["lease"].startswith("fix:")
    assert set(result["resolved"]) == {"CHANGELOG.md", "src/pkg/__about__.py"}
    assert (stale_branch / "other.py").exists() and "y = 2" in (stale_branch / "app.py").read_text()
    assert _git(stale_branch, "rev-list", "--count", "HEAD..origin/main") == "0"

    result, code = pp.cmd_bump(stale_branch, "origin/main", None, apply=True)
    assert code == 0 and result["version"] == "0.109.1" and result["committed"]
    assert (stale_branch / "src/pkg/__about__.py").read_text() == _about("0.109.1")
    assert (stale_branch / "CHANGELOG.md").read_text() == _changelog(
        "### Fixed\n\n- Judge fix (v0.109.1).\n", "\n### Changed\n\n- Renamed (v0.109.0).\n")
    assert _git(stale_branch, "log", "-1", "--format=%s") == "chore: bump version to 0.109.1"
    assert pp.cmd_status(stale_branch)[0]["clean"]


def test_code_conflict_aborts_the_rebase_and_changes_nothing(stale_branch):
    _git(stale_branch, "checkout", "-q", "main")
    _commit(stale_branch, "clash", {"app.py": "x = 1\ny = 99\n"})
    _git(stale_branch, "push", "-q", "origin", "main")
    _git(stale_branch, "checkout", "-q", "fix")
    before = _git(stale_branch, "rev-parse", "HEAD")
    result, code = pp.cmd_freshen(stale_branch, "main")
    assert code == 3 and result["action"] == "conflict" and result["files"] == ["app.py"]
    assert _git(stale_branch, "rev-parse", "HEAD") == before
    assert not pp._rebasing(stale_branch) and pp.cmd_status(stale_branch)[0]["clean"]


def test_up_to_date_branch_is_left_alone(stale_branch):
    pp.cmd_freshen(stale_branch, "main")
    head = _git(stale_branch, "rev-parse", "HEAD")
    result, code = pp.cmd_freshen(stale_branch, "main")
    assert code == 0 and result["action"] == "up_to_date"
    assert _git(stale_branch, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("branch, base, kind, expected", [
    ("0.109.1", "0.109.0", "patch", {"action": "skip", "reason": "already bumped", "version": "0.109.1"}),
    ("0.109.0", "0.109.0", "patch", {"action": "bump", "from": "0.109.0", "to": "0.109.1", "kind": "patch"}),
    ("0.108.1", "0.109.0", "patch", {"action": "bump", "from": "0.108.1", "to": "0.109.1", "kind": "patch"}),
    ("0.109.0", "0.109.0", "minor", {"action": "bump", "from": "0.109.0", "to": "0.110.0", "kind": "minor"}),
    ("0.109.0", "0.109.0", "major", {"action": "bump", "from": "0.109.0", "to": "1.0.0", "kind": "major"}),
    ("0.1.0", None, "patch", {"action": "skip", "reason": "file is new on the branch"}),
])
def test_bump_decision_table(branch, base, kind, expected):
    assert pp.decide_bump(branch, base, kind) == expected


def test_bump_kind_reads_the_default_from_the_environment(monkeypatch):
    monkeypatch.delenv("QUOIN_PR_DEFAULT_BUMP", raising=False)
    assert pp.bump_kind(None) == "patch"
    monkeypatch.setenv("QUOIN_PR_DEFAULT_BUMP", "minor")
    assert pp.bump_kind(None) == "minor" and pp.bump_kind("major") == "major"
    monkeypatch.setenv("QUOIN_PR_DEFAULT_BUMP", "huge")
    with pytest.raises(ValueError):
        pp.bump_kind(None)


def test_version_conflict_with_other_changes_is_not_resolved():
    text = ('<<<<<<< HEAD\nversion = "0.2.0"\ndeps = ["a"]\n=======\n'
            'version = "0.1.1"\ndeps = ["b"]\n>>>>>>> fix\n')
    assert pp.resolve_version_conflict("pyproject.toml", text) is None


def test_changelog_conflict_outside_unreleased_is_not_resolved():
    text = "# Changelog\n\n## [0.1.0]\n\n<<<<<<< HEAD\n- a\n=======\n- b\n>>>>>>> fix\n"
    assert pp.resolve_changelog_conflict(text) is None
