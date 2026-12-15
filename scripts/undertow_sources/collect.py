"""Collect every public input Undertow (the private layer) reads, inside Market Watch.

Kevin, 2026-12-15: "No data pulls should be done outside of market watch frame
work. I want 1 source of data pull." Undertow used to download these files
itself; this module is the same set of pulls, owned by Market Watch.

    python -m scripts.undertow_sources.collect --out <dir> [--cadence daily|weekly|monthly|all]
        [--groups files,regime,central_banks] [--only <path prefix>] [--dry-run] [--keep-vintages]

The output folder has Undertow's history layout (fred_DGS10.csv, boc_yields.csv,
credit/, fx/, curves/, macro/, macro2/, macro3/, regime/{ca,us,au}/, cb/...), so
Undertow reads it by pointing its history directory at it. Nothing else changes.

* catalog.json lists every file with its source, kind and cadence.
* regime_ca.py / regime_us.py / regime_au.py build regime/<cc>/ (StatCan, Valet,
  FRED, ALFRED vintages, ABS, RBA tables, decision dates, Greenbook gap).
* central_banks.py collects Fed / Bank of Canada / RBA publications with text.
* A file is replaced only by a body that passes write_if_good(); a failed pull
  keeps the stored file and is reported in manifest.json.
* --keep-vintages copies each changed file to _vintages/<UTC date>/<path> so a
  first-published history builds up (retrieved_at) for every series.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import shutil
import tempfile
import time
import zipfile
from typing import Any

from scripts.undertow_sources import fetch as F

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "catalog.json")
CADENCE_ORDER = {"daily": 0, "weekly": 1, "monthly": 2, "quarterly": 3, "once": 4}
CFTC_WHERE = (
    "report_date_as_yyyy_mm_dd > '2010-01-01' AND ("
    "contract_market_name like '%AUSTRALIAN DOLLAR%' OR contract_market_name like '%CANADIAN DOLLAR%' OR "
    "contract_market_name like '%UST 2Y%' OR contract_market_name like '%UST 5Y%' OR contract_market_name like '%UST 10Y%' OR "
    "contract_market_name like '%2-YEAR%' OR contract_market_name like '%5-YEAR%' OR contract_market_name like '%10-YEAR%' OR "
    "contract_market_name like '%SOFR%' OR contract_market_name like '%USD INDEX%' OR contract_market_name like '%ULTRA%')"
)
# StatCan relabelled every vintage "Chained (2017) dollars"; the real reference year follows the release date.
_STATCAN_BASIS = (("2023-11-30", "2017"), ("2018-11-30", "2012"), ("0000-00-00", "2007"))


def load_catalog() -> list[dict[str, Any]]:
    with open(CATALOG) as f:
        return json.load(f)["files"]


def due(entry: dict[str, Any], cadence: str, out: str) -> bool:
    c = entry.get("cadence")
    if c is None:
        return False
    if cadence == "all":
        return True
    if c == "once":
        return not os.path.exists(os.path.join(out, entry["path"]))
    return CADENCE_ORDER[c] <= CADENCE_ORDER[cadence]


# ------------------------------------------------------------------ kinds

def _simple(entry, out, get):
    body = get(entry["url"])
    return F.write_if_good(os.path.join(out, entry["path"]), body)


def _fred(entry, out, get):
    body = get(entry["url"])
    if not body[:40].lower().startswith((b"date", b"observation_date")):
        return "refused: not a FRED csv"
    return F.write_if_good(os.path.join(out, entry["path"]), body, min_bytes=40)


def _valet(entry, out, get):
    body = get(entry["url"])
    if b"OBSERVATIONS" not in body[:200000]:
        return "refused: Valet body without OBSERVATIONS"
    return F.write_if_good(os.path.join(out, entry["path"]), body, min_bytes=200)


def _cftc(entry, out, get):
    body = get(entry["url"], params={"$limit": "50000", "$where": CFTC_WHERE, "$order": "report_date_as_yyyy_mm_dd"})
    json.loads(body)
    return F.write_if_good(os.path.join(out, entry["path"]), body)


def _statcan_vectors(entry, out, get, latest: int = 18):
    """Merge the latest periods of each vector into the stored extract (full table CSV layout)."""
    import pandas as pd

    path = os.path.join(out, entry["path"])
    if not os.path.exists(path):
        return "skipped: no stored extract to merge into (seed it from Undertow's history once)"
    x = pd.read_csv(path, low_memory=False, dtype=str)
    vecs = sorted({int(v.lstrip("v")) for v in x["VECTOR"].dropna().unique()})
    body = json.dumps([{"vectorId": v, "latestN": latest} for v in vecs]).encode()
    res = json.loads(get(entry["url"], data=body, headers={"Content-Type": "application/json"}))
    n0, add, done = len(x), [], 0
    for item in res:
        if item.get("status") != "SUCCESS":
            continue
        o = item["object"]
        vid = "v" + str(o["vectorId"])
        tmpl = x[x.VECTOR == vid]
        if tmpl.empty:
            continue
        have = set(tmpl.REF_DATE)
        for p in o.get("vectorDataPoint", []):
            ref, val = str(p.get("refPer"))[:7], p.get("value")
            if val is None:
                continue
            if ref in have:
                x.loc[(x.VECTOR == vid) & (x.REF_DATE == ref), "VALUE"] = str(val)
            else:
                row = tmpl.iloc[-1].copy()
                row["REF_DATE"], row["VALUE"] = ref, str(val)
                add.append(row)
        done += 1
    if not done:
        return "refused: no vector returned"
    if add:
        x = pd.concat([x, pd.DataFrame(add)], ignore_index=True)
    if len(x) < n0:
        return "refused: merge lost rows"
    return F.write_if_good(path, x.to_csv(index=False).encode())


def _statcan_vintage_table(entry, out, get):
    """Stream a StatCan release (vintage) table and keep the filtered rows (Canada, SAAR, chained dollars)."""
    tmp = tempfile.mkdtemp(prefix="statcan-")
    try:
        z = F.download_to(entry["url"], os.path.join(tmp, entry["table"] + ".zip"))
        flt = {k: (set(v) if isinstance(v, list) else {v}) for k, v in entry["filter"].items()}
        series_key = "Estimates" if "Estimates" in flt else None
        rows, seen = [], set()
        with zipfile.ZipFile(z) as zf:
            with zf.open(entry["table"] + ".csv") as f:
                for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    if not r.get("VALUE") or any(r.get(k) not in v for k, v in flt.items()):
                        continue
                    rel = r.get("Release") or r.get("Releases") or ""
                    try:
                        iso = dt.datetime.strptime(rel, "%B %d, %Y").date().isoformat()
                    except ValueError:
                        iso = ""
                    ref = r["REF_DATE"]
                    if series_key:  # quarterly table: YYYY-MM -> YYYYQn
                        y, m = ref[:4], int(ref[5:7])
                        ref = f"{y}Q{(m - 1) // 3 + 1}"
                    key = (iso, ref, r.get(series_key, "") if series_key else "")
                    if key in seen:
                        continue
                    seen.add(key)
                    basis_year = next(b for start, b in _STATCAN_BASIS if iso >= start)
                    row = [rel, iso, ref] + ([r[series_key]] if series_key else []) + [r["VALUE"], r.get("Prices", ""), basis_year, r.get("STATUS", "")]
                    rows.append(row)
        head = ["release", "release_iso", "ref_period"] + (["series"] if series_key else []) + ["value", "basis", "basis_reference_year_per_note", "status"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        w.writerows(sorted(rows, key=lambda r: (r[1], r[2])))
        return F.write_if_good(os.path.join(out, entry["path"]), buf.getvalue().encode())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _philly_workbook(entry, out, get):
    status = _simple(entry, out, get)
    if status != "written":
        return status
    # the csv beside it is the first sheet as text (DATE, vintage columns); '#N/A' marks values not yet published
    import openpyxl

    wb = openpyxl.load_workbook(os.path.join(out, entry["path"]), read_only=True, data_only=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    for row in wb.worksheets[0].iter_rows(values_only=True):
        w.writerow(["#N/A" if v is None else v for v in row])
    F.write_if_good(os.path.join(out, entry["path"][:-5] + ".csv"), buf.getvalue().encode())
    return status


KINDS = {
    "fred": _fred,
    "boc_valet": _valet,
    "rba_table": _simple,
    "boc_csv": _simple,
    "alfred_vintage": _fred,
    "cftc_tff": _cftc,
    "statcan_vectors": _statcan_vectors,
    "statcan_vintage_table": _statcan_vintage_table,
    "philly_rtdsm": _philly_workbook,
}


def collect_files(out, cadence="daily", only=None, dry_run=False, get=F.get, pause=0.3):
    report = {}
    for entry in load_catalog():
        if entry["kind"] not in KINDS or (only and not entry["path"].startswith(only)) or not due(entry, cadence, out):
            continue
        if dry_run:
            report[entry["path"]] = "due"
            continue
        try:
            report[entry["path"]] = KINDS[entry["kind"]](entry, out, get)
        except Exception as exc:  # one failed source never stops the rest; the stored file stays
            report[entry["path"]] = f"failed: {str(exc)[:200]}"
        time.sleep(pause)
    return report


def collect_regime(out, countries=("ca", "us", "au")):
    from scripts.undertow_sources import regime_au, regime_ca, regime_us

    mods = {"ca": regime_ca, "us": regime_us, "au": regime_au}
    report = {}
    for c in countries:
        try:
            mods[c].main(out)
            report[f"regime/{c}"] = "ran"
        except Exception as exc:
            report[f"regime/{c}"] = f"failed: {str(exc)[:200]}"
    return report


def keep_vintages(out, report):
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    for path, status in report.items():
        if status == "written" and os.path.isfile(os.path.join(out, path)):
            dst = os.path.join(out, "_vintages", day, path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(out, path), dst)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--cadence", default="daily", choices=["daily", "weekly", "monthly", "quarterly", "all"])
    ap.add_argument("--groups", default="files,central_banks", help="comma list of files, regime, central_banks")
    ap.add_argument("--only", default=None, help="only catalog paths starting with this prefix")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-vintages", action="store_true")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    groups = set(a.groups.split(","))
    started = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    report: dict[str, Any] = {}
    if "files" in groups:
        report.update(collect_files(a.out, a.cadence, a.only, a.dry_run))
    if "regime" in groups and not a.dry_run:
        report.update(collect_regime(a.out))
    if "central_banks" in groups and not a.dry_run:
        from scripts.undertow_sources import central_banks

        report.update(central_banks.collect(os.path.join(a.out, "cb", "raw")))
    if a.keep_vintages and not a.dry_run:
        keep_vintages(a.out, report)
    manifest = {"started": started, "finished": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cadence": a.cadence, "groups": sorted(groups), "results": report}
    if not a.dry_run:
        with open(os.path.join(a.out, "undertow_sources_manifest.json"), "w") as f:
            json.dump(manifest, f, indent=1, sort_keys=True)
    bad = {k: v for k, v in report.items() if str(v).startswith(("failed", "refused"))}
    print(json.dumps({"checked": len(report), "problems": len(bad)}))
    for k, v in sorted(bad.items()):
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
