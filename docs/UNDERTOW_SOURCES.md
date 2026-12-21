# Undertow source data

Market Watch owns public-source collection for Undertow. Undertow reads the resulting source files and market-state snapshots with its own pulls disabled.

The existing **Launch Market Watch** workflow produces both outputs on authorized live ACP launches on `main`. The workflow exports market data from the launch's frozen packet when available, or from its verified live acquisition if the launch stops before freeze. Trader Room acceptance is unnecessary. The export carries the launch ID, session, market-state digest and acquisition receipt or packet digest. It also includes the launch's economic temperature scores at `core.temperature_scores` when the evidence matches the ingestion receipt and staged score file. The score payload preserves the calibration anchor and original ingestion dates. An unverified score vintage is omitted and its status is reported separately so the market data remains usable. Market Watch keeps its existing accepted datasets and frozen evidence.

A separate read-only job restores the newest usable history artifact. It checks daily files and central bank publications, processes due monthly and quarterly releases, then refreshes regime inputs and due catalog sources. Each stage uploads a self-contained history archive, including its latest checkpoints if the collector times out. A retry on the same New York date resumes incomplete work and skips successful checks. The market-state export and public dashboard publish independently.

A missing source file triggers its initial collection. Later checks merge recent observations and revisions for endpoints with date filters. The catalog FRED and Valet requests cover the last two years, CFTC covers 91 days, and the regime FRED, Valet and ABS requests cover five years. StatCan regime tables check source version headers daily and only download on a change or when headers are unavailable. Full-file inputs retain their source cadences, including the monthly and quarterly workbooks. Benchmark revisions older than a source's rolling window require a full reconciliation. ALFRED month-end vintages and archived policy decisions retain completed history and resume interrupted scans. After three unsuccessful checks, old ALFRED gaps move to monthly retries. Recent month-ends keep their daily checks and run ahead of retries for older gaps. The source manifests identify failed checks and incomplete bootstraps.

| Artifact | Contents | Retention |
|---|---|---|
| `undertow-market-state` | One launch's market data and verified economic temperature scores | 90 days |
| `undertow-history-daily` | Current rolling public-source history and cadence manifests after the daily check | 30 days |
| `undertow-history-weekly` | Rolling history after the regime and catalog check | 30 days |
| `undertow-history-monthly`, `undertow-history-quarterly` | Rolling history after the corresponding release check | 30 days |

The first launch starts the backfill. If a source remains incomplete, later launches resume from the newest usable archive. After an interruption longer than the artifact retention period, the rolling cache may need to be seeded again. GitHub Actions artifacts hold only Market Watch's public-source inputs and are downloadable with an authenticated GitHub CLI account that has read access. They are a rolling handoff and recovery cache. Google Drive remains the canonical archive for raw evidence and long-term vintages.

## Run Undertow with the latest Market Watch data

Use the existing private Undertow checkout, existing history directory and normal output path. The authenticated `gh` session can be inherited from the agent environment. The command finds the latest usable history and up to ten recent Market Watch sessions, including artifacts from launches that stopped before acceptance. It prints the dates and selected history artifact ID.

```bash
set -euo pipefail
MW=/absolute/path/to/market-watch-public-dashboard
UNDERTOW=/absolute/path/to/Market-watch-private
HDIR=/absolute/path/to/existing-undertow/history
OUT=/absolute/path/to/undertow-output.json
WORK=$(mktemp -d)
gh auth status
(
  cd "$MW"
  python3 -m scripts.undertow_sources.handoff materialize \
    --market-watch "$MW" \
    --out "$WORK/feed" \
    --install-history "$HDIR"
)
test -d "$WORK/feed/market-watch"
UNDERTOW_OWN_PULLS=0 python3 "$UNDERTOW/engine/run.py" "$WORK/feed/market-watch" "$HDIR" "$OUT"
```

The scratch overlay exposes the Market Watch checkout's other data through links. It retains accepted datasets and gives Undertow's reader the expected filename for sessions that only have market data. Those market-only records retain their own type and provenance, and are written only inside the overlay. The history install merges published source files into the existing directory, preserving unmatched private files, caches and the ledger and digest stored beside it. If no new history is available, the existing history remains usable. Check the reported market session and manifest dates before treating data as current. Remove the scratch directory after the reader finishes.

An agent using the GitHub connector can also list the artifacts of an authorized `Launch Market Watch` run on `main` and download the market and latest history ZIPs by artifact ID. Pass the saved paths as `--market-zip` and `--history-zip` to the same command. This works with previously downloaded artifacts without a signed-in CLI session.

## Source coverage

