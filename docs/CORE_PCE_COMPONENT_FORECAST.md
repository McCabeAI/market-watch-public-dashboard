# Core PCE component carry-rule research

Isolated backtest module: `scripts/core_pce_release/component_forecast.py`. **`selected_rule()` and `predict_carried_mom()` are not wired** into `prepare_model.py` or the production calculator.

## Vintage and scope

- Primary fixture: `tests/core_pce_release/fixtures/november_2026_api_retry_audit.zip` (`bea_component_history.json` through **2026-10**, `components.json` for November 2026 weights).
- Alternate on-disk snapshot: `data/core_pce_release/snapshot_2026-09-30/bea_component_history.json` (through **2026-08**); scores in this document use the November fixture only.
- This is a **latest-vintage BEA extract**, not a real-time forecasting vintage. Reported MAEs are **proxy backtests** on revised component indexes; they do **not** claim real-time skill.
- Expanding window: target months with ≥12 prior included months, last scored **2026-09**; holdout **2026-10**. **2026-11** is never a fitting target.

## Selection outcome

The frozen history has **16** index months, **2025-07 through 2026-10**. Requiring 12 prior months leaves three expanding targets (2026-07, 2026-08, 2026-09) and one holdout month (2026-10). `robust_median_36` has no coverage. Scores are latest-vintage proxy backtests, not real-time results.

On that short window, `trailing_median_6` has the lowest expanding weighted MAE. That comparison is reported as `research_leader()`. It is **not** the selected rule. Adopting it would rank several rules on four out-of-sample months from one revised vintage. Recreation's holdout MAE is worse than carry by about 0.08 points (0.6636 versus 0.5809), and that group is under the 5% weight screen, so a one-month group gate would not have caught it.

`selected_rule()` stays **`last_published_mom`**. `non_carry_adopted` is false. The block reason is `oos_sample_too_short` (need 12 expanding targets and 3 holdout targets). The production calculator is unchanged. Observed CPI and PPI rows stay authoritative. Carried lines keep the last published BEA month-over-month rate.

| Metric | `last_published_mom` (selected) | `trailing_median_6` (research leader, not adopted) |
| --- | ---: | ---: |
| Expanding weighted MAE (pp) | 0.5839 | 0.4424 |
| Holdout weighted MAE (pp) | 0.5902 | 0.4520 |
| Lift vs carry, expanding (pp) | 0.0000 | 0.1414 |
| Lift vs carry, holdout (pp) | 0.0000 | 0.1382 |

The 3/6/12-month mean sensitivity helper (`carried_mean_sensitivity`) is a separate what-if. It does not replace the carry-only corrected nowcast.

## Group weight shares (|weight|/Σ|weight|)

- **goods**: 0.1546
- **housing**: 0.1645
- **health**: 0.1728
- **transport**: 0.0403
- **recreation**: 0.0390
- **food_services**: 0.0574
- **finance_insurance**: 0.0501
- **nonprofit**: 0.1639
- **other_services**: 0.1573

## `group_for_component(name, source_text)`

Each line maps to exactly one of nine groups (keyword order: nonprofit → health → transport → housing → food_services → finance_insurance → recreation → goods → other_services). Housing includes rent/OER/lodging and household utility services (water, sewage, garbage). Goods includes merchandise, vehicles, apparel, and software goods. Transport is motor/air/transit services (not parts/tires). See the function docstring and implementation for full keyword lists.

## Exported API (not yet wired)

- `selected_rule() -> str` — `last_published_mom` on this fixture
- `research_leader() -> str` — lowest expanding MAE on the short sample; not adopted
- `predict_carried_mom(history_indexes, *, target_period, rule) -> Decimal | None`
- `carried_mean_sensitivity(rows, history, release, windows=(3,6,12))` — sensitivity only; leaves `observed_bls_*` rows unchanged

## MAE tables (percentage points)

