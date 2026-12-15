"""Estimate post-F2 Australian yields from ASX bond-futures settlements."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from math import isclose
from typing import Callable, Mapping

from scripts.asx_eod import (
    ASX_EOD_TEMPLATE,
    SYDNEY,
    _all_rows,
    _extract_publication_time,
    _extract_trade_dates,
    _is_business_day,
    _num,
    _section_for_product,
    expected_latest_published_session,
)

BRIDGE_MAX_GAP_DAYS = 7
TENOR_LEGS = {"2Y": ("YT",), "5Y": ("YT", "XT"), "10Y": ("XT",)}
PRODUCTS = {"YT": "YT - 3 YEAR BONDS", "XT": "XT - 10 YEAR BONDS"}
_EXPIRY = re.compile(r"[A-Z][a-z]{2} \d{4}")


def parse_bond_futures(
    page: str, contracts: Mapping[str, str] | None = None
) -> tuple[date | None, dict[str, dict]]:
    """Read the requested or most-held expiry in each verified product section."""
    _, trade_date, error = _extract_trade_dates(page)
    if error or trade_date is None:
        return None, {}
    rows = _all_rows(page)
    out: dict[str, dict] = {}
    for code, marker in PRODUCTS.items():
        section = _section_for_product(rows, marker) or []
        for row in section:
            if len(row) < 8 or not _EXPIRY.fullmatch(row[0]):
                continue
            expiry = row[0]
            if contracts and expiry != contracts[code]:
                continue
            settlement = _num(row[5])
            change = 0.0 if row[6] == "-" else _num(row[6])
            open_interest = _num(row[7])
            if (
                settlement is None or not 0 < settlement < 200
                or change is None or not -100 < change < 100
                or open_interest is None or not 0 < open_interest < float("inf")
            ):
                continue
            if code not in out or open_interest > out[code]["open_interest"]:
                out[code] = {
                    "expiry": expiry,
                    "settlement": settlement,
                    "yield_change": -change,
                    "open_interest": open_interest,
                }
    return trade_date, out


def bridge_au_rates(
    f2: Mapping[str, Mapping[date, float]],
    end: date,
    fetch_page: Callable[[str], bytes],
    *,
    as_of: datetime,
) -> dict:
    """Return a proxy series with trade dates and the matching report timestamps.

    Use the first eligible report's most-held expiry for each product throughout
    the bridge. The first move comes from that expiry's reported daily change.
    Verify subsequent moves against consecutive settlements of the same expiry.
    """
    result: dict = {
        "evidence_class": "proxy",
        "source": "ASX bond-futures EOD",
        "trade_eligible": False,
        "f2_last_observation": None,
        "bridged_dates": [],
        "contracts": {},
        "source_reports": {},
        "series": {tenor: {} for tenor in TENOR_LEGS},
    }
    latest = {
        max((day for day in f2.get(tenor, {}) if day <= end), default=None)
        for tenor in TENOR_LEGS
    }
    if len(latest) != 1 or None in latest:
        result["skipped"] = "F2 tenors do not share a latest observation"
        return result
    last = latest.pop()
    result["f2_last_observation"] = last.isoformat()
    published_session = expected_latest_published_session(as_of)
    if published_session is None or min(end, published_session) <= last:
        return result
    if (end - last).days > BRIDGE_MAX_GAP_DAYS:
        result["skipped"] = "F2 anchor exceeds the bridge window"
        return result

    levels = {tenor: f2[tenor][last] for tenor in TENOR_LEGS}
    contracts: dict[str, str] | None = None
    previous: dict[str, dict] = {}
    for offset in range(1, (min(end, published_session) - last).days + 1):
        day = last + timedelta(days=offset)
        if not _is_business_day(day):
            continue
        key = day.isoformat()
        url = ASX_EOD_TEMPLATE.format(yymmdd=day.strftime("%y%m%d"))
        try:
            page = fetch_page(url).decode("utf-8", errors="replace")
            trade_date, legs = parse_bond_futures(page, contracts)
        except (OSError, RuntimeError, ValueError) as exc:
            result["stopped"] = f"{key}: {str(exc)[:120]}"
            break
        if trade_date != day or any(code not in legs for code in PRODUCTS):
            result["stopped"] = f"{key}: report missing required YT/XT expiries or dated {trade_date}"
            break

        generated = _extract_publication_time(page)
        published = datetime.fromisoformat(generated).replace(tzinfo=SYDNEY) if generated else None
        if published is None or published.date() < day or published > as_of:
            result["stopped"] = f"{key}: report generation time is missing or outside the observation window"
            break
        if previous and any(
            not isclose(
                previous[code]["settlement"] - legs[code]["settlement"],
                legs[code]["yield_change"],
                abs_tol=0.0001,
            )
            for code in PRODUCTS
        ):
            result["stopped"] = f"{key}: settlement changes disagree with the previous session"
            break
        if contracts is None:
            contracts = {code: legs[code]["expiry"] for code in PRODUCTS}
        for tenor, codes in TENOR_LEGS.items():
            levels[tenor] += sum(legs[code]["yield_change"] for code in codes) / len(codes)
            result["series"][tenor][key] = round(levels[tenor], 4)
        result["bridged_dates"].append(key)
        result["contracts"][key] = contracts
        result["source_reports"][key] = {"url": url, "report_generated_at": published.isoformat()}
        previous = legs
    return result
