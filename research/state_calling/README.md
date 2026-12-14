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

## Limits

- Revised data stands in for what was published at the time. Publication is approximated by fixed lags (one month for unemployment and payrolls, two for most monthly series, four to five for GDP). No first-release vintages.
- The business survey is an OECD confidence index standing in for the ISM and PMI series Market Watch scores. It is not the production series. An earlier version of these scripts used the Chicago Fed index as the survey leg of the "as built" proxy and real income where production scores nominal income; both were corrected on 2026-12-14 after review (nominal income is rebuilt as real income times the PCE price index).
- Activity and Consumer evidence is US only. Canada and Australia have quarterly accounts and thin free monthly history; Canada's monthly GDP by industry is not tested here.
- The later US period holds two recessions.
- Consumer states are defined from real spending, so spending readings have a head start on that table.
- Worsening, tight, weak and strong are after-the-fact definitions chosen here. Only the recession dates are official.
