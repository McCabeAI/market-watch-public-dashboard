"""Canada macro ingestion adapter (StatCan WDS, S&P PMI, housing collectors)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from scripts.canada_energy_data import (
    AER_OIL_UNITS,
    CALENDAR_DAY_RATE,
    CanadaEnergyError,
    aer_oil_points,
    aer_vintage,
    merge_aer_years,
    parse_aer_st3_oil_workbook,
    statcan_vector_history_points,
    with_calendar_day_rates,
)
from scripts.canada_housing_data import (
    STATCAN_NHPI_CSV,
    STATCAN_NHPI_PAGE,
    parse_statcan_nhpi,
    _statcan_rows,
)
from scripts.harvest_ca_pmi import (
    PMI_LISTING_URL,
    discover_canada_services_listing,
    parse_release_artifact,
)
from scripts.macro_source_refresh import parse_statcan_vector_payload
from scripts.macro_ingestion.adapters.ca_cpi_bulk import fetch_cpi_csv
from scripts.macro_ingestion.calendar import latest_due_release
from scripts.macro_ingestion.pmi import fetch_composite_pmi
from scripts.macro_ingestion.runner import live_opener
from scripts.temperature_level import month_before

COUNTRY = "CA"
USER_AGENT = "market-watch-macro-ingestion/1.0"
STATCAN_WDS_URL = (
    "https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods"
)

# Vectors proven in data/temperature_history/ca.json (not guessed).
_TRIM_MEDIAN_VECTOR_IDS = (108785715, 108785714)
_CPI_SCORE_IDS = {"CA.Inflation.headline", "CA.Inflation.underlying"}
# Published q/q percent series (not levels) on StatCan WDS.
_DIRECT_QOQ_VECTOR_IDS = frozenset({1594571755, 1594571783})

_VECTOR_RE = re.compile(r"v(\d+)", re.IGNORECASE)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _quarter_period_from_raw(ref_per_raw: str) -> str | None:
    if len(ref_per_raw) < 7:
        return None
    try:
        year = int(ref_per_raw[:4])
        month = int(ref_per_raw[5:7])
    except ValueError:
        return None
    quarter = (month - 1) // 3 + 1
    return f"{year}-Q{quarter}"


def _month_period(ref_per: str) -> str | None:
    if len(ref_per) < 7:
        return None
    return ref_per[:7]


def _wds_points_by_vector(payload: Any) -> dict[int, list[dict[str, Any]]]:
    blocks = payload if isinstance(payload, list) else [payload]
    out: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        if not isinstance(block, dict):
            continue
        obj = block.get("object") if isinstance(block.get("object"), dict) else block
        vid = obj.get("vectorId")
        if vid is None:
            continue
        points = obj.get("vectorDataPoint") or obj.get("vectorDataPoints") or []
        out[int(vid)] = [p for p in points if isinstance(p, dict)]
    return out


def _statcan_wds_fetch(
    vector_ids: list[int],
    *,
    opener: Callable[..., dict[str, Any]],
    timeout: float,
    latest_n: int,
) -> dict[str, Any]:
    if not vector_ids:
        return {
            "ok": False,
            "error": "no StatCan vector id",
            "http_status": None,
            "body": b"",
            "url": STATCAN_WDS_URL,
        }
    body = json.dumps(
        [{"vectorId": int(v), "latestN": int(latest_n)} for v in vector_ids]
    ).encode("utf-8")
    url = STATCAN_WDS_URL
    if opener is live_opener:
        try:
            request = Request(
                url,
                data=body,
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            with urlopen(request, timeout=timeout) as response:
                raw = response.read()
                return {
                    "ok": True,
                    "url": url,
                    "http_status": getattr(response, "status", None) or response.getcode(),
                    "body": raw,
                    "error": None,
                }
        except (URLError, TimeoutError, OSError) as exc:
            return {
                "ok": False,
                "url": url,
                "http_status": exc.code if isinstance(exc, HTTPError) else None,
                "body": b"",
                "error": str(exc),
            }
    return opener(url, timeout=timeout)


def _levels_monthly(points: list[dict[str, Any]]) -> list[tuple[str, float]]:
    rows: list[tuple[str, float]] = []
    for point in points:
        period = _month_period(str(point.get("refPer") or ""))
        if not period:
            continue
        try:
            rows.append((period, float(point.get("value"))))
        except (TypeError, ValueError):
            continue
    rows.sort()
    return rows


def _levels_quarterly(points: list[dict[str, Any]]) -> list[tuple[str, float]]:
    rows: list[tuple[str, float]] = []
    for point in points:
        raw = str(point.get("refPerRaw") or point.get("refPer") or "")
        period = _quarter_period_from_raw(raw)
        if not period:
            continue
        try:
            rows.append((period, float(point.get("value"))))
        except (TypeError, ValueError):
            continue
    rows.sort()
    return rows


def _yoy_from_monthly_levels(levels: list[tuple[str, float]]) -> tuple[str, float] | None:
    if not levels:
        return None
    by_period = dict(levels)
    period = levels[-1][0]
    lag = period
    for _ in range(12):
        lag = month_before(lag)
        if lag is None:
            return None
    prior = by_period.get(lag)
    latest = by_period.get(period)
    if prior in (None, 0) or latest is None:
        return None
    return period, (latest / prior - 1.0) * 100.0


# Months of CA monthly GDP m/m emitted per run: the whole scored window (the
# six-month leg of the three/six-month blend). Emitting every window month on
# every run is the revision policy: each collection restates all six months at
# the vintage Statistics Canada publishes that day, so one window never mixes
# a fresh month with months frozen at older vintages.
CA_GDP_MONTHLY_POINTS = 6


def _mom_pct_from_levels(levels: list[tuple[str, float]]) -> tuple[str, float] | None:
    if len(levels) < 2:
        return None
    prev_period, prev_val = levels[-2]
    period, latest = levels[-1]
    if prev_val == 0:
        return None
    if month_before(period) != prev_period:
        return None
    return period, (latest / prev_val - 1.0) * 100.0


def _mom_pct_series_from_levels(levels: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Every m/m change between consecutive fetched months, oldest first.

    Emitting the whole fetched window lets the bridge fill a month that an
    earlier blocked run skipped, and record publisher revisions of prior months.
    """
    out: list[tuple[str, float]] = []
    for (prev_period, prev_val), (period, latest) in zip(levels, levels[1:]):
        if prev_val == 0 or month_before(period) != prev_period:
            continue
        out.append((period, (latest / prev_val - 1.0) * 100.0))
    return out


