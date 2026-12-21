"""Official FRED transports for the Undertow catalog and US regime collector."""

from concurrent.futures import Future
from datetime import date, datetime
import csv
import io
import json
import logging
import math
import os
from pathlib import Path
import re
from threading import Lock
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from scripts.undertow_sources import fetch


API = "https://api.stlouisfed.org/fred/series/observations"
GRAPH = "https://fred.stlouisfed.org/graph/fredgraph.csv"
TABLE = "https://fred.stlouisfed.org/data/{series}.txt"
TREASURY = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{year}/all"
TREASURY_ARCHIVE = "https://home.treasury.gov/system/files/276/yield-curve-rates-1990-2024.csv"
TREASURY_ARCHIVE_START = 1990
TREASURY_ARCHIVE_END = 2024
TREASURY_COLUMNS = {"DGS2": "2 Yr", "DGS10": "10 Yr"}
BLS = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
BLS_UNRATE = "LNS14000000"
HTTP_STATUS = re.compile(r"\bHTTP(?: Error)? (\d{3})\b")
SERIES = re.compile(r"[A-Za-z0-9_]+")
OBSERVATION = re.compile(r"\d{4}-\d{2}-\d{2}")
API_LIMIT = 100_000
LOG = logging.getLogger(__name__)


def is_official_graph(url):
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.netloc, parts.path) in {
        ("fred.stlouisfed.org", "/graph/fredgraph.csv"),
        ("alfred.stlouisfed.org", "/graph/alfredgraph.csv"),
    }


class FredError(RuntimeError):
    pass


def _observation(day, value, rows):
    if not isinstance(day, str) or not OBSERVATION.fullmatch(day) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid observation date")
    if day in rows:
        raise ValueError("duplicate observation date")
    if value not in ("", ".") and not math.isfinite(float(value)):
        raise ValueError("invalid observation value")
    rows[day] = "." if value == "" else value


def _api_rows(body, lower, vintage):
    data = json.loads(body)
    observations = data["observations"]
    if data["count"] != len(observations) or data["offset"] != 0:
        raise ValueError("incomplete API response")
    if vintage and (data["realtime_start"] != vintage or data["realtime_end"] != vintage):
        raise ValueError("unexpected vintage")
    rows = {}
    for row in observations:
        _observation(row["date"], row["value"], rows)
    if lower and any(day < lower for day in rows):
        raise ValueError("unexpected observation range")
    return rows


def _table_rows(body, series):
    # FRED's table serves the first rows directly and the remainder in an
    # embedded div. Reading only table cells truncates long histories.
    page = body.decode("utf-8")
    identity = re.search(r"<th\b[^>]*>\s*Series ID\s*</th>\s*<td\b[^>]*>\s*([A-Za-z0-9_]+)\s*</td>", page)
    table = re.search(r'<table\b[^>]*\bid="data-table-observations"[^>]*>(.*?)</table>', page, re.S)
    if not identity or identity[1] != series or not table:
        raise ValueError("unexpected FRED table identity")
    rows = {}
    for day, value in re.findall(r"<th\b[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</th>\s*<td\b[^>]*>\s*([^<]*?)\s*</td>", table[1]):
        _observation(day, value, rows)
    extra = re.search(r'<div\b[^>]*\bid="extra-rows"[^>]*>(.*?)</div>', page, re.S)
    if extra:
        for line in extra[1].split("#"):
            if line.strip():
                day, value = line.strip().split("|")
                _observation(day.strip(), value.strip(), rows)
    span = re.search(r"<th\b[^>]*>\s*Date Range\s*</th>\s*<td\b[^>]*>\s*(\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})\s*</td>", page)
    if not rows or not span or min(rows) != span[1] or max(rows) != span[2]:
        raise ValueError("incomplete FRED table range")
    return rows


def _describe_error(exc):
    # Never propagate URLs or response bodies from an authenticated request.
    match = HTTP_STATUS.search(str(exc))
    return f"HTTP {match[1]}" if match else type(exc).__name__


def _treasury_rows(body, start, end):
    reader = csv.reader(io.StringIO(body.decode("utf-8-sig")), strict=True)
    header = next(reader)
    required = ("Date", *TREASURY_COLUMNS.values())
    if any(header.count(name) != 1 for name in required):
        raise ValueError("unexpected Treasury curve columns")
    date_column, *columns = (header.index(name) for name in required)
    rows = {series: {} for series in TREASURY_COLUMNS}
    for row in reader:
        if len(row) != len(header):
            raise ValueError("unexpected Treasury curve row")
        raw_date = row[date_column].strip()
        year_format = "%y" if len(raw_date.rsplit("/", 1)[-1]) == 2 else "%Y"
        day = datetime.strptime(raw_date, "%m/%d/" + year_format).date()
        if not start <= day.year <= end:
            raise ValueError("unexpected Treasury curve year")
        for series, column in zip(rows, columns):
            value = row[column].strip()
            _observation(day.isoformat(), "" if value == "N/A" else value, rows[series])
    if any(not any(value != "." for value in series.values()) for series in rows.values()):
        raise ValueError("empty Treasury curve")
    return rows


