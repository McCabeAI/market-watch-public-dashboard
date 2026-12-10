# Core PCE release-day CPI acquisition

## Operator triggers

Use manual GitHub issue titles only:

- `[run-cpi] YYYY-MM`
- `[run-ppi] YYYY-MM`

There is no cron or scheduled workflow for these steps.

## BLS bounds

| Limit | Value |
|--------|--------|
| HTTP timeout | 8 seconds |
| BLS requests per run | 4 |
| Aggregate elapsed | 20 seconds |
| Missing-id retry | One retry of a failed 25-id chunk, only while a request slot remains |

Fetch order: usable **SA** CPI components (by weight), then **NSA** CPI reference series (`bls_seasonal U`), then the core CPI context series. Each request is a chunk of 25 ids, so the first requests are the SA series the estimate uses. A chunk that returns no points is retried once before the next chunk. Series never sent because the cap was hit are `budget_exhausted`, not unpublished.

## Diagnoses (do not conflate)

- **transport / timeout** — no points returned; may retry missing ids once inside the cap.
- **quota** — `bls_quota`, ceiling, or throttled; no second fetch.
- **unpublished target** — history includes an earlier month but not the target release month.
- **series missing** — HTTP succeeded but the series id was absent from the payload.

## Official rounded MoM fallback

Approximate only. A table must match release month, series label (case-folded), and seasonal basis (`SA` vs `NSA`). Exact BLS indexes are preferred. **NSA tables do not fill SA component series.**

`fetch_official_sources` also requests the BLS release tables `cpi.t01.htm` and `cpi.t02.htm` with an 8-second timeout and at most two table GETs, independent of API success. Live HTML parsing reads the caption reference month, header `id`/`headers` column layout (including row footnote 1 for row-specific not-seasonally-adjusted rows), and never applies the research-only pipe “last three rates” rule. Parse failures are recorded in `source_audit` as blocked or `official_table_unparsed`; they are not silent `None`. Both tables can contribute SA and NSA rows, which are merged before `release_observation_maps` and `cpi_time_baseline.json` admission. The PPI one-shot path loads that baseline for fresh PPI updates instead of rebuilding from raw CPI caches.

## Packet status

| Situation | Status |
|-----------|--------|
| Integrity failure (BEA, weights, PCEPILFE, survey vintage, etc.) | `NOT READY` |
| All usable SA series have exact target + anchor indexes | `READY` |
| Some fresh target SA rows, gaps remain | `PROVISIONAL` (coverage listed; not a silent all-carry) |
| Zero fresh CPI and no valid SA fallback | `NOT READY` (`cpi_not_published`) |

## Pre-release local check

```bash
python -m scripts.core_pce_release readiness --release YYYY-MM
```

`live_bls_endpoint` is `unverified`. This confirms local registry and template snapshot only; it does **not** expect unreleased CPI for the target month.

## PPI handoff

PPI reuses the CPI-time `central_mom_percent` stored on the frozen packet. **Provisional** CPI packets stay labeled `cpi_packet_status: PROVISIONAL` in the PPI comment and are not described as fully validated. Upgrading a provisional packet to `READY` writes `supersedes_provisional_central` and archives the prior file as `frozen_cpi_packet_provisional.json`.

Domestic-air PPI is not CPI airline fares (no mapping onto BEA line 207). No future PPI values are invented.

## Locked replays

September and October 2026 locked regression replays are unchanged.