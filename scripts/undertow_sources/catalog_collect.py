"""Bounded updates for catalog sources that support a start date."""

import csv
from datetime import date, timedelta
import io
import json
import re
from math import isfinite
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from scripts.undertow_sources import fetch as F


def _query(url, **params):
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query.update(params)
    return urlunsplit(parts._replace(query=urlencode(query)))


def _period(label, kind):
    if kind == "boc_valet":
        quarter = re.fullmatch(r"(\d{4})Q([1-4])", label)
        if quarter:
            return date(int(quarter[1]), 1 + 3 * (int(quarter[2]) - 1), 1)
        if re.fullmatch(r"\d{4}-\d{2}", label):
            return date.fromisoformat(label + "-01")
        if re.fullmatch(r"\d{4}", label):
            return date(int(label), 1, 1)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", label):
        raise ValueError(f"invalid observation date {label!r}")
    return date.fromisoformat(label)


def _valet_section(row):
    """A Valet CSV section title such as REVISIONS or ERRORS: one upper-case cell."""
    return len(row) == 1 and re.fullmatch(r"[A-Z][A-Z _]*", row[0].strip()) is not None


def observations(body, kind, series):
    records = list(csv.reader(io.StringIO(body.decode("utf-8-sig")), strict=True))
    start = records.index(["OBSERVATIONS"]) + 1 if kind == "boc_valet" else 0
    head = records[start] if start < len(records) else []
    axes = {"date", "k"} if kind == "boc_valet" else {"date", "observation_date"}
    if not head or head[0].lower() not in axes or sorted(head[1:]) != sorted(series):
        raise ValueError("unexpected observation columns")
    keyed = head[0].lower() == "k"
    rows = {}
    for row in records[start + 1:]:
        if not row:
            continue
        if kind == "boc_valet" and _valet_section(row):
            break  # Valet appends REVISIONS or ERRORS blocks after the observations.
        label = row[0].strip()
        key = label if keyed else _period(label, kind)
        if len(row) != len(head) or not key or key in rows:
            raise ValueError("malformed or duplicate observation row")
        if any(v not in ("", ".") and not isfinite(float(v)) for v in row[1:]):
            raise ValueError("non-finite observation value")
        rows[key] = row
    if not rows or not any(value not in ("", ".") for row in rows.values() for value in row[1:]):
        raise ValueError("no observations")
    return records[:start], head, rows


def supports_update(entry, path):
    kind = entry["kind"]
    if kind != "boc_valet":
        return kind in {"fred", "cftc_tff", "statcan_vectors"}
    if not path.is_file():
        return True
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.reader(source)
        if any(row == ["OBSERVATIONS"] for row in rows):
            header = next(rows, [])
            return not header or header[0].lower() != "k"
    return True  # A malformed seed still needs repair.


def _csv_update(entry, path, get):
    kind = entry["kind"]
    series = entry["id"].split(",")
    try:
        prefix, header, old = observations(path.read_bytes(), kind, series)
    except (ValueError, IndexError, csv.Error, UnicodeError):
        return None  # Let the full bootstrap handler repair an invalid seed.
    if header[0].lower() == "k":
        return None  # A keyed snapshot has no date filter.
    # Include routine revisions and long release gaps. Benchmark revisions
    # outside this interval require a separate full-source reconciliation.
    lower = max(min(old), max(old) - timedelta(days=730))
    param = "start_date" if kind == "boc_valet" else "cosd"
    body = get(_query(entry["url"], **{param: lower.isoformat()}))
    _, incoming_header, updates = observations(body, kind, series)
    if kind == "boc_valet" and incoming_header[0].lower() != header[0].lower():
        return "refused: observation axis changed"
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
        old[day] = [previous[0] if previous else row[0], *values]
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
