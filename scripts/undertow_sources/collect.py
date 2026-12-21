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
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import chain
from threading import Lock
import csv
import datetime as dt
import io
import json
import math
import os
import re
import shutil
import tempfile
import time
import zipfile
from typing import Any
from pathlib import Path

from scripts.undertow_sources import catalog_collect, fetch as F
from scripts.undertow_sources import fred as fred_source

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "catalog.json")
CADENCE_ORDER = {"daily": 0, "weekly": 1, "monthly": 2, "quarterly": 3, "once": 4}
ISSUES = ("failed", "refused", "partial", "skipped", "deferred")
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
    with open(CATALOG, encoding="utf-8") as f:
        catalog = json.load(f)
    for entry in catalog["files"]:
        if entry["kind"] == "statcan_vectors":
            entry["seed"] = catalog["statcan_seeds"][os.path.basename(entry["path"])]
    return catalog["files"]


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

def _csv_rows(body):
    return csv.reader(io.StringIO(body.decode("utf-8-sig")), strict=True)


def _date_bounds(header, rows, *, check_numeric=False):
    first = last = None
    for row in rows:
        if not row:
            continue
        if len(row) != len(header):
            raise ValueError("unexpected CSV row width")
        ref = dt.date.fromisoformat(row[0].strip())
        if check_numeric:
            for value in row[1:]:
                if value not in ("", ".") and not math.isfinite(float(value)):
                    raise ValueError("non-finite observation")
        first = ref if first is None else min(ref, first)
        last = ref if last is None else max(ref, last)
    if first is None:
        raise ValueError("no observations")
    return first, last


def _write_dated(path, body, bounds, parse):
    if os.path.isfile(path):
        try:
            with open(path, "rb") as current:
                old_bounds = parse(current.read())
        except (ValueError, csv.Error, StopIteration):
            pass  # A previously corrupt extract can be repaired.
        else:
            if bounds[0] > old_bounds[0] or bounds[1] < old_bounds[1]:
                return f"refused: observation dates {bounds} would shorten stored coverage {old_bounds}"
    return F.write_if_good(path, body, min_bytes=20)


def _rba(entry, out, get):
    body = get(entry["url"])
    if entry["path"].endswith((".xls", ".xlsx")):
        if body.startswith(b"PK\x03\x04"):
            with zipfile.ZipFile(io.BytesIO(body)) as z:
                if "xl/workbook.xml" not in z.namelist() or z.testzip():
                    return "refused: invalid RBA workbook"
        elif not body.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            return "refused: not an RBA workbook"
    else:
        from scripts.undertow_sources.regime_au import pdate
        rows = _csv_rows(body)
        header = next((row for row in rows if row and row[0] == "Series ID"), [])
        if len(header) < 2 or not any(row and pdate(row[0]) and any(row[1:]) for row in rows):
            return "refused: no RBA series with observations"
    return F.write_if_good(os.path.join(out, entry["path"]), body)


def _boc_csv(entry, out, get):
    def bounds(body):
        rows = _csv_rows(body)
        head = next(rows)
        if head[0].strip().lower() != "date" or not any(c.strip().startswith("ZC") for c in head[1:]):
            raise ValueError("not a Bank of Canada zero-coupon curve CSV")
        return _date_bounds(head, rows)

    body = get(entry["url"], timeout=45)
    return _write_dated(os.path.join(out, entry["path"]), body, bounds(body), bounds)


def _fred(entry, out, get):
    def bounds(body):
        rows = _csv_rows(body)
        head = next(rows, [])
        if len(head) != 2 or head[0].lower() not in ("date", "observation_date"):
            raise ValueError("not a FRED CSV")
        sid = entry.get("id")
        if entry.get("kind") == "alfred_vintage":
            vintage = dt.date.fromisoformat(entry["vintage_date"])
            sid = f"{sid}_{vintage:%Y%m%d}"
        if sid and head[1] != sid:
            raise ValueError(f"expected FRED series {sid}")
        return _date_bounds(head, rows, check_numeric=True)

    body = get(entry["url"])
    return _write_dated(os.path.join(out, entry["path"]), body, bounds(body), bounds)


