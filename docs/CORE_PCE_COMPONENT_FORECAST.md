# Core PCE component carry-rule research

For the frozen unavailable-input forecast wired into corrected admission, see [CORE_PCE_UNAVAILABLE_INPUT_FORECAST.md](CORE_PCE_UNAVAILABLE_INPUT_FORECAST.md).

Isolated backtest module: `scripts/core_pce_release/component_forecast.py`. **`selected_rule()` and `predict_carried_mom()` are not wired** into `prepare_model.py` or the production calculator.

## Data sources and vintage

| Source | Months | Period span | Role |
| --- | ---: | --- | --- |
| November zip fixture (`bea_component_history.json`) | **16** | 2025-07 → 2026-10 | Packet-truncated proxy; **cannot** adopt non-carry rules (`oos_sample_too_short`) |
| Official BEA workbook `Section2All_xls.xlsx` (U20404-M / U20405-Q), latest download | **814** | 1959-01 → 2026-10 | Long-history research sample |
| On-disk September snapshot | ~24 | through 2026-08 | Not used for rule selection (too short for 5-year bar) |

- Workbook SHA256 (November 25, 2026 file): **`a72e24ff67513b77fec38fcb1ce947e8b65c9f79d7d9c8fb81c95621ae84b4e3`**
- Summary fixture (no xlsx in repo): `tests/core_pce_release/fixtures/bea_workbook_research_summary.json`
- **Vintage label:** `latest_vintage_proxy_not_realtime` — one current BEA revised workbook, not a vintage archive. No official real-time vintage series was available in this environment.

Weights in the workbook backtest use **U20405-Q expenditure shares** for the calendar quarter of each target month when present; otherwise the latest **prior** quarter (never a future quarter). Missing line-quarters fall back to frozen packet `weight_share`, labeled in code as `frozen_packet` / `mixed:…`.

## Forecast populations (fixed from November 2026 corrected admission)

| Population | Lines | Used in selection/holdout bar |
| --- | ---: | --- |
| CPI pending / carried (CPI source, not `observed_bls_*`) | **30** | **Yes** — adoption bar applies here only |
| Non-CPI/PPI forecast (PPI, implicit, judgment, composite, …) | **71** | Scored separately; **not** mixed into CPI bar |

Observed BLS CPI/PPI rows are out of scope for carry-rule forecasting.

## Research design (pre-specified)

**Candidate rules (only):** `last_published_mom`; trailing mean 3/6/12; trailing median 3/6/12; `robust_median_36` (≥12 prior months).

**Selection sample:** expanding target months with ≥12 prior months, **excluding** the last **3** published BEA months → **799** targets (through **2026-07** on the workbook).

**Holdout:** last **3** published months → **2026-08**, **2026-09**, **2026-10** (locked after rule choice).

**Selection metric:** mean of |Σ weight×(predicted−actual)| across targets (CPI-carried population). Component MAE reported in parallel.

**Group fallback:** pick one global rule on the selection sample; any of the nine `group_for_component` groups where that rule’s selection sample aggregate error is worse than carry **stays on carry** for scoring.

**Adoption bar (production `selected_rule()` only):** non-carry adopted only if holdout mean absolute aggregate error is **≥10% lower** than carry for the CPI-carried population **and** ≤2 groups have worse holdout aggregate error than carry. Otherwise `selected_rule()` remains `last_published_mom`.

## Official workbook outcome

| Item | Value |
| --- | --- |
| Sample length | 814 monthly index periods (1959-01 → 2026-10) |
| Selection global winner | **`trailing_median_12`** |
| Group carry exceptions (selection) | **none** |
| **Bar met?** | **No** — holdout aggregate error **worse** than carry (improvement ≈ **−44.7%**, not +10%) |
| **`selected_rule()`** | **`last_published_mom`** (unchanged; calculator not wired) |
| Block reason | `holdout_aggregate_improvement_below_10pct` |

### CPI-carried aggregate error (mean |signed aggregate| across targets, pp)

| Rule | Selection | Holdout |
| --- | ---: | ---: |
| `last_published_mom` (carry) | 0.013128 | **0.007607** |
| `trailing_median_12` (selection winner) | **0.010950** | 0.011005 |

Weight-weighted component MAE on the same population (selection / holdout): carry **0.53117 / 0.63844**; `trailing_median_12` **0.40263 / 0.51868**. Holdout aggregate improvement versus carry is **−44.7%**. Two of the nine groups are worse than carry on the holdout, which is the allowed cap, so the bar fails on the aggregate error alone.

The separate non-CPI/PPI population (71 lines) is not in that bar. On that population, `trailing_median_12` holdout mean absolute aggregate error is 0.04496 versus carry 0.08081. That score does not change `selected_rule()`.

The short 16-month packet reports `robust_median_36` as `research_leader()` because its expanding MAE is the lowest finite value. Expanding coverage for that rule is only 0.6667, so the comparison is not on the full window. `oos_sample_too_short` still keeps `selected_rule()` on last month.

## November 2026 research comparator (bar failed — research only)

Central with carry-only corrected replay (frozen packet): **`0.1624811522629703612679170135`**

If only the 30 CPI-carried lines used `trailing_median_12` with long workbook indexes through 2026-10 (observed rows and the 71 non-CPI/PPI lines unchanged): **`0.1480069722791898237989246227`**. That is **−0.014474** percentage points versus carry (**−1.45 bp**). **Does not** change the published replay central.

Applying the same rule to every non-observed line, including the non-CPI/PPI lines, would print `0.2375690498505070538972843987`. That mix is not the CPI-carried comparator.

Existing `carried_mean_sensitivity` (3/6/12-month means on the packet) remains a separate what-if.

## Short-packet MAE tables (16-month fixture; not selection)

`evaluation_tables()` still reflects the truncated packet. `selected_rule()` consults `/tmp/Section2All_xls.xlsx` or `BEA_OFFICIAL_WORKBOOK_PATH` when present, else the short packet gate.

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
robust_median_36 | 0.4397 | 0.4340 | 0.1441 | 0.1562 | 0.6667 | 1.0000
seasonal_same_month_prior_year | 0.5674 | 0.5821 | 0.0165 | 0.0081 | 0.6667 | 1.0000
sibling_last_mom | 0.5839 | 0.5902 | 0.0000 | 0.0000 | 1.0000 | 1.0000
```

## Exported API (not wired)

- `selected_rule() -> str` — `last_published_mom` after official workbook bar (current run)
- `research_leader() -> str | None` — lowest expanding MAE on the **short** packet
- `official_workbook_evaluation_tables()` — long-history metrics when workbook file exists
- `predict_carried_mom(...)`, `carried_mean_sensitivity(...)`, `november_research_central(...)`

## `group_for_component(name, source_text)`

Each line maps to exactly one of nine groups (keyword order: nonprofit → health → transport → housing → food_services → finance_insurance → recreation → goods → other_services). See implementation for keyword lists.