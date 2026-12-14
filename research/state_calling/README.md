# State-calling tests

Research code behind the rate-of-change readings in `scripts/temperature_level.py`. Nothing in Market Watch imports or runs it.

The question is descriptive, not predictive: **using only data published by then, did a reading rank a month that was in a state above a month that was not?** The figure is an AUC. 50% is a coin, 100% is perfect. It is not forecast accuracy and no market price is involved. States are dated afterwards (official recession dates; growth or unemployment over a window centred on the month).

## Run

```
cd research/state_calling
python3 unemployment_turn.py      # results/unemployment_turn.json
python3 activity_consumer.py      # results/activity_consumer.json
python3 growth_and_trigger.py     # results/growth_and_trigger.json
```

Needs `pandas` and `numpy`. `data/` holds the FRED files as downloaded on 2026-12-14, so the committed results reproduce exactly. `python3 fetch.py` refreshes them (network; run by hand only).

## What it found

Two periods throughout: an early one (to 2005) and a later one (2006 on). Nothing was tuned on the later period.

**Unemployment turn (US, Canada, Australia; 2006 on; worsening / recession / improving).** One-month change 67 / 85 / 65. Exact Sahm rule 84 / 82 / 74. Three-month average against its own previous 12-month average 89 / 87 / 85. Six-month change of the three-month average 89 / 86 / 87. The Sahm rule is a good alarm and a poor all-clear because it measures from the low. This is what `Labor.unemployment_turn` reports.

**The trigger on that reading is a trade-off, not an optimum.** Months flagged, against months that were worsening (unemployment up 0.4 or more over the centred year) or in recession, three countries:

| Trigger | Caught, to 2005 / 2006 on | Flags that were right, to 2005 / 2006 on |
| --- | --- | --- |
| 0.10 | 74% / 64% | 60% / 48% |
| 0.20 | 61% / 48% | 65% / 55% |
| 0.30 | 54% / 38% | 70% / 68% |
| 0.50 | 37% / 25% | 81% / 65% |

0.2 is an early flag. Since 2006 just over half of its flags were right, and it differs a lot by country:

| 0.2 trigger, 2006 on | Caught | Flags that were right |
| --- | --- | --- |
| United States | 61% | 67% |
| Canada | 53% | 60% |
| Australia | 31% | 37% |

Before 2006 Australia was 66% and 64%, so this is not a fixed property of the series, but on the recent record the `worsening` label carries little authority there. The continuous `gap` is the reading. The label is a convenience.

**Activity and Consumer, recession and weak-growth states (US).** The latest quarter of GDP is the weakest activity reading (weak growth 76% / 59%, recession 89% / 76%); monthly readings do better (Chicago Fed index 85% / 84% and 97% / 93%). Full tables in `results/activity_consumer.json`.

**Activity and Consumer outside recessions (US, expansion months only).** This is the harder and more useful test: telling growth under 1.5% from growth over 2.5%.

| Reading | To 2005 | 2006 on |
| --- | --- | --- |
| Activity as built (GDP 60, survey 40), survey proxied | 75% | 44% |
| Activity reweighted (GDP 20, survey 80), survey proxied | 84% | 54% |
| Chicago Fed index, 3-month average | 86% | 69% |
| Payrolls, six months annualised | 73% | 75% |
| Chicago Fed 40, surveys 30, jobs 20, GDP 10 | 88% | 75% |
| Consumer as built | n/a | 57% |
| Consumer reweighted (35 / 35 / 20 / 10) | n/a | 54% |
| Real spending, six months annualised | 86% | 77% |
| Real retail 35, real spending 35, confidence change 20, real income 10 | n/a | 68% |

Reweighting the existing inputs does not help outside recessions. The "as built" rows are proxies, not the production score: the survey leg is an OECD business confidence index put on a 50-centred scale, because ISM and PMI history is not freely published. They show that a GDP-heavy score of this shape has been no better than a coin since 2006. They do not show what the production Activity score itself would have scored. Timely monthly inputs (jobs growth, a broad monthly index, real spending) are what help.

**No reading here calls acceleration as it happens.** The six-month change in every activity reading scored under 50% against speeding up or slowing (GDP-based ones 22% to 27%). Published growth arrives late enough that by the time the reading has risen, growth has usually already turned. A six-month change in a score describes where the score has moved; it should not be read as "the economy is accelerating now". The unemployment reading is the exception because unemployment is published within weeks.

## Timely activity test (United States and Canada)

`python3 timely_activity.py data results/timely_activity.json` (about a minute; needs numpy and pandas). It reads only the files in `data/`: FRED series, Bank of Canada Business Outlook Survey balances (`valet_*.csv`) and Statistics Canada extracts (`statcan_*.csv`, monthly GDP by industry from table 36-10-0434-01, pulled 2026-12-14).

