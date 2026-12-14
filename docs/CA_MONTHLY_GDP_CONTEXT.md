# Canadian monthly industry GDP on the Activity card

## What is scored

From 2026-12-14 the Canadian Activity GDP component (`CA.Activity.gdp_domestic_demand`, weight 0.6) is scored on **monthly GDP by industry**, all industries (Statistics Canada table 36-10-0434-01, vector `v65201210`, score series `GDP_monthly_all_industries_v65201210`, transformation `mom_sa_pct`).

- Reading: the **equal blend of the three-month and six-month annualized rates**, each compounded from month-on-month changes (`mom_sa_compound_annualized_blend_n3_n6`). Window: six consecutive months.
- Complete windows only (`require_complete_window`): if any of the six months is missing the component is unobserved, its coverage contribution is 0 and `short_window` is true. It is never scored on a shorter run.
- Momentum: the three-month annualized rate is carried beside the level (`component_state.momentum`, `scored: false`) and shown on Country Detail. It does not enter the score.
- Anchor: 1.8 percent, Canadian potential growth. Unchanged.
- Scale: 10 points per percentage point. Unchanged.

**Quarterly expenditure GDP** (`GDP_real_market_prices_qq_v1594571783`, `qoq_sa_pct`) is no longer a score input. It stays in history and is shown as context.

## Why

Quarterly GDP arrives about two months after the quarter ends, and the old reading averaged two quarters, so the score described growth from up to eight months earlier. Monthly GDP arrives about two months after the month and the reading covers three months.

The test in `research/state_calling/` (see its README, "Timely activity test") asks one question: in months when the economy was expanding, did the reading, using only data published by that month-end, rank slow-growth months (under 1.5 percent over the centred year) below fast-growth months (over 2.5 percent)? 50 percent is a coin flip.

| GDP measurement (revised data) | from 1997 | 2006 on | without 2020-21 | noise (sd 2010-19) |
|---|---|---|---|---|
| Quarterly, last two quarters (scored until now) | 68 | 64 | 61 | 1.47 |
| Quarterly, latest quarter | 71 | 67 | 65 | 1.94 |
| Monthly, three months annualized (PR 411 as first opened) | 81 | 79 | 78 | 2.07 |
| Monthly, six months annualized | 79 | 76 | 74 | 1.41 |
| Monthly, equal blend of three and six months (**scored now**) | 82 | 80 | 78 | 1.60 |

### On what was actually published at the time

Statistics Canada keeps every release of monthly GDP by industry (real-time table 36-10-0491-01, 142 releases from 2015-03-03 to 2026-11-30) and of quarterly expenditure GDP (36-10-0431, 57 releases from 2012-11-30). `research/state_calling/ca_gdp_measures.py` rebuilds each reading at every month-end from the newest release published by then. The truth is still today's revised growth. Monthly sample: 141 month-ends from 2015-03, of which 43 slow and 53 fast.

| GDP measurement | as first published | without 2020-21 | same months on revised data | mean gap to the revised reading |
|---|---|---|---|---|
| Quarterly, last two quarters | 62 | 61 | 65 / 62 | 1.1 pts |
| Quarterly, latest quarter | 65 | 64 | 67 / 63 | 1.6 pts |
| Monthly, three months annualized | 82 | 80 | 80 / 79 | 1.5 pts |
| Monthly, six months annualized | 80 | 82 | 79 / 77 | 0.9 pts |
| Monthly, equal blend (**scored now**) | 87 | 85 | 83 / 81 | 1.0 pts |

The quarterly rows above start in 2012-11 and the monthly rows in 2015-03, so they are not on the same dates. On the **identical 141 month-ends** (2015-03 to 2026-11, every measure present; `first_release_same_dates` in the results file):

| GDP measurement, as first published | all 141 months | without 2020-21 | before 2020 | 2022 on |
|---|---|---|---|---|
| Quarterly, last two quarters (scored before) | 66.5 | 68.2 | 80.0 | 53.0 |
| Quarterly, latest quarter | 69.4 | 70.3 | 71.9 | 67.0 |
| Monthly, three months annualized | 82.2 | 80.2 | 74.3 | 88.1 |
| Monthly, six months annualized | 80.3 | 82.4 | 81.7 | 83.3 |
| Monthly, equal blend (**scored now**) | 86.5 | 84.9 | 81.9 | 89.6 |

Slow / fast months behind each column: 43 / 53, 38 / 36, 20 / 21, 18 / 15. Read plainly: before 2020 the old quarterly measure did about as well as the blend (80.0 against 81.9, on 41 months); most of the blend's advantage comes from 2022 on, where the quarterly measure was close to a coin. The sub-periods are small.