def _valet(entry, out, get):
    path = Path(out, entry["path"])
    series = entry["id"].split(",")
    body = get(entry["url"])
    prefix, header, rows = catalog_collect.observations(body, "boc_valet", series)
    if path.is_file():
        try:
            _, prior_header, prior = catalog_collect.observations(path.read_bytes(), "boc_valet", series)
        except (ValueError, csv.Error, UnicodeError):
            pass  # A valid full response can repair a previously corrupt seed.
        else:
            if header[0].lower() != prior_header[0].lower() or prior.keys() - rows.keys():
                return "refused: Valet snapshot would remove stored observation keys"
    clean = io.StringIO()
    csv.writer(clean, lineterminator="\n").writerows([*prefix, header, *rows.values()])
    return F.write_if_good(path, clean.getvalue().encode(), min_bytes=20)


def _cftc(entry, out, get):
    limit = 50000
    body = get(entry["url"], params={"$limit": str(limit), "$where": CFTC_WHERE,
                                  "$order": "report_date_as_yyyy_mm_dd"}, timeout=45)
    rows = json.loads(body)
    if not isinstance(rows, list) or not rows or len(rows) >= limit or not all(
        isinstance(row, dict) and row.get("report_date_as_yyyy_mm_dd") and row.get("contract_market_name")
        for row in rows
    ):
        return "refused: malformed, empty or capped CFTC result"
    return F.write_if_good(os.path.join(out, entry["path"]), body)


def _statcan_vectors(entry, out, get, latest: int = 18):
    """Merge recent observations into a previously seeded full-table extract."""
    path = os.path.join(out, entry["path"])
    seed = entry.get("seed")
    initialize = not os.path.isfile(path)
    if initialize:
        if seed is None:
            return "refused: no StatCan seed specification"
        head = seed["columns"]
        rows = []
        templates = {int(row["VECTOR"].lstrip("v")): row for row in seed["vectors"]}
        latest = 1000  # Includes the complete monthly history for each cataloged vector.
    else:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            head = reader.fieldnames or []
            if not {"VECTOR", "REF_DATE", "VALUE"}.issubset(head):
                return "refused: invalid StatCan seed header"
            rows = list(reader)
        templates = {int(row["VECTOR"].lstrip("v")): row for row in rows if row["VECTOR"]}
    indexed = {}
    for row in rows:
        if row["VECTOR"]:
            key = (int(row["VECTOR"].lstrip("v")), row["REF_DATE"])
            indexed.setdefault(key, []).append(row)
    vecs = sorted(templates)
    if not vecs:
        return "refused: no vectors in StatCan seed"
    done = set()
    for start in range(0, len(vecs), 100):
        batch = vecs[start:start + 100]
        payload = [{"vectorId": v, "latestN": latest} for v in batch]
        res = json.loads(get(entry["url"], data=json.dumps(payload).encode(),
                             headers={"Content-Type": "application/json"}))
        for item in res:
            if item.get("status") != "SUCCESS":
                continue
            obj = item["object"]
            vid = int(obj["vectorId"])
            if vid not in batch or (initialize and obj.get("productId") != seed["table"]):
                continue
            for point in obj.get("vectorDataPoint", []):
                ref, val = str(point.get("refPer", ""))[:7], point.get("value")
                if val is None or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", ref) or not math.isfinite(float(val)):
                    continue
                key = (vid, ref)
                if key not in indexed:
                    row = dict(templates[vid], REF_DATE=ref, VALUE=str(val))
                    for field in ("STATUS", "SYMBOL", "TERMINATED"):
                        if field in head:
                            row[field] = ""
                    if "DECIMALS" in head:
                        row["DECIMALS"] = point.get("decimals", "")
                    indexed[key] = [row]
                    rows.append(row)
                else:
                    for row in indexed[key]:
                        row["VALUE"] = str(val)
                done.add(vid)
    if not done:
        return "refused: no observations from requested StatCan vectors"
    if initialize and len(done) < len(vecs):
        return f"refused: StatCan seed covers only {len(done)}/{len(vecs)} vectors"
    if initialize:
        rows.sort(key=lambda row: (row["REF_DATE"], row["VECTOR"]))
    status = F.write_if_good(path, F.csv_body(head, ([row[k] for k in head] for row in rows)))
    if status in ("written", "unchanged") and len(done) < len(vecs):
        return f"partial: {status}, {len(done)}/{len(vecs)} vectors returned"
    return status


