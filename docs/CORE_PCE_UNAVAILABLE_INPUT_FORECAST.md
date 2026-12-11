# Core PCE unavailable-input forecast policy

Research and frozen adoption for carrying BEA component lines that lack a current-month observation at CPI time. This is **not** real-time forecast validation against subsequent BEA releases.

## Vintage and data

| Field | Value |
| --- | --- |
| Workbook | [Section2All_xls.xlsx](https://apps.bea.gov/national/Release/XLS/Underlying/Section2All_xls.xlsx) |
| SHA-256 | `a72e24ff67513b77fec38fcb1ce947e8b65c9f79d7d9c8fb81c95621ae84b4e3` |
| Published | November 25, 2026 (file created Nov 24 2026 11:18AM) |
| Retrieved | 2026-12-11 |
| Label | `latest_vintage_proxy_not_realtime` — **NOT real-time** |

Indexes in `tests/core_pce_release/fixtures/unavailable_input_forecast_history.json` span 2023-10 through 2026-10 for policy-eligible lines.

## Populations and frozen rules

Membership is by `source_family` on each component row (not November line-number lists).

| Population | Families | Frozen rule | Notes |
| --- | --- | --- | --- |
| `ppi_pending` | PPI, PPI_COMPOSITE | `robust_median_36` | Requires 36 prior MoMs strictly before target; else last published MoM |
| `implicit_and_other` | IMPLICIT, BEA_OTHER, OTHER, MISSING | `trailing_median_12` | Requires 12 prior MoMs; else carry |
| `mixed_composite` | MIXED | `last_published_mom` | **Rejected:** trailing_mean_12 holdout MAE improvement only 5.2%; first holdout half worse than carry |
| `cpi_acquisition_gap` | CPI | `last_published_mom` | **Rejected:** fixed November unmatched cohort is not a legal eligibility key; all-structural CPI `trailing_median_12` fails the 10% bar with ~3bp negative bias |

Policy version: `unavailable_input_forecast_v1` in `scripts/core_pce_release/forecast_policy.py`.

## Evaluation splits

- **Selection:** 2016-01 through 2024-10  
- **Holdout:** 2024-11 through 2026-10  
- **Regimes:** pre-COVID, COVID, post-COVID selection, holdout halves, exploratory 2026-08–10, recent 2023–2024-10  
- **Rolling 24m:** fraction of windows where the adopted rule beats carry on aggregate signed error  

**Weight rule:** latest calendar quarter whose end month is on or before the anchor (`target − 1`); production `_select_weight_quarter`; revised expenditure levels — not target-quarter weights and not real-time vintages.

## Holdout results (from research fixture)

**PPI pending (`robust_median_36`):** holdout MAE 0.02267 vs carry 0.02795 (improvement fraction 0.189); 0 groups worse on holdout.

**Implicit and other (`trailing_median_12`):** holdout MAE 0.01755 vs carry 0.02192 (improvement fraction 0.200); 1 group worse.

**CPI gap proxy (rejected for adoption):** holdout MAE 0.01314 vs carry 0.01679 with `trailing_median_12`, but not adopted — see rejection text above.

**Mixed composite (rejected):** selection winner `trailing_mean_12` holdout improvement only 5.2%; worse than carry on first 12 holdout months.

## November 2026 reference

| Measure | Central MoM (%) |
| --- | --- |
| **Production corrected central (2026-11 and later)** | `0.2291808128823447408519867739` (policy estimate) |
| Named audit comparator (`carry_only_comparator_mom_percent`; `CARRY_REFERENCE_RELEASES` / `2026-11`) | `0.1624811522629703612679170135` |
| Policy minus carry comparator | `0.0666996606193743795840697604` percentage points (**6.67 bp**) |

The production central for corrected releases from November 2026 onward is the **policy estimate**, not the carry-only comparator. The carry-only number is stored for audit (`carry_only_comparator_mom_percent`) and matches builds of `build_baseline` without `forecast_policy` on the same admission bundle. The policy central is still an **estimate**, not released BEA data.

On that same frozen November baseline, signed weight splits as:

| Bucket | Signed weight |
| --- | ---: |
| Observed CPI (exact SA + rounded SA + rounded NSA) | 0.5458366226534708426394110276 |
| Forecast (`robust_median_36` on 22 PPI/PPI-composite lines, net of offsets; `trailing_median_12` on 23 implicit/other/missing lines) | 0.2210093047274983708336375468 |
| Still carried (28 unmatched CPI lines + 28 mixed lines) | 0.2331540726190307865269514258 |

The previous all-carried signed weight was 0.4541633773465291573605889725. The policy forecasts 0.221 of that and leaves 0.233 on last month. It does not treat the remaining carried share as observed.

Largest November line movement is PPI **domestic scheduled passenger air transportation**, line 207: last published MoM −3.504% versus 36-month median +0.373%, contribution **+0.04400 percentage points (4.40 bp)**. That is not a CPI airfare substitution. Nonprofit hospital line 184 and its accounting offset 359 move by equal and opposite contributions, so they do not change the aggregate. Other material non-cancelling moves include proprietary nursing homes (line 189, +0.68 bp), portfolio management (line 268, +0.54 bp), and commercial banks (line 255, −0.48 bp).

Keyword `group_for_component` contributions on the policy estimate (signed, percentage points of core MoM). The keyword order files “nonprofit hospitals” under nonprofit before health; treat the groups as diagnostics.

| Group | Observed | Forecast | Still carried |
| --- | ---: | ---: | ---: |
| goods | −0.02468 | +0.00000 | −0.02088 |
| housing | +0.07830 | +0.00932 | +0.00288 |
| health | +0.01273 | +0.01734 | +0.00326 |
| transport | +0.00431 | +0.00741 | 0 |
| recreation | +0.02242 | −0.00014 | +0.00635 |
| food_services | +0.01803 | 0 | 0 |
| finance_insurance | 0 | +0.01588 | −0.00032 |
| nonprofit | +0.00064 | ~0 | +0.03599 |
| other_services | +0.00249 | +0.00159 | +0.03626 |

Combined post-CPI holdout (PPI median-36, implicit/other median-12, mixed left on carry; CPI treated as observed) mean absolute aggregate error is 0.04010 versus carry 0.05407 (25.8% lower). Holdout bias is −0.00735 versus carry +0.00484 percentage points. The PPI rule’s most recent 12 holdout months improve on carry by about 8.8% (0.02641 versus 0.02896), less than the full 24-month 18.9%, and the 36-month median’s bias is more negative than carry in every regime. Those facts are disclosed; they did not fail the pre-specified bar (each half still beat carry, zero keyword groups worse, rolling 24-month windows 107/107).

## Wiring behavior

- `build_baseline(..., forecast_policy=POLICY_VERSION)` applies when `admission=="corrected"` for every non-locked release (including `2026-11`). Observed BLS rows are never rewritten.
- `self_prepare` extends packet history from anchor−15 to anchor−48 months so a 36-month median can be computed when indexes exist; short history still falls back to carry per frozen window rules (`robust_median_36` needs 36 prior MoMs).
- September and October 2026 remain **legacy** locked baselines (`LOCKED_BASELINE_RELEASES`); they do not receive the forecast policy.
- `OFFSET_PRIMARY` lines copy forecast metadata from primaries after the policy pass.
- `frozen_cpi_packet.json` records `forecast_policy_version` and `carry_only_comparator_mom_percent` when present. Rebuilding over a pre-policy packet archives the prior file once to `frozen_cpi_packet_pre_policy.json` and records supersession metadata.
- PPI restores the frozen `cpi_time_baseline.json` and refuses a corrected baseline whose `forecast_policy.version` is not current (`pre_policy_cpi_packet`). PPI does not refit history or reforecast CPI time.

### Staging November before PPI

1. Re-run authorized manual CPI preparation (`run-cpi` / `build_cpi_packet`) for `2026-11` so component history includes the long BEA window (anchor−48, already `history_start`) or the committed long-history fixture overlay at staging time.
2. Confirm `frozen_cpi_packet.json`: `central_mom_percent` is the policy estimate (`0.2291808128823447408519867739`), `carry_only_comparator_mom_percent` is `0.1624811522629703612679170135`, and `forecast_policy_version` is `unavailable_input_forecast_v1`.
3. If upgrading from a pre-policy packet, confirm the prior file was archived to `frozen_cpi_packet_pre_policy.json` and the new packet records `supersedes_pre_policy_*` fields.
4. Only then run PPI. PPI applies source observations on the frozen baseline; it does not reforecast.

**Limitations:** latest-vintage policy, not real-time validation; raw PPI inputs are not official BEA seasonally adjusted series; a transformed bridge is not a BEA SA observation either. Short history falls back to carry under frozen window rules. Reproducing the policy reference central at CPI time requires the long history window (fixture overlay or extended live history) before PPI; PPI does not rebuild it. After a PPI replacement, `source_coverage` on the revised bundle is the current status split (observed, forecast, carried, proxy, transformed). The frozen `cpi_time_baseline.json` keeps the CPI admission split. Keyword group subtotals use the default 28-digit Decimal precision, so the printed group pieces can differ from the reported central by a few units in the last place. The sum of line weight times revised mom reconciles to the reported central at that same precision.

No claim of real-time skill or official BEA endorsement.