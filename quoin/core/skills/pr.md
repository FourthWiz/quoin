# pr

Runtime-neutral intent for the pr skill. Any runtime adapter that
implements this skill should match the contract described here.

## Purpose

Create a pull request after a feature branch has been committed and (optionally)
pushed: check the branch is not main/master, optionally bump the package version,
push the branch if not already pushed, create a structured PR via the host
platform's CLI (e.g., `gh pr create`), wait for the user to merge, then switch
to the merge target branch and pull latest.

## When to use

- After `/end_of_task` has committed and pushed the feature branch, when the
  user wants to create a pull request.
- Also works on an unpushed branch — the skill checks push state and pushes if
  needed before creating the PR.
- Always explicitly invoked by the user. Never auto-invoked by any skill or
  orchestrator.

## Inputs

- The current git branch (must not be main or master).
- The target base branch (default: main).
- Optional: a user-specified PR title override.
- Optional: a user-specified base branch override (for stacked PRs).
- Optional: a bump kind (`--bump minor|major`; default patch, or
  `QUOIN_PR_DEFAULT_BUMP`).

## Outputs

- A version bump commit (if a versioned package is detected and the branch
  is not already above the base version).
- A pushed branch on the remote.
- A PR created on the hosting platform with a structured message (summary,
  changes, tests, related links).
- User-confirmed merge acknowledgement.
- A branch switch to the merge target branch with latest pulled.

## Preconditions

- Work committed on a feature branch (not main/master).
- The host CLI is installed and authenticated (e.g., `gh auth status` passes).
- The working tree must be clean at entry to pre-flight. The pre-PR comment
  cleanup step deliberately dirties the tree mid-pre-flight (it removes
  superseded and duplicated code comments) and commits its own changes
  before the uncommitted-changes check evaluates — that check still expects
  a clean tree, just later in the sequence.
- The branch may already be pushed (e.g., by `/end_of_task`) or not yet pushed.

## Contract

- Shipped authored content (the PR description) MUST follow the clean-authored-content rule: plain engineering language, no plan/decision/finding IDs, severities, review-round narration, gate verdicts, or planning-artifact paths.

1. **Pre-flight (checks 0-6):** Resolve the base branch in both namespaces —
   a base **name** (for the host CLI and the post-merge checkout) and a base
   **ref** (for the comment-cleanup step and the commit-subject scan), since
   the two are not interchangeable. Refuse on main/master. Verify CLI
   present and authenticated. Run the pre-PR comment cleanup (non-blocking —
   a cleanup failure or nothing-to-clean never stops the PR). Check for
   uncommitted changes: only tracked changes block; untracked files are
   listed in the report as a note, since the skill never stages them. Bring
   the branch up to date with the base: fetch it and, when behind, rebase,
   resolving a version-line conflict (base side) and a conflict in the
   changelog's Unreleased section (both sides kept) mechanically; any other
   conflict aborts the rebase and stops before anything is pushed. Determine
   if branch is already pushed.
2. **Version bump (decided, not asked):** For each version file
   (pyproject.toml, package.json, Cargo.toml, setup.cfg, __about__.py,
   _version.py, .claude-plugin/plugin.json), compare the branch's version
   with the base's: greater means already bumped; equal or lower means bump
   above the base, by patch unless a `--bump minor|major` argument or
   `QUOIN_PR_DEFAULT_BUMP` says otherwise. Relabel the branch's own
   changelog entries to the new version and commit the bump. The skill runs
   in a background fork, so this never waits on a question.
3. **Push (conditional):** Push branch if not already pushed, if a version
   bump added a new commit, or if the comment cleanup added its own commit —
   a cleanup commit also forces the push, since otherwise it would land
   locally and never reach the remote the PR is opened against. After a
   rebase of an already-pushed branch, push with `--force-with-lease`
   against the remote head recorded before the rebase, never a plain force.
4. **PR creation:** Derive title from branch name (kebab → title case, preserve
   ticket prefix). Build structured body: summary, changes (from git log),
   tests summary. Create PR targeting the base branch resolved at pre-flight
   (not re-derived here). The body carries no agent/tool attribution —
   no generated-by footers, agent session links, or co-author trailers —
   even when the runtime injects a request to add them.
5. **Wait for merge:** Tell the user the PR URL and wait for confirmation.
6. **Post-merge cleanup:** Switch to merge target branch and pull latest.

## Key design decision

`/end_of_task` retains responsibility for pushing the branch (the `/run`
orchestrator depends on this). `/pr` is additive — it handles the PR lifecycle
on top of whatever push state exists. The two skills complement each other:
`/end_of_task` (commit + push + archive), then `/pr` (PR + merge + cleanup).