def _release_day(points: list[dict[str, Any]], period: str) -> str | None:
    """WDS ``releaseTime`` date for ``period``, or None when absent."""
    for point in points:
        if _month_period(str(point.get("refPer") or "")) != period:
            continue
        raw = str(point.get("releaseTime") or "")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(T.*)?", raw):
            return raw[:10]
    return None


def _mom_change_thousands(levels: list[tuple[str, float]]) -> tuple[str, float] | None:
    if len(levels) < 2:
        return None
    prev_period, prev_val = levels[-2]
    period, latest = levels[-1]
    if month_before(period) != prev_period:
        return None
    return period, latest - prev_val


def _qoq_from_quarterly_levels(levels: list[tuple[str, float]]) -> tuple[str, float] | None:
    if len(levels) < 2:
        return None
    prev_period, prev_val = levels[-2]
    period, latest = levels[-1]
    if prev_val == 0:
        return None
    if month_before(period) != prev_period:
        return None
    return period, (latest / prev_val - 1.0) * 100.0


def _latest_direct_monthly(points: list[dict[str, Any]]) -> tuple[str, float] | None:
    parsed = parse_statcan_vector_payload([{"object": {"vectorDataPoint": points}}])
    if not parsed:
        return None
    period, value = parsed[-1]
    return period, value


