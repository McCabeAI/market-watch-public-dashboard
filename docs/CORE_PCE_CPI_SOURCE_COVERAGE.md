# Core PCE CPI source coverage (November 2026 evidence)

Frozen November 2026 fixtures document how partial CPI API coverage and NSA admission rules affect the post-CPI baseline. Published BLS Table 2 month-over-month rates are **rounded**; they are not exact index ratios.

## Legacy partial CPI plus twelve rounded SA fills

With `admission="legacy"`, only exact seasonally adjusted CPI indexes in the API cache are observed; every other line carries the last published BEA component month (October for a November target).

With `admission="corrected"` but **no** NSA maps, the twelve missing SA series are filled from official one-decimal rounded November SA percents. That **legacy-plus-12** central is **0.2710293113179345535386945609** on the frozen audit packet.

## Independent 51-group NSA sensitivity (not the corrected model)

Research matched 51 BEA NSA CPI source groups to BLS Table 2 labels. If, holding other assumptions fixed, each matched line’s rate were replaced by its November rounded NSA percent (still on the legacy-plus-12 SA base), the central would move by **-13.32317298698216482432267934** basis points to **0.1377975814481129052954677675**. This is a sensitivity exercise; it does not apply catalog admission or identity checks.

## Flat domestic air fare on that sensitivity

Setting PCE line 207 (PPI domestic scheduled passenger air transportation, **not** CPI domestic air fare) to a **0%** month-over-month assumption on top of the 51-group sensitivity yields **0.1775708957663422650588737700**. That value is a hypothetical scenario, not an observation or a target. Line 207 remains a carried PPI rate in the corrected model (October mom about -3.5%).

## Corrected admission model

The corrected path admits **only** catalog-backed CPI whose BEA seasonal status is exactly **NSA** (`seasonal_treatment` = `bea_uses_nsa_directly`), whose source text is a plain `CPI …` line (no PPI, implicit, composite, or fixed-weighted blends), and whose September and October BEA component moms match rounded BLS NSA rates within **0.055** percentage points, using identity months strictly before the target month (no lookahead).

On the November fixture the replay central is **0.1624811522629703612679170135**. It equals the legacy-plus-12 central plus the signed contribution of admitted NSA lines only, and it does **not** equal the 51-group sensitivity central. The hand reconstruction of that same sum agrees through 1e-27.

The 25 cached SA series are exact index ratios on 32 PCE lines (signed weight 0.2310554658248422371700916101). The 12 missing SA series are approximate rounded rates on 22 PCE lines (signed weight 0.06563390610315834611448791443). Admitted NSA lines are 60, all approximate (signed weight 0.2491472507254702593548315031). The remaining signed weight, about 0.454, stays carried.

### Catalog exclusions (five groups / seven lines)

These lines appear in the 51-group label match but **fail** registry admission (`catalog_series_unresolved`): no verified `CUUR…` monthly NSA row in `series_registry.json` for that PCE line.

| Lines | Issue |
|-------|--------|
| 68 | Eyeglasses and eye care — no CUUR registry row |
| 139 | Cosmetics — no CUUR registry row |
| 167 | Water and sewerage — no CUUR row; **sewage** vs **sewerage** is an explicit non-alias (`do_not_fuzzy_match`) |
| 310, 312, 313, 314 | Apparel laundry / drycleaning spellings — no CUUR row; **drycleaning** vs **dry cleaning** is a non-alias |

Lines 110 and 135 (`CPI Sewing machines, fabrics, and supplies`) are also `catalog_series_unresolved`. They are outside the 51-group match, so leaving them carried does not change the sensitivity comparison.

## Coverage categories (`source_coverage`)

On the corrected path, signed PCE weights are tagged as:

- **exact_cpi_sa** — exact BLS SA index ratio  
- **approximate_rounded_cpi_sa** — official rounded SA mom (±0.05 pp band)  
- **exact_nsa_direct** — exact BLS NSA index ratio for admitted lines  
- **approximate_rounded_nsa_direct** — official rounded NSA mom for admitted lines  
- **transformed** — reserved (zero unless a transform is applied)  
- **carried** — last published BEA component or parent baseline (not observed CPI)

`rounding_sensitivity_abs_pp` sums `|weight| × 0.05` over approximate-rounded rows only.

## September and October audit locks

Releases **2026-09** and **2026-10** stay on the prior method: default `build_baseline(..., admission="legacy")` with no extra fields, preserving locked snapshot aggregates.

## Policy vs seasonal treatment

Snapshot `policy` strings from `classify_source` are unchanged. `seasonal_treatment()` is the economic distinction for CPI admission; coarse `requires_explicit_seasonal_adjustment` still covers both NSA and SA-by-BEA for snapshot compatibility.

PPI is never promoted to a PCE CPI rate. Domestic airline fare in BEA Table 2.4.4U is PPI-based, not the BLS CPI domestic air fare index.