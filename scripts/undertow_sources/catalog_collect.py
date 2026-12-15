"""Bounded updates for catalog sources that support a start date."""

import csv
from datetime import date, timedelta
import io
import json
from math import isfinite
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from scripts.undertow_sources import fetch as F


def _query(url, **params):
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query.update(params)
    return urlunsplit(parts._replace(query=urlencode(query)))


def _observations(body, kind, series):
    records = list(csv.reader(io.StringIO(body.decode("utf-8-sig")), strict=True))
    if kind == "boc_valet":
        start = records.index(["OBSERVATIONS"]) + 1
    else:
        start = 0
    head = records[start]
    if head[0].lower() not in {"date", "observation_date"} or sorted(head[1:]) != sorted(series):
        raise ValueError("unexpected observation columns")
    rows = {}
    for row in records[start + 1:]:
        if not row:
            continue
        day = date.fromisoformat(row[0])
        if len(row) != len(head) or day in rows:
            raise ValueError("malformed or duplicate observation row")
        if any(v not in ("", ".") and not isfinite(float(v)) for v in row[1:]):
            raise ValueError("non-finite observation value")
        rows[day] = row
    if not rows:
        raise ValueError("no observations")
    return records[:start], head, rows


def _csv_update(entry, path, get):
    kind = entry["kind"]
    series = entry["id"].split(",")
    try:
        prefix, header, old = _observations(path.read_bytes(), kind, series)
    except (ValueError, IndexError, csv.Error, UnicodeError):
        return None  # Let the full bootstrap handler repair an invalid seed.
    # Include routine revisions and long release gaps. Benchmark revisions
    # outside this interval require a separate full-source reconciliation.
    lower = max(min(old), max(old) - timedelta(days=730))
    param = "start_date" if kind == "boc_valet" else "cosd"
    body = get(_query(entry["url"], **{param: lower.isoformat()}))
    _, incoming_header, updates = _observations(body, kind, series)
    if min(updates) < lower:
        return "refused: observation response ignored the requested range"
    if max(updates) < max(old):
        return "refused: observation update predates the stored latest observation"
    # Missing rows in a partial upstream response must not delete history.
    columns = [incoming_header.index(name) for name in header[1:]]
    for day, row in updates.items():
        previous = old.get(day)
        values = [row[column] for column in columns]
        if previous:
            values = [prior if value in ("", ".") else value
                      for prior, value in zip(previous[1:], values)]
        old[day] = [row[0], *values]
    buf = io.StringIO()
    csv.writer(buf).writerows([*prefix, header, *(old[day] for day in sorted(old))])
    return F.write_if_good(path, buf.getvalue().encode(), min_bytes=20, keep_ratio=0)


def _cftc_rows(body, limit):
    records = json.loads(body)
    if not isinstance(records, list) or not records or len(records) >= limit:
        raise ValueError("empty or capped CFTC result")
    result = {}
    for row in records:
        day = date.fromisoformat(row["report_date_as_yyyy_mm_dd"][:10])
        name = row["contract_market_name"]
        if not name:
            raise ValueError("CFTC market missing")
        key = (day, name)
        if key in result:
            raise ValueError("duplicate CFTC market and report date")
        result[key] = row
    return result


def _cftc_update(entry, path, get, where):
    limit = 50000
    try:
        old = _cftc_rows(path.read_bytes(), limit)
    except (ValueError, TypeError, KeyError):
        return None
    lower = max(min(key[0] for key in old), max(key[0] for key in old) - timedelta(days=91))
    body = get(
        entry["url"],
        params={"$limit": str(limit), "$where": f"({where}) AND report_date_as_yyyy_mm_dd >= '{lower.isoformat()}'",
                "$order": "report_date_as_yyyy_mm_dd"},
        timeout=45,
    )
    updates = _cftc_rows(body, limit)
    if any(day < lower for day, _ in updates):
        return "refused: CFTC response ignored the requested range"
    if max(updates)[0] < max(old)[0]:
        return "refused: CFTC update predates the stored latest report"
    old.update(updates)
    payload = json.dumps([old[key] for key in sorted(old)], separators=(",", ":")).encode()
    return F.write_if_good(path, payload, keep_ratio=0)


def refresh(entry, out, get, *, cftc_where):
    """Return a status, or None when the existing full fetch is needed."""
    path = Path(out) / entry["path"]
    if not path.is_file():
        return None
    if entry["kind"] in {"fred", "boc_valet"}:
        return _csv_update(entry, path, get)
    if entry["kind"] == "cftc_tff":
        return _cftc_update(entry, path, get, cftc_where)
    return None