```
rule | expanding_MAE | holdout_MAE | lift_exp | lift_hold | expanding_cov | holdout_cov
---------------------------------------------------------------------------------------
last_published_mom | 0.5839 | 0.5902 | 0.0000 | 0.0000 | 1.0000 | 1.0000
trailing_mean_3 | 0.4984 | 0.4783 | 0.0855 | 0.1120 | 1.0000 | 1.0000
trailing_mean_6 | 0.4524 | 0.4660 | 0.1314 | 0.1243 | 1.0000 | 1.0000
trailing_mean_12 | 0.4700 | 0.4625 | 0.1139 | 0.1278 | 0.6667 | 1.0000
trailing_median_3 | 0.5094 | 0.4950 | 0.0745 | 0.0952 | 1.0000 | 1.0000
trailing_median_6 | 0.4424 | 0.4520 | 0.1414 | 0.1382 | 1.0000 | 1.0000
trailing_median_12 | 0.4476 | 0.4313 | 0.1363 | 0.1590 | 0.6667 | 1.0000
robust_median_36 | NaN | NaN | NaN | NaN | 0.0000 | 0.0000
seasonal_same_month_prior_year | 0.5674 | 0.5821 | 0.0165 | 0.0081 | 0.6667 | 1.0000
sibling_last_mom | 0.5839 | 0.5902 | 0.0000 | 0.0000 | 1.0000 | 1.0000

By group (expanding window MAE):
  [goods] weight_share=0.1546
    last_published_mom: 1.2782
    trailing_mean_3: 1.0524
    trailing_mean_6: 1.0320
    trailing_mean_12: 1.1043
    trailing_median_3: 1.1212
    trailing_median_6: 1.0343
    trailing_median_12: 1.1156
    robust_median_36: NaN
    seasonal_same_month_prior_year: 1.4785
    sibling_last_mom: 1.2782
  [housing] weight_share=0.1645
    last_published_mom: 0.2020
    trailing_mean_3: 0.2645
    trailing_mean_6: 0.1956
    trailing_mean_12: 0.2087
    trailing_median_3: 0.2852
    trailing_median_6: 0.1811
    trailing_median_12: 0.1944
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.1930
    sibling_last_mom: 0.2020
  [health] weight_share=0.1728
    last_published_mom: 0.4262
    trailing_mean_3: 0.3471
    trailing_mean_6: 0.2823
    trailing_mean_12: 0.3224
    trailing_median_3: 0.3518
    trailing_median_6: 0.2981
    trailing_median_12: 0.2555
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.3097
    sibling_last_mom: 0.4262
  [transport] weight_share=0.0403
    last_published_mom: 1.2600
    trailing_mean_3: 1.1482
    trailing_mean_6: 0.9953
    trailing_mean_12: 0.9036
    trailing_median_3: 1.2194
    trailing_median_6: 1.0397
    trailing_median_12: 0.9436
    robust_median_36: NaN
    seasonal_same_month_prior_year: 1.1063
    sibling_last_mom: 1.2600
  [recreation] weight_share=0.0390
    last_published_mom: 0.6922
    trailing_mean_3: 0.5638
    trailing_mean_6: 0.5615
    trailing_mean_12: 0.5665
    trailing_median_3: 0.5962
    trailing_median_6: 0.5480
    trailing_median_12: 0.5288
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.4456
    sibling_last_mom: 0.6922
  [food_services] weight_share=0.0574
    last_published_mom: 0.2074
    trailing_mean_3: 0.1062
    trailing_mean_6: 0.1042
    trailing_mean_12: 0.1320
    trailing_median_3: 0.1364
    trailing_median_6: 0.1150
    trailing_median_12: 0.1205
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.1632
    sibling_last_mom: 0.2074
  [finance_insurance] weight_share=0.0501
    last_published_mom: 0.7565
    trailing_mean_3: 0.7319
    trailing_mean_6: 0.5877
    trailing_mean_12: 0.5715
    trailing_median_3: 0.6644
    trailing_median_6: 0.5534
    trailing_median_12: 0.5561
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.7037
    sibling_last_mom: 0.7565
  [nonprofit] weight_share=0.1639
    last_published_mom: 0.2589
    trailing_mean_3: 0.1844
    trailing_mean_6: 0.1634
    trailing_mean_12: 0.1348
    trailing_median_3: 0.1355
    trailing_median_6: 0.1323
    trailing_median_12: 0.0929
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.1878
    sibling_last_mom: 0.2589
  [other_services] weight_share=0.1573
    last_published_mom: 0.6946
    trailing_mean_3: 0.5775
    trailing_mean_6: 0.5571
    trailing_mean_12: 0.5871
    trailing_median_3: 0.5884
    trailing_median_6: 0.5206
    trailing_median_12: 0.5736
    robust_median_36: NaN
    seasonal_same_month_prior_year: 0.7380
    sibling_last_mom: 0.6946

By group (holdout MAE):
    goods / last_published_mom: 1.2598
    goods / trailing_mean_3: 1.1079
    goods / trailing_mean_6: 1.0737
    goods / trailing_mean_12: 1.0797
    goods / trailing_median_3: 1.0210
    goods / trailing_median_6: 0.9999
    goods / trailing_median_12: 1.0400
    goods / robust_median_36: NaN
    goods / seasonal_same_month_prior_year: 1.2048
    goods / sibling_last_mom: 1.2598
    housing / last_published_mom: 0.1345
    housing / trailing_mean_3: 0.0625
    housing / trailing_mean_6: 0.0599
    housing / trailing_mean_12: 0.1072
    housing / trailing_median_3: 0.1346
    housing / trailing_median_6: 0.0893
    housing / trailing_median_12: 0.1023
    housing / robust_median_36: NaN
    housing / seasonal_same_month_prior_year: 0.2307
    housing / sibling_last_mom: 0.1345
    health / last_published_mom: 0.4263
    health / trailing_mean_3: 0.3503
    health / trailing_mean_6: 0.3136
    health / trailing_mean_12: 0.3353
    health / trailing_median_3: 0.3254
    health / trailing_median_6: 0.3064
    health / trailing_median_12: 0.2227
    health / robust_median_36: NaN
    health / seasonal_same_month_prior_year: 0.3018
    health / sibling_last_mom: 0.4263
    transport / last_published_mom: 2.6066
    transport / trailing_mean_3: 2.0842
    transport / trailing_mean_6: 2.1156
    transport / trailing_mean_12: 1.9812
    transport / trailing_median_3: 2.2654
    transport / trailing_median_6: 2.1316
    transport / trailing_median_12: 1.9285
    transport / robust_median_36: NaN
    transport / seasonal_same_month_prior_year: 1.8499
    transport / sibling_last_mom: 2.6066
    recreation / last_published_mom: 0.5809
    recreation / trailing_mean_3: 0.6757
    recreation / trailing_mean_6: 0.6073
    recreation / trailing_mean_12: 0.5390
    recreation / trailing_median_3: 0.8116
    recreation / trailing_median_6: 0.6636
    recreation / trailing_median_12: 0.6207
    recreation / robust_median_36: NaN
    recreation / seasonal_same_month_prior_year: 0.9248
    recreation / sibling_last_mom: 0.5809
    food_services / last_published_mom: 0.3080
    food_services / trailing_mean_3: 0.2705
    food_services / trailing_mean_6: 0.2594
    food_services / trailing_mean_12: 0.2315
    food_services / trailing_median_3: 0.2858
    food_services / trailing_median_6: 0.2430
    food_services / trailing_median_12: 0.2460
    food_services / robust_median_36: NaN
    food_services / seasonal_same_month_prior_year: 0.2815
    food_services / sibling_last_mom: 0.3080
    finance_insurance / last_published_mom: 0.5251
    finance_insurance / trailing_mean_3: 0.3346
    finance_insurance / trailing_mean_6: 0.3449
    finance_insurance / trailing_mean_12: 0.3971
    finance_insurance / trailing_median_3: 0.2532
    finance_insurance / trailing_median_6: 0.2961
    finance_insurance / trailing_median_12: 0.3547
    finance_insurance / robust_median_36: NaN
    finance_insurance / seasonal_same_month_prior_year: 0.5918
    finance_insurance / sibling_last_mom: 0.5251
    nonprofit / last_published_mom: 0.2167
    nonprofit / trailing_mean_3: 0.1519
    nonprofit / trailing_mean_6: 0.2066
    nonprofit / trailing_mean_12: 0.2171
    nonprofit / trailing_median_3: 0.1988
    nonprofit / trailing_median_6: 0.1700
    nonprofit / trailing_median_12: 0.1642
    nonprofit / robust_median_36: NaN
    nonprofit / seasonal_same_month_prior_year: 0.5215
    nonprofit / sibling_last_mom: 0.2167
    other_services / last_published_mom: 0.5871
    other_services / trailing_mean_3: 0.4360
    other_services / trailing_mean_6: 0.3868
    other_services / trailing_mean_12: 0.3196
    other_services / trailing_median_3: 0.4710
    other_services / trailing_median_6: 0.3895
    other_services / trailing_median_12: 0.3458
    other_services / robust_median_36: NaN
    other_services / seasonal_same_month_prior_year: 0.4053
    other_services / sibling_last_mom: 0.5871
```