def _statcan_vintage_table(entry, out, get, *, details=None):
    """Stream StatCan's CSV, retaining only the selected series and vintage dimensions."""
    table = entry["table"]
    path = os.path.join(out, entry["path"])
    meta = os.path.join(os.path.dirname(entry["path"]), table + "_MetaData.csv")
    filters = {k: set(v if isinstance(v, list) else [v]) for k, v in entry["filter"].items()}
    series_key = "Estimates" if "Estimates" in filters else None
    head = ["release", "release_iso", "ref_period"] + (["series"] if series_key else [])
    head += ["value", "basis", "basis_reference_year_per_note", "status"]
    rows = {}
    releases = {}
    with tempfile.TemporaryDirectory(prefix="statcan-") as tmp:
        archive = F.download_to(entry["url"], os.path.join(tmp, table + ".zip"))
        with zipfile.ZipFile(archive) as zf:
            with zf.open(table + ".csv") as csv_file:
                # Most of the monthly archive is unrelated industry data. Screen
                # by label before decoding fields, then apply the full CSV filter.
                first = next(csv_file).decode("utf-8-sig")
                labels = [label.encode() for label in filters.get(series_key or
                          "North American Industry Classification System (NAICS)", ())]
                matching = (line.decode("utf-8") for line in csv_file
                            if not labels or any(label in line for label in labels))
                reader = csv.DictReader(chain((first,), matching), strict=True)
                if not ({"REF_DATE", "VALUE"} | filters.keys()).issubset(reader.fieldnames or []):
                    return "refused: unexpected StatCan vintage table columns"
                for r in reader:
                    if not r.get("VALUE") or any(r.get(k) not in v for k, v in filters.items()):
                        continue
                    rel = r.get("Release") or r.get("Releases") or ""
                    if rel not in releases:
                        releases[rel] = dt.datetime.strptime(rel, "%B %d, %Y").date().isoformat()
                    iso = releases[rel]
                    ref = r["REF_DATE"]
                    month = dt.date.fromisoformat(ref + "-01")
                    if series_key:
                        ref = f"{month.year}Q{(month.month - 1) // 3 + 1}"
                    series = [r[series_key]] if series_key else []
                    key = (iso, ref, *series)
                    basis = next(b for start, b in _STATCAN_BASIS if iso >= start)
                    row = [rel, iso, ref, *series, r["VALUE"], r["Prices"], basis, r.get("STATUS", "")]
                    # The quarterly table duplicates a set of vintages under
                    # both labels. Prefer the release's actual reference basis.
                    if key not in rows or f"({basis})" in r["Prices"]:
                        rows[key] = row
            meta_body = zf.read(os.path.basename(meta)) if os.path.basename(meta) in zf.namelist() else None
    if not rows:
        return "refused: StatCan vintage table yielded no matching observations"

    carried = 0
    if os.path.isfile(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != head:
                return "refused: unexpected stored StatCan vintage columns"
            for r in reader:
                key = (r["release_iso"], r["ref_period"], *([r["series"]] if series_key else []))
                if key not in rows:
                    rows[key] = [r[k] for k in head]
                    carried += 1
    status = F.write_if_good(path, F.csv_body(head, (rows[k] for k in sorted(rows))))
    if status in ("written", "unchanged") and details is not None:
        details[meta] = (F.write_if_good(os.path.join(out, meta), meta_body) if meta_body
                         else "refused: StatCan archive missing table metadata")
    return f"partial: {status}, retained {carried} rows absent from current table" if carried else status


def _philly_workbook(entry, out, get, *, details=None):
    import openpyxl

    path = entry["path"]
    body = get(entry["url"])
    workbook_data = io.BytesIO(body)
    with zipfile.ZipFile(workbook_data) as zf:
        if zf.testzip():
            return "refused: corrupt Philadelphia Fed workbook"
        # The official employment workbook has space-padded hours in
        # document timestamps. Repair only the copy passed to openpyxl.
        core = "docProps/core.xml"
        if core in zf.namelist():
            props = zf.read(core)
            fixed = re.sub(rb"(\d{4}-\d\d-\d\dT) (\d:)", rb"\g<1>0\2", props)
            if fixed != props:
                workbook_data = io.BytesIO()
                with zipfile.ZipFile(workbook_data, "w", compression=zipfile.ZIP_DEFLATED) as repaired:
                    for name in zf.namelist():
                        repaired.writestr(name, fixed if name == core else zf.read(name))
    wb = openpyxl.load_workbook(workbook_data, read_only=True, data_only=True)
    try:
        rows = iter(wb.worksheets[0].iter_rows(values_only=True))
        head = next(rows, ())
        if len(head) < 2 or str(head[0]).strip().upper() != "DATE":
            return "refused: missing DATE and vintage columns in Philadelphia Fed workbook"
        values = [["#N/A" if v is None else v for v in row] for row in rows]
        if not values or not any(any(v != "#N/A" for v in row[1:]) for row in values):
            return "refused: no observations in Philadelphia Fed workbook"
        csv_body = F.csv_body(head, values)
    finally:
        wb.close()

    tables = [path[:-5] + ".csv", *entry.get("csv_aliases", [])]
    files = {**dict.fromkeys(tables, csv_body), path: body}
    for name, data in files.items():
        refusal = F.refusal_reason(os.path.join(out, name), data)
        if refusal:
            return f"{refusal} for {name}"
    statuses = {name: F.write_if_good(os.path.join(out, name), data) for name, data in files.items()}
    if details is not None:
        details.update({name: statuses[name] for name in tables})
    return statuses[path]


def _cme_fx_futures(entry, out, get):
    """Append the shared settlement packet staged by the launch workflow."""
    from scripts.rates.cme_fx import STAGED_SETTLEMENTS_ENV, append_history, read_staged_settlements

    staged = os.environ.get(STAGED_SETTLEMENTS_ENV)
    if not staged or not Path(staged).is_file():
        return "failed: no shared CME FX settlement artifact"
    return append_history(os.path.join(out, entry["path"]), read_staged_settlements(Path(staged)))

KINDS = {
    "fred": _fred,
    "boc_valet": _valet,
    "rba_table": _rba,
    "boc_csv": _boc_csv,
    "alfred_vintage": _fred,
    "cftc_tff": _cftc,
    "statcan_vectors": _statcan_vectors,
    "statcan_vintage_table": _statcan_vintage_table,
    "philly_rtdsm": _philly_workbook,
    "cme_fx_futures": _cme_fx_futures,
}


def collect_files(out, cadence="daily", only=None, dry_run=False, get=F.get, pause=0.3, *,
                  after_cadence=None, skip_once=False, workers=4, retry_paths=None, refresh=None, fred=None):
    entries = []
    for entry in load_catalog():
        if entry["kind"] not in KINDS:
            continue
        path = entry["path"]
        related = [path, *entry.get("csv_aliases", [])]
        if entry["kind"] == "philly_rtdsm":
            related.append(path[:-5] + ".csv")
        if entry["kind"] == "statcan_vintage_table":
            related.append(os.path.join(os.path.dirname(path), entry["table"] + "_MetaData.csv"))
        if only and not any(name.startswith(only) for name in related):
            continue
        if retry_paths is not None and retry_paths.isdisjoint(related):
            continue
        if retry_paths is None and not due(entry, cadence, out):
            continue
        if skip_once and entry["cadence"] == "once":
            continue
        if after_cadence is not None and CADENCE_ORDER[entry["cadence"]] <= CADENCE_ORDER[after_cadence]:
            continue
        entries.append(entry)
    if dry_run:
        return {entry["path"]: "due" for entry in entries}

    requests = {}
    request_lock = Lock()

    def get_series(url, **kwargs):
        # Several Undertow paths are aliases backed by the same public CSV.
        # Coalesce identical in-flight requests even across independent workers.
        key = (url, tuple(sorted(kwargs.items())))
        with request_lock:
            result = requests.get(key)
            owner = result is None
            if owner:
                result = requests[key] = Future()
        if owner:
            try:
                result.set_result(get(url, **kwargs))
            except Exception as exc:
                result.set_exception(exc)
        return result.result()

    def collect_entry(entry):
        path = entry["path"]
        report = {}
        key = f"catalog/{path}"
        fetch = get_series if entry["kind"] in {"fred", "boc_valet", "alfred_vintage"} else get
        if fred is not None and entry["kind"] in {"fred", "alfred_vintage"} and fred_source.is_official_graph(entry["url"]):
            fetch = fred.get_csv

        def fetch_entry():
            status = None
            if refresh is not None:
                status = catalog_collect.refresh(entry, out, fetch, cftc_where=CFTC_WHERE)
            if status is None:
                extra = {"details": report} if entry["kind"] in {"philly_rtdsm", "statcan_vintage_table"} else {}
                status = KINDS[entry["kind"]](entry, out, fetch, **extra)
            report[path] = status
            if pause:
                time.sleep(pause)
            return report

        try:
            if refresh is None:
                return fetch_entry()
            range_supported = catalog_collect.supports_update(entry, Path(out, path))
            interval = 7 if entry["cadence"] == "weekly" and not range_supported else 1
            if (entry["kind"] != "cme_fx_futures" and os.path.isfile(os.path.join(out, path))
                    and not refresh.should_run(key, interval_days=interval)):
                prior = refresh.run(key, fetch_entry, interval_days=interval)
                return dict.fromkeys(prior, "retained")
            result = fetch_entry()
            if any(status.startswith(ISSUES) for status in result.values()):
                refresh.report(result)
            else:
                refresh.record(key, result)
            return result
        except Exception as exc:  # one source must never stop the rest
            report[path] = f"failed: {str(exc)[:200]}"
            if refresh is not None:
                refresh.report(report)
            return report

    if not entries:
        return {}
    report = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(collect_entry, entries):
            report.update(result)
    return report


def collect_regime(out, countries=("ca", "us", "au"), *, retry_paths=None, refresh=None, fred=None):
    from scripts.undertow_sources import regime_au, regime_ca, regime_us

    mods = {"ca": regime_ca, "us": regime_us, "au": regime_au}

    def collect_country(c):
        prefix = f"regime/{c}"
        try:
            args = {"refresh": refresh} if refresh is not None else {}
            if c == "us" and fred is not None:
                args["fred_reader"] = fred
            if retry_paths is None or prefix in retry_paths and not any(p.startswith(prefix + "/") for p in retry_paths):
                manifest = mods[c].main(out, **args)
            else:
                names = {p.removeprefix(prefix + "/") for p in retry_paths if p.startswith(prefix + "/")}
                if not names:
                    return {}
                steps = set()
                for name in names:
                    if name.startswith("fomc_"):
                        steps.add("decisions")
                    elif name.startswith("media_"):
                        steps.update(("media_statements", "decisions"))
                    else:
                        steps.add(name.removesuffix("_dates").removesuffix("_missing"))
                manifest = mods[c].main(out, only=steps, **args)
            errors = manifest.get("errors", manifest.get("failed", {}))
            report = {f"{prefix}/{name}": "ok" for name in manifest["files"]}
            report.update({f"{prefix}/{name}": f"failed: {str(reason)[:200]}" for name, reason in errors.items()})
            status = "partial" if report and errors else "ok"
            if not manifest["files"]:
                status = "failed: no regime steps completed"
            report[prefix] = status
            return report
        except Exception as exc:
            return {prefix: f"failed: {str(exc)[:200]}"}

    report = {}
    with ThreadPoolExecutor(max_workers=len(mods)) as pool:
        for result in pool.map(collect_country, countries):
            report.update(result)
    return report


def keep_vintages(out, report):
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    for path, status in report.items():
        if (status == "written" or status.startswith("partial: written")) and os.path.isfile(os.path.join(out, path)):
            dst = os.path.join(out, "_vintages", day, path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(out, path), dst)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--cadence", default="daily", choices=["daily", "weekly", "monthly", "quarterly", "all"])
    ap.add_argument("--groups", default="files,central_banks", help="comma list of files, regime, central_banks")
    ap.add_argument("--only", default=None, help="only catalog paths starting with this prefix")
    ap.add_argument("--after-cadence", choices=["daily", "weekly", "monthly", "quarterly"],
                    help="exclude catalog files at this cadence or shorter")
    ap.add_argument("--skip-once", action="store_true", help="exclude one-time catalog files")
    ap.add_argument("--manifest", help="write the run manifest at this path")
    ap.add_argument("--retry-from", help="retry incomplete sources from this run manifest")
    ap.add_argument("--retry-catalog-only", action="store_true", help="retry incomplete catalog entries only")
    ap.add_argument("--resume", action="store_true", help="persist successful source checks for subsequent runs")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-vintages", action="store_true")
    ap.add_argument("--latest-boc-audio", action="store_true", help="capture the latest Bank of Canada decision audio")
    a = ap.parse_args(argv)
    if a.retry_catalog_only and not a.retry_from:
        ap.error("--retry-catalog-only requires --retry-from")
    os.makedirs(a.out, exist_ok=True)
    groups = set(a.groups.split(","))
    started = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    report: dict[str, Any] = {}
    retry_paths = None
    attempt = 1
    if a.retry_from:
        with open(a.retry_from, encoding="utf-8") as f:
            previous = json.load(f)
        if previous["cadence"] != a.cadence or set(previous["groups"]) != groups:
            ap.error("--retry-from must have the same cadence and groups as this run")
        attempt = int(previous.get("attempt", 1)) + 1
        report.update(previous["results"])
        retry_paths = {path for path, status in report.items() if status.startswith(ISSUES)}
    output = a.manifest or os.path.join(a.out, "undertow_sources_manifest.json")
    refresh = None
    if a.resume and not a.dry_run:
        from scripts.undertow_sources.progress import Refresh

        refresh = Refresh(output, a.cadence, groups)
    fred = fred_source.Reader()

    def regime():
        return collect_regime(a.out, retry_paths=retry_paths, refresh=refresh, fred=fred)

    def files():
        if "files" not in groups:
            return {}
        return collect_files(a.out, a.cadence, a.only, a.dry_run, after_cadence=a.after_cadence,
                             skip_once=a.skip_once, retry_paths=retry_paths, refresh=refresh, fred=fred,
                             workers=8 if refresh is not None and a.cadence == "weekly" else 4)

    if "regime" in groups and not a.dry_run and not a.retry_catalog_only:
        if refresh is not None:
            # Independent output files and a shared, locked progress manifest.
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending_regime = pool.submit(regime)
                report.update(files())
                updated = pending_regime.result()
        else:
            updated = regime()
            report.update(files())
        if retry_paths is not None:
            for path in retry_paths:
                if path.startswith("regime/") and path.count("/") > 1:
                    country = path.rsplit("/", 1)[0]
                    if country in updated and path not in updated:
                        report.pop(path, None)
        report.update(updated)
        if refresh is not None:
            refresh.report(updated)
    else:
        report.update(files())
    if "central_banks" in groups and not a.dry_run and retry_paths is None:
        from scripts.undertow_sources import central_banks

        report.update(central_banks.collect(os.path.join(a.out, "cb", "raw"), download_audio=a.latest_boc_audio))
    if a.keep_vintages and not a.dry_run:
        keep_vintages(a.out, report)
    bad = {k: v for k, v in report.items() if v.startswith(ISSUES)}
    status = "partial" if bad else "complete"
    manifest = {"started": started, "finished": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cadence": a.cadence, "groups": sorted(groups), "status": status, "attempt": attempt,
                "checked": len(report), "problems": len(bad), "results": report}
    if refresh is not None:
        refresh.finish(manifest)
    elif not a.dry_run:
        F.write_json(output, manifest)
    print(json.dumps({"status": status, "checked": len(report), "problems": len(bad)}))
    for k, v in sorted(bad.items()):
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    # Record the successful source for each series, without enabling HTTP
    # library logs that could include credential-bearing query strings.
    import logging

    fred_source.LOG.addHandler(logging.StreamHandler())
    fred_source.LOG.setLevel(logging.INFO)
    fred_source.LOG.propagate = False
    raise SystemExit(main())