def _latest_direct_quarterly(points: list[dict[str, Any]]) -> tuple[str, float] | None:
    levels = _levels_quarterly(points)
    if not levels:
        return None
    return levels[-1]


def _vector_ids_for_spec(spec: dict[str, Any]) -> list[int]:
    series_id = str(spec.get("series_id") or "")
    if series_id == "CPI_trim_and_median_yoy":
        return list(_TRIM_MEDIAN_VECTOR_IDS)
    return [int(v) for v in _VECTOR_RE.findall(series_id)]


def _latest_n_for_spec(spec: dict[str, Any]) -> int:
    series_id = str(spec.get("series_id") or "")
    transform = str(spec.get("transform") or "")
    if "_derived_yoy" in series_id or series_id == "CPI_trim_and_median_yoy":
        return 15
    if "_derived_qq" in series_id or transform == "mom_sa_pct_and_qoq_sa_pct":
        return 8
    if transform in {"mom_sa_pct", "mom_sa_change_thousands", "qoq_sa_pct"}:
        return 6
    return 4


def _make_point(
    period: str,
    value: float,
    *,
    transform: str,
    source_url: str,
    revision_status: str = "final",
) -> dict[str, Any]:
    return {
        "period": period,
        "value": value,
        "transformation": transform,
        "revision_status": revision_status,
        "source_url": source_url,
    }