`scripts/undertow_sources/catalog.json` registers the FRED and ALFRED series, Bank of Canada Valet series and zero curves, RBA tables, StatCan extracts and release vintages, Philadelphia Fed workbooks, and CFTC positioning. The collector preserves Undertow's existing paths, including `credit/`, `fx/`, `curves/`, `macro*/` and the root-level rate histories. The three regime collectors write `regime/{ca,us,au}/`. See [regime input definitions](UNDERTOW_REGIME_INPUTS.md). Central-bank listings and available source text go in `cb/raw/`. The daily job also captures the latest listed Bank of Canada decision's official audio at `cb/raw/boc/latest-decision.mp3`, bounded to 64 MiB. The sibling `latest-decision-audio.json` records the latest decision date, status and digest of the last usable recording. If a new recording fails verification, its status is unavailable and the prior audio keeps its own date. Undertow matches the recording to the requested decision before transcribing it. Interpretation and transcription stay in Undertow.

Australian sovereign yields continue to use official RBA F2 observations and dates. The separate `rates.AU.bridge` block publishes ASX YT/XT settlement-based proxy estimates for some newer Sydney sessions. It identifies the contract and settlement dates used and is ineligible for trade marks. Canada follows the Bank of Canada's publication lag. Source dates and stale or unavailable feeds remain visible in the market-state output.


## CME FX futures settlements

Official CME daily settlements for the quarterly (March, June, September, December) contracts of Euro FX (6E), Japanese yen (6J), British pound (6B), Swiss franc (6S), Canadian dollar (6C), Australian dollar (6A) and New Zealand dollar (6N). They come from the same CME settlements endpoint, fetch helper, trade-date verification and freshness stamping as the ZQ, SR3 and euro short-rate contracts (`scripts/rates/cme_fx.py`). A payload is used only when it is the final report, its `tradeDate` matches the requested session and its product header names the expected currency. A currency that fails is reported unavailable with the reason; nothing is filled from another session, product or spot rate.

- **Market state:** `fx_futures` in the market-state snapshot, so `undertow-market-state` carries it at `core.market_state.data.fx_futures`. Each `currencies.<CCY>` entry has the session date, freshness, every live quarterly contract (code, named month, settlement, volume, open interest, last trade date, IMM value date) and `roll`.
- **History:** `fx/cme_fx_futures.csv` in `undertow-history-daily`, one row per session, currency and contract, append-only from the first collection. The launch stages one collection in a workflow artifact. The market snapshot and history both read those marks, without a second request to CME. History only adds verified marks acquired on each launch and keeps all stored rows.
- **Roll:** front to next quarterly. Points are given in futures terms (USD per foreign unit) and as market-convention forward points. 6J, 6S and 6C are quoted inverted against USDJPY, USDCHF and USDCAD, so their pair points are negative when dollar rates are higher. `implied_rate_gap_pct = (F_next / F_front - 1) * 360 / days * 100` is the USD-minus-foreign implied rate over the IMM-to-IMM window, cross-currency basis included. When the front is within five business days of its last trade or reports zero volume, the next two quarterlies are used and `roll.switch_reason` says why.
- **Timing:** CME settles FX futures at about 2 p.m. Chicago and publishes the final report later that evening. Last trade is the second business day before the third Wednesday (the business day before for 6C); exchange holidays are not applied to that calendar.
- **Pairs and crosses:** `fx_futures.pairs.<PAIR>` uses one eligible settlement session and matching IMM value dates for both legs. Two consecutive quarters must be present for each forward window. Positive long-base carry is a discount in quote-per-base terms. The simple ACT/360 USD-minus-foreign proxy is retained on each currency roll. Pair windows use annualised log ACT/360 carry so consistently matched intervals compare across directions. The slope is the difference between consecutive windows in basis points. The figures are research marks and can differ from OTC financing because of the futures settlement convention.
- **Spot carry:** requires a synchronized spot mark with a source and the actual spot value date for that pair. `carry_pairs(..., spots=...)` supports such a mark. The current ECB reference fixing does not coincide with the CME settlement fixing, so the launch leaves spot carry unavailable. Using the actual spot value date accounts for differences such as USD/CAD's shorter spot settlement convention.
- **Coverage:** FX futures do not gate the snapshot. Source defects and missing contracts remain visible. History starts with deployment. The series cover the seven contracts listed above.

To verify production acquisition without launching or publishing Market Watch, run `timeout 120s python -m scripts.rates.cme_fx --verify` with the market-state requirements installed.

## FRED and US regime recovery

Set the optional repository Actions secret `FRED_API_KEY` to use the official
FRED observations API for catalog and US regime series and individual ALFRED
catalog vintages. The collector checks the request range and exact vintage,
validates dates and values, and coalesces identical series requests within
each collection stage. The public FRED graph CSV and official table data are
also supported. Table fallback validates the series ID and complete date range.
ALFRED vintages retain their historical dates when switching source.

An authorized same-day Market Watch rerun retries failed FRED daily and US
regime entries, preserving last-good files when a source remains unavailable.
The history job reports a failure if ten or more previously available FRED
series fail or the entire US regime collection fails. Historical source gaps
are still listed in the manifest.
The job uploads its partial archive first so successful repairs and source
status remain available. The separate dashboard publication can still finish.
