#!/usr/bin/env python3
"""pr_preflight.py - the mechanical pre-flight steps of /pr.

/pr runs as a background fork that cannot ask the user anything, so the steps
that used to end a run with a question are decided here, the same way every
time:

``status``
    Tracked changes block a PR; untracked files do not (/pr never stages
    them). Prints ``clean``, ``tracked`` and ``untracked``. Exit 1 when
    tracked changes exist.

``freshen --base NAME``
    Fetches the base and, when the branch is behind it, rebases onto it.
    Conflicts in a version file (only the version line differs) take the
    base side; conflicts inside the ``## [Unreleased]`` section of
    ``CHANGELOG.md`` keep both sides, the branch's entries first. Any other
    conflict aborts the rebase and exits 3 with the conflicting files, so
    nothing is changed. Prints ``action`` (``up_to_date`` | ``rebased`` |
    ``conflict`` | ``error``), ``behind``, ``already_pushed`` and ``lease``
    (the ``--force-with-lease`` value to push with after a rebase) and
    ``upstream`` (the base commit, for ``bump --base-ref``). It refuses
    (``error``) when a rebase is already in progress or the remote branch
    has commits the local branch lacks, so a lease push cannot drop them.

``bump --base-ref REF [--bump patch|minor|major] [--apply]``
    Decides the version bump per version file by comparing the branch's
    version with the base's: greater means already bumped (skip); equal or
    lower means bump above the base, by patch unless ``--bump`` or
    ``QUOIN_PR_DEFAULT_BUMP`` says otherwise. With ``--apply`` it writes the
    files, relabels the branch's own ``(vX.Y.Z)`` changelog entries and
    commits ``chore: bump version to X.Y.Z``.

Every subcommand prints one JSON object. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

BUMP_KINDS = ("patch", "minor", "major")
CHANGELOG = "CHANGELOG.md"
_SEMVER = r"\d+\.\d+\.\d+"

# basename -> regex whose group 2 is the version; group 1 and 3 are kept.
VERSION_PATTERNS = {
    "pyproject.toml": re.compile(r'(?m)^(version\s*=\s*")(' + _SEMVER + r')(")'),
    "Cargo.toml": re.compile(r'(?m)^(version\s*=\s*")(' + _SEMVER + r')(")'),
    "package.json": re.compile(r'("version"\s*:\s*")(' + _SEMVER + r')(")'),
    "plugin.json": re.compile(r'("version"\s*:\s*")(' + _SEMVER + r')(")'),
    "setup.cfg": re.compile(r"(?m)^(version\s*=\s*)(" + _SEMVER + r")()\s*$"),
    "__about__.py": re.compile(r'''(?m)^(__version__\s*=\s*["'])(''' + _SEMVER + r''')(["'])'''),
    "_version.py": re.compile(r'''(?m)^(__version__\s*=\s*["'])(''' + _SEMVER + r''')(["'])'''),
}
_LABEL = re.compile(r"\(v" + _SEMVER + r"\)")


# ── git helpers ──────────────────────────────────────────────────────────────

def _git(repo: Path, *args: str, check: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ, **(env or {}))
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=full_env)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def _out(repo: Path, *args: str) -> str:
    return _git(repo, *args, check=True).stdout.strip()


# ── version files ────────────────────────────────────────────────────────────

def _pattern_for(path: str):
    name = path.rsplit("/", 1)[-1]
    if name == "plugin.json" and not path.endswith(".claude-plugin/plugin.json"):
        return None
    return VERSION_PATTERNS.get(name)


def is_version_file(path: str) -> bool:
    return _pattern_for(path) is not None


def version_files(repo: Path) -> list[str]:
    """Tracked version files at the root or at most two directories down."""
    found = []
    for path in _out(repo, "ls-files").splitlines():
        if path.count("/") <= 2 and _pattern_for(path) is not None:
            found.append(path)
    return sorted(found)


def read_version(path: str, text: str | None) -> str | None:
    pattern = _pattern_for(path)
    if pattern is None or text is None:
        return None
    m = pattern.search(text)
    return m.group(2) if m else None


def _parse(v: str) -> tuple[int, int, int]:
    a, b, c = (int(x) for x in v.split("."))
    return a, b, c


def bump_version(v: str, kind: str) -> str:
    major, minor, patch = _parse(v)
    if kind == "major":
        return f"{major + 1}.0.0"
    if kind == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def decide_bump(branch: str | None, base: str | None, kind: str = "patch") -> dict:
    """The bump decision table for one version file."""
    if branch is None:
        return {"action": "skip", "reason": "no version on the branch"}
    if base is None:
        return {"action": "skip", "reason": "file is new on the branch"}
    if _parse(branch) > _parse(base):
        return {"action": "skip", "reason": "already bumped", "version": branch}
    return {"action": "bump", "from": branch, "to": bump_version(base, kind), "kind": kind}


def bump_kind(arg: str | None) -> str:
    kind = arg or os.environ.get("QUOIN_PR_DEFAULT_BUMP", "").strip().lower() or "patch"
    if kind not in BUMP_KINDS:
        raise ValueError(f"bump kind must be one of {', '.join(BUMP_KINDS)}, got {kind!r}")
    return kind


def _show(repo: Path, ref: str, path: str) -> str | None:
    proc = _git(repo, "show", f"{ref}:{path}")
    return proc.stdout if proc.returncode == 0 else None


def relabel_changelog(text: str, base_text: str | None, version: str) -> str:
    """Point the branch's own changelog entries at ``version``.

    Only lines of the ``## [Unreleased]`` section that the base does not
    have are touched, so released entries and the base's own unreleased
    entries keep their labels.
    """
    base_lines = set((base_text or "").splitlines())
    out, unreleased = [], False
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            unreleased = line.startswith("## [Unreleased]")
        elif unreleased and line.rstrip("\r\n") not in base_lines:
            line = _LABEL.sub(f"(v{version})", line)
        out.append(line)
    return "".join(out)


# ── conflict resolution ──────────────────────────────────────────────────────

def _hunks(text: str):
    """Split conflicted text into plain lines and (ours, base, theirs) hunks.

    ``base`` is None unless the conflict was written in diff3 style.
    """
    lines = text.splitlines(keepends=True)
    parts, i = [], 0
    while i < len(lines):
        if not lines[i].startswith("<<<<<<<"):
            parts.append(lines[i])
            i += 1
            continue
        ours, base, theirs, side = [], None, [], "ours"
        i += 1
        while i < len(lines) and not lines[i].startswith(">>>>>>>"):
            line = lines[i]
            if line.startswith("|||||||"):
                side, base = "base", []
            elif line.startswith("=======") and side in ("ours", "base"):
                side = "theirs"
            elif side == "ours":
                ours.append(line)
            elif side == "base":
                base.append(line)
            elif side == "theirs":
                theirs.append(line)
            i += 1
        if i >= len(lines):
            raise ValueError("unterminated conflict")
        parts.append((ours, base, theirs))
        i += 1
    return parts


def resolve_version_conflict(path: str, text: str) -> str | None:
    """Take the base side of hunks that differ only in the version line."""
    pattern = _pattern_for(path)
    out, parts = [], _hunks(text)
    if not any(isinstance(p, tuple) for p in parts):
        return None
    for part in parts:
        if isinstance(part, str):
            out.append(part)
            continue
        ours, _base, theirs = part

        def strip(side):
            return [pattern.sub(r"\g<1>X\g<3>", line) for line in side]

        if strip(ours) != strip(theirs):
            return None
        out.extend(ours)
    return "".join(out)


def _blank(line: str) -> bool:
    return not line.strip()


def resolve_changelog_conflict(text: str) -> str | None:
    """Keep both sides of hunks inside ``## [Unreleased]``, branch entries first.

    Only hunks where both sides purely add lines are resolved: a diff3 base
    section must be blank, or an edited or removed entry would come back.
    """
    out, section, parts = [], None, _hunks(text)
    if not any(isinstance(p, tuple) for p in parts):
        return None
    for part in parts:
        if isinstance(part, str):
            if part.startswith("## "):
                section = part
            out.append(part)
            continue
        ours, common, theirs = part
        if section is None or not section.startswith("## [Unreleased]"):
            return None
        if common is None or any(not _blank(line) for line in common):
            return None
        if any(line.startswith("## ") for line in ours + theirs):
            return None
        mine = list(theirs)
        while mine and _blank(mine[-1]):
            mine.pop()
        base = list(ours)
        while base and _blank(base[0]):
            base.pop(0)
        if mine and base:
            if not mine[-1].endswith("\n"):
                mine[-1] += "\n"
            out.extend(mine + ["\n"] + base)
        else:
            out.extend(mine or base)
    return "".join(out)


def _resolve_file(repo: Path, path: str) -> bool:
    file = repo / path
    try:
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    try:
        if path == CHANGELOG:
            resolved = resolve_changelog_conflict(text)
        elif is_version_file(path):
            resolved = resolve_version_conflict(path, text)
        else:
            return False
    except ValueError:
        return False
    if resolved is None:
        return False
    file.write_text(resolved, encoding="utf-8")
    _git(repo, "add", "--", path, check=True)
    return True


def _conflicted(repo: Path) -> list[str]:
    return [p for p in _out(repo, "diff", "--name-only", "--diff-filter=U").splitlines() if p]


def _rebasing(repo: Path) -> bool:
    git_dir = Path(_out(repo, "rev-parse", "--absolute-git-dir"))
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


_NO_EDITOR = {"GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true"}


def rebase_onto(repo: Path, upstream: str) -> dict:
    """Rebase HEAD onto ``upstream``, resolving routine conflicts."""
    resolved: set[str] = set()
    proc = _git(repo, "-c", "merge.conflictStyle=diff3", "rebase", upstream, env=_NO_EDITOR)
    if proc.returncode != 0 and not _rebasing(repo):
        return {"ok": False, "started": False, "files": [], "error": (proc.stderr or proc.stdout).strip()}
    for _ in range(1000):
        if not _rebasing(repo):
            if proc.returncode != 0:
                return {"ok": False, "files": [], "error": (proc.stderr or proc.stdout).strip()}
            return {"ok": True, "resolved": sorted(resolved)}
        files = _conflicted(repo)
        if not files:
            return _abort(repo, [], (proc.stderr or proc.stdout).strip())
        blocking = [p for p in files if not _resolve_file(repo, p)]
        if blocking:
            return _abort(repo, blocking)
        resolved.update(files)
        if _git(repo, "diff", "--cached", "--quiet").returncode == 0:
            proc = _git(repo, "-c", "merge.conflictStyle=diff3", "rebase", "--skip", env=_NO_EDITOR)
        else:
            proc = _git(repo, "-c", "merge.conflictStyle=diff3", "rebase", "--continue", env=_NO_EDITOR)
    return _abort(repo, [], "rebase did not finish")


def _abort(repo: Path, files: list[str], error: str = "") -> dict:
    _git(repo, "rebase", "--abort")
    out = {"ok": False, "files": sorted(files)}
    if error:
        out["error"] = error
    return out


# ── subcommands ──────────────────────────────────────────────────────────────

def cmd_status(repo: Path) -> tuple[dict, int]:
    tracked = _git(repo, "status", "--porcelain", "--untracked-files=no", check=True).stdout.splitlines()
    untracked = _out(repo, "ls-files", "--others", "--exclude-standard").splitlines()
    result = {"clean": not tracked, "tracked": tracked, "untracked": [u for u in untracked if u]}
    return result, 0 if not tracked else 1


def _error(message: str) -> tuple[dict, int]:
    return {"action": "error", "error": message}, 2


def _valid_branch(repo: Path, name: str) -> bool:
    return bool(name) and not name.startswith("-") and \
        _git(repo, "check-ref-format", "--branch", name).returncode == 0


def cmd_freshen(repo: Path, base: str, remote: str = "origin") -> tuple[dict, int]:
    if _rebasing(repo):
        return _error("a rebase is already in progress; finish or abort it first")
    branch = _out(repo, "branch", "--show-current")
    for name in (branch, base, remote):
        if not _valid_branch(repo, name):
            return _error(f"not a valid branch or remote name: {name!r}")
    remote_head = _git(repo, "ls-remote", remote, f"refs/heads/{branch}").stdout.split()
    already_pushed = bool(remote_head)
    before = _out(repo, "rev-parse", "HEAD")
    if already_pushed:
        _git(repo, "fetch", remote, f"refs/heads/{branch}")
        if _git(repo, "merge-base", "--is-ancestor", remote_head[0], before).returncode != 0:
            return _error(f"{remote}/{branch} has commits the local branch does not; "
                          "pull or merge them before running /pr")
    lease = f"{branch}:{remote_head[0]}" if remote_head else None
    fetched = _git(repo, "fetch", remote, f"refs/heads/{base}")
    if fetched.returncode != 0:
        return _error(fetched.stderr.strip())
    upstream = _out(repo, "rev-parse", "FETCH_HEAD")
    behind = int(_out(repo, "rev-list", "--count", f"HEAD..{upstream}"))
    result = {"branch": branch, "base": base, "upstream": upstream, "behind": behind,
              "already_pushed": already_pushed, "lease": lease}
    if behind == 0:
        return dict(result, action="up_to_date"), 0
    outcome = rebase_onto(repo, upstream)
    if outcome["ok"]:
        return dict(result, action="rebased", before=before, resolved=outcome["resolved"]), 0
    if outcome.get("started") is False:
        return dict(result, action="error", error=outcome["error"]), 2
    result.update(action="conflict", files=outcome["files"])
    if outcome.get("error"):
        result["error"] = outcome["error"]
    return result, 3


def cmd_bump(repo: Path, base_ref: str, kind_arg: str | None, apply: bool) -> tuple[dict, int]:
    kind = bump_kind(kind_arg)
    if base_ref.startswith("-") or _git(repo, "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}").returncode != 0:
        return _error(f"base ref not found: {base_ref!r}")
    decisions = []
    for path in version_files(repo):
        branch_v = read_version(path, (repo / path).read_text(encoding="utf-8"))
        if branch_v is None:
            continue
        base_v = read_version(path, _show(repo, base_ref, path))
        decisions.append(dict(decide_bump(branch_v, base_v, kind), file=path))
    to_bump = [d for d in decisions if d["action"] == "bump"]
    result = {"kind": kind, "files": decisions, "committed": False}
    if not to_bump:
        result["action"] = "skip" if decisions else "no_version_file"
        return result, 0
    targets = sorted({d["to"] for d in to_bump}, key=_parse)
    result.update(action="bump", version=targets[-1])
    if not apply:
        return result, 0
    changed = []
    for d in to_bump:
        file = repo / d["file"]
        pattern = _pattern_for(d["file"])
        text = file.read_text(encoding="utf-8")
        file.write_text(pattern.sub(lambda m: m.group(1) + d["to"] + m.group(3), text, count=1), encoding="utf-8")
        changed.append(d["file"])
    changelog = repo / CHANGELOG
    if changelog.exists():
        text = changelog.read_text(encoding="utf-8")
        new = relabel_changelog(text, _show(repo, base_ref, CHANGELOG), targets[-1])
        if new != text:
            changelog.write_text(new, encoding="utf-8")
            changed.append(CHANGELOG)
    _git(repo, "add", "--", *changed, check=True)
    _git(repo, "commit", "-m", f"chore: bump version to {targets[-1]}", "--", *changed, check=True)
    result.update(committed=True, changed=changed)
    return result, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=".", help="repository (default: cwd)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("freshen")
    p.add_argument("--base", required=True, help="base branch name in the remote")
    p.add_argument("--remote", default="origin")
    p = sub.add_parser("bump")
    p.add_argument("--base-ref", required=True, help="git ref of the base, e.g. origin/main")
    p.add_argument("--bump", choices=BUMP_KINDS, default=None)
    p.add_argument("--apply", action="store_true", help="write, relabel and commit")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    try:
        if args.cmd == "status":
            result, code = cmd_status(repo)
        elif args.cmd == "freshen":
            result, code = cmd_freshen(repo, args.base, args.remote)
        else:
            result, code = cmd_bump(repo, args.base_ref, args.bump, args.apply)
    except (RuntimeError, ValueError) as exc:
        result, code = {"action": "error", "error": str(exc)}, 2
    print(json.dumps(result, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
