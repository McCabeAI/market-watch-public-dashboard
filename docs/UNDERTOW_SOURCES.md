# Undertow sources: one data pull, owned by Market Watch

Kevin, 2026-12-15: "No data pulls should be done outside of market watch frame work. I want 1 source of data pull."

Undertow is Kevin's private trading layer on top of Market Watch. Until 2026-12-15 it downloaded a large set of public
files itself (long history, the daily short end, FX, credit, macro, Statistics Canada, the regime data map and the central
bank reader). Those downloads are now switched off in Undertow. This change puts every one of them inside Market Watch so
Market Watch is the single source. Nothing here changes an existing Market Watch score, packet or workflow.

## What is in this change

| Piece | File | What it does |
|---|---|---|
| Catalog | `scripts/undertow_sources/catalog.json` | Every file Undertow pulled (526 entries): path, source kind, URL, cadence |
| Collector | `scripts/undertow_sources/collect.py` | Runs the catalog by cadence, guarded writes, manifest, optional vintage copies |
| HTTP helpers | `scripts/undertow_sources/fetch.py` | Plain client user agent, retries, refuses HTML error pages and short bodies |
| Regime inputs | `scripts/undertow_sources/regime_{ca,us,au}.py` | Undertow's regime data map pulls, ported unchanged (spec: `docs/UNDERTOW_REGIME_INPUTS.md`) |
| Central banks | `scripts/undertow_sources/central_banks.py` | Fed, BoC, RBA publications, speeches, papers, minutes, press conference Q&A, with text |
| Australian yields | `scripts/asx_bond_futures.py`, `scripts/market_state.py` | Bridges the weekly RBA F2 file to the latest ASX session with YT/XT futures changes |
| Tests | `tests/test_undertow_sources.py`, `tests/test_asx_bond_futures.py` | No network |

Catalog by kind: FRED 283, Bank of Canada Valet 192, RBA tables 17, StatCan vector extracts 10, Philadelphia Fed real-time
workbooks 5, ALFRED vintages 4, StatCan release-vintage tables 2, CFTC TFF 1, Bank of Canada zero curves 1, derived 11.
By cadence: daily 80 (yields, bills, policy rates, FX, credit, oil, equities, VIX, breakevens), weekly 417, monthly or
quarterly 7, once 11 (closed historical workbooks).

## Running it

```
python -m scripts.undertow_sources.collect --out <dir> --cadence daily                     # every weekday
python -m scripts.undertow_sources.collect --out <dir> --cadence weekly --groups files,regime,central_banks --keep-vintages
python -m scripts.undertow_sources.collect --out <dir> --dry-run                           # lists what is due
```

The output folder has Undertow's own history layout (`fred_DGS10.csv`, `boc_yields.csv`, `credit/`, `fx/`, `curves/`,
`macro/`, `macro2/`, `macro3/`, `regime/{ca,us,au}/`, `cb/raw/`), so Undertow reads it by pointing its history directory at
it. A failed or suspicious pull never replaces a stored file; it is listed in `undertow_sources_manifest.json`.
`--keep-vintages` copies every changed file to `_vintages/<UTC date>/`, which builds the first-published history the
regime method asks for (retrieved_at for every series).

## Decisions for review

1. **Where the output lives.** This repository is public. The data is all public, but the folder is large (about 120 MB
   today, the CFTC file alone 25 MB and the BoC zero curves 17 MB, plus StatCan vintage zips streamed at about 530 MB) and
   it is Kevin's private layer's input set. Suggest a private store (the Drive evidence store or a private repo), not git here.
2. **Wiring.** No workflow is added. The natural hook is the daily ingestion job: `--cadence daily` after the market
   state collection, `--cadence weekly` once a week. Kevin's rule is that nothing runs without his approval.
3. **Undertow also needs daily market data when a launch does not finalise.** Undertow reads
   `data/overnight/runs/*/assembled_dataset.json`, which is only written for finalised launches; none was written Dec 12-15,
   so Undertow's rates stopped at the last one. A daily market-only snapshot that does not wait on launch acceptance would
   fix that; the `--cadence daily` files above cover the same ground for history.
4. **Australian yields.** RBA F2 is weekly. `scripts/asx_bond_futures.py` extends F2 with the most-held ASX 3-year (YT)
   and 10-year (XT) futures settlement changes (2Y with YT, 10Y with XT, 5Y with their average), never levels; F2 replaces
   the bridged days once published; provenance is in `rates.AU.bridge` and the AU source note. Checked against F2 on
   2026-12-08 and 12-09: 3-year -8.5bp vs -8.5bp and -1.0 vs -1.5; 10-year -8.0 vs -8.0 and -2.5 vs -2.6.
5. **Canada.** Bank of Canada bond yields post 09:30-10:00 ET with a one-day lag, so a run before 10 AM has Canada one
   session behind. No faster official source is used.
6. **Central bank text.** Undertow's judgement (lean, phase, tone, the digest) stays in Undertow; this module stores the
   raw listings and text. The Fed's site refused plain HTTP clients from Undertow's cloud sessions; Market Watch already
   reads `federalreserve.gov` feeds, so it should work here. Bank of Canada press conferences are audio only: the module
   records the mp3 link per decision date (`boc_decision_dates`), and downloading the audio is opt-in. Transcription
   (Whisper) stays a downstream step.
7. **To confirm on first run.** The Philadelphia Fed real-time workbook URLs follow its current pattern but were not
   fetched from here; the StatCan release column in 36-10-0491 / 36-10-0431 is read as `Release`.
8. **Left out on purpose.** Yahoo Finance (rate-limited from cloud IPs, and the SOFR contract history it served covered only
   Jan-May 2020), web.archive.org copies of ICE BofA history (FRED serves only three years of ICE indexes now).