def _statcan_points(spec: dict[str, Any], wds_by_vector: dict[int, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    transform = str(spec.get("transform") or "")
    series_id = str(spec.get("series_id") or "")
    source_url = str(spec.get("endpoint") or STATCAN_WDS_URL)
    points: list[dict[str, Any]] = []

    if series_id == "CPI_trim_and_median_yoy":
        trim_pts = wds_by_vector.get(_TRIM_MEDIAN_VECTOR_IDS[0]) or []
        med_pts = wds_by_vector.get(_TRIM_MEDIAN_VECTOR_IDS[1]) or []
        trim_map = dict(parse_statcan_vector_payload([{"object": {"vectorDataPoint": trim_pts}}]))
        med_map = dict(parse_statcan_vector_payload([{"object": {"vectorDataPoint": med_pts}}]))
        common = sorted(set(trim_map) & set(med_map))
        if not common:
            return []
        period = common[-1]
        value = (trim_map[period] + med_map[period]) / 2.0
        return [_make_point(period, value, transform=transform, source_url=source_url)]

    if transform == "mom_sa_pct_and_qoq_sa_pct":
        monthly_id = int(_VECTOR_RE.findall(series_id.split(";")[0])[0])
        quarterly_id = int(_VECTOR_RE.findall(series_id.split(";")[1])[0])
        # Monthly GDP is scored on the blend of its three-month and six-month
        # annualized rates, so each run carries the whole six-month window from
        # one StatCan vintage, oldest first. Revised months replace the stored
        # ones together, and a run that misses a release heals on the next one.
        mom_series = _mom_pct_series_from_levels(
            _levels_monthly(wds_by_vector.get(monthly_id) or [])
        )[-CA_GDP_MONTHLY_POINTS:]
        qoq = _latest_direct_quarterly(wds_by_vector.get(quarterly_id) or [])
        for mom_period, mom_value in mom_series:
            points.append(
                _make_point(mom_period, mom_value, transform=transform, source_url=source_url)
            )
        if qoq:
            points.append(_make_point(qoq[0], qoq[1], transform=transform, source_url=source_url))
        return points

    vector_ids = _vector_ids_for_spec(spec)
    if not vector_ids:
        return []
    vid = vector_ids[0]
    raw_points = wds_by_vector.get(vid) or []

    if transform == "percent":
        latest = _latest_direct_monthly(raw_points)
        if latest:
            points.append(_make_point(latest[0], latest[1], transform=transform, source_url=source_url))
        return points

    if transform == "yoy_pct":
        if "_derived_yoy" in series_id:
            derived = _yoy_from_monthly_levels(_levels_monthly(raw_points))
            if derived:
                points.append(_make_point(derived[0], derived[1], transform=transform, source_url=source_url))
            return points
        latest = _latest_direct_monthly(raw_points)
        if latest:
            points.append(_make_point(latest[0], latest[1], transform=transform, source_url=source_url))
        return points

    if transform == "mom_sa_pct":
        series = _mom_pct_series_from_levels(_levels_monthly(raw_points))
        last = len(series) - 1
        for index, (period, value) in enumerate(series):
            point = _make_point(period, value, transform=transform, source_url=source_url)
            day = _release_day(raw_points, period)
            # WDS releaseTime is the date of the value's current vintage. Only the
            # newest month is still on its first publication. The same date on an
            # earlier month is a revision, and must not be stored as a first release.
            if index == last:
                point["revision_status"] = "final"
                if day:
                    point["release_date"] = day
            else:
                point["revision_status"] = "revised"
                point["release_date"] = None
                if day:
                    point["latest_release_vintage"] = day
            points.append(point)
        return points

    if transform == "mom_sa_change_thousands":
        derived = _mom_change_thousands(_levels_monthly(raw_points))
        if derived:
            points.append(_make_point(derived[0], derived[1], transform=transform, source_url=source_url))
        return points

    if transform == "qoq_sa_pct":
        if vid in _DIRECT_QOQ_VECTOR_IDS:
            latest = _latest_direct_quarterly(raw_points)
        elif "_derived_qq" in series_id:
            latest = _qoq_from_quarterly_levels(_levels_quarterly(raw_points))
        else:
            latest = _latest_direct_quarterly(raw_points)
        if latest:
            points.append(_make_point(latest[0], latest[1], transform=transform, source_url=source_url))
        return points

    if transform == "index_level":
        latest = _latest_direct_monthly(raw_points)
        if latest:
            points.append(_make_point(latest[0], latest[1], transform=transform, source_url=source_url))
        return points

    return points


def _payload_ok(
    *,
    body: bytes,
    http_status: int | None,
    points: list[dict[str, Any]],
    source_url: str,
) -> dict[str, Any]:
    digest = _sha256(body)
    return {
        "ok": True,
        "points": points,
        "vintage": f"latest_available:{digest[:12]}",
        "raw_sha256": digest,
        "http_status": http_status,
        "body": body,
        "error": None,
        "source_url": source_url,
    }


def _statcan_cpi_points(
    spec: dict[str, Any],
    vectors: dict[int, list[dict[str, Any]]],
    *,
    source_url: str,
    cutoff: datetime,
    archive_vintage: datetime | None = None,
) -> list[dict[str, Any]]:
    series_id = spec["series_id"]
    vector_ids = _vector_ids_for_spec(spec)
    local = ZoneInfo("America/Toronto")
    cutoff_day = cutoff.astimezone(local).date().isoformat()
    due = latest_due_release(spec, cutoff)
    expected_period = due.get("period") if due else None
    levels = {vid: dict(_levels_monthly(vectors.get(vid, []))) for vid in vector_ids}
    if not all(levels.values()):
        raise ValueError("missing one or more required CPI vectors")
    if any(
        not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period)
        or not isfinite(value)
        or (series_id != "CPI_trim_and_median_yoy" and value <= 0)
        for monthly in levels.values()
        for period, value in monthly.items()
    ):
        raise ValueError("malformed CPI observation")
    latest_periods = {max(monthly) for monthly in levels.values()}
    if len(latest_periods) != 1:
        raise ValueError("CPI vectors have different latest reference periods")
    latest = latest_periods.pop()
    if expected_period and latest < expected_period:
        raise ValueError(f"stale CPI release: expected {expected_period}, observed {latest}")
    if latest >= cutoff_day[:7] or (expected_period and latest > expected_period):
        raise ValueError(f"CPI release {latest} is outside the published release calendar as of cutoff")

    # Revisit the previous two releases so missed months or publisher revisions
    # can fill their original periods. The latest archive is never first-vintage
    # proof for any older observation.
    common = sorted(set.intersection(*(set(monthly) for monthly in levels.values())))
    points = []
    for period in common[-3:]:
        if series_id == "CPI_trim_and_median_yoy":
            value = sum(monthly[period] for monthly in levels.values()) / len(vector_ids)
        else:
            monthly = levels[vector_ids[0]]
            headline = _yoy_from_monthly_levels(sorted((m, v) for m, v in monthly.items() if m <= period))
            if not headline:
                if period == latest:
                    raise ValueError("headline CPI missing year-ago index")
                continue
            _, value = headline

        inputs = {period}
        if series_id != "CPI_trim_and_median_yoy":
            inputs.add(f"{int(period[:4]) - 1:04d}{period[4:]}")
        vintages = []
        if not archive_vintage:
            for vid in vector_ids:
                for wire_point in vectors[vid]:
                    raw = wire_point.get("releaseTime")
                    if not raw or _month_period(str(wire_point.get("refPer") or "")) not in inputs:
                        continue
                    instant = datetime.fromisoformat(raw)
                    vintages.append(instant.replace(tzinfo=local) if instant.tzinfo is None else instant)
        vintage_at = archive_vintage or max(vintages, default=None)
        if vintage_at and vintage_at > cutoff:
            raise ValueError(f"CPI vintage {vintage_at.isoformat()} is after cutoff")
        vintage = vintage_at.astimezone(local).date().isoformat() if vintage_at else None
        first_release = due["instant"].astimezone(local).date().isoformat() if due and period == expected_period else None
        current = period == latest and (not vintage or first_release == vintage)
        point = _make_point(
            period, value, transform=spec["transform"], source_url=source_url,
            revision_status="final" if current else "revised",
        )
        if current and first_release:
            point["release_date"] = first_release
        if vintage:
            point["latest_release_vintage"] = vintage
        points.append(point)
    return points


def _fetch_statcan_cpi(
    spec: dict[str, Any], *, opener: Callable[..., dict[str, Any]], now: datetime, timeout: float
) -> dict[str, Any]:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    vector_ids = _vector_ids_for_spec(spec)
    fetched = _statcan_wds_fetch(vector_ids, opener=opener, timeout=timeout, latest_n=15)
    wds_error = fetched.get("error") or "statcan_wds_failed"
    if fetched.get("ok"):
        try:
            body = fetched["body"]
            url = str(spec.get("endpoint") or STATCAN_WDS_URL)
            points = _statcan_cpi_points(
                spec, _wds_points_by_vector(json.loads(body)), source_url=url, cutoff=now
            )
            return _payload_ok(body=body, http_status=fetched.get("http_status"), points=points, source_url=url)
        except (KeyError, TypeError, ValueError) as exc:
            wds_error = str(exc)

    try:
        vectors, evidence, url, vintage = fetch_cpi_csv(
            vector_ids, now=now, opener=None if opener is live_opener else opener, timeout=timeout
        )
        points = _statcan_cpi_points(
            spec, vectors, source_url=url, cutoff=now, archive_vintage=vintage
        )
        return _payload_ok(body=evidence, http_status=200, points=points, source_url=url)
    except (KeyError, ValueError) as exc:
        return {
            "ok": False,
            "status": "source_failed",
            "error": f"StatCan CPI WDS: {wds_error}. CSV fallback: {exc}",
            "http_status": fetched.get("http_status"),
        }


def _fetch_statcan_series(
    spec: dict[str, Any],
    *,
    opener: Callable[..., dict[str, Any]],
    timeout: float,
) -> dict[str, Any]:
    series_id = spec.get("series_id")
    if series_id is None:
        return {
            "ok": False,
            "status": "source_failed",
            "error": f"{spec['id']}: series_id unpinned; no official vector id in catalog",
            "http_status": None,
        }
    vector_ids = _vector_ids_for_spec(spec)
    if not vector_ids:
        return {
            "ok": False,
            "status": "source_failed",
            "error": f"{spec['id']}: no StatCan vector id on series_id",
            "http_status": None,
        }
    latest_n = _latest_n_for_spec(spec)
    fetched = _statcan_wds_fetch(vector_ids, opener=opener, timeout=timeout, latest_n=latest_n)
    if not fetched.get("ok"):
        return {
            "ok": False,
            "status": "source_failed",
            "error": fetched.get("error") or "statcan_wds_failed",
            "http_status": fetched.get("http_status"),
        }
    body = fetched.get("body") or b""
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {
            "ok": False,
            "status": "source_failed",
            "error": "statcan_wds_invalid_json",
            "http_status": fetched.get("http_status"),
        }
    wds_by_vector = _wds_points_by_vector(payload)
    points = _statcan_points(spec, wds_by_vector)
    if not points:
        return {
            "ok": False,
            "status": "source_failed",
            "error": "statcan payload had no scored points",
            "http_status": fetched.get("http_status"),
            "raw_sha256": _sha256(body),
        }
    return _payload_ok(
        body=body,
        http_status=fetched.get("http_status"),
        points=points,
        source_url=str(spec.get("endpoint") or STATCAN_WDS_URL),
    )


def _opener_bytes(
    opener: Callable[..., dict[str, Any]],
    url: str,
    *,
    timeout: float,
) -> tuple[bytes | None, int | None, str | None]:
    result = opener(url, timeout=timeout)
    if not result.get("ok"):
        return None, result.get("http_status"), result.get("error") or "fetch_failed"
    return result.get("body") or b"", result.get("http_status"), None


def _fetch_housing_nhpi(
    spec: dict[str, Any],
    *,
    opener: Callable[..., dict[str, Any]],
    timeout: float,
) -> dict[str, Any]:
    def _fetch(url: str) -> bytes:
        data, _, err = _opener_bytes(opener, url, timeout=timeout)
        if data is None:
            raise OSError(err or "housing_fetch_failed")
        return data

    try:
        rows = _statcan_rows(STATCAN_NHPI_CSV, _fetch)
        parsed = parse_statcan_nhpi(rows)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": "source_failed",
            "error": str(exc),
            "http_status": None,
        }
    ref = str(parsed.get("reference_period") or "")
    period = ref[:7] if len(ref) >= 7 else ref
    metric = (parsed.get("metrics") or {}).get("new_housing_price_index") or {}
    value = metric.get("value")
    if not period or value is None:
        return {
            "ok": False,
            "status": "source_failed",
            "error": "nhpi_parse_missing_value",
        }
    point = _make_point(
        period,
        float(value),
        transform=str(spec.get("transform") or "index_level"),
        source_url=STATCAN_NHPI_PAGE,
    )
    return _payload_ok(
        body=json.dumps(parsed).encode(),
        http_status=200,
        points=[point],
        source_url=STATCAN_NHPI_PAGE,
    )


