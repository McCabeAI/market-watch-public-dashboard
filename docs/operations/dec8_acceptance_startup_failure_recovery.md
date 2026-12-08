# Dec 8 acceptance startup failure recovery (PR 394)

Run this procedure only after the repair PR is merged to `main`.

## What failed

Accept ACP Overnight Output GitHub Actions runs [48050617840](https://github.com/McCabeAI/market-watch-public-dashboard/actions/runs/48050617840) (2026-12-08T11:31:41Z) and [48174377411](https://github.com/McCabeAI/market-watch-public-dashboard/actions/runs/48174377411) (2026-12-08T22:15:28Z) concluded `startup_failure` with **zero jobs** on `pull_request_target` for PR 394 head `dd84af9a0557f1d6a82772730174f97d23f25d8d`. No validator ran. Failed-jobs retry returned HTTP **403** because there are no jobs to rerun. Closing and reopening the unchanged PR reproduced `startup_failure`; that is not a recovery path.

## Why existing dispatch cannot recover today

- `scripts/market_watch_launch/recover_accepted_finalization.sh` and `.github/workflows/recover-accepted-finalization.yml` require the immutable inbox file already on `main` and replay stages 06–07 only.
- PR 394 is open and unmerged. `data/overnight/inbox/overnight-20261208/scheduled_output.json` is absent on main at `68450949366714b656a3140764a7b06b4bc339e4`.
- Launch `mwl-20261208T090514Z-99a0b871` stages `06_acceptance` and `07_finalize` are `pending`.
- Review `review-001` is `frozen`, packet `bff0ee49874a77b7c98f39abe54b3e648df08854e65a304f9e46ac9c720be20e`.

Do **not** hand-merge the provider PR, edit launch JSON or books to simulate acceptance, or rerun traders, freeze, or the overnight pipeline.

## Pre-dispatch eligibility (after repair is on main)

Stop if any of these changed:

- PR 394 not open, or head not `dd84af9a0557f1d6a82772730174f97d23f25d8d`, or base not `main`
- Another open PR delivers `data/overnight/inbox/overnight-20261208/scheduled_output.json`
- Review `review-001` not `frozen`
- Starting book content hashes not `26987cd34beef47d781364cfeb9d8299a31a15bd913fd725828d8ebf70e1226c` (trader) and `b14eab32d52f76c301692b1b25dd6ab357d8b3494d23d414ef229fbaad31f9f3` (PM)
- Git blobs on `main` not `de681d2e3098ccbb9251337a4bdc8ec99f60801f` (trader books) and `e852a42ffce44710b5df44ab9d5dd079b12cf627` (PM books)
- A newer freeze superseded launch `mwl-20261208T090514Z-99a0b871`
- Any Accept ACP Overnight Output or recovery workflow run for this head is queued or in progress

## Local fixture proof (no network, no mutation)

```bash
ACCEPTANCE_RECOVERY_FIXTURE_DIR=tests/fixtures/overnight_acceptance_recovery/dec8 \
ACCEPTANCE_RECOVERY_EXECUTE=0 \
bash scripts/overnight/recover_startup_failed_acceptance.sh
```

Expect exit code **0** and plan JSON with `action` `accept`, `reason` `startup_failed_zero_jobs`.

## Live dispatch (once, from trusted main)

Only if the re-check passed:

```bash
gh workflow run recover-overnight-acceptance.yml --ref main \
  -f pr_number=394 \
  -f expected_head_sha=dd84af9a0557f1d6a82772730174f97d23f25d8d \
  -f expected_launch_id=mwl-20261208T090514Z-99a0b871 \
  -f expected_review_id=review-001 \
  -f expected_run_id=overnight-20261208 \
  -f expected_packet_sha256=bff0ee49874a77b7c98f39abe54b3e648df08854e65a304f9e46ac9c720be20e
```

At most **two** failed recovery dispatches are allowed; the printed plan JSON includes the count. A third non-success recovery dispatch is refused (`retry_bound`). Do not loop. Do not `gh run rerun --failed` on runs 48050617840 or 48174377411.

The recovery workflow checks out **`main` only**, downloads the one inbox JSON from the PR, and re-checks canonical book blobs immediately before merge. Stages already accepted, finalized, or published are resumed or reconciled without re-applying books or P&L. A confirmed Pages dispatch is not repeated.

## Expected artifacts after a successful live run

(Not claimed to exist today.)

- PR 394 merged; inbox sha256 `4be52221bd88cb01dcb2153dc36833fe15679d886e7b5d5180720815e88494ac` on `main`
- Review status `accepted`
- Launch stages `06_acceptance` and `07_finalize` `succeeded`
- Pages continuation shows `dispatch_confirmed` true with a numeric run id, or `production_published` true
- Live site publication is verified only via that Pages run’s success and the existing pages publication reconcile — this document does not claim the site was published.

## Authoring note

This repair was not live-dispatched by the authoring agent.