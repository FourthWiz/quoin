# Pushthrough: cloud loops

Read this only when Start picks cloud, or when Stop or Status meet a loop whose `loop.mode` is `cloud`. Shorthand (`H`, `P`, `SID`, `FACTS`) is the one defined in SKILL.md. A cloud loop is either a chain of one-off runs (each run books the next one while no stop condition fired) or one recurring hourly schedule; both run the prompt from `H render-cloud-prompt --state P`.

## Create

1. When this start replaces a cloud loop that is not stopped: `H cloud-sync --state P` first (a cloud run may already have stopped it; then skip the stop), else `H stop --state P --reason stopped_by_user` first (its stop note makes the old link exit). When the result has `stop_note_posted` false, run the same stop once more (it returns `already_stopped` and retries the note). Still false: report "the old cloud loop could not be told to stop (REASON); not starting a second one" and stop, so two chains never nudge the same PR.
2. Run `H init --mode cloud [--cloud-mode M] --pr URL --channel C --recipients @FILE [--slack-thread @FILE] [--self-slack ID] [--window W] [--tz T] [--cap N] --session SID [--replace]` with the arguments of the confirmed dry run. A refusal: print `message` and stop.
3. Take the run prompt from `H render-cloud-prompt --state P` and keep it in `$PROJECT_ROOT/.workflow_artifacts/cache/pushthrough-N-prompt.tmp.txt` (`N` is the PR number).
4. Recurring: `H cron --state P`, then create the recurring task through the schedule skill with the loop-scoped name `schedule_name`, the repository, the prompt, its `cron`, and the Slack connector attached when the channel is Slack or `--self-slack` was passed. When `cron_at_create` in `FACTS` is false, create it with an hourly cron first and set the calendar cron afterwards with the schedule skill's update. Chain: `H next-run --state P`, then create a one-off run named `schedule_name` at its `run_at` (its `one_off_cron` when the tool takes a one-shot cron) with the same prompt and the same connector rule.
5. When creation fails: `H stop --state P --reason cloud_create_failed`, then `AskUserQuestion` with "run locally instead" and "cancel", showing the reason. Local: `H init --mode local --replace --pr URL --channel C --recipients @FILE --session SID` then SKILL.md steps 7 and 8. Cancel: stop.
6. Record the schedule: `H set-schedule --state P --id ID (--cron C | --run-at T)`.
7. First pass now: `H tick --stateless --state P --no-chain`, and act on it like a cloud run does: a Slack nudge `text` is posted unchanged to the thread, a `stop` prints `report` and sends `self_dm` to yourself when it is present. The reminder is then recorded where the cloud runs read it (the Slack thread or the PR marker).
8. Delete the temp prompt file and the recipients and thread temp files with `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fsops.py rm PATH`. End with one line: cloud loop started, its name, the first run time, `/pushthrough stop` and `/pushthrough status`.

## Stop

Run `H cloud-sync --state P --schedules @FILE` first; when it returns a `stopped`, a cloud run already stopped the loop: skip the stop note and go straight to the schedule deletion below. Otherwise `H stop --state P --reason stopped_by_user` posts the stop note on the PR (or edits the marker comment a run created) and returns `schedule_name`. Then list the scheduled tasks named `schedule_name` through the schedule skill and delete the enabled ones when `cli_can_delete_schedule` in `FACTS` is true. Otherwise say: "the next cloud run will see the stop note and exit without booking another; you can delete it now in the web UI". Print `report`; when `stop_note_posted` is false, say the pending run may still run once more.

## Status

Run `H cloud-sync --state P --schedules @FILE` (the file the Reap step wrote), then `H status --state P`. Render where it runs (cloud, mode), `loop_status`, the schedule entry named `schedule_name` (enabled, next run), `last_reminder` (count and time, read from the PR or the Slack thread), window and time zone, lifetime end, the last 5 events and `live_error` when present. `status` gives no next action for a cloud loop: cloud runs keep their own history. When `loop_dead` is true, add the text from `## Dead loop`; Status only reports it.

## Trust

The loop's own markers are read from comments by the person's stored login or the viewer login; a collaborator with write access can edit such a comment and so change the count or insert a stop marker. That needs repository write power the person's collaborators already hold, so it is documented, not guarded.

## Reap

The output of the Reap step in SKILL.md is used here and in Start: `live` is true for an enabled entry whose loop is not over. A cloud loop of this PR whose entry is `live` and whose `loop_id` differs from the local state's loop counts as a duplicate. When `cli_can_delete_schedule` is false, stopped loops keep their listed entries until the person removes them in the web UI; those entries never block a restart.

## Dead loop

Say "the cloud chain seems to have ended without a stop note (last run LAST)", where LAST is `last_reminder.last` or the last schedule time. Nothing is stopped automatically.
- Start: `AskUserQuestion` with "stop it and start a new cloud loop" and "cancel". On the first choice only: `H stop --state P --reason chain_dead` (it posts the stop note so a late link exits and marks the state stopped), then continue at step 2 of Start with a new loop id and schedule name, passing `--replace` to both `init` calls. Cancel touches nothing.
- Status: report it read-only and suggest `/pushthrough` (it offers the restart) or `/pushthrough stop`.