def _wants_calendar_day_rate(spec: dict[str, Any]) -> bool:
    return CALENDAR_DAY_RATE in {str(t) for t in (spec.get("derived_transforms") or [])}


def _fetch_aer_st3_oil(
    spec: dict[str, Any],
    *,
    opener: Callable[..., dict[str, Any]],
    timeout: float,
) -> dict[str, Any]:
    """AER ST3 crude oil and equivalent workbook: current year plus bounded backfill.

    One workbook feeds four catalog rows; each row reads it independently so a
    row's ledger status reflects exactly the bytes it parsed.
    """
    selector = spec.get("source_selector") or {}
    series_key = str(selector.get("series_key") or "")
    endpoint = str(spec.get("endpoint") or "")
    if not series_key or not endpoint:
        return {
            "ok": False,
            "status": "source_failed",
            "error": f"{spec.get('id')}: aer series_key or endpoint missing in catalog",
            "http_status": None,
        }

    body, http_status, err = _opener_bytes(opener, endpoint, timeout=timeout)
    if body is None:
        return {
            "ok": False,
            "status": "source_failed",
            "error": err or "aer_st3_unreachable",
            "http_status": http_status,
        }
    if body[:4] != b"PK\x03\x04":
        lowered = body[:8000].lower()
        challenge = any(
            token in lowered for token in (b"access denied", b"captcha", b"cf-challenge", b"just a moment")
        )
        return {
            "ok": False,
            "status": "source_failed",
            "error": "aer_st3_body_not_xlsx",
            "http_status": http_status,
            "challenge_page": challenge,
            "raw_sha256": _sha256(body),
            "body": body,
        }
    try:
        parsed = parse_aer_st3_oil_workbook(body)
    except CanadaEnergyError as exc:
        return {
            "ok": False,
            "status": "source_failed",
            "error": str(exc),
            "http_status": http_status,
            "raw_sha256": _sha256(body),
            "body": body,
        }
    if series_key not in (parsed.get("series") or {}):
        return {
            "ok": False,
            "status": "source_failed",
            "error": f"aer_st3_series_key_unknown:{series_key}",
            "http_status": http_status,
            "raw_sha256": _sha256(body),
            "body": body,
        }
    units = str(parsed.get("units") or AER_OIL_UNITS)
    current_points = aer_oil_points(parsed, series_key, source_url=endpoint)

    backfill_points: list[dict[str, Any]] = []
    backfill_errors: list[dict[str, Any]] = []
    for archive_url in spec.get("backfill_endpoints") or []:
        archive_url = str(archive_url)
        abody, astatus, aerr = _opener_bytes(opener, archive_url, timeout=timeout)
        if abody is None or abody[:4] != b"PK\x03\x04":
            backfill_errors.append(
                {"url": archive_url, "http_status": astatus, "error": aerr or "aer_archive_not_xlsx"}
            )
            continue
        try:
            archive = parse_aer_st3_oil_workbook(abody)
        except CanadaEnergyError as exc:
            backfill_errors.append({"url": archive_url, "http_status": astatus, "error": str(exc)})
            continue
        if archive.get("units") != parsed.get("units"):
            backfill_errors.append(
                {"url": archive_url, "http_status": astatus, "error": "aer_archive_units_mismatch"}
            )
            continue
        backfill_points.extend(aer_oil_points(archive, series_key, source_url=archive_url))

    merged = merge_aer_years(current_points, backfill_points)
    if not merged:
        return {
            "ok": False,
            "status": "source_failed",
            "error": "aer_st3_no_published_months",
            "http_status": http_status,
            "raw_sha256": _sha256(body),
            "body": body,
        }
    points = with_calendar_day_rates(merged, units=units) if _wants_calendar_day_rate(spec) else [
        {**point, "units": units} for point in merged
    ]
    payload = _payload_ok(body=body, http_status=http_status, points=points, source_url=endpoint)
    payload["vintage"] = aer_vintage(parsed)
    payload["units"] = units
    payload["publisher_run_date"] = parsed.get("run_date")
    payload["backfill_errors"] = backfill_errors
    return payload


