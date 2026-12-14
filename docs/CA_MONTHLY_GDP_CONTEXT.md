# Canadian monthly industry GDP on the Activity card

## What is scored

From 2026-12-14 the Canadian Activity GDP component (`CA.Activity.gdp_domestic_demand`, weight 0.6) is scored on **monthly GDP by industry**, all industries (Statistics Canada table 36-10-0434-01, vector `v65201210`, score series `GDP_monthly_all_industries_v65201210`, transformation `mom_sa_pct`).

- Reading: the three-month annualized rate, compounded from the latest three month-on-month changes (`mom_sa_compound_annualized_n3`).
- Anchor: 1.8 percent, Canadian potential growth. Unchanged.
- Scale: 10 points per percentage point. Unchanged.

**Quarterly expenditure GDP** (`GDP_real_market_prices_qq_v1594571783`, `qoq_sa_pct`) is no longer a score input. It stays in history and is shown as context.

## Why

Quarterly GDP arrives about two months after the quarter ends, and the old reading averaged two quarters, so the score described growth from up to eight months earlier. Monthly GDP arrives about two months after the month and the reading covers three months.

The test in `research/state_calling/` (see its README, "Timely activity test") asks one question: in months when the economy was expanding, did the reading, using only data published by that month-end, rank slow-growth months (under 1.5 percent over the centred year) below fast-growth months (over 2.5 percent)? 50 percent is a coin flip.

| Reading, Canada | from 1997 | 2006 on | 2006 on, without 2020-21 |
|---|---|---|---|
| Quarterly GDP, latest quarter | 71 | 67 | 65 |
| Quarterly GDP, last two quarters (the reading scored until now) | 62 | 64 | 61 |
| Monthly GDP, three-month annualized (the reading scored now) | 86 | 79 | 78 |
| Stand-in for the Activity score, quarterly GDP in the GDP slot | n/a | 70 | 67 |
| Stand-in for the Activity score, monthly GDP in the GDP slot | n/a | 82 | 80 |

The Activity rows are **stand-ins**, not the production score: the survey leg uses the Bank of Canada Business Outlook Survey because the production PMI history is not free. There is no first-release (real-time vintage) file for Canadian monthly GDP, so the test uses revised data with real publication lags.

## What to expect

- The three-month rate is noisier than the two-quarter average it replaces. Its standard deviation was about 2.0 points in 2010-2019 against 1.3 for the quarterly reading, so the component moves roughly one and a half times as much, and the path check can flag month-to-month jumps over 15 points. The scale was deliberately left at 10 rather than fitted.
- A change in the Activity score still means "the score moved". The acceleration test found no activity reading that calls speeding up or slowing down reliably as it happens.

## Ingestion

- The store row is unchanged: one combined id `monthly_v65201210;quarterly_v1594571783` with transformation `mom_sa_pct_and_qoq_sa_pct`.
- The frequency split (`scripts/run_state/identity.py`) now projects **monthly** prints onto the score series and marks **quarterly** prints as context. A quarterly print can never enter the score under the monthly label; it is rejected as a frequency mismatch.
- The adapter emits the latest three month-on-month changes on every run, so a missed release heals on the next run and publisher revisions of the last two months are recorded.
- Reconciliation reports a stored monthly print that is newer than the scored one as `newer_source_not_scored`. A newer quarterly print alone reports `frequency_split_context`.

## Backfill

Before this change monthly prints were context, so the bridge never appended them and each run stored only the latest month. History therefore had no monthly print after 2026-06.

- 2026-07 is the print the 2026-10-28 launch collected (`data/market_watch_launches/mwl-20261028T092641Z-4c970004/ingestion/observations/ca.json`). The history row carries a note saying so.
- 2026-08 and 2026-09 are the values held in the live ingestion store, merged by the normal bridge.

All three are the values Market Watch itself retrieved at the time, not a later vintage.

## Country Detail

The scored observation is the monthly print. The latest quarterly store row is surfaced as an extra **context** observation (`score_role` context, `score_input` false, weight 0) labelled as quarterly expenditure GDP.