The gain is not a product of revisions: on first-published data the blend ranks slow against fast months better than either leg and far better than quarterly GDP. The first-published three-month rate was within half a point of today's revised figure in only 35% of months (mean revision 1.1 points), which is the second reason not to score three months alone. The sample is 2015 on, one long expansion plus 2020, so it is thinner than the revised test.

The Activity-score rows in the earlier version of this note were **stand-ins** (Bank of Canada survey in the survey slot) and are kept in `research/state_calling/README.md`.

## What to expect

- The blend is about as noisy as the two-quarter average it replaces (standard deviation 1.60 against 1.47 in 2010-2019) and about a quarter less noisy than three months alone (2.07). On 2026-12-14 the three readings were: old quarterly 54.2, three months alone 31.4, blend 43.2. September GDP fell 0.3% with oil sands maintenance and refinery shutdowns; the blend records the weakness without reading one month as a collapse.
- A change in the Activity score still means "the score moved". The acceleration test found no activity reading that calls speeding up or slowing down reliably as it happens.

## Ingestion

- The store row is unchanged: one combined id `monthly_v65201210;quarterly_v1594571783` with transformation `mom_sa_pct_and_qoq_sa_pct`.
- The frequency split (`scripts/run_state/identity.py`) now projects **monthly** prints onto the score series and marks **quarterly** prints as context. A quarterly print can never enter the score under the monthly label; it is rejected as a frequency mismatch.
- The adapter emits **all six window months** on every run (`CA_GDP_MONTHLY_POINTS = 6`), so a missed release heals on the next run.

## Revisions

One rule, `revision_policy: newest_retrieval_wins` on the component:

- Every run restates all six window months at the vintage Statistics Canada publishes that day. A changed value is appended as a revision row and the newest row for a month is the one scored, so one window is always one vintage.
- A print retrieved from the source **before** the row already in history is an older vintage (a replayed launch, a stale store row). The bridge skips it as `older_vintage_not_applied` instead of appending it on top of the newer row.
- **One response at a time.** The merge reads every print the observation store holds, from many Statistics Canada responses. Only the newest response may write, and only if it carries all six consecutive window months itself (a month whose value did not change counts: the store records the newer payload against it). If the newest response lacks a month, nothing from it is applied and the skip reason is `incomplete_window_not_applied`: history keeps the last complete vintage. An older stored print can never fill the missing month. Prints from earlier responses are `older_vintage_not_applied`.
- **Revised and revised back.** A print is a duplicate only against the value in force (the newest row for that month). A figure revised from A to B and later back to A ends at A; before, the old A row made the new A look like a duplicate and B stayed.
- Neither skip reason blocks a launch (`scripts/market_watch_launch/lineage.py`): the score holds at the last complete vintage. Score reconciliation and the stale-component check both skip a newer print held back for one of these reasons, and the staged result lists it under `availability_warnings` with that reason and its `source_period`, so a held release is visible without stopping the morning run.
- Which response is newest: a response that repeats every stored value adds no row of its own; the store only records its hash as an alias on the rows it repeats. The gate therefore dates each response by the latest row that names it (its own rows or rows it is an alias on) and breaks ties by order of sight (an alias was seen after the row's own payload and after aliases listed before it). Without this, a complete retry that left the missing month unchanged was mistaken for the earlier incomplete response and stayed blocked.
- Launch staging regression tests for the four cases (complete release; incomplete release; complete retry with the missing month unchanged; complete retry with it revised) are in `tests/macro_ingestion/test_ca_gdp_window_gate.py::CaGdpLaunchStagingTests`.
- Reconciliation reports a stored monthly print that is newer than the scored one as `newer_source_not_scored`. A newer quarterly print alone reports `frequency_split_context`.

## Backfill

Before this change monthly prints were context, so the bridge never appended them after 2026-06 and the stored April to June rows were rounded to two decimals from a September retrieval. The six window months, 2026-04 to 2026-09, are now all taken from **one** Statistics Canada vintage (table 36-10-0434-01, vector `v65201210`, retrieved 2026-12-14, the same file as `research/state_calling/data/statcan_gdp_monthly.csv`). Each row carries a note saying so. April to June are revision rows on top of the older ones, which stay in history.

The first version of this change took July from the 2026-10-28 launch and August and September from later collections. That mixed three vintages in one window and gave -1.17% for the three-month rate where a single vintage gives -1.00%.

## Country Detail

The scored observation is the monthly print. The latest quarterly store row is surfaced as an extra **context** observation (`score_role` context, `score_input` false, weight 0) labelled as quarterly expenditure GDP.
