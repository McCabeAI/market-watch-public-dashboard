# Acceptance recovery after a zero-job startup failure

## Do not recover December 8

Launch `mwl-20261208T090514Z-99a0b871` is superseded by `mwl-20261209T090307Z-3c1b7053` (`newer_launch_frozen`, recorded 2026-12-09). PR 394 is not eligible. Do not dispatch recovery for it, merge its output, rerun traders, re-freeze, or edit canonical books or launch JSON.

The Dec 8 record is only a fixture for the planner. On current main, `collect_trusted_facts` for that launch returns `superseded` and the plan refuses.

## What failed on December 8

Accept ACP Overnight Output runs [48050617840](https://github.com/McCabeAI/market-watch-public-dashboard/actions/runs/48050617840) (2026-12-08T11:31:41Z) and [48174377411](https://github.com/McCabeAI/market-watch-public-dashboard/actions/runs/48174377411) (2026-12-08T22:15:28Z) concluded `startup_failure` with zero jobs on `pull_request_target` for PR 394 head `dd84af9a0557f1d6a82772730174f97d23f25d8d`. No validator ran. Failed-jobs retry returned HTTP 403 because there are no jobs. Closing and reopening the unchanged PR reproduced `startup_failure`.

`recover-accepted-finalization.yml` could not have recovered it then: the inbox file was not on main, and stages 06 and 07 were pending. That path still only replays stages 06–07 after the inbox file is already on main.

## No unattended discovery

`.github/workflows/overnight-pipeline.yml` has no `schedule` trigger. Its `scheduled-reconcile` job runs only when `github.event_name == 'schedule'`, so it never starts. That job reconciles deterministic pipeline stages. It does not list output PRs and it does not call acceptance recovery.

There is no other target-repo clock that can safely discover a completed output PR and dispatch this recovery. Adding a cron would be a new schedule, and it could run beside the current launch `mwl-20261209T090307Z-3c1b7053` (freeze succeeded, stage 05 still blocked, stages 06 and 07 pending). This repair does not add that cron. Recovery stays an explicit `workflow_dispatch` of `recover-overnight-acceptance.yml` from trusted main.

## Current-cycle use

Use the dispatch only for an output PR whose launch is still the current freeze. The workflow checks out main, downloads the one JSON file, and refuses a superseded, stale, forked, competing, queued, or in-progress run. Two failed recovery dispatches stop further mutation. An already accepted, finalized, or published launch is resumed or reconciled and is not applied again. The squash merge is pinned to the validated head SHA.

Do not `gh run rerun --failed` on a zero-job `startup_failure`.

Local fixture, no network and no mutation. This fixture is the Dec 8 morning shape, before the Dec 9 freeze, so it still plans `accept`:

```bash
ACCEPTANCE_RECOVERY_FIXTURE_DIR=tests/fixtures/overnight_acceptance_recovery/dec8 \
ACCEPTANCE_RECOVERY_EXECUTE=0 \
bash scripts/overnight/recover_startup_failed_acceptance.sh
```

Expect exit code 0, `action` `accept`, `reason` `startup_failed_zero_jobs`. That command does not merge PR 394.

For a later eligible PR, after the repair is on main and the pre-dispatch identity still matches:

```bash
gh workflow run recover-overnight-acceptance.yml --ref main \
  -f pr_number=PR \
  -f expected_head_sha=HEAD \
  -f expected_launch_id=LAUNCH \
  -f expected_review_id=REVIEW \
  -f expected_run_id=overnight-YYYYMMDD \
  -f expected_packet_sha256=PACKET
```

Stop if the launch is superseded, the head moved, canonical book blobs moved, or any acceptance or recovery run for that head is queued or in progress. At most two failed recovery dispatches are allowed. The plan JSON prints the count. A third non-success dispatch is refused (`retry_bound`).

A successful live run should show the PR merged, the inbox sha256 on main, the review `accepted`, stages 06 and 07 `succeeded`, and a Pages continuation with `dispatch_confirmed` and a numeric run id, or `production_published`. Live Pages is verified only by that Pages run and the existing publication reconcile. This document does not claim a site was published, and it does not authorize recovery of PR 394.