def _fetch_statcan_vector_history(
    spec: dict[str, Any],
    *,
    opener: Callable[..., dict[str, Any]],
    timeout: float,
) -> dict[str, Any]:
    """Full bounded history for one StatCan vector, release dates and revision flags kept."""
    vector_ids = _vector_ids_for_spec(spec)
    if len(vector_ids) != 1:
        return {
            "ok": False,
            "status": "source_failed",
            "error": f"{spec.get('id')}: exactly one StatCan vector id required on series_id",
            "http_status": None,
        }
    latest_n = int(spec.get("history_latest_n") or 36)
    fetched = _statcan_wds_fetch(vector_ids, opener=opener, timeout=timeout, latest_n=latest_n)
    if not fetched.get("ok"):
        return {
            "ok": False,
            "status": "source_failed",
            "error": fetched.get("error") or "statcan_wds_failed",
            "http_status": fetched.get("http_status"),
        }
    body = fetched.get("body") or b""
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {
            "ok": False,
            "status": "source_failed",
            "error": "statcan_wds_invalid_json",
            "http_status": fetched.get("http_status"),
            "raw_sha256": _sha256(body),
            "body": body,
        }
    source_url = str(spec.get("endpoint") or STATCAN_WDS_URL)
    uom_label = str(spec.get("source_uom_label") or spec.get("units") or "")
    points = statcan_vector_history_points(
        payload, vector_ids[0], source_url=source_url, uom_label=uom_label
    )
    if not points:
        return {
            "ok": False,
            "status": "source_failed",
            "error": "statcan payload had no points for vector",
            "http_status": fetched.get("http_status"),
            "raw_sha256": _sha256(body),
            "body": body,
        }
    if _wants_calendar_day_rate(spec):
        points = with_calendar_day_rates(points, units=uom_label)
    return _payload_ok(
        body=body,
        http_status=fetched.get("http_status"),
        points=points,
        source_url=source_url,
    )


