"""CME G10 FX futures official settlements and the IMM quarterly roll.

Acquires the official CME daily settlement of the quarterly (H, M, U, Z)
contracts of the seven CME FX majors through the same settlements endpoint,
fetch helper, trade-date verification and freshness stamping as the ESR and
ZQ modules:

    https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/{product_id}/FUT
        ?tradeDate=MM/DD/YYYY&strategy=DEFAULT&pageSize=500

A currency whose settlement cannot be verified for a session is reported as
unavailable with the reason. Nothing is filled from another session, another
product or a spot rate.

Quote convention
----------------
Every CME FX major is quoted in US dollars per one unit of the foreign
currency. For EUR, GBP, AUD and NZD that is the market pair (EURUSD, GBPUSD,
AUDUSD, NZDUSD). For JPY, CHF and CAD it is the inverse of the market pair
(USDJPY, USDCHF, USDCAD), so the market-convention outright is ``1 / F``.

Roll
----
For one session, the roll is read between two consecutive quarterly
contracts, *front* and *next*, whose delivery (value) dates are their IMM
dates, the third Wednesday of the contract month.

* ``points_futures = F_next - F_front`` in futures quote terms (USD per
  foreign unit). Positive when the dollar earns more than the foreign
  currency over the window.
* ``pair_forward_points = (P_next - P_front) / pip`` where ``P`` is the
  market-convention outright (``F`` for EURUSD-style pairs, ``1 / F`` for
  USDJPY, USDCHF, USDCAD) and ``pip`` is 0.0001 (0.01 for USDJPY). Sign as a
  trader quotes it: for EURUSD, GBPUSD, AUDUSD, NZDUSD the points are positive
  when USD implied rates are above the foreign ones; for USDJPY, USDCHF,
  USDCAD they are negative in that case (dollar at a forward discount in
  foreign-currency terms is the same thing seen from the other side).
* ``days`` = calendar days between the two IMM value dates.
* ``implied_rate_gap_pct = (F_next / F_front - 1) * 360 / days * 100``, the
  simple ACT/360 annualised USD-minus-foreign implied rate differential over
  the IMM-to-IMM window. It is the futures-implied (cross-currency basis
  included) carry, not an OIS differential, and it is identical in futures
  and pair terms because ``P_front / P_next = F_next / F_front`` for the
  inverted pairs.

Front-contract rule: the front is the nearest quarterly contract whose last
trading day is on or after the session. When it is within
``ROLL_SWITCH_SESSIONS`` business days of its last trading day (the session
itself excluded, the last trading day included) or its reported volume is
zero, the roll uses the next two quarterly contracts instead and says why.
"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable, Mapping, Sequence

from scripts.rates.cme_esr import (
    MONTHS,
    _MONTH_CODES,
    _fetch_bytes,
    _iso_calendar_date,
    _optional_count,
    _parse_cme_update_time,
    _parse_month_label,
    _settlement_price,
    third_wednesday,
)
from scripts.rates.cme_session import FRESH_MAX_AGE_DAYS, stamp_cme_publication_fields

FetchBytes = Callable[..., bytes]

CURVE_KEY = "CME_FX"
SETTLEMENTS_TEMPLATE = (
    "https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/"
    "{product_id}/FUT?tradeDate={trade_date}&strategy=DEFAULT&pageSize=500"
)
CME_FX_PAGE = "https://www.cmegroup.com/markets/fx.html"
QUARTERLY = frozenset({"MAR", "JUN", "SEP", "DEC"})
ROLL_SWITCH_SESSIONS = 5
LOOKBACK_DAYS = 8
METHOD = "CME FX futures settlements API"

_LAST_TRADE_TWO_DAYS = (
    "9:16 a.m. CT on the second business day before the third Wednesday of the "
    "contract month (usually Monday)"
)
_LAST_TRADE_ONE_DAY = (
    "9:16 a.m. CT on the business day before the third Wednesday of the "
    "contract month (usually Tuesday)"
)

# Product ids are the ones Market Watch already uses for the same CME FX
# products in scripts/positioning_data.py (CME_FX_PRODUCTS, Volume/LastTotals).
# ds_header keywords must appear in the settlement payload's dsHeader, so a
# wrong product id fails closed instead of publishing another product.
PRODUCTS: dict[str, dict[str, Any]] = {
    "EUR": {
        "product": "6E", "product_id": "58", "name": "Euro FX futures",
        "pair": "EURUSD", "inverted": False, "pip": 0.0001,
        "price_range": (0.5, 2.5), "business_days_before_imm": 2,
        "ds_header": ("EURO FX", "EUR/USD"),
    },
    "JPY": {
        "product": "6J", "product_id": "69", "name": "Japanese yen futures",
        "pair": "USDJPY", "inverted": True, "pip": 0.01,
        "price_range": (0.003, 0.02), "business_days_before_imm": 2,
        "ds_header": ("JAPANESE YEN", "JPY/USD"),
    },
    "GBP": {
        "product": "6B", "product_id": "42", "name": "British pound futures",
        "pair": "GBPUSD", "inverted": False, "pip": 0.0001,
        "price_range": (0.8, 3.0), "business_days_before_imm": 2,
        "ds_header": ("BRITISH POUND", "GBP/USD"),
    },
    "CHF": {
        "product": "6S", "product_id": "86", "name": "Swiss franc futures",
        "pair": "USDCHF", "inverted": True, "pip": 0.0001,
        "price_range": (0.5, 2.5), "business_days_before_imm": 2,
        "ds_header": ("SWISS FRANC", "CHF/USD"),
    },
    "CAD": {
        "product": "6C", "product_id": "48", "name": "Canadian dollar futures",
        "pair": "USDCAD", "inverted": True, "pip": 0.0001,
        "price_range": (0.4, 1.5), "business_days_before_imm": 1,
        "ds_header": ("CANADIAN DOLLAR", "CAD/USD"),
    },
    "AUD": {
        "product": "6A", "product_id": "37", "name": "Australian dollar futures",
        "pair": "AUDUSD", "inverted": False, "pip": 0.0001,
        "price_range": (0.3, 1.5), "business_days_before_imm": 2,
        "ds_header": ("AUSTRALIAN DOLLAR", "AUD/USD"),
    },
    "NZD": {
        "product": "6N", "product_id": "78", "name": "New Zealand dollar futures",
        "pair": "NZDUSD", "inverted": False, "pip": 0.0001,
        "price_range": (0.3, 1.2), "business_days_before_imm": 2,
        "ds_header": ("NEW ZEALAND DOLLAR", "NZD/USD"),
    },
}
_REJECTED_HEADER_WORDS = ("E-MINI", "E-MICRO", "MICRO")

QUOTE_CONVENTION = (
    "CME FX futures are quoted in USD per one foreign unit: EURUSD, GBPUSD, AUDUSD and "
    "NZDUSD directly; USDJPY, USDCHF and USDCAD inverted (market outright = 1 / F)."
)
ROLL_FORMULA = {
    "points_futures": "F_next - F_front (USD per foreign unit)",
    "pair_forward_points": "(P_next - P_front) / pip, P = F or 1/F for USDJPY, USDCHF, USDCAD",
    "days": "calendar days between the two IMM value dates (third Wednesdays)",
    "implied_rate_gap_pct": "(F_next / F_front - 1) * 360 / days * 100, USD minus foreign, ACT/360 simple",
    "front_rule": (
        f"nearest quarterly with last trade on or after the session; if it is within "
        f"{ROLL_SWITCH_SESSIONS} business days of last trade or reports zero volume, "
        "use the next two quarterlies"
    ),
}
HISTORY_HEADER = (
    "session_date", "currency", "product", "contract", "named_month", "last_trade_date",
    "value_date", "settlement", "volume", "open_interest", "roll_leg", "report_type", "source_url",
)


def _weekdays_back(day: date, count: int) -> date:
    while count:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            count -= 1
    return day


def last_trade_date(currency: str, named_month: str) -> date:
    """Last trading day from the IMM date. Weekdays only; exchange holidays not applied."""
    imm = third_wednesday(int(named_month[:4]), int(named_month[5:7]))
    return _weekdays_back(imm, int(PRODUCTS[currency]["business_days_before_imm"]))


def business_days_to(session: date, last_trade: date) -> int:
    """Weekdays after *session* up to and including *last_trade*."""
    count, day = 0, session
    while day < last_trade:
        day += timedelta(days=1)
        if day.weekday() < 5:
            count += 1
    return count


def settlements_url(currency: str, session: date) -> str:
    return SETTLEMENTS_TEMPLATE.format(
        product_id=PRODUCTS[currency]["product_id"], trade_date=session.strftime("%m/%d/%Y")
    )


def _verify_payload(payload: object, *, currency: str, session_date: date) -> dict[str, Any]:
    spec = PRODUCTS[currency]
    label = f"CME {spec['product']}"
    if not isinstance(payload, dict):
        raise ValueError(f"unexpected {label} settlements payload type: {type(payload)!r}")
    report_type = payload.get("reportType")
    if report_type is None or str(report_type).strip().lower() != "final":
        raise ValueError(f"non-final {label} settlement reportType={report_type!r}")
    header = str(payload.get("dsHeader") or "").upper()
    if not any(word in header for word in spec["ds_header"]) or any(
        word in header for word in _REJECTED_HEADER_WORDS
    ):
        raise ValueError(f"wrong {label} product dsHeader={payload.get('dsHeader')!r}")
    settlements = payload.get("settlements")
    if not isinstance(settlements, list) or not settlements:
        raise ValueError(f"empty or missing {label} settlements list")
    observation = _iso_calendar_date(payload.get("tradeDate"))
    if not observation:
        raise ValueError(f"{label} settlements payload missing verified tradeDate")
    if observation != session_date.isoformat():
        raise ValueError(
            f"{label} tradeDate {observation!r} does not match requested session "
            f"{session_date.isoformat()!r}"
        )
    update_time = payload.get("updateTime")
    if update_time is not None and str(update_time).strip():
        updated = _parse_cme_update_time(update_time)
        if not updated:
            raise ValueError(f"unparseable {label} updateTime={update_time!r}")
        if updated != observation:
            raise ValueError(f"{label} updateTime date {updated!r} contradicts tradeDate {observation!r}")
    return payload


def parse_settlements(
    text: str, *, currency: str, session_date: date, source_url: str | None
) -> list[dict[str, Any]]:
    """Verified quarterly contracts still trading on *session_date*, nearest first."""
    spec = PRODUCTS[currency]
    payload = _verify_payload(json.loads(text), currency=currency, session_date=session_date)
    observation = session_date.isoformat()
    low, high = spec["price_range"]
    rows: list[dict[str, Any]] = []
    for item in payload["settlements"]:
        if not isinstance(item, dict):
            continue
        parsed = _parse_month_label(str(item.get("month") or ""))
        if not parsed or parsed[1] not in QUARTERLY:
            continue
        named_month, month_abbr, year_digit = parsed
        price = _settlement_price(item)
        if price is None:
            continue
        if not low < price < high:
            raise ValueError(
                f"CME {spec['product']} {item.get('month')} settlement {price} outside "
                f"USD-per-{currency} range {spec['price_range']}"
            )
        last_trade = last_trade_date(currency, named_month)
        if last_trade < session_date:
            continue
        imm = third_wednesday(int(named_month[:4]), int(named_month[5:7]))
        rows.append(
            {
                "code": f"{spec['product']}{_MONTH_CODES[month_abbr]}{year_digit}",
                "named_month": named_month,
                "month_label": f"{month_abbr} {named_month[:4]}",
                "settlement": price,
                "volume": _optional_count(item.get("volume")),
                "open_interest": _optional_count(item.get("openInterest")),
                "last_trade_date": last_trade.isoformat(),
                "last_trade_rule": (
                    _LAST_TRADE_ONE_DAY if spec["business_days_before_imm"] == 1 else _LAST_TRADE_TWO_DAYS
                ),
                "value_date": imm.isoformat(),
                "observation_date": observation,
                "as_of": observation,
                "mark_kind": "official_settlement",
                "trade_date_verified": True,
                "report_type": str(payload.get("reportType")).strip(),
                "source_url": source_url,
            }
        )
    rows.sort(key=lambda row: row["named_month"])
    if not rows:
        raise ValueError(f"CME {spec['product']} settlement contained no live quarterly contracts")
    return rows


def compute_roll(currency: str, contracts: Sequence[Mapping[str, Any]], session_date: date) -> dict[str, Any]:
    """Front-to-next quarterly roll, or next-to-following under the switch rule."""
    spec = PRODUCTS[currency]
    if len(contracts) < 2:
        return {"status": "unavailable", "reason": "fewer than two live quarterly settlements"}
    front = contracts[0]
    switch_reason = None
    sessions_left = business_days_to(session_date, date.fromisoformat(front["last_trade_date"]))
    if sessions_left <= ROLL_SWITCH_SESSIONS:
        switch_reason = f"front {front['code']} is {sessions_left} business days from last trade"
    elif front.get("volume") == 0:
        switch_reason = f"front {front['code']} reported zero volume"
    offset = 1 if switch_reason else 0
    if len(contracts) < offset + 2:
        return {"status": "unavailable", "reason": f"{switch_reason}; no following quarterly settlement"}
    near, far = contracts[offset], contracts[offset + 1]
    f_near, f_far = float(near["settlement"]), float(far["settlement"])
    days = (date.fromisoformat(far["value_date"]) - date.fromisoformat(near["value_date"])).days
    p_near, p_far = (1.0 / f_near, 1.0 / f_far) if spec["inverted"] else (f_near, f_far)
    return {
        "status": "ok",
        "pair_used": [near["code"], far["code"]],
        "rule": "next_to_following" if switch_reason else "front_to_next",
        "switch_reason": switch_reason,
        "front_code": near["code"],
        "next_code": far["code"],
        "front_value_date": near["value_date"],
        "next_value_date": far["value_date"],
        "days": days,
        "points_futures": round(f_far - f_near, 10),
        "pair": spec["pair"],
        "pair_front_outright": round(p_near, 8),
        "pair_next_outright": round(p_far, 8),
        "pair_forward_points": round((p_far - p_near) / spec["pip"], 4),
        "pip": spec["pip"],
        "implied_rate_gap_pct": round((f_far / f_near - 1.0) * 360.0 / days * 100.0, 6),
        "implied_rate_gap_sign": "USD minus foreign",
    }


def _currency_meta(currency: str) -> dict[str, Any]:
    spec = PRODUCTS[currency]
    return {
        "currency": currency,
        "product": spec["product"],
        "product_id": spec["product_id"],
        "name": spec["name"],
        "pair": spec["pair"],
        "futures_quote": f"USD per {currency}",
        "inverted": spec["inverted"],
    }


def acquire_currency(
    fetch_bytes: FetchBytes,
    currency: str,
    *,
    today: date,
    now: datetime | None = None,
    sessions: Sequence[date] | None = None,
) -> dict[str, Any]:
    """Latest verified official settlement for one product in the lookback window."""
    attempts: list[dict[str, Any]] = []
    last_error: Exception | None = None
    if sessions is None:
        sessions = [today - timedelta(days=n) for n in range(LOOKBACK_DAYS)]
    for session in sessions:
        if session.weekday() >= 5:
            continue
        url = settlements_url(currency, session)
        attempt: dict[str, Any] = {"url": url, "http_status": None, "error": None, "via": None}
        try:
            raw, attempt = _fetch_bytes(fetch_bytes, url, referer=CME_FX_PAGE)
            contracts = parse_settlements(
                raw.decode("utf-8", errors="replace"), currency=currency, session_date=session, source_url=url
            )
            age = (today - session).days
            if age > FRESH_MAX_AGE_DAYS or age < -1:
                raise ValueError(f"CME {currency} session {session} outside the freshness window")
            freshness, pub = stamp_cme_publication_fields(
                curve_key=CURVE_KEY, rows=contracts, today=today,
                mark_kind="official_settlement", trade_date_verified=True, now=now,
            )
            attempts.append(attempt)
            roll = compute_roll(currency, contracts, session)
            for row in contracts:
                row["roll_leg"] = (
                    "front" if row["code"] == roll.get("front_code")
                    else "next" if row["code"] == roll.get("next_code") else ""
                )
            return {
                **_currency_meta(currency),
                "status": "ok" if freshness == "fresh" else freshness,
                "freshness": freshness,
                "session_date": session.isoformat(),
                "trade_date_verified": True,
                "mark_kind": "official_settlement",
                "report_type": contracts[0]["report_type"],
                "source_url": url,
                "contracts": contracts,
                "roll": roll,
                "publication_status": pub,
                "attempts": attempts,
                "error": None,
            }
        except Exception as exc:
            last_error = exc
            attempt["error"] = str(exc)
            attempts.append(attempt)
    return {
        **_currency_meta(currency),
        "status": "unavailable",
        "freshness": "unavailable",
        "session_date": None,
        "trade_date_verified": False,
        "contracts": [],
        "roll": {"status": "unavailable", "reason": "no verified settlement"},
        "attempts": attempts,
        "error": f"no verified CME {PRODUCTS[currency]['product']} settlement in "
                 f"{LOOKBACK_DAYS}-day lookback: {last_error}",
    }


def collect_fx_futures(
    fetch_bytes: FetchBytes,
    *,
    today: date,
    now: datetime | None = None,
    currencies: Sequence[str] = tuple(PRODUCTS),
) -> dict[str, Any]:
    """Market-state block ``fx_futures``: one verified session per currency."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = pool.map(lambda ccy: acquire_currency(fetch_bytes, ccy, today=today, now=now), currencies)
        blocks = dict(zip(currencies, results))
    sessions = sorted({b["session_date"] for b in blocks.values() if b.get("session_date")})
    session = sessions[-1] if sessions else None
    for block in blocks.values():
        if block.get("session_date") and block["session_date"] != session:
            block["session_mismatch"] = True
            if block["status"] == "ok":
                block["status"] = "stale"
    ok = [ccy for ccy, b in blocks.items() if b["status"] == "ok"]
    status = "ok" if len(ok) == len(blocks) else "partial" if any(b.get("contracts") for b in blocks.values()) else "unavailable"
    return {
        "version": 1,
        "status": status,
        "session_date": session,
        "source": METHOD,
        "mark_kind": "official_settlement",
        "timing": "CME daily settlement, about 2 p.m. Chicago; published later the same evening",
        "quote_convention": QUOTE_CONVENTION,
        "roll_formula": ROLL_FORMULA,
        "limits": "IMM date to IMM date, not spot to three months; history starts when collection began",
        "currencies": blocks,
        "unavailable": sorted(ccy for ccy, b in blocks.items() if b["status"] == "unavailable"),
    }


