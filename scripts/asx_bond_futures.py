"""Bridge the RBA F2 Australian government bond yields with ASX bond futures.

RBA F2 is published about once a week, so the latest Australian cash yields can
trail the other markets by up to a week. The ASX end-of-day futures report
(the same report scripts/asx_eod.py reads for IB and IR) carries the 3-year (YT)
and 10-year (XT) Treasury bond futures, quoted as 100 minus yield.

For each ASX trading day after the last F2 date, the bridge takes the most-held
YT and XT contract's settlement change (a price rise is a yield fall) and chains
it onto the last F2 level:

* 2Y moves with YT, 10Y with XT, 5Y with the average of the two;
* the bridge never starts more than BRIDGE_MAX_GAP_DAYS after the last F2 date,
  and stops at the first day without both products (no gaps are filled);
* bridged dates are reported in provenance, and F2 replaces them as soon as the
  RBA publishes those days.

Futures yields are not cash yields, so only daily changes are used, never levels.
"""
from __future__ import annotations

import html
import re
from datetime import date, timedelta
from typing import Callable, Mapping

from scripts.asx_eod import ASX_EOD_TEMPLATE, _is_business_day

BRIDGE_MAX_GAP_DAYS = 7
BRIDGE_MAX_DAYS = 10
TENOR_LEGS = {"2Y": ("YT",), "5Y": ("YT", "XT"), "10Y": ("XT",)}

_ROW = re.compile(r"([A-Z][a-z]{2} \d{4}) \S+ \S+ \S+ \S+ ([\d.]+) (-|-?[\d.]+) ([\d,]+)")
_TRADE_DATE = re.compile(r"close of trade date (\d\d)/(\d\d)/(\d\d)")


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def parse_bond_futures(page: str) -> tuple[date | None, dict[str, dict]]:
    """Trade date and, for YT and XT, the most-held contract with its yield change in percentage points."""
    t = _text(page)
    m = _TRADE_DATE.search(t)
    trade_date = date(2000 + int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None
    out: dict[str, dict] = {}
    for code in ("YT", "XT"):
        i = t.find(f"{code} - ")
        if i < 0:
            continue
        seg = t[i : i + 1500]
        j = seg.find("Click here")
        seg = seg[:j] if j > 0 else seg
        best = None
        for expiry, sett, chg, oi in _ROW.findall(seg):
            open_interest = int(oi.replace(",", ""))
            if best is None or open_interest > best["open_interest"]:
                best = {
                    "expiry": expiry,
                    "settlement": float(sett),
                    # "-" is printed for an unchanged settlement
                    "yield_change": 0.0 if chg == "-" else -float(chg),
                    "open_interest": open_interest,
                }
        if best is not None:
            out[code] = best
    return trade_date, out


def bridge_au_rates(
    f2: Mapping[str, Mapping[date, float]],
    end: date,
    fetch_page: Callable[[str], bytes],
) -> tuple[dict[str, dict[date, float]], dict]:
    """Return F2 extended with ASX bond-futures changes past its last date, and provenance."""
    out = {tenor: dict(series) for tenor, series in f2.items()}
    last = min(max(series) for series in f2.values() if series)
    provenance: dict = {"f2_last_observation": last.isoformat(), "bridged_dates": [], "contracts": {}}
    levels = {tenor: out[tenor][last] for tenor in TENOR_LEGS if tenor in out and last in out[tenor]}
    if len(levels) != len(TENOR_LEGS):
        provenance["skipped"] = "F2 tenors do not share a last date"
        return out, provenance
    day = last
    while len(provenance["bridged_dates"]) < BRIDGE_MAX_DAYS:
        day += timedelta(days=1)
        if day > end:
            break
        if not _is_business_day(day):
            continue
        if (day - last).days > BRIDGE_MAX_GAP_DAYS and not provenance["bridged_dates"]:
            break
        url = ASX_EOD_TEMPLATE.format(yymmdd=day.strftime("%y%m%d"))
        try:
            page = fetch_page(url).decode("utf-8", errors="replace")
        except Exception as exc:  # holiday, not yet published, or blocked: stop, never skip a day
            provenance["stopped"] = f"{day.isoformat()}: {str(exc)[:120]}"
            break
        trade_date, legs = parse_bond_futures(page)
        if trade_date != day or not all(code in legs for code in ("YT", "XT")):
            provenance["stopped"] = f"{day.isoformat()}: report missing YT/XT or dated {trade_date}"
            break
        for tenor, codes in TENOR_LEGS.items():
            levels[tenor] += sum(legs[c]["yield_change"] for c in codes) / len(codes)
            out[tenor][day] = round(levels[tenor], 4)
        provenance["bridged_dates"].append(day.isoformat())
        provenance["contracts"][day.isoformat()] = {c: legs[c]["expiry"] for c in ("YT", "XT")}
    return out, provenance
