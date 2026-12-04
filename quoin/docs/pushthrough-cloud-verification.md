# Cloud push-through: platform checks

Tier 1 reference. The cloud mode of `/pushthrough` rests on platform behaviour that the code assumes but nobody has confirmed. Every assumption lives in one dictionary, `CLOUD_FACTS` in the helper, with a status of `verified` or `to-verify`. This checklist confirms the open ones.

The pipeline never runs this checklist. A person runs it, with a live claude.ai account, a scratch repository and a throwaway pull request. No automated test makes a GitHub, Slack or scheduler call.

## Checklist

1. Create, list, update and delete a scheduled task from the CLI with `/schedule`. Note the shortest recurring interval and whether delete works from the CLI.
2. Inside a cloud run, create a one-off run one hour ahead and list it. Note the tool name, the time format it takes (an ISO-8601 UTC time or a one-shot cron) and whether a gap shorter than an hour is accepted.
3. After a one-off run has fired, list the tasks again: is it still listed, and disabled? Note how late runs start.
4. Create a task with the calendar cron `7 8-18 3-10 12 *`, and one with a `CRON_TZ=` prefix. Note whether each is accepted at creation, or only through an update.
5. Inside a run, delete or pause that run's own schedule.
6. Inside a run, run `gh auth status`, `gh pr view` on the scratch pull request and a dry check of the update-branch call.
7. Inside a run, run `python3 --version` (3.10 or later is needed), then `python3 -m pip install quoin==VERSION`, then look the helper up with `find_spec` from the same `python3`.
8. Inside a run, list the Slack tool names and post a thread reply as the person in auto mode.
9. Inside a run, send a Slack direct message to the person.
10. Remove a reviewer and add them again; note whether GitHub sends a new notification.
11. Run one no-op task with a long prompt and note the usage it draws.
12. End to end: start `/pushthrough` in cloud mode on the scratch pull request, approve it, and confirm that a chain schedules nothing more (or that a recurring schedule's later fires exit at once). Then stop and restart on the same pull request and confirm the old link exits and the new chain continues.

## Platform facts

Record what you observe in the last column.

| Key | Assumed value | Status | How to check | Observed result |
|---|---|---|---|---|
| `chain_from_run` | true | to-verify | Step 2: from inside a cloud run, create a one-off run one hour ahead. | |
| `schedule_tool` | the schedule skill's create/list/update tool | to-verify | Step 2: note the exact tool name the run uses to create and list scheduled tasks. | |
| `one_off_time_format` | ISO-8601 UTC | to-verify | Step 2: note whether the tool takes an ISO-8601 UTC time or a one-shot cron. | |
| `chain_gap_min` | 60 | to-verify | Step 2: try a one-off run sooner than an hour and note whether it is accepted. | |
| `run_lateness_max_min` | 30 | to-verify | Step 3: note how many minutes after its scheduled time a run starts. | |
| `recurring_min_interval_min` | 60 | verified | Step 1: create a recurring task from the CLI and note the shortest interval it accepts. | |
| `cron_tz_prefix` | false | to-verify | Step 4: create a task with a `CRON_TZ=` cron and note whether it is accepted. | |
| `cron_at_create` | true | to-verify | Step 4: create a task with the calendar cron directly, else create it hourly and update the cron. | |
| `cli_can_delete_schedule` | false | to-verify | Step 1: delete a scheduled task from the CLI, or note that only the web UI can. | |
| `run_can_delete_schedule` | false | to-verify | Step 5: from inside a run, delete or pause its own schedule. | |
| `fired_one_off_listed` | true | to-verify | Step 3: after a one-off run fired, list the tasks and note whether it is still listed and disabled. | |
| `account_connector_prefix` | mcp__claude_ai_ | to-verify | Step 8: list the Slack tool names inside a run and note their common prefix. | |
| `gh_in_cloud` | true | to-verify | Step 6: in a run, `gh auth status`, `gh pr view` and an update-branch dry check. | |
| `pypi_reachable` | true | verified | Step 7: in a run, install the package with `python3 -m pip install`. | |
| `cloud_python_ok` | true | to-verify | Step 7: in a run, `python3 --version` is 3.10 or later and the `find_spec` lookup works from the same interpreter. | |
| `acts_as_person` | true | verified | Step 12: GitHub and Slack actions from a run appear as the person. | |
| `slack_post_passes_auto_mode` | true | to-verify | Step 8: a thread reply from a run goes through in auto mode. | |
| `self_dm_supported` | true | to-verify | Step 9: a run sends a Slack direct message to the person. | |
| `rerequest_notifies` | true | to-verify | Step 10: removing then adding a reviewer sends a new notification. | |
| `max_prompt_chars` | 12000 | to-verify | Step 11: a no-op run with a long prompt; note the longest prompt accepted and the usage it draws. | |

## After the spike

- Edit the values and statuses in `CLOUD_FACTS`; nothing else reads a platform assumption.
- If a run cannot create a one-off run, set `QUOIN_PUSHTHROUGH_CLOUD=recurring` to use one recurring schedule instead of a chain.
- If runs have no GitHub API access, set `QUOIN_PUSHTHROUGH_CLOUD=off` so every start runs locally.