Same question as the harder test above: in expansion months, does the reading rank months of slow growth (under 1.5% over the centred year) below months of fast growth (over 2.5%), using only what had been published by that month-end? Publication lags: surveys and jobless claims none; jobs, industrial production, retail and the Chicago Fed index one month; real business sales two; US GDP three; Canadian monthly GDP two; Canadian quarterly GDP four; the Bank of Canada survey three months from the start of its quarter.

Canada, share of slow/fast month pairs ranked correctly (from 1997 / 2006 on / 2006 on without 2020-21):

| Reading | From 1997 | 2006 on | Without 2020-21 |
| --- | --- | --- | --- |
| Quarterly GDP, last two quarters (scored until 2026-12-14) | 62% | 64% | 61% |
| Quarterly GDP, latest quarter | 71% | 67% | 65% |
| Monthly GDP, three months annualised (scored from 2026-12-14) | 86% | 79% | 78% |
| Monthly GDP, six months annualised | 80% | 76% | 74% |
| Stand-in for the Activity score, quarterly GDP in the GDP slot | n/a | 70% | 67% |
| Stand-in for the Activity score, monthly GDP in the GDP slot | n/a | 82% | 80% |

This is the evidence for scoring `CA.Activity.gdp_domestic_demand` on monthly GDP (see `docs/CA_MONTHLY_GDP_CONTEXT.md`). The stand-in rows are not the production score: the survey leg is the Bank of Canada survey, not the PMI that production scores. There were 74 slow months and 168 slow-or-fast comparisons in the Canadian sample.

United States (to 2005 / 2006 on / without 2020-21): the stand-in for the score as built (GDP 60, survey 40) scores 80% / 49% / 39%; a blend with no GDP (half Chicago Fed index, half an equal mix of the Philadelphia Fed survey, payrolls and hours, jobless claims against last year, industrial production and real business sales) scores 91% / 78% / 70%. Only 23 slow months since 2006, so that sample is thin. Nothing in Market Watch has been changed for the United States yet; the six series would have to be collected first.

A check on first-release data (Philadelphia Fed real-time files, not committed because of their size) gave the same ordering for the United States. There is no first-release file for Canadian monthly GDP or for the Chicago Fed index, so those rows rest on revised data.

Activity acceleration is still not callable by any reading here.

## Canada: which GDP measurement (`ca_gdp_measures.py`)

`python3 research/state_calling/ca_gdp_measures.py` writes `results/ca_gdp_measures.json`. It compares five readings for the Canadian GDP slot on the slow-against-fast question, first on today's revised data and then on what Statistics Canada had published at each month-end (real-time tables 36-10-0491-01 monthly, 142 releases from 2015-03, and 36-10-0431 quarterly, 57 releases from 2012-11; extracts in `data/ca_gdp_*_vintages.csv`, all industries / GDP at market prices, chained dollars, annual rates).

| Reading | revised: 2006 on / without 2020-21 | noise (sd 2010-19) | first published: all / without 2020-21 |
|---|---|---|---|
| Quarterly, last two quarters | 64 / 61 | 1.47 | 62 / 61 |
| Quarterly, latest quarter | 67 / 65 | 1.94 | 65 / 64 |
| Monthly, three months annualized | 79 / 78 | 2.07 | 82 / 80 |
| Monthly, six months annualized | 76 / 74 | 1.41 | 80 / 82 |
| Monthly, equal blend of three and six | 80 / 78 | 1.60 | 87 / 85 |

The two first-published columns above use each measure's own history (quarterly from 2012-11, monthly from 2015-03). `first_release_same_dates` in the results file repeats all five on the identical 141 month-ends, to one decimal (all / without 2020-21 / before 2020 / 2022 on): quarterly last two quarters 66.5 / 68.2 / 80.0 / 53.0; latest quarter 69.4 / 70.3 / 71.9 / 67.0; three months 82.2 / 80.2 / 74.3 / 88.1; six months 80.3 / 82.4 / 81.7 / 83.3; blend 86.5 / 84.9 / 81.9 / 89.6. Before 2020 the quarterly average and the blend are level; the gap opens from 2022.

The first-published sample is 141 month-ends from 2015-03 (43 slow, 53 fast). The price base of the vintage levels changes across releases (2007, 2012, 2017 dollars), so only growth rates within one release are used. The first-published three-month rate was within half a point of today's revised figure in 35% of months.

## Limits

- Revised data stands in for what was published at the time. Publication is approximated by fixed lags (one month for unemployment and payrolls, two for most monthly series, four to five for GDP). No first-release vintages.
- The business survey is an OECD confidence index standing in for the ISM and PMI series Market Watch scores. It is not the production series. An earlier version of these scripts used the Chicago Fed index as the survey leg of the "as built" proxy and real income where production scores nominal income; both were corrected on 2026-12-14 after review (nominal income is rebuilt as real income times the PCE price index).
- The first three scripts test Activity and Consumer on US data only. Canada is covered by `timely_activity.py` (below); Australia is not tested.
- The later US period holds two recessions.
- Consumer states are defined from real spending, so spending readings have a head start on that table.
- Worsening, tight, weak and strong are after-the-fact definitions chosen here. Only the recession dates are official.