def history_rows(block: Mapping[str, Any]) -> list[list[str]]:
    """CSV rows (``HISTORY_HEADER``) for one currency block."""
    rows = []
    for c in block.get("contracts") or []:
        rows.append([
            block["session_date"], block["currency"], block["product"], c["code"], c["named_month"],
            c["last_trade_date"], c["value_date"], repr(float(c["settlement"])),
            "" if c.get("volume") is None else str(c["volume"]),
            "" if c.get("open_interest") is None else str(c["open_interest"]),
            c.get("roll_leg") or "", c.get("report_type") or "", c.get("source_url") or "",
        ])
    return rows


def _read_history(path: str) -> dict[tuple[str, str, str], list[str]]:
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.reader(f, strict=True)
        if tuple(next(reader, ())) != HISTORY_HEADER:
            raise ValueError("unexpected stored CME FX futures history header")
        stored = {}
        for row in reader:
            if len(row) != len(HISTORY_HEADER):
                raise ValueError("malformed stored CME FX futures history row")
            date.fromisoformat(row[0])
            stored[(row[0], row[1], row[3])] = row
    return stored


def append_history(
    path: str,
    fetch_bytes: FetchBytes,
    *,
    today: date,
    now: datetime | None = None,
    currencies: Sequence[str] = tuple(PRODUCTS),
    budget_seconds: float = 180.0,
) -> str:
    """Append verified sessions to the append-only history CSV.

    For each currency, sessions in the lookback window are checked newest
    first and the walk stops at the first session already stored, so a missed
    day is filled on the next run. Stored rows are never changed or removed.
    Requests stop after *budget_seconds* so an unreachable CME cannot hold
    the daily collector; unchecked currencies are reported. Returns a
    collector status string.
    """
    from scripts.undertow_sources import fetch as F

    try:
        stored = _read_history(path)
    except (ValueError, csv.Error, UnicodeError) as exc:
        return f"refused: {exc}"
    have = {(key[0], key[1]) for key in stored}
    added: dict[tuple[str, str, str], list[str]] = {}
    missing = []
    deadline = time.monotonic() + budget_seconds
    for ccy in currencies:
        found = False
        for n in range(LOOKBACK_DAYS):
            session = today - timedelta(days=n)
            if session.weekday() >= 5:
                continue
            if (session.isoformat(), ccy) in have:
                found = True
                break
            if time.monotonic() > deadline:
                break
            block = acquire_currency(fetch_bytes, ccy, today=today, now=now, sessions=[session])
            if block["status"] == "unavailable":
                continue
            found = True
            for row in history_rows(block):
                added.setdefault((row[0], row[1], row[3]), row)
        if not found:
            missing.append(ccy)
    if not added:
        if stored and not missing:
            return "unchanged"
        return f"failed: no verified CME FX settlement for {','.join(missing) or 'any currency'}"
    merged = {**added, **stored}
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HISTORY_HEADER)
    writer.writerows(merged[key] for key in sorted(merged))
    status = F.write_if_good(path, buf.getvalue().encode(), min_bytes=20, keep_ratio=1.0)
    if missing and not status.startswith("refused"):
        return f"partial: {status}, unavailable {','.join(missing)}"
    return status
