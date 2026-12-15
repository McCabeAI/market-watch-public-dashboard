# Regime (data map) inputs Undertow needs from Market Watch ingestion

Written 2026-12-15 for the single Market Watch ingestion pull request. Undertow no longer pulls any of this itself
(Kevin's rule, 2026-12-15). Until Market Watch carries it, the regime cards run on files stored 2026-12-14.

## How the engine reads it today
- Reader: `engine/datamap.py` (Canada, generic runner), `engine/datamap_us.py`, `engine/datamap_au.py`. Each has `load(hist)`
  that reads tidy CSVs from `history/regime/<cc>/` plus `manifest.json` (`pulled`, `files: {name: {rows, last}}`).
- The old pull scripts are the exact recipe for each file (URL, filters, column names): `engine/datamap_fetch.py` (Canada),
  `engine/datamap_fetch_us.py`, `engine/datamap_fetch_au.py`. They must not be run; use them as the specification.
- Easiest hand-over: Market Watch writes the same files (same names and columns) to a folder Undertow reads, or exposes the
  same series in its observation store with reference period, value, retrieved_at and release date. If the store route is
  taken, only the three `load()` functions need to change. Nothing downstream changes.
- Cadence: weekly is enough for everything except policy rates and yields (daily, already in Market Watch).

## What must keep release vintages (first-published values)
The method rule is "only what had been published at the time". These need every release kept, not just the latest value:
1. Canada monthly GDP, StatCan 36-10-0491-01 (vintage file already in `history/macro3/vintage/ca_gdp_monthly_vintages.csv`).
2. Canada CPI-trim, CPI-median, CPI-common, StatCan 18-10-0259-01 (release table; `core_vintages.csv`: release, ref, measure, value).
3. US real consumer spending PCEC96 and core PCE price index PCEPILFE, month-end vintages from ALFRED
   (`vint_pcec96.csv` from 1994, `vint_pcepilfe.csv` from 2000-08: vintage date, ref month, value).
4. From now on, for every other series: keep each value with its retrieved_at so a first-published history builds up.
   Today those are revised figures shifted by a publication lag (labour, CPI parts, producer and import prices, wages,
   retail, national accounts, all Australian inputs).

## Canada (`history/regime/ca/`)
StatCan full-table CSV zips (`https://www150.statcan.gc.ca/n1/tbl/csv/<pid>-eng.zip`), Canada rows only:
| File | Table | What is kept |
|---|---|---|
| lfs.csv | 14-10-0287 | unemployment rate, employment rate 25-54, participation, unemployed, population 15+ (seasonally adjusted) |
| vacancies.csv | 14-10-0432 | job vacancies, payroll employees, vacancy rate |
| core_vintages.csv | 18-10-0259 | trim / median / common by release date (vintages) |
| core_current.csv | 18-10-0256 | trim, median, common, CPIX, CPI ex 8 volatile (and seasonally adjusted) |
| cpi_sa.csv | 18-10-0006 | seasonally adjusted CPI aggregates incl. all-items excluding food and energy |
| cpi_parts.csv | 18-10-0004 | CPI by product group, 2002=100, from 1984 (26 basket groups + services, goods, shelter, energy, gasoline, rent, mortgage interest) |
| cpi_weights.csv | 18-10-0007 | basket weights, "Distribution to selected geographies", by basket year |
| ippi.csv / rmpi.csv | 18-10-0265 / 18-10-0268 | industrial product prices (total, total ex energy), raw materials (total, crude energy) |
| retail.csv | 20-10-0067 | retail sales nominal and chained volume index |
| accounts.csv | 36-10-0104 | quarterly expenditure accounts, chained 2017 dollars, SAAR (final domestic demand, household consumption) |
| population.csv | 17-10-0009 | quarterly population |
Also read from `history/macro/`: statcan_gdp_monthly.csv (36-10-0434, all industries), statcan_hours.csv (vector v4391505).

Bank of Canada Valet (`valet.csv`, one column per series, daily/monthly/quarterly mixed):
INDINF_OUTGAPR_Q, INDINF_OUTGAPMPR_Q, INDINF_OUTGAPI_Q, INDINF_OUTGAPM_Q (the Bank's own output gap: benchmark only),
INDINF_WC_Q, INDINF_LFSWC_M, INDINF_LFSMICRO_M, INDINF_SEPHWC_M, INDINF_BOS_LSI_Q, INDINF_SLSALLSEC_Q, INDINF_BOSOVER3_Q,
INDINF_BOS2TO3_Q, INDINF_ULCTE_Q, INDINF_CPI_TRIM_M, INDINF_CPI_MEDIAN_M, INDINF_CPI_COMMON_M, INDINF_CPI_M, INDINF_CPIENER_M,
CES_C1_MID_TERM, CES_C1_SHORT_TERM, CES_C1_LONG_TERM, BUSEFFRATE, HHEFFRATE, SLOS_BUS_LEND, SLOS_ML_LEND, SLOS_NML_LEND,
CAPACITYSIGNIF, CAPACITYSOME, FUTURESALES, EMPLOY, INVESTMACHEQUIP, V39079 (overnight target), V122530 (bank rate),
V122531, V122533, V122538, V122539, V80691335 (posted 5-year mortgage), V80691311, FXUSDCAD.
(OUTPUTPRICES, INPUTPRICES, V122540, V122541 were requested and not served.)

Decisions: `decisions_raw.csv` (date, title, url) from the Bank's press-release listing, every rate announcement since 1997 (227 rows).
Also read: `history/boc_yields.csv` (BD.CDN.2YR.DQ.YLD), `boc_tbills.csv` (TB.CDN.1Y.MID), `boc_policy.csv` (V39079), `fred_DEXCAUS.csv`.

## United States (`history/regime/us/`)
FRED series, one CSV each in `fred/<ID>.csv` (date, value), full history:
- Labour and capacity: UNRATE, LNS12300060, JTSJOL, UNEMPLOY, TCU, AWHI, CNP16OV, CIVPART, PAYEMS, AWHAETP
- Demand: PCEC96, PCECC96, LB0000031Q020SBEA, FINSLC1, RRSFS, GDPC1, GDPPOT
- Inflation: PCEPILFE, PCEPI, PCETRIM12M159SFRBDAL, MEDCPIM094SFRBCLE, CPIAUCSL, CUSR0000SAS, CUSR0000SAC, CUSR0000SAH1,
  CUSR0000SEHA, CPIENGSL, CUSR0000SETB01, CUSR0000SASL2RS
- CPI breadth components: CUSR0000SAF11, CUSR0000SEFV, CUSR0000SAF116, CUSR0000SEHC, CUSR0000SEHB, CUSR0000SAH21, CUSR0000SEHG,
  CUSR0000SAH3, CUSR0000SETB, CUSR0000SETG, CUSR0000SAM1, CUSR0000SAM2, CUSR0000SAG1, CPIAPPSL, CPIRECSL, CPIEDUSL
  (weights are fixed December 2024 BLS relative importance, hardcoded in datamap_us.py; a proper BLS relative-importance
  table by year would be better)
- Costs, wages, expectations: IR, PPIACO, WPSFD4131, PPILFE, DTWEXBGS, TWEXBMTH, AHETPI, MICH
- Policy and credit: DFEDTARU, DFEDTAR, DGS2, DGS1, MORTGAGE30US, BAMLH0A2HYBEY (single-B yield; FRED serves 3 years only), DRTSCILM
- Not needed: ATLSBUSRGEP (it is expected sales growth, removed from the read)
Vintages: `vint_pcec96.csv`, `vint_pcepilfe.csv` (ALFRED month-end vintages, see above).
Fed staff output gap (benchmark only): `greenbook_gap.csv` from the Philadelphia Fed file
`Greenbook_Output_Gap_DH_Web.xlsx` (Greenbook date, quarter, gap; 1996-03 to 2020-12, released five years late).
Decisions: `decisions_raw.csv` (date, scheduled flag) for every FOMC meeting from 1994, from federalreserve.gov
calendar and historical-year pages.

## Australia (`history/regime/au/`)
RBA statistical tables (`https://www.rba.gov.au/statistics/tables/csv/<table>-data.csv`), each kept whole as `rba_<table>.csv`
with a `_titles.csv` beside it: g1, g2, g3, g4, h1, h2, h4, h5, f1.1, f2.1, f5, f6, f7, f11, a2, i2, plus the history
workbooks for f2 and f11. Series the read uses:
- G1: GCPIAGYP (CPI yoy), GCPIOCPMTMYP / GCPIOCPMTMQP (trimmed mean yoy / qoq), GCPIOCPMWMYP (weighted median yoy),
  GCPINTIYP (non-tradables yoy), GCPITIYP (tradables yoy)
- G3: GCONEXP (consumer), GMAREXPYY (market economists, 2 years), GUNIEXPYY (union officials, 2 years)
- H1/H2: GGDPCVGDP (real GDP), GGDPECCVDD (domestic final demand), GGDPECCVPSH (household consumption); H4: GWPIYP (wage price index yoy)
- A2: ARBAMPCNCRT (cash rate target changes); F1.1: FIRMMCRT, FIRMMBAB180; F2.1: FCMYGBAG2 (2-year bond)
- F5: FILRHLBVS, FILRSBVRT, FILRHL3YF; F6: FLRHOFVA (new owner-occupier variable); F7: FLRBFNSBV (new small business variable)
- F11: FXRTWI (trade-weighted index); I2: GRCPAIAD (commodity prices, context only)
ABS Data API (`https://data.api.abs.gov.au/rest/data/ABS,<flow>/<key>`, SDMX CSV):
| File | Flow and key | What |
|---|---|---|
| abs_lf.csv | LF `M13+M16+M12+M11+M3+M6+M9.3.1599.20.AUS.M` | unemployment rate, employment ratio, participation, persons (seasonally adjusted) |
| abs_lf_under.csv | LF_UNDER `M23+M22+M24+M3+M11+M16.3.1599+2534+3544+4554.20.AUS.M` | underemployment and employment by age |
| abs_pop_ages.csv | LF_AGES `M11.3.1599+2534+3544+4554.10.AUS.M` | civilian population by age (original) |
| abs_hours.csv | LF_HOURS `M18.3.1599.TOT.20.AUS.M` | monthly hours worked |
| abs_jv.csv | JV (job vacancies, quarterly) | vacancies |
| abs_cpi_q.csv | CPI `1..10+20.50.Q` | quarterly CPI index, all expenditure classes, original and seasonally adjusted |
| abs_cpi_m.csv | CPI `1+3.999902+999903+10001.10+20.50.M` | monthly CPI: all groups, trimmed mean, index and annual change |
| abs_cpi_weights.csv, abs_cpi_codes.csv | CPI_WEIGHTS | class weights by reweight year (2018 on) and the class hierarchy |
| abs_import_prices.csv | ITPI (import price index 6011001) | quarterly |
| abs_ppi_fd.csv | PPI_FD | producer prices, final demand |
| abs_retail_q.csv, abs_hsi_q.csv | retail turnover volumes; household spending indicator volumes | quarterly |
Decisions: `decisions_raw.csv` (date, change, level) built from A2 plus the RBA media-release index (`media_statements.csv`);
before December 2007 the dates are by rule (first Tuesday, announced Wednesday).
Stored but not used in the read: `rba_forecasts.csv` (RBA historical forecasts archive).

## Not available anywhere free (listed on the page as missing)
Market consensus before each release; meeting-by-meeting market pricing history; each bank's forecasts by horizon;
firms' inflation expectations for the US; NAB capacity use for Australia; an RBA output-gap series.