def _bls_unemployment_rows(body, start, end):
    payload = json.loads(body)
    if payload["status"] != "REQUEST_SUCCEEDED" or payload["message"]:
        raise ValueError("BLS reported an unsuccessful or incomplete request")
    series, = payload["Results"]["series"]
    if series["seriesID"] != BLS_UNRATE:
        raise ValueError("unexpected BLS series")
    rows = {}
    for observation in series["data"]:
        period = observation["period"]
        if period == "M13":
            continue
        if not re.fullmatch(r"M(?:0[1-9]|1[0-2])", period):
            raise ValueError("unexpected BLS period")
        year = observation["year"]
        if not re.fullmatch(r"\d{4}", year) or not start <= int(year) <= end:
            raise ValueError("unexpected BLS year")
        value = observation["value"]
        _observation(f"{year}-{period[1:]}-01", "" if value == "-" else value, rows)
    if not any(value != "." for value in rows.values()):
        raise ValueError("empty BLS series")
    return rows


class Reader:
    """Coalesce concurrent alias requests and pace official source downloads."""

    def __init__(self, get=fetch.get, *, key=None, interval=0.6, today=None):
        self.get = get
        self.key = os.getenv("FRED_API_KEY", "").strip() if key is None else key
        self.interval = interval
        self.today = today or date.today()
        self.lock = Lock()
        self.pacing = Lock()
        self.last_request = 0.0
        self.requests = {}
        self.graph_denials = set()
        self.api_retry_at = 0.0

    def _download(self, url, **kwargs):
        with self.pacing:
            time.sleep(max(0.0, self.interval - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
        # FRED calls use one attempt here so retries also pass through pacing.
        return self.get(url, timeout=12, retries=1, **kwargs)

    def _cached(self, request, load):
        with self.lock:
            result = self.requests.get(request)
            leader = result is None
            if leader:
                result = self.requests[request] = Future()
        if leader:
            try:
                result.set_result(load())
            except Exception as exc:
                result.set_exception(exc)
        return result.result()

    def _treasury_year(self, year):
        params = {
            "_format": "csv", "field_tdr_date_value": str(year), "page": "",
            "type": "daily_treasury_yield_curve",
        }
        rows = _treasury_rows(self._download(TREASURY.format(year=year), params=params), year, year)
        for tenor in rows.values():
            if min(tenor) > f"{year}-01-10" or (
                year < self.today.year and max(tenor) < f"{year}-12-21"
            ):
                raise ValueError("incomplete Treasury curve year")
        return rows

    def _treasury_archive(self):
        start, end = TREASURY_ARCHIVE_START, TREASURY_ARCHIVE_END
        rows = _treasury_rows(self._download(TREASURY_ARCHIVE), start, end)
        for tenor in rows.values():
            years = {int(day[:4]) for day, value in tenor.items() if value != "."}
            if years != set(range(start, end + 1)) or min(tenor) > f"{start}-01-10" or max(tenor) < f"{end}-12-21":
                raise ValueError("incomplete Treasury archive")
        return rows

    def _treasury(self, series, lower):
        rows = {}
        start = date.fromisoformat(lower).year
        if start <= TREASURY_ARCHIVE_END:
            archive = self._cached(("treasury_archive",), self._treasury_archive)
            rows.update({day: value for day, value in archive[series].items() if lower <= day <= self.today.isoformat()})
        for year in range(max(start, TREASURY_ARCHIVE_END + 1), self.today.year + 1):
            curve = self._cached(("treasury", year), lambda: self._treasury_year(year))
            rows.update(curve[series])
        return rows

    def _bls(self, lower):
        rows = {}
        first = max(1948, date.fromisoformat(lower).year) if lower else 1948
        for start in range(first, self.today.year + 1, 10):
            end = min(start + 9, self.today.year)
            body = json.dumps({
                "seriesid": [BLS_UNRATE], "startyear": str(start), "endyear": str(end),
            }).encode()
            result = self._download(BLS, data=body, headers={"Content-Type": "application/json"})
            chunk = _bls_unemployment_rows(result, start, end)
            # In January the latest released observation can be from last year.
            released_through = min(end, self.today.year - (self.today.month <= 2))
            years = {int(day[:4]) for day in chunk}
            if not set(range(start, released_through + 1)) <= years:
                raise ValueError("incomplete BLS year range")
            rows.update(chunk)
        return rows

    def _official(self, series, lower, vintage):
        errors = []
        with self.lock:
            api_ready = self.key and time.monotonic() >= self.api_retry_at
        if api_ready:
            params = {
                "series_id": series, "api_key": self.key, "file_type": "json",
                "limit": str(API_LIMIT),
            }
            if lower:
                params["observation_start"] = lower
            if vintage:
                params.update(realtime_start=vintage, realtime_end=vintage)
            try:
                rows = _api_rows(self._download(API, params=params), lower, vintage)
                if not any(v != "." for v in rows.values()):
                    raise ValueError("no observations")
                LOG.info("%s collected from FRED API", series)
                return rows
            except Exception as exc:
                reason = _describe_error(exc)
                errors.append(f"API {reason}")
                if reason == "HTTP 429":
                    with self.lock:
                        self.api_retry_at = time.monotonic() + 60.0
        elif self.key:
            errors.append("API cooling down after rate limit")
        if vintage:
            # Latest revised data cannot replace a dated ALFRED snapshot.
            query = urlencode({"id": series, "vintage_date": vintage})
            endpoint = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
            try:
                rows = _graph_rows(self._download(f"{endpoint}?{query}"), f"{series}_{vintage.replace('-', '')}")
                LOG.info("%s collected from ALFRED CSV", series)
                return rows
            except Exception as exc:
                errors.append(f"ALFRED CSV {_describe_error(exc)}")
        else:
            query = urlencode({"id": series, **({"cosd": lower} if lower else {})})
            with self.lock:
                graph_blocked = len(self.graph_denials) >= 3
            if graph_blocked:
                errors.append("graph CSV skipped after HTTP 403 on three series")
            else:
                try:
                    rows = _graph_rows(self._download(f"{GRAPH}?{query}"), series)
                    LOG.info("%s collected from FRED graph CSV", series)
                    return rows
                except Exception as exc:
                    reason = _describe_error(exc)
                    errors.append(f"graph CSV {reason}")
                    if reason == "HTTP 403":
                        with self.lock:
                            self.graph_denials.add(series)
            try:
                rows = _table_rows(self._download(TABLE.format(series=series)), series)
                LOG.info("%s collected from FRED table", series)
                return rows
            except Exception as exc:
                errors.append(f"table {_describe_error(exc)}")
            # H.15 nominal constant maturities come from Treasury's par curve.
            # Its public archive starts in 1990, after either FRED series starts.
            if series in TREASURY_COLUMNS and lower and lower >= "1990-01-01":
                try:
                    rows = self._treasury(series, lower)
                except Exception as exc:
                    errors.append(f"Treasury {_describe_error(exc)}")
                else:
                    LOG.warning("%s collected from U.S. Treasury daily par yield curve", series)
                    return rows
            # FRED identifies LNS14000000 as the seasonally adjusted UNRATE source.
            if series == "UNRATE":
                try:
                    rows = self._bls(lower)
                except Exception as exc:
                    errors.append(f"BLS {_describe_error(exc)}")
                else:
                    LOG.warning("%s collected from Bureau of Labor Statistics %s", series, BLS_UNRATE)
                    return rows
        raise FredError(f"{series} official FRED collection failed ({', '.join(errors)})")

    def csv(self, series, *, lower=None, vintage=None):
        if not SERIES.fullmatch(series):
            raise ValueError("invalid series ID")
        if lower:
            lower = date.fromisoformat(lower).isoformat()
        if vintage:
            vintage = date.fromisoformat(vintage).isoformat()
        # Use a common revision range for FRED aliases and the regime copy.
        # Each caller still receives only its own requested date range.
        shared_lower = min(lower, date(self.today.year - 5, 1, 1).isoformat()) if lower and not vintage else lower
        request = (series, shared_lower, vintage)
        rows = self._cached(request, lambda: self._official(*request))
        header = f"{series}_{vintage.replace('-', '')}" if vintage else series
        rows = [(d, v) for d, v in sorted(rows.items()) if lower is None or d >= lower]
        if not any(v != "." for _, v in rows):
            raise FredError(f"{series} returned no usable observations in the requested range")
        return fetch.csv_body(["observation_date", header], rows)

    def get_csv(self, url):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        return self.csv(query["id"][0], lower=query.get("cosd", [None])[0], vintage=query.get("vintage_date", [None])[0])


def _graph_rows(body, header):
    reader = csv.reader(io.StringIO(body.decode("utf-8-sig")), strict=True)
    if next(reader, None) not in (["observation_date", header], ["DATE", header]):
        raise ValueError("unexpected FRED CSV series")
    rows = {}
    for day, value in reader:
        _observation(day, value, rows)
    if not any(value != "." for value in rows.values()):
        raise ValueError("empty FRED CSV")
    return rows


def failed_series(results, *, history: Path | None = None):
    """Return failed current-series IDs, optionally requiring a last-good file."""
    failed = set()
    for path, status in results.items():
        if not str(status).startswith(("failed", "refused")):
            continue
        match = re.fullmatch(r"(?:.*/)?fred_([A-Za-z0-9_]+)(?:\.csv)?", path)
        if not match:
            continue
        if history is not None:
            stored_path = f"regime/us/fred/{match[1]}.csv" if path.startswith("regime/us/") else path
            if not (history / stored_path).is_file():
                continue
        failed.add(match[1])
    return failed