def fetch_series(
    spec: dict[str, Any],
    *,
    opener: Callable[..., dict[str, Any]],
    now: datetime,
    timeout: float = 20,
) -> dict[str, Any]:
    """Return adapter payload for one Canada catalog row."""
    spec_id = str(spec.get("id") or "")
    method = str(spec.get("retrieval_method") or "")

    if spec_id == "CA.Consumer.confidence" or method == "unavailable":
        return {
            "ok": False,
            "status": "license_gap",
            "error": str(spec.get("gap_reason") or "bank_of_canada_csce_no_machine_readable_series"),
            "http_status": None,
        }

    if method == "aer_st3_oil_workbook":
        return _fetch_aer_st3_oil(spec, opener=opener, timeout=timeout)

    if method == "statcan_wds_vector_history":
        if spec.get("series_id") is None:
            return {
                "ok": False,
                "status": "source_failed",
                "error": f"{spec_id}: vector id unpinned in catalog",
                "http_status": None,
            }
        return _fetch_statcan_vector_history(spec, opener=opener, timeout=timeout)

    if spec_id == "CA.Activity.ivey_pmi":
        return {
            "ok": False,
            "status": "not_applicable",
            "error": "ivey_pmi_conflict_only_weight_zero_not_fetched",
            "http_status": None,
        }

    if spec_id == "CA.Activity.flash_composite_pmi":
        return {
            "ok": False,
            "status": "not_applicable",
            "error": "flash_composite_context_only_no_public_primary_pinned",
            "http_status": None,
        }

    if method == "existing_canada_housing_data":
        return _fetch_housing_nhpi(spec, opener=opener, timeout=timeout)

    if method in {
        "s_p_global_services_pmi_pdf_composite_section",
        "existing_harvest_ca_pmi",
    } or str(spec.get("series_id") or "") == "SP_GLOBAL_CA_COMPOSITE":
        return fetch_composite_pmi(
            spec,
            opener=opener,
            now=now,
            timeout=timeout,
            country=COUNTRY,
            flash=False,
            listing_url=PMI_LISTING_URL,
            discover=discover_canada_services_listing,
            parse=parse_release_artifact,
        )

    if method == "statcan_wds_vectors":
        if spec.get("series_id") is None:
            return {
                "ok": False,
                "status": "source_failed",
                "error": f"{spec_id}: vector id unpinned in catalog fragment",
                "http_status": None,
            }
        if spec_id in _CPI_SCORE_IDS:
            return _fetch_statcan_cpi(spec, opener=opener, now=now, timeout=timeout)
        return _fetch_statcan_series(spec, opener=opener, timeout=timeout)

    return {
        "ok": False,
        "status": "source_failed",
        "error": f"unsupported retrieval_method={method}",
        "http_status": None,
    }
