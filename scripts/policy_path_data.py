"""Credential-free policy-path and money-market context for Market Watch.

This module keeps the policy benchmark separate from the sovereign curve:
- Canada: BoC CORRA + Montréal Exchange 1M/3M CORRA futures.
- United States: NY Fed SOFR + 1M SOFR futures (CME preferred; delayed ICE/eSignal hosted-runner fallback).
- Australia: RBA F1 AONIA/OIS/BAB data, ASX 30-day cash-rate futures (IB), and ASX 90-day bank-bill futures (IR / BBSW).

Exchange/web prices are delayed research/reference data, never executable marks.
"""

from __future__ import annotations

import copy
import csv
import html
import io
import json
import os
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from scripts.asx_eod import acquire_asx_cash_futures, bbsw_ois_basis_evidence, legacy_ib_rows
from scripts.asx_futures_cache import default_cache_path
from scripts.canada_rates_calendar import is_canada_business_day, previous_canada_business_day

FetchBytes = Callable[..., bytes]

BOC_CORRA_PAGE = "https://www.bankofcanada.ca/rates/interest-rates/corra/"
BOC_CORRA_JSON = "https://www.bankofcanada.ca/valet/observations/group/CORRA/json?recent=45"
MX_EXPECTATIONS_URL = "https://www.m-x.ca/en/trading/tools/canadian-interest-rate-expectations"
# Official end-of-day file (one row per contract per trade date: settlement, volume, open interest).
MX_HISTORICAL_URL = "https://www.m-x.ca/en/trading/data/historical"
MX_SETTLEMENT_LOOKBACK_DAYS = 10
NYFED_SOFR_URL = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/90.json"
NYFED_SOFR_PAGE = "https://www.newyorkfed.org/markets/reference-rates/sofr"
CME_SOFR_URL = "https://www.cmegroup.com/markets/interest-rates/stirs/one-month-sofr.quotes.html"
CME_SR3_URL = "https://www.cmegroup.com/markets/interest-rates/stirs/three-month-sofr.quotes.html"
CME_SOFR_BULLETIN_URL = "https://www.cmegroup.com/daily_bulletin/current/Section10_Interest_Rate_Futures_Continued.pdf"
ESIGNAL_SOFR_CHAIN_URL = "https://quotes.esignal.com/esignalprod/quote.action?symbol=SR1"
ESIGNAL_SR3_CHAIN_URL = "https://quotes.esignal.com/esignalprod/quote.action?symbol=SR3-CME"
CME_SOFR_PRODUCT_ID = "8463"
CME_SR3_PRODUCT_ID = "8462"
CME_SOFR_SETTLEMENTS_TEMPLATE = (
    "https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/"
    + CME_SOFR_PRODUCT_ID
    + "/FUT?tradeDate={trade_date}&strategy=DEFAULT&pageSize=500"
)
CME_SR3_SETTLEMENTS_TEMPLATE = (
    "https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/"
    + CME_SR3_PRODUCT_ID
    + "/FUT?tradeDate={trade_date}&strategy=DEFAULT&pageSize=500"
)
CME_SR3_QUOTES_V2_URL = (
    "https://www.cmegroup.com/CmeWS/mvc/quotes/v2/" + CME_SR3_PRODUCT_ID
)
_SR3_QUARTERLY_MONTHS = frozenset({"MAR", "JUN", "SEP", "DEC"})
_SR3_MONTH_CODES = {"MAR": "H", "JUN": "M", "SEP": "U", "DEC": "Z"}
_SR3_TARGET_MATURITIES = ("2027-03", "2027-09")
RBA_F1_URL = "https://www.rba.gov.au/statistics/tables/csv/f1-data.csv"
RBA_F1_PAGE = "https://www.rba.gov.au/statistics/tables/"
ASX_EOD_TEMPLATE = "https://www.asx.com.au/data/futures/reports/EODWebMarketSummary{yymmdd}SFD.htm"
ASX_IR_HISTORY = (
    "https://www.asx.com.au/markets/trade-our-derivatives-market/overview/"
    "interest-rate-derivatives/interest-rate-derivatives-settlement-history"
)

MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
    "JANUARY": 1, "FEBRUARY": 2, "MARCH": 3, "APRIL": 4, "JUNE": 6,
    "JULY": 7, "AUGUST": 8, "SEPTEMBER": 9, "OCTOBER": 10,
    "NOVEMBER": 11, "DECEMBER": 12,
}

EA_ESTR_BENCHMARK_DEADLINE_SEC = 20.0


def join_ea_benchmark(
    ea_future: Future[dict[str, Any]],
    *,
    elapsed: float,
    deadline_sec: float = EA_ESTR_BENCHMARK_DEADLINE_SEC,
) -> dict[str, Any]:
    """Join the background €STR benchmark collect with a wall-clock budget.

    If the future already completed, its result is used even when ``elapsed``
    exceeds ``deadline_sec``. A still-running future past the deadline yields an
    unavailable EA block without blocking for the full remaining budget.
    """
    from scripts.euro_area_rates_data import ECB_ESTR_PAGE

    remaining = deadline_sec - elapsed
    try:
        if ea_future.done():
            return ea_future.result()
        if remaining <= 0:
            raise TimeoutError(
                f"€STR benchmark timed out after {deadline_sec:.0f}s"
            )
        return ea_future.result(timeout=remaining)
    except (FuturesTimeoutError, TimeoutError) as exc:
        err = str(exc) if "€STR benchmark" in str(exc) else (
            f"€STR benchmark timed out after {deadline_sec:.0f}s"
        )
        return {
            "status": "unavailable",
            "country": "EA",
            "error": err,
            "benchmark": None,
            "contracts_3m": [],
            "sources": {"benchmark_url": ECB_ESTR_PAGE},
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "country": "EA",
            "error": f"€STR benchmark failed: {exc}",
            "benchmark": None,
            "contracts_3m": [],
            "sources": {"benchmark_url": ECB_ESTR_PAGE},
        }


def _num(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s or s in {"-", "—", "UNCH", "N/A", "NA"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell is not None and self._row is not None:
            self._row.append(_clean(" ".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if any(cell for cell in self._row):
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None

    def handle_data(self, data: str) -> None:
        cleaned = _clean(data)
        if not cleaned:
            return
        self.text.append(cleaned)
        if self._cell is not None:
            self._cell.append(cleaned)


def _parse_expiry(label: str) -> str | None:
    s = _clean(label).upper()
    match = re.search(
        r"\b(JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUN(?:E)?|"
        r"JUL(?:Y)?|AUG(?:UST)?|SEP(?:TEMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)"
        r"[\s-]+(20\d{2})\b",
        s,
    )
    if not match:
        return None
    month = MONTHS[match.group(1)]
    return f"{match.group(2)}-{month:02d}"


def _contract_row(
    *,
    expiry: str,
    code: str | None,
    price: float,
    benchmark: float,
    source: str,
    volume: float | None = None,
    open_interest: float | None = None,
    observation_date: str | None = None,
    as_of: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    implied = 100.0 - price
    row: dict[str, Any] = {
        "expiry": expiry,
        "code": code,
        "price": round(price, 6),
        "implied_rate": round(implied, 6),
        "change_from_overnight_bps": round((implied - benchmark) * 100.0, 2),
        "volume": volume,
        "open_interest": open_interest,
        "source": source,
    }
    if observation_date:
        row["observation_date"] = observation_date
    if as_of:
        row["as_of"] = as_of
    if source_url:
        row["source_url"] = source_url
    return row


def parse_boc_corra_json(text: str) -> dict[str, Any]:
    payload = json.loads(text)
    observations = payload.get("observations") or []
    points: list[tuple[date, float]] = []
    for row in observations:
        cell = row.get("AVG.INTWO")
        rate = _num(cell.get("v") if isinstance(cell, dict) else cell)
        d_raw = row.get("d")
        if rate is None or d_raw is None:
            continue
        d_iso = _iso_calendar_date(d_raw)
        if d_iso is None:
            continue
        points.append((date.fromisoformat(d_iso), rate))
    if not points:
        raise ValueError("BoC CORRA group did not expose AVG.INTWO")
    points.sort(key=lambda p: p[0])
    latest = points[-1]
    history = [
        {"effective_date": d.isoformat(), "percent_rate": r} for d, r in points
    ]
    return {
        "rate": latest[1],
        "as_of": latest[0].isoformat(),
        "history": history,
    }


def parse_boc_corra_html(text: str) -> dict[str, Any]:
    """Compatibility parser for page fixtures; live collection uses Valet JSON."""
    parser = _TableParser()
    parser.feed(text)
    for table in parser.tables:
        header_dates: list[str] = []
        for row in table:
            if not row:
                continue
            if not header_dates:
                header_dates = [cell for cell in row if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", cell)]
            if row and "Canadian Overnight Repo Rate Average (CORRA)" in row[0]:
                values = [x for x in (_num(cell) for cell in row[1:]) if x is not None]
                if values:
                    return {"rate": values[-1], "as_of": header_dates[-1] if header_dates else None}
    raise ValueError("BoC CORRA page did not expose a current rate")

# Official TMX maintenance copy. Present only when the public websites are
# replaced by the outage notice; a live expectations table does not contain it.
_TMX_WEBSITE_UNAVAILABLE_MARKERS = (
    "Our websites are currently unavailable",
    "Nos sites Web sont actuellement indisponibles",
)


def mx_expectations_outage_reason(text: str) -> str | None:
    """Explain a TMX-wide website outage. Does not invent futures prices."""
    if any(marker in text for marker in _TMX_WEBSITE_UNAVAILABLE_MARKERS):
        return (
            "TMX public websites are unavailable "
            "(official notice: security mitigation related to PHP). "
            "MX expectations page did not expose CORRA futures rows. "
            "No substitute prices were used."
        )
    return None


def parse_mx_expectations_html(text: str, *, benchmark: float) -> dict[str, Any]:
    parser = _TableParser()
    parser.feed(text)
    contracts: dict[str, list[dict[str, Any]]] = {"1m": [], "3m": []}
    for table in parser.tables:
        header = " | ".join(" | ".join(row) for row in table[:3]).upper()
        family = "3m" if "CRA CONTRACT" in header else "1m" if "COA CONTRACT" in header else None
        if family is None:
            continue
        for row in table:
            if not row:
                continue
            expiry = _parse_expiry(row[0])
            if not expiry:
                continue
            code_match = re.search(r"\(([A-Z0-9]+)\)", row[0].upper())
            nums = [_num(cell) for cell in row[1:]]
            price = next((x for x in nums if x is not None and 90.0 < x < 100.5), None)
            if price is None:
                continue
            contracts[family].append(
                _contract_row(
                    expiry=expiry,
                    code=code_match.group(1) if code_match else None,
                    price=price,
                    benchmark=benchmark,
                    source="MX_CORRA_FUTURES",
                )
            )
    if not contracts["1m"] and not contracts["3m"]:
        outage = mx_expectations_outage_reason(text)
        if outage:
            raise ValueError(outage)
        raise ValueError("MX expectations page did not expose CORRA futures rows")
    for family in contracts:
        contracts[family].sort(key=lambda row: row["expiry"])
    return contracts


_FUTURES_MONTH_CODES = {code: month for month, code in enumerate("FGHJKMNQUVXZ", start=1)}


def mx_settlement_url(root: str, start: date, end: date) -> str:
    return f"{MX_HISTORICAL_URL}?symbol={root}&from={start.isoformat()}&to={end.isoformat()}&dnld=1"


def _mx_settlements_by_date(
    text: str, *, root: str, benchmark: float, source_url: str = MX_HISTORICAL_URL,
) -> dict[date, list[dict[str, Any]]]:
    """Group official MX futures settlement rows by validated trade date."""
    by_day: dict[date, dict[str, dict[str, Any]]] = {}
    for record in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        symbol = str(record.get("Symbol") or "").strip().upper()
        day_text = str(record.get("Date") or "").strip()
        match = re.fullmatch(re.escape(root) + r"([FGHJKMNQUVXZ])(\d{2})", symbol)
        if not match or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_text):
            continue
        try:
            day = date.fromisoformat(day_text)
        except ValueError:
            continue
        settlement = _num(record.get("Settlement Price"))
        if settlement is None or not 90.0 < settlement < 100.5:
            continue
        expiry = f"20{match.group(2)}-{_FUTURES_MONTH_CODES[match.group(1)]:02d}"
        row = _contract_row(
            expiry=expiry,
            code=symbol,
            price=settlement,
            benchmark=benchmark,
            source="MX_CORRA_SETTLEMENT",
            volume=_num(record.get("Volume")),
            open_interest=_num(record.get("Open Interest")),
            observation_date=day_text,
            as_of=day_text,
            source_url=source_url,
        )
        contracts = by_day.setdefault(day, {})
        prior = contracts.get(symbol)
        if prior is not None and prior != row:
            raise ValueError(f"MX conflicting {symbol} settlement on {day}")
        contracts[symbol] = row
    if not by_day:
        raise ValueError(f"MX settlement file has no {root} settlement rows")
    return {day: sorted(rows.values(), key=lambda row: row["expiry"]) for day, rows in by_day.items()}


def parse_mx_settlement_csv(text: str, *, root: str, benchmark: float) -> tuple[str, list[dict[str, Any]]]:
    """Return the latest valid trade date and its settlements for one MX root."""
    by_day = _mx_settlements_by_date(text, root=root, benchmark=benchmark)
    day = max(by_day)
    return day.isoformat(), by_day[day]


def fetch_mx_corra_settlements(fetch_bytes: FetchBytes, *, today: date, benchmark: float) -> dict[str, Any]:
    """Select the latest Canadian business date with both official CRA and COA marks."""
    start = today - timedelta(days=MX_SETTLEMENT_LOOKBACK_DAYS)
    dates_by_family = {}
    for family, root in (("3m", "CRA"), ("1m", "COA")):
        url = mx_settlement_url(root, start, today)
        text = fetch_bytes(url).decode("utf-8-sig")
        dates_by_family[family] = _mx_settlements_by_date(text, root=root, benchmark=benchmark, source_url=url)
    shared = dates_by_family["3m"].keys() & dates_by_family["1m"].keys()
    valid_days = [day for day in shared if start <= day <= today and is_canada_business_day(day)]
    if not valid_days:
        raise ValueError("MX has no shared CRA and COA settlement date in the requested window")
    day = max(valid_days)
    expected = previous_canada_business_day(today)
    return {
        "trade_date": day.isoformat(),
        "expected_trade_date": expected.isoformat(),
        "freshness": "fresh" if day >= expected else "stale",
        "3m": dates_by_family["3m"][day],
        "1m": dates_by_family["1m"][day],
    }


def parse_nyfed_sofr_json(text: str) -> dict[str, Any]:
    payload = json.loads(text)
    rows = payload.get("refRates") or payload.get("rates") or []
    history: list[dict[str, Any]] = []
    for row in rows:
        kind = str(row.get("type") or row.get("rateType") or "").upper()
        if kind and "SOFR" not in kind:
            continue
        rate = _num(row.get("percentRate") or row.get("rate") or row.get("value"))
        if rate is None:
            continue
        effective = row.get("effectiveDate") or row.get("effective_date") or row.get("date")
        history.append(
            {
                "effective_date": effective,
                "percent_rate": rate,
                "source": "NY_FED",
                "source_url": NYFED_SOFR_PAGE,
            }
        )
    if not history:
        raise ValueError("NY Fed response did not contain SOFR")
    history.sort(key=lambda item: str(item.get("effective_date") or ""))
    latest = history[-1]
    return {
        "rate": latest["percent_rate"],
        "as_of": latest["effective_date"],
        "source": "NY_FED",
        "source_url": NYFED_SOFR_PAGE,
        "history": history,
    }


def _parse_cme_month(label: str) -> str | None:
    m = re.fullmatch(r"([A-Z]{3})\s+(\d{2})", _clean(label).upper())
    if not m or m.group(1) not in MONTHS:
        return None
    year = 2000 + int(m.group(2))
    return f"{year:04d}-{MONTHS[m.group(1)]:02d}"


def _iso_calendar_date(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%d %b %Y",
        "%d %B %Y",
        "%b %d %Y",
        "%B %d %Y",
        "%d-%b-%Y",
    ):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    if re.fullmatch(r"\d{8}", s):
        try:
            return datetime.strptime(s, "%Y%m%d").date().isoformat()
        except ValueError:
            pass
    if "T" in s:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    return None


def _parse_sr3_month_label(label: str) -> tuple[str, str, str] | None:
    """Return (expiry YYYY-MM, quarterly month abbr, year digit) from a CME month label."""
    raw = _clean(label).upper()
    if not raw or raw == "TOTAL" or raw.startswith("TOTAL"):
        return None
    spaced = re.sub(r"\s+", " ", raw)
    m = re.fullmatch(r"([A-Z]{3,9})\s+(\d{2}|\d{4})", spaced)
    if not m:
        compact = re.sub(r"\s+", "", spaced)
        m = re.fullmatch(r"([A-Z]{3,9})(\d{2}|\d{4})", compact)
    if not m:
        return None
    month_token = m.group(1)
    month_abbr = None
    for key in _SR3_QUARTERLY_MONTHS:
        if month_token == key or month_token.startswith(key):
            month_abbr = key
            break
    if month_abbr is None:
        return None
    year_token = m.group(2)
    year = int(year_token) if len(year_token) == 4 else 2000 + int(year_token)
    expiry = f"{year:04d}-{MONTHS[month_abbr]:02d}"
    return expiry, month_abbr, year_token[-1]


def _sr3_settlement_price(item: dict[str, Any]) -> float | None:
    for key in ("settle", "settlement", "settlementPrice"):
        price = _num(item.get(key))
        if price is not None:
            return price
    return None


def _filter_sr3_expired_contracts(
    rows: list[dict[str, Any]],
    observation_date: str | None,
) -> list[dict[str, Any]]:
    if not observation_date:
        return rows
    obs = datetime.strptime(observation_date, "%Y-%m-%d").date()
    obs_key = (obs.year, obs.month)
    kept: list[dict[str, Any]] = []
    for row in rows:
        expiry = str(row.get("expiry") or "")
        if len(expiry) < 7:
            kept.append(row)
            continue
        exp_key = (int(expiry[:4]), int(expiry[5:7]))
        if exp_key < obs_key:
            continue
        kept.append(row)
    return kept


def _stamp_sr3_contract_metadata(
    rows: list[dict[str, Any]],
    *,
    observation_date: str | None,
    source_url: str | None,
) -> list[dict[str, Any]]:
    if not observation_date and not source_url:
        return rows
    stamped: list[dict[str, Any]] = []
    for row in rows:
        updated = dict(row)
        if observation_date:
            updated["observation_date"] = observation_date
            updated["as_of"] = observation_date
        if source_url:
            updated["source_url"] = source_url
        stamped.append(updated)
    return stamped


def _extract_cme_bulletin_trade_date(text: str) -> str | None:
    for pattern in (
        r"TRADE\s+DATE[:\s]+(\d{1,2}/\d{1,2}/\d{4})",
        r"FOR\s+TRADE\s+DATE[:\s]+(\d{1,2}/\d{1,2}/\d{4})",
        r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b",
    ):
        match = re.search(pattern, text, re.I)
        if match:
            iso = _iso_calendar_date(match.group(1))
            if iso:
                return iso
    return None


def _extract_esignal_delayed_observation_date(text: str) -> str | None:
    match = re.search(
        r"Delayed data retrieved on\s+([A-Za-z]+\s+\d{1,2}\s+\d{4})",
        text,
        re.I,
    )
    if not match:
        return None
    return _iso_calendar_date(match.group(1))


def _expiry_from_sr3_code(code: str, *, reference_year: int = 2026) -> str | None:
    """Map a single-digit CME year code into the listing decade around reference_year.

    Digit 0 in 2026 is 2030, not 2020. Years more than one year behind the
    reference roll forward ten years.
    """
    m = re.fullmatch(r"SR3([HMUZ])(\d)", code.upper())
    if not m:
        return None
    month = {"H": 3, "M": 6, "U": 9, "Z": 12}[m.group(1)]
    digit = int(m.group(2))
    year = (reference_year // 10) * 10 + digit
    if year < reference_year - 1:
        year += 10
    return f"{year:04d}-{month:02d}"


def _expiration_month_matches_code(expiration_month: str, code: str) -> bool:
    parsed = _parse_sr3_month_label(expiration_month)
    if not parsed:
        return False
    expiry, month_abbr, year_digit = parsed
    m = re.fullmatch(r"SR3([HMUZ])(\d)", code.upper())
    if not m:
        return False
    expected_abbr = next(
        (abbr for abbr, letter in _SR3_MONTH_CODES.items() if letter == m.group(1)),
        None,
    )
    return expected_abbr == month_abbr and year_digit == m.group(2) and expiry.endswith(f"-{MONTHS[month_abbr]:02d}")


def parse_cme_sofr_settlements_json(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    payload = json.loads(text)
    rows: list[dict[str, Any]] = []
    for item in payload.get("settlements") or []:
        expiry = _parse_cme_month(str(item.get("month") or ""))
        price = _num(item.get("settle"))
        if not expiry or price is None or not 90.0 < price < 100.5:
            continue
        rows.append(
            _contract_row(
                expiry=expiry,
                code=None,
                price=price,
                benchmark=benchmark,
                source="CME_1M_SOFR_SETTLEMENT",
                volume=_num(item.get("volume")),
                open_interest=_num(item.get("openInterest")),
            )
        )
    rows.sort(key=lambda row: row["expiry"])
    if not rows:
        raise ValueError("CME 1M SOFR settlement response contained no usable contracts")
    return rows


def parse_cme_sofr_bulletin_text(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    """Parse SR1 rows from CME's official Section 10 Daily Bulletin text."""
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    try:
        start = next(i for i, line in enumerate(lines) if line == "SR1 FUT")
    except StopIteration as exc:
        raise ValueError("CME Daily Bulletin did not contain SR1 FUT") from exc
    rows: list[dict[str, Any]] = []
    for line in lines[start + 1 :]:
        if line.startswith("TOTAL SR1 FUT"):
            break
        m = re.match(
            r"^(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})\s+"
            r"(?:----\s+){0,3}.*?\s(9\d\.\d{3,4})\s+\(\s*([0-9.]+)\)",
            line,
        )
        if not m:
            continue
        expiry = f"20{m.group(2)}-{MONTHS[m.group(1)]:02d}"
        price = float(m.group(3))
        rows.append(
            _contract_row(
                expiry=expiry,
                code=None,
                price=price,
                benchmark=benchmark,
                source="CME_DAILY_BULLETIN_SR1",
            )
        )
    if not rows:
        raise ValueError("CME Daily Bulletin SR1 block contained no usable contracts")
    return rows


def parse_cme_sofr_bulletin_pdf(data: bytes, *, benchmark: float) -> list[dict[str, Any]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("pypdf required for CME Daily Bulletin") from exc
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    return parse_cme_sofr_bulletin_text(text, benchmark=benchmark)


def parse_cme_sr3_bulletin_text(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    """Parse CME Three-Month SOFR futures (SR3) from the official Daily Bulletin."""
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    try:
        start = next(i for i, line in enumerate(lines) if line == "SR3 FUT")
    except StopIteration as exc:
        raise ValueError("CME Daily Bulletin did not contain SR3 FUT") from exc
    month_codes = {"MAR": "H", "JUN": "M", "SEP": "U", "DEC": "Z"}
    rows: list[dict[str, Any]] = []
    for line in lines[start + 1 :]:
        if line.startswith("TOTAL SR3 FUT"):
            break
        m = re.match(
            r"^(MAR|JUN|SEP|DEC)(\d{2})\s+"
            r"(?:----\s+){0,3}.*?\s(9\d\.\d{3,4})\s+\(\s*([0-9.]+)\)",
            line,
        )
        if not m:
            continue
        month = MONTHS[m.group(1)]
        year = 2000 + int(m.group(2))
        price = float(m.group(3))
        rows.append(
            _contract_row(
                expiry=f"{year:04d}-{month:02d}",
                code=f"SR3{month_codes[m.group(1)]}{m.group(2)[-1]}",
                price=price,
                benchmark=benchmark,
                source="CME_DAILY_BULLETIN_SR3",
            )
        )
    if not rows:
        raise ValueError("CME Daily Bulletin SR3 block contained no usable contracts")
    return rows


def parse_cme_sr3_bulletin_pdf(data: bytes, *, benchmark: float) -> list[dict[str, Any]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("pypdf required for CME Daily Bulletin") from exc
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    return parse_cme_sr3_bulletin_text(text, benchmark=benchmark)


def parse_cme_sr3_html(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    """Parse quarterly SR3 delayed quotes directly from CME's public quote table."""
    parser = _TableParser()
    parser.feed(text)
    rows: list[dict[str, Any]] = []
    for table in parser.tables:
        for row in table:
            if not row:
                continue
            first = row[0].upper()
            code_match = re.search(r"\b(SR3[HMUZ]\d)\b", first)
            expiry = _parse_expiry(first)
            if not code_match or not expiry:
                continue
            # CME quote table: Month, Options, Chart, Last, Change, PriorSettle,
            # Open, High, Low, Volume, Updated. Use delayed Last as the paper reference.
            price = _num(row[3]) if len(row) > 3 else None
            if price is None or not 90.0 < price < 100.5:
                continue
            volume = _num(row[9]) if len(row) > 9 else None
            rows.append(
                _contract_row(
                    expiry=expiry,
                    code=code_match.group(1),
                    price=price,
                    benchmark=benchmark,
                    source="CME_SR3_DELAYED_QUOTE",
                    volume=volume,
                )
            )
    rows = sorted({row["expiry"]: row for row in rows}.values(), key=lambda row: row["expiry"])
    if not rows:
        raise ValueError("CME Three-Month SOFR quote page exposed no usable quarterly contracts")
    return rows


def parse_cme_sr3_settlements_json(
    text: str,
    *,
    benchmark: float,
    observation_date: str | None = None,
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Parse official CME settlement API rows for product 8462 (Three-Month SOFR)."""
    payload = json.loads(text)
    items = payload if isinstance(payload, list) else payload.get("settlements") or []
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        label = str(item.get("month") or "")
        parsed = _parse_sr3_month_label(label)
        price = _sr3_settlement_price(item)
        if not parsed or price is None or not 90.0 < price < 100.5:
            continue
        expiry, month_abbr, year_digit = parsed
        rows.append(
            _contract_row(
                expiry=expiry,
                code=f"SR3{_SR3_MONTH_CODES[month_abbr]}{year_digit}",
                price=price,
                benchmark=benchmark,
                source="CME_SR3_SETTLEMENT",
                volume=_num(item.get("volume")),
                open_interest=_num(item.get("openInterest")),
                observation_date=observation_date,
                as_of=observation_date,
                source_url=source_url,
            )
        )
    rows.sort(key=lambda row: row["expiry"])
    rows = _filter_sr3_expired_contracts(rows, observation_date)
    if not rows:
        raise ValueError("CME Three-Month SOFR settlement response contained no usable quarterly contracts")
    return rows


def parse_cme_sr3_quotes_json(
    text: str,
    *,
    benchmark: float,
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Parse CME quotes v2 JSON for Three-Month SOFR (product 8462)."""
    payload = json.loads(text)
    observation_date = _iso_calendar_date(payload.get("tradeDate"))
    if not observation_date:
        for quote in payload.get("quotes") or []:
            if not isinstance(quote, dict):
                continue
            observation_date = _iso_calendar_date(quote.get("lastUpdated"))
            if observation_date:
                break
    if not observation_date:
        raise ValueError("CME SR3 quotes v2 response missing tradeDate")

    rows: list[dict[str, Any]] = []
    for quote in payload.get("quotes") or []:
        if not isinstance(quote, dict):
            continue
        code = str(quote.get("quoteCode") or "").upper()
        if not re.fullmatch(r"SR3[HMUZ]\d", code):
            continue
        expiration_month = str(quote.get("expirationMonth") or "")
        if expiration_month and not _expiration_month_matches_code(expiration_month, code):
            continue
        expiry = _parse_sr3_month_label(expiration_month)
        if expiry:
            expiry = expiry[0]
        else:
            exp_date = _iso_calendar_date(quote.get("expirationDate"))
            if exp_date:
                expiry = exp_date[:7]
            else:
                ref_year = int(observation_date[:4]) if observation_date else 2026
                expiry = _expiry_from_sr3_code(code, reference_year=ref_year)
        if not expiry:
            continue

        last_raw = quote.get("last")
        last_s = str(last_raw).strip() if last_raw is not None else ""
        last_price = _num(last_raw) if last_s and last_s != "-" else None
        prior_price = _num(quote.get("priorSettle"))

        price: float | None = None
        source = "CME_SR3_DELAYED_QUOTE"
        if last_s and last_s != "-":
            if last_price is None or not 90.0 < last_price < 100.5:
                continue
            price = last_price
        elif prior_price is not None and 90.0 < prior_price < 100.5:
            price = prior_price
            source = "CME_SR3_PRIOR_SETTLEMENT"
        else:
            continue

        rows.append(
            _contract_row(
                expiry=expiry,
                code=code,
                price=price,
                benchmark=benchmark,
                source=source,
                volume=_num(quote.get("volume")),
                observation_date=observation_date,
                as_of=observation_date,
                source_url=source_url,
            )
        )

    rows = sorted({row["code"]: row for row in rows}.values(), key=lambda row: row["expiry"])
    rows = _filter_sr3_expired_contracts(rows, observation_date)
    if not rows:
        raise ValueError("CME SR3 quotes v2 response contained no usable quarterly contracts")
    return rows


def _curl_cffi_get(url: str, *, referer: str | None = None) -> bytes | None:
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        return None
    headers = {
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    for impersonate in ("chrome", "safari18_0"):
        try:
            resp = cffi_requests.get(url, impersonate=impersonate, timeout=30, headers=headers)
        except Exception:
            continue
        if getattr(resp, "status_code", 0) == 200 and resp.content:
            return bytes(resp.content)
    return None


def _is_production_fetch_bytes(fetch_bytes: FetchBytes) -> bool:
    return (
        getattr(fetch_bytes, "__module__", None) == "scripts.market_state"
        and getattr(fetch_bytes, "__name__", None) == "fetch_bytes"
    )


def _invoke_fetch_bytes(fetch_bytes: FetchBytes, url: str, **kwargs: Any) -> bytes:
    try:
        return fetch_bytes(url, retries=1, **kwargs)
    except TypeError:
        return fetch_bytes(url, **kwargs)


def _fetch_cme_bytes(
    fetch_bytes: FetchBytes,
    url: str,
    *,
    referer: str | None = None,
    **kwargs: Any,
) -> bytes:
    kwargs.setdefault("user_agent", _BROWSER_UA)
    if referer:
        kwargs.setdefault("referer", referer)
    try:
        return _invoke_fetch_bytes(fetch_bytes, url, **kwargs)
    except Exception as primary_exc:
        if not _is_production_fetch_bytes(fetch_bytes):
            raise
        data = _curl_cffi_get(url, referer=referer or kwargs.get("referer"))
        if data:
            return data
        raise primary_exc


def _parse_cme_sr3_update_time(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in (
        "%A, %d %b %Y %I:%M %p",
        "%A, %d %b %Y %I:%M:%S %p",
    ):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _verified_cme_sr3_settlement_observation_date(
    payload: object,
    *,
    session_date: date,
) -> str:
    if isinstance(payload, list):
        raise ValueError("bare list CME SR3 settlements payload is undated")
    if not isinstance(payload, dict):
        raise ValueError(f"unexpected CME SR3 settlements payload type: {type(payload)!r}")
    report_type = payload.get("reportType")
    if report_type is None or str(report_type).strip().lower() != "final":
        raise ValueError(f"non-final CME SR3 settlement reportType={report_type!r}")
    settlements = payload.get("settlements")
    if not isinstance(settlements, list) or not settlements:
        raise ValueError("empty CME SR3 settlements payload")
    observation_date = _iso_calendar_date(payload.get("tradeDate"))
    if not observation_date:
        raise ValueError("CME SR3 settlements payload missing verified tradeDate")
    if observation_date != session_date.isoformat():
        raise ValueError(
            "CME SR3 tradeDate "
            f"{observation_date!r} does not match requested session {session_date.isoformat()!r}"
        )
    update_time = payload.get("updateTime")
    if update_time is not None and str(update_time).strip():
        updated = _parse_cme_sr3_update_time(update_time)
        if not updated:
            raise ValueError(f"unparseable CME SR3 updateTime={update_time!r}")
        if updated != observation_date:
            raise ValueError(
                f"CME SR3 updateTime date {updated!r} contradicts tradeDate {observation_date!r}"
            )
    return observation_date


def _fetch_recent_cme_sr3_settlements(
    *,
    today: date,
    fetch_bytes: FetchBytes,
    benchmark: float,
) -> tuple[list[dict[str, Any]], str]:
    last_error: Exception | None = None
    for offset in range(0, 8):
        d = today - timedelta(days=offset)
        trade_date = d.strftime("%m/%d/%Y")
        url = CME_SR3_SETTLEMENTS_TEMPLATE.format(trade_date=trade_date)
        try:
            raw = _fetch_cme_bytes(fetch_bytes, url, referer=CME_SR3_URL)
            body = raw.decode("utf-8", errors="replace")
            payload = json.loads(body)
            observation_date = _verified_cme_sr3_settlement_observation_date(
                payload,
                session_date=d,
            )
            rows = parse_cme_sr3_settlements_json(
                body,
                benchmark=benchmark,
                observation_date=observation_date,
                source_url=url,
            )
            _accept_fresh_sr3_rows(rows, today)
            return rows, url
        except Exception as exc:
            last_error = exc
    raise ValueError(f"no usable CME SR3 settlement response in 8-day lookback: {last_error}")


def _accept_fresh_sr3_rows(rows: list[dict[str, Any]], today: date) -> None:
    """Reject undated, stale, or future-dated strips. Do not relabel them as today."""
    if not rows:
        raise ValueError("SR3 source returned no contracts")
    observed_raw = rows[0].get("observation_date") or rows[0].get("as_of")
    observed = _iso_calendar_date(observed_raw)
    if not observed:
        raise ValueError("SR3 source missing verified observation date")
    delta = (today - date.fromisoformat(observed)).days
    if delta > 8:
        raise ValueError(f"SR3 observation {observed} is older than 8 days")
    if delta < -1:
        raise ValueError(f"SR3 observation {observed} is after the session date")


def _accept_fresh_sr1_rows(rows: list[dict[str, Any]], today: date) -> None:
    """SR1 observation vintage: same window as SR3."""
    if not rows:
        raise ValueError("SR1 source returned no contracts")
    observed_raw = rows[0].get("observation_date") or rows[0].get("as_of")
    observed = _iso_calendar_date(observed_raw)
    if not observed:
        raise ValueError("SR1 source missing verified observation date")
    delta = (today - date.fromisoformat(observed)).days
    if delta > 8:
        raise ValueError(f"SR1 observation {observed} is older than 8 days")
    if delta < -1:
        raise ValueError(f"SR1 observation {observed} is after the session date")


def stamp_sr1_contract_observation(
    rows: list[dict[str, Any]],
    *,
    observation_date: str,
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Attach observation_date / as_of / source_url to parsed SR1 rows (test hook)."""
    return _stamp_sr3_contract_metadata(
        rows,
        observation_date=observation_date,
        source_url=source_url,
    )


def parse_esignal_sofr_html(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    """Parse delayed ICE One-Month SOFR index futures chain from eSignal."""
    parser = _TableParser()
    parser.feed(text)
    rows: list[dict[str, Any]] = []
    month_codes = {"F":1,"G":2,"H":3,"J":4,"K":5,"M":6,"N":7,"Q":8,"U":9,"V":10,"X":11,"Z":12}
    for table in parser.tables:
        for row in table:
            joined = " ".join(row)
            m = re.search(r"SR1\s+([FGHJKMNQUVXZ])(\d{2})", joined, re.I)
            if not m:
                continue
            nums = [_num(cell) for cell in row]
            price = next((x for x in nums if x is not None and 90.0 < x < 100.5), None)
            if price is None:
                continue
            year = 2000 + int(m.group(2))
            expiry = f"{year:04d}-{month_codes[m.group(1).upper()]:02d}"
            rows.append(
                _contract_row(
                    expiry=expiry,
                    code=f"SR1{m.group(1).upper()}{m.group(2)}",
                    price=price,
                    benchmark=benchmark,
                    source="ESIGNAL_ICE_1M_SOFR_DELAYED",
                )
            )
    if not rows:
        # Some quote-board responses are layout text rather than table markup.
        blob = " ".join(parser.text)
        pattern = re.compile(
            r"SR1\s+([FGHJKMNQUVXZ])(\d{2}).{0,80}?([9][0-9]\.\d{2,4})\s+[sey]?",
            re.I,
        )
        for m in pattern.finditer(blob):
            year = 2000 + int(m.group(2))
            rows.append(
                _contract_row(
                    expiry=f"{year:04d}-{month_codes[m.group(1).upper()]:02d}",
                    code=f"SR1{m.group(1).upper()}{m.group(2)}",
                    price=float(m.group(3)),
                    benchmark=benchmark,
                    source="ESIGNAL_ICE_1M_SOFR_DELAYED",
                )
            )
    rows = sorted({row["expiry"]: row for row in rows}.values(), key=lambda row: row["expiry"])
    if not rows:
        raise ValueError("eSignal delayed SOFR quote board exposed no usable contracts")
    return rows


def parse_esignal_sr3_html(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    """Parse delayed CME Three-Month SOFR futures chain from eSignal."""
    parser = _TableParser()
    parser.feed(text)
    rows: list[dict[str, Any]] = []
    month_codes = {"H":3,"M":6,"U":9,"Z":12}

    def quote(cell: str) -> float | None:
        m = re.fullmatch(r"\s*(9\d(?:\.\d+)?)\s*[sey]?\s*", cell, re.I)
        return float(m.group(1)) if m else None

    for table in parser.tables:
        for row in table:
            joined = " ".join(row)
            m = re.search(r"SR3\s+([HMUZ])(\d{2})-CME\b", joined, re.I)
            if not m:
                continue
            price = next((x for x in (quote(cell) for cell in row[1:]) if x is not None), None)
            if price is None:
                continue
            year = 2000 + int(m.group(2))
            expiry = f"{year:04d}-{month_codes[m.group(1).upper()]:02d}"
            rows.append(
                _contract_row(
                    expiry=expiry,
                    code=f"SR3{m.group(1).upper()}{m.group(2)[-1]}",
                    price=price,
                    benchmark=benchmark,
                    source="ESIGNAL_CME_SR3_DELAYED",
                )
            )

    if not rows:
        # eSignal occasionally flattens the quote board into layout text.
        blob = " ".join(parser.text)
        pattern = re.compile(
            r"SR3\s+([HMUZ])(\d{2})-CME.{0,120}?(9\d(?:\.\d+)?)\s*[sey]?",
            re.I,
        )
        for m in pattern.finditer(blob):
            year = 2000 + int(m.group(2))
            rows.append(
                _contract_row(
                    expiry=f"{year:04d}-{month_codes[m.group(1).upper()]:02d}",
                    code=f"SR3{m.group(1).upper()}{m.group(2)[-1]}",
                    price=float(m.group(3)),
                    benchmark=benchmark,
                    source="ESIGNAL_CME_SR3_DELAYED",
                )
            )

    rows = sorted({row["expiry"]: row for row in rows}.values(), key=lambda row: row["expiry"])
    if not rows:
        raise ValueError("eSignal delayed CME SR3 quote board exposed no usable contracts")
    return rows


def parse_cme_sofr_html(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    parser = _TableParser()
    parser.feed(text)
    out: list[dict[str, Any]] = []
    for table in parser.tables:
        for row in table:
            if not row:
                continue
            first = row[0].upper()
            if "SR1" not in first:
                continue
            expiry = _parse_expiry(first)
            code = re.search(r"\b(SR1[A-Z]\d)\b", first)
            if not expiry or not code:
                continue
            # Quote table is Month, Options, Chart, Last, Change, Prior Settle, ...
            price = None
            if len(row) >= 4:
                price = _num(row[3])
            if price is None or not 90.0 < price < 100.5:
                # Defensive fallback: first plausible 90-100 quote after the contract cell.
                for cell in row[1:]:
                    candidate = _num(cell)
                    if candidate is not None and 90.0 < candidate < 100.5:
                        price = candidate
                        break
            if price is None:
                continue
            volume = _num(row[9]) if len(row) > 9 else None
            out.append(
                _contract_row(
                    expiry=expiry,
                    code=code.group(1),
                    price=price,
                    benchmark=benchmark,
                    source="CME_1M_SOFR",
                    volume=volume,
                )
            )
    dedup = {row["code"]: row for row in out}
    rows = sorted(dedup.values(), key=lambda row: row["expiry"])
    if not rows:
        raise ValueError("CME 1M SOFR page did not expose quote rows")
    return rows


def _parse_rba_f1_day(raw: str) -> date | None:
    raw = raw.strip()
    if not re.match(r"\d{2}-[A-Za-z]{3}-\d{4}$", raw):
        return None
    try:
        return datetime.strptime(raw, "%d-%b-%Y").date()
    except ValueError:
        return None


def parse_rba_f1_csv(text: str) -> dict[str, Any]:
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    titles: list[str] | None = None
    series_ids: list[str] | None = None
    series_row = None
    for i, row in enumerate(rows):
        if not row:
            continue
        key = row[0].strip().lower()
        if key == "title":
            titles = row
        elif key == "series id":
            series_ids = row
            series_row = i
            break
    if titles is None or series_ids is None or series_row is None:
        raise ValueError("RBA F1 metadata rows missing")
    wanted = {
        "Interbank Overnight Cash Rate": "aonia",
        "EOD 1-month BABs/NCDs": "bill_1m",
        "EOD 3-month BABs/NCDs": "bill_3m",
        "EOD 6-month BABs/NCDs": "bill_6m",
        "1-month OIS": "ois_1m",
        "3-month OIS": "ois_3m",
        "6-month OIS": "ois_6m",
    }
    columns: dict[str, int] = {}
    for idx, title in enumerate(titles):
        if title in wanted:
            columns[wanted[title]] = idx
    missing = set(wanted.values()) - set(columns)
    if missing:
        raise ValueError(f"RBA F1 missing columns {sorted(missing)}")

    series: dict[str, list[tuple[str, float]]] = {key: [] for key in columns}
    for row in rows[series_row + 1 :]:
        if not row:
            continue
        d = row[0].strip()
        if _parse_rba_f1_day(d) is None:
            continue
        for key, idx in columns.items():
            if idx >= len(row):
                continue
            value = _num(row[idx])
            if value is not None:
                series[key].append((d, value))
    if not series["aonia"]:
        raise ValueError("RBA F1 has no AONIA observations")

    def latest(key: str) -> dict[str, Any] | None:
        if not series[key]:
            return None
        d, value = series[key][-1]
        return {"as_of": d, "rate": value}

    aonia = latest("aonia")
    assert aonia is not None
    aonia_series = series["aonia"]
    if aonia_series:
        last_day = _parse_rba_f1_day(aonia_series[-1][0])
        cutoff = last_day - timedelta(days=90) if last_day else None
        history_fm: list[dict[str, Any]] = []
        for d_raw, val in aonia_series:
            day = _parse_rba_f1_day(d_raw)
            if cutoff is not None and day is not None and day < cutoff:
                continue
            history_fm.append(
                {"effective_date": day.isoformat() if day else d_raw, "percent_rate": val}
            )
        aonia = {**aonia, "history": history_fm}
    ois = {tenor: latest(f"ois_{tenor}") for tenor in ("1m", "3m", "6m")}
    bills = {tenor: latest(f"bill_{tenor}") for tenor in ("1m", "3m", "6m")}
    basis: dict[str, Any] = {}
    for tenor in ("1m", "3m", "6m"):
        o = ois[tenor]
        b = bills[tenor]
        if not o or not b:
            basis[tenor] = None
        else:
            o_date = datetime.strptime(o["as_of"], "%d-%b-%Y").date()
            b_date = datetime.strptime(b["as_of"], "%d-%b-%Y").date()
            if abs((b_date - o_date).days) > 7:
                basis[tenor] = {
                    "status": "unavailable_cross_vintage",
                    "ois_as_of": o["as_of"],
                    "bank_bill_as_of": b["as_of"],
                    "bank_bill_minus_ois_bps": None,
                }
            else:
                basis[tenor] = {
                    "status": "ok",
                    "as_of": min(o["as_of"], b["as_of"]),
                    "bank_bill_minus_ois_bps": round((b["rate"] - o["rate"]) * 100.0, 2),
                }
    return {
        "benchmark": {"name": "AONIA", **aonia},
        "ois": ois,
        "bank_bills": bills,
        "bank_bill_minus_ois": basis,
    }


def parse_asx_cash_futures_html(text: str, *, benchmark: float) -> list[dict[str, Any]]:
    """Legacy policy-path entry point; delegates to the shared ASX EOD IB parser."""
    return legacy_ib_rows(text, benchmark=benchmark)


def _asx_contracts_meta(product: dict[str, Any], stem: str) -> dict[str, Any]:
    return {
        f"contracts_{stem}_status": product.get("status"),
        f"contracts_{stem}_as_of": product.get("as_of"),
        f"contracts_{stem}_freshness": product.get("freshness"),
        f"contracts_{stem}_execution_eligible": product.get("execution_eligible"),
        f"contracts_{stem}_error": product.get("error"),
        f"contracts_{stem}_provenance": product.get("provenance"),
    }


def _asx_product_unavailable(error: str | None) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "freshness": None,
        "execution_eligible": False,
        "error": error,
        "contracts": [],
        "raw_contracts": [],
        "as_of": None,
        "observation_date": None,
        "source_url": None,
        "provenance": None,
    }


def _terminal_summary(contracts: list[dict[str, Any]]) -> dict[str, Any] | None:
    liquid = [
        row for row in contracts
        if row.get("implied_rate") is not None and (row.get("volume") or 0) > 0
    ]
    usable = liquid or contracts
    if not usable:
        return None
    terminal = usable[-1]
    out: dict[str, Any] = {
        "expiry": terminal["expiry"],
        "implied_rate": terminal["implied_rate"],
    }
    if terminal.get("change_from_overnight_bps") is not None:
        out["change_from_overnight_bps"] = terminal["change_from_overnight_bps"]
    return out


_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


def _fetch_text(fetch_bytes: FetchBytes, url: str, **kwargs: Any) -> str:
    raw = fetch_bytes(url, **kwargs)
    if isinstance(raw, str):
        return raw
    return raw.decode("utf-8", errors="replace")


def _acquire_sr1_contracts(
    fetch_bytes: FetchBytes,
    *,
    today: date,
    benchmark: float,
) -> tuple[list[dict[str, Any]], str, str]:
    """SR1 policy context. Failures stay local and never discard NY Fed SOFR."""
    errors: list[str] = []

    def _finalize(
        rows: list[dict[str, Any]],
        url: str,
        method: str,
        *,
        observation_date: str,
    ) -> tuple[list[dict[str, Any]], str, str]:
        stamped = _stamp_sr3_contract_metadata(
            rows,
            observation_date=observation_date,
            source_url=url,
        )
        stamped = _filter_sr3_expired_contracts(stamped, observation_date)
        if not stamped:
            raise ValueError("SR1 strip contained no contracts after expiry filtering")
        _accept_fresh_sr1_rows(stamped, today)
        return stamped, url, method

    try:
        bulletin = fetch_bytes(
            CME_SOFR_BULLETIN_URL,
            user_agent=_BROWSER_UA,
            referer="https://www.cmegroup.com/market-data/daily-bulletin.html",
        )
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise ValueError("pypdf required for CME Daily Bulletin") from exc
        reader = PdfReader(io.BytesIO(bulletin))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        observation_date = _extract_cme_bulletin_trade_date(text)
        if not observation_date:
            raise ValueError("CME Daily Bulletin SR1 block missing verified trade date")
        rows = parse_cme_sofr_bulletin_text(text, benchmark=benchmark)
        return _finalize(
            rows,
            CME_SOFR_BULLETIN_URL,
            "CME Daily Bulletin SR1 settlements",
            observation_date=observation_date,
        )
    except Exception as exc:
        errors.append(f"CME bulletin: {exc}")
    try:
        html = _fetch_text(fetch_bytes, ESIGNAL_SOFR_CHAIN_URL, user_agent=_BROWSER_UA)
        observation_date = _extract_esignal_delayed_observation_date(html)
        if not observation_date:
            raise ValueError(
                "eSignal SR1 page missing delayed data observation timestamp"
            )
        rows = parse_esignal_sofr_html(html, benchmark=benchmark)
        return _finalize(
            rows,
            ESIGNAL_SOFR_CHAIN_URL,
            "delayed ICE One-Month SOFR futures chain via eSignal fallback because CME blocks hosted runners",
            observation_date=observation_date,
        )
    except Exception as exc:
        errors.append(f"eSignal SR1: {exc}")
    raise ValueError("SR1 credential-free chain failed: " + "; ".join(errors))


def _acquire_sr3_contracts(
    fetch_bytes: FetchBytes,
    *,
    today: date,
    benchmark: float,
) -> tuple[list[dict[str, Any]], str, str]:
    """SR3 tradable curve via CME official sources, then delayed eSignal fallback."""
    errors: list[str] = []

    def _fresh(rows: list[dict[str, Any]], url: str, method: str) -> tuple[list[dict[str, Any]], str, str]:
        _accept_fresh_sr3_rows(rows, today)
        return rows, url, method

    try:
        rows, url = _fetch_recent_cme_sr3_settlements(
            today=today,
            fetch_bytes=fetch_bytes,
            benchmark=benchmark,
        )
        return _fresh(rows, url, "CME SR3 settlements API")
    except Exception as exc:
        errors.append(f"CME SR3 settlements: {exc}")
    try:
        body = _fetch_cme_bytes(fetch_bytes, CME_SR3_QUOTES_V2_URL, referer=CME_SR3_URL).decode(
            "utf-8",
            errors="replace",
        )
        rows = parse_cme_sr3_quotes_json(
            body,
            benchmark=benchmark,
            source_url=CME_SR3_QUOTES_V2_URL,
        )
        return _fresh(rows, CME_SR3_QUOTES_V2_URL, "CME SR3 quotes v2 API")
    except Exception as exc:
        errors.append(f"CME SR3 quotes v2: {exc}")
    try:
        html = _fetch_cme_bytes(fetch_bytes, CME_SR3_URL, referer=CME_SR3_URL).decode(
            "utf-8",
            errors="replace",
        )
        rows = parse_cme_sr3_html(html, benchmark=benchmark)
        return _fresh(rows, CME_SR3_URL, "CME Three-Month SOFR delayed quote page")
    except Exception as exc:
        errors.append(f"CME SR3 quote page: {exc}")
    try:
        bulletin = _fetch_cme_bytes(
            fetch_bytes,
            CME_SOFR_BULLETIN_URL,
            referer="https://www.cmegroup.com/market-data/daily-bulletin.html",
        )
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise ValueError("pypdf required for CME Daily Bulletin") from exc
        reader = PdfReader(io.BytesIO(bulletin))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        observation_date = _extract_cme_bulletin_trade_date(text)
        if not observation_date:
            raise ValueError("CME Daily Bulletin SR3 block missing verified trade date")
        rows = parse_cme_sr3_bulletin_text(text, benchmark=benchmark)
        rows = _stamp_sr3_contract_metadata(
            rows,
            observation_date=observation_date,
            source_url=CME_SOFR_BULLETIN_URL,
        )
        rows = _filter_sr3_expired_contracts(rows, observation_date)
        if not rows:
            raise ValueError("CME Daily Bulletin SR3 block contained no current quarterly contracts")
        return _fresh(rows, CME_SOFR_BULLETIN_URL, "CME Daily Bulletin SR3 settlements")
    except Exception as exc:
        errors.append(f"CME SR3 bulletin: {exc}")
    try:
        raw = _fetch_cme_bytes(fetch_bytes, ESIGNAL_SR3_CHAIN_URL, referer=ESIGNAL_SR3_CHAIN_URL)
        html = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        observation_date = _extract_esignal_delayed_observation_date(html)
        if not observation_date:
            raise ValueError("eSignal SR3 page missing delayed data observation timestamp")
        rows = parse_esignal_sr3_html(html, benchmark=benchmark)
        rows = _stamp_sr3_contract_metadata(
            rows,
            observation_date=observation_date,
            source_url=ESIGNAL_SR3_CHAIN_URL,
        )
        rows = _filter_sr3_expired_contracts(rows, observation_date)
        if not rows:
            raise ValueError("eSignal delayed CME SR3 quote board contained no current quarterly contracts")
        return _fresh(rows, ESIGNAL_SR3_CHAIN_URL, "delayed CME SR3 futures chain via eSignal")
    except Exception as exc:
        errors.append(f"eSignal SR3: {exc}")
    targets = ", ".join(_SR3_TARGET_MATURITIES)
    raise ValueError(
        "SR3 credential-free fallback chain failed "
        f"(target maturities {targets}): "
        + "; ".join(errors)
    )


def _short_rate_rows(block: dict[str, Any]) -> list[dict[str, Any]]:
    status = block.get("status")
    if status in {"ok", "stale"}:
        rows = block.get("rows")
        if isinstance(rows, list):
            return rows
    return []


def collect_policy_paths(
    *,
    today: date,
    fetch_bytes: FetchBytes,
    short_rate_store: Path | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    countries: dict[str, Any] = {}
    sources: dict[str, Any] = {}

    # Canada
    try:
        corra_json = fetch_bytes(BOC_CORRA_JSON).decode("utf-8", errors="replace")
        corra = parse_boc_corra_json(corra_json)
        settlement_error = None
        try:
            mx = fetch_mx_corra_settlements(fetch_bytes, today=today, benchmark=float(corra["rate"]))
            contracts_source, path_url, contracts_as_of = "mx_settlement_file", MX_HISTORICAL_URL, mx["trade_date"]
            contracts_freshness = mx["freshness"]
            method = "100 minus official MX CORRA futures settlement price"
            if contracts_freshness == "stale":
                settlement_error = f"MX settlement {contracts_as_of} predates expected session {mx['expected_trade_date']}"
        except Exception as exc:
            # The expectations page has prices but no trade date, volume or open interest.
            settlement_error = str(exc)[:300]
            mx_html = fetch_bytes(MX_EXPECTATIONS_URL).decode("utf-8", errors="replace")
            mx = parse_mx_expectations_html(mx_html, benchmark=float(corra["rate"]))
            contracts_source, path_url, contracts_as_of = "mx_expectations_page", MX_EXPECTATIONS_URL, None
            contracts_freshness = "unverified"
            method = "100 minus undated MX expectations-page reference price"
        preferred = mx["1m"] if mx["1m"] else mx["3m"]
        countries["CA"] = {
            "status": "ok" if contracts_freshness == "fresh" else "partial",
            "benchmark": {"name": "CORRA", **corra},
            "contracts_1m": mx["1m"],
            "contracts_3m": mx["3m"],
            "contracts_as_of": contracts_as_of,
            "contracts_source": contracts_source,
            "contracts_freshness": contracts_freshness,
            "terminal": _terminal_summary(preferred or mx["3m"]),
            "method": method + "; research/reference path, not meeting probabilities",
        }
        if settlement_error:
            countries["CA"]["contracts_settlement_error"] = settlement_error
            countries["CA"]["error"] = settlement_error
        sources["CA_policy"] = {
            "status": "ok" if contracts_freshness == "fresh" else "partial",
            "benchmark_url": BOC_CORRA_PAGE,
            "path_url": path_url,
        }
    except Exception as exc:
        countries["CA"] = {"status": "unavailable", "error": str(exc)}
        sources["CA_policy"] = {"status": "unavailable", "error": str(exc), "benchmark_url": BOC_CORRA_PAGE, "path_url": MX_EXPECTATIONS_URL}

    from scripts.euro_area_rates_data import collect_ea_policy_path

    ea_started_monotonic = time.monotonic()
    ea_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ea_estr")
    ea_future = ea_executor.submit(collect_ea_policy_path, today, fetch_bytes=fetch_bytes)

    # United States. NY Fed SOFR is authoritative for funding and is kept even
    # when SR1 or SR3 futures acquisition fails. ESR collection is isolated.
    try:
        sofr_payload = fetch_bytes(NYFED_SOFR_URL).decode("utf-8", errors="replace")
        sofr = parse_nyfed_sofr_json(sofr_payload)
    except Exception as exc:
        countries["US"] = {"status": "unavailable", "error": str(exc)}
        sources["US_policy"] = {
            "status": "unavailable",
            "error": str(exc),
            "benchmark_url": NYFED_SOFR_PAGE,
            "path_url": CME_SOFR_URL,
        }
        sofr = None

    benchmark_usd = float(sofr["rate"]) if sofr is not None else None

    from scripts.rates.short_rate_isolation import collect_usd_eur_short_rates
    from scripts.rates.short_rate_store import load_store

    esr_last_official: list[dict[str, Any]] | None = None
    if short_rate_store is not None:
        try:
            seeded = load_store(short_rate_store)
        except ValueError:
            seeded = {"version": 1, "curves": {}}
        esr_record = (seeded.get("curves") or {}).get("ESR")
        if esr_record and isinstance(esr_record.get("rows"), list):
            esr_last_official = copy.deepcopy(esr_record["rows"])

    def acquire_sr1_wrapped(fb: FetchBytes, *, today: date, benchmark: float, last_official=None):
        if benchmark_usd is None:
            raise ValueError("NY Fed SOFR unavailable")
        return _acquire_sr1_contracts(fb, today=today, benchmark=benchmark_usd)

    def acquire_sr3_wrapped(fb: FetchBytes, *, today: date, benchmark: float, last_official=None):
        if benchmark_usd is None:
            raise ValueError("NY Fed SOFR unavailable")
        return _acquire_sr3_contracts(fb, today=today, benchmark=benchmark_usd)

    def acquire_esr_wrapped(
        fb: FetchBytes,
        *,
        today: date,
        benchmark: float | None,
        last_official=None,
    ):
        from scripts.rates.cme_esr import acquire_esr_contracts

        return acquire_esr_contracts(
            fb,
            today=today,
            benchmark=benchmark,
            last_official=esr_last_official if last_official is None else last_official,
        )

    isolated = collect_usd_eur_short_rates(
        today=today,
        fetch_bytes=fetch_bytes,
        benchmark_usd=benchmark_usd,
        benchmark_eur=None,
        store_path=short_rate_store,
        acquire_sr1=acquire_sr1_wrapped,
        acquire_sr3=acquire_sr3_wrapped,
        acquire_esr=acquire_esr_wrapped,
    )
    esr_block = isolated["ESR"]
    sr1_block = isolated.get("SR1") if isinstance(isolated.get("SR1"), dict) else None

    if sofr is not None:
        benchmark_rate = float(sofr["rate"])
        sr1_block = isolated["SR1"]
        sr3_block = isolated["SR3"]
        contracts = _short_rate_rows(sr1_block)
        contracts_3m = _short_rate_rows(sr3_block)
        sr1_error = None if sr1_block.get("status") == "ok" else sr1_block.get("error")
        sr3_error = None if sr3_block.get("status") == "ok" else sr3_block.get("error")
        sr1_freshness = (
            "fresh"
            if sr1_block.get("status") == "ok"
            else "stale"
            if sr1_block.get("status") == "stale"
            else "unavailable"
        )
        sr3_freshness = (
            "fresh"
            if sr3_block.get("status") == "ok"
            else "stale"
            if sr3_block.get("status") == "stale"
            else "unavailable"
        )
        us_curve_source = sr1_block.get("source_url") or CME_SOFR_URL
        sr3_source = sr3_block.get("source_url") or ESIGNAL_SR3_CHAIN_URL
        us_curve_method = sr1_block.get("method") or "SR1 unavailable"
        sr3_method = sr3_block.get("method") or "SR3 unavailable"
        futures_errors = [item for item in (sr1_error, sr3_error) if item]
        if sr3_freshness == "fresh" and contracts_3m:
            us_status = "ok"
        else:
            us_status = "partial"
        countries["US"] = {
            "status": us_status,
            "benchmark": {
                "name": "SOFR",
                **sofr,
                "source": sofr.get("source") or "NY_FED",
                "source_url": sofr.get("source_url") or NYFED_SOFR_PAGE,
            },
            "contracts_1m": contracts,
            "contracts_3m": contracts_3m,
            "sr1_freshness": sr1_freshness,
            "sr3_freshness": sr3_freshness,
            "terminal": _terminal_summary(contracts or contracts_3m),
            "method": f"Policy context: 100 minus {us_curve_method}. Tradable curve: 100 minus {sr3_method}.",
        }
        if sr1_error:
            countries["US"]["sr1_error"] = sr1_error
        if sr3_error:
            countries["US"]["sr3_error"] = sr3_error
        if futures_errors:
            countries["US"]["error"] = "; ".join(futures_errors)
        sources["US_policy"] = {
            "status": us_status,
            "benchmark_url": NYFED_SOFR_PAGE,
            "path_url": us_curve_source,
            "tradable_curve_url": sr3_source,
        }
        if futures_errors:
            sources["US_policy"]["error"] = "; ".join(futures_errors)

    # Australia — RBA F1 and ASX IB/IR are independent; one failure must not discard the other.
    f1: dict[str, Any] | None = None
    f1_error: str | None = None
    try:
        f1_text = fetch_bytes(RBA_F1_URL).decode("utf-8-sig", errors="replace")
        f1 = parse_rba_f1_csv(f1_text)
    except Exception as exc:
        f1_error = str(exc)

    benchmark_rate: float | None = None
    if f1 is not None:
        bm = f1.get("benchmark") if isinstance(f1.get("benchmark"), dict) else {}
        raw = _num((bm or {}).get("rate"))
        if raw is not None:
            benchmark_rate = float(raw)

    cache_path = os.environ.get("MW_ASX_FUTURES_CACHE") or default_cache_path()
    asx_url: str | None = None
    ib_product: dict[str, Any] = _asx_product_unavailable(None)
    ir_product: dict[str, Any] = _asx_product_unavailable(None)
    try:
        asx = acquire_asx_cash_futures(
            fetch_bytes,
            today=today,
            benchmark=benchmark_rate,
            cache_path=cache_path,
            as_of=as_of,
        )
        asx_url = asx.get("source_url")
        ib_product = asx["products"]["IB"]
        ir_product = asx["products"]["IR"]
    except Exception as exc:
        err = str(exc)
        ib_product = _asx_product_unavailable(err)
        ir_product = _asx_product_unavailable(err)

    au_block: dict[str, Any] = {
        "contracts_1m": list(ib_product.get("contracts") or []),
        "contracts_3m": list(ir_product.get("contracts") or []),
        "listed_contracts_3m": list(ir_product.get("raw_contracts") or []),
        **_asx_contracts_meta(ib_product, "1m"),
        **_asx_contracts_meta(ir_product, "3m"),
        "method": (
            "RBA F1 AONIA/OIS/bank-bill cash context; ASX IB is 30-day interbank cash "
            "(monthly average AONIA), cash settled; ASX IR is 90-day bank bills (3m BBSW), "
            "cash settled and not an overnight future; RBA meeting odds use IB only, not IR"
        ),
    }
    if f1 is not None:
        au_block["benchmark"] = f1["benchmark"]
        au_block["ois"] = f1["ois"]
        au_block["bank_bills"] = f1["bank_bills"]
        au_block["bank_bill_minus_ois"] = f1["bank_bill_minus_ois"]
    if f1_error:
        au_block["f1_error"] = f1_error
    if ib_product.get("error"):
        au_block["ib_error"] = str(ib_product["error"])
    if ir_product.get("error"):
        au_block["ir_error"] = str(ir_product["error"])

    cash_basis = None
    if isinstance(f1, dict):
        basis_map = f1.get("bank_bill_minus_ois")
        if isinstance(basis_map, dict):
            cash_basis = basis_map.get("3m")
    au_block["bbsw_ois_basis"] = bbsw_ois_basis_evidence(
        cash_basis=cash_basis if isinstance(cash_basis, dict) else None,
        ir_product=ir_product,
        ib_product=ib_product,
    )
    au_block["terminal"] = _terminal_summary(au_block.get("contracts_1m") or [])

    failures: list[str] = []
    if f1_error:
        failures.append(f1_error)
    if ib_product.get("status") not in ("ok", None):
        if ib_product.get("error"):
            failures.append(str(ib_product["error"]))
        elif ib_product.get("status") == "unavailable":
            failures.append("ASX IB unavailable")
        elif ib_product.get("freshness") == "stale":
            failures.append("ASX IB settlements are stale")
    if ir_product.get("status") == "unavailable" and ir_product.get("error"):
        failures.append(str(ir_product["error"]))

    has_f1_benchmark = f1 is not None and benchmark_rate is not None
    ib_ok = (
        ib_product.get("status") == "ok"
        and ib_product.get("freshness") == "current"
        and bool(au_block.get("contracts_1m"))
    )
    has_usable = has_f1_benchmark or au_block.get("contracts_1m") or au_block.get("contracts_3m")

    if has_f1_benchmark and ib_ok:
        au_status = "ok"
    elif has_usable:
        au_status = "partial"
        au_block["error"] = "; ".join(failures) if failures else "AU policy path partially available"
    else:
        au_status = "unavailable"
        au_block["error"] = "; ".join(failures) if failures else "AU policy path unavailable"

    au_block["status"] = au_status
    countries["AU"] = au_block

    path_url = ib_product.get("source_url") or asx_url or ASX_IR_HISTORY
    sources["AU_policy"] = {
        "status": au_status,
        "benchmark_url": RBA_F1_PAGE,
        "path_url": path_url,
        "tradable_curve_url": ir_product.get("source_url") or asx_url or path_url,
        "settlement_history_url": ASX_IR_HISTORY,
        "ib_status": ib_product.get("status"),
        "ir_status": ir_product.get("status"),
        "ib_as_of": ib_product.get("as_of"),
        "ir_as_of": ir_product.get("as_of"),
    }
    if au_status != "ok" and au_block.get("error"):
        sources["AU_policy"]["error"] = au_block["error"]

    try:
        from scripts.euro_area_rates_data import merge_esr_into_ea_policy_path

        elapsed = time.monotonic() - ea_started_monotonic
        try:
            ea = join_ea_benchmark(ea_future, elapsed=elapsed)
        finally:
            ea_executor.shutdown(wait=False)

        ea = merge_esr_into_ea_policy_path(ea, esr_block=esr_block)
        countries["EA"] = ea
        sources["EA_policy"] = {
            "status": ea.get("status"),
            **(ea.get("sources") or {}),
            **({"error": ea.get("error")} if ea.get("status") == "unavailable" else {}),
        }
        if ea.get("esr_source_url"):
            sources["EA_policy"]["esr_curve_url"] = ea.get("esr_source_url")
    except Exception as exc:
        countries["EA"] = {"status": "unavailable", "error": str(exc), "country": "EA"}
        sources["EA_policy"] = {"status": "unavailable", "error": str(exc)}

    try:
        from scripts.japan_rates_data import collect_jp_policy_path

        jp = collect_jp_policy_path(today, fetch_bytes=fetch_bytes)
        countries["JP"] = jp
        sources["JP_policy"] = {
            "status": jp.get("status"),
            **(jp.get("sources") or {}),
            **({"error": jp.get("error")} if jp.get("status") == "unavailable" else {}),
        }
    except Exception as exc:
        countries["JP"] = {"status": "unavailable", "error": str(exc), "country": "JP"}
        sources["JP_policy"] = {"status": "unavailable", "error": str(exc)}

    futures_basis: dict[str, Any] = {
        "version": 1,
        "status": "unavailable",
        "recommendation": None,
        "curves": {},
        "reason": "ZQ and EURIBOR basis were not attached",
    }
    try:
        from scripts.rates.stir_attach import attach_zq_euribor_and_basis

        futures_basis = attach_zq_euribor_and_basis(
            countries,
            today=today,
            fetch_bytes=fetch_bytes,
            store_path=short_rate_store,
            sr1_block=sr1_block,
            esr_block=esr_block,
        )
    except Exception as exc:
        futures_basis = {
            "version": 1,
            "status": "unavailable",
            "recommendation": None,
            "curves": {},
            "reason": f"ZQ/EURIBOR attach failed: {exc}",
        }
        us_existing = countries.get("US")
        if isinstance(us_existing, dict) and "contracts_zq" not in us_existing:
            us_existing["contracts_zq"] = []
            us_existing["zq_status"] = "unavailable"
            us_existing["zq_freshness"] = "unavailable"
            us_existing["zq_error"] = str(exc)
        ea_existing = countries.get("EA")
        if isinstance(ea_existing, dict) and "euribor_status" not in ea_existing:
            ea_existing["contracts_euribor"] = []
            ea_existing["euribor_status"] = "unavailable"
            ea_existing["euribor_error"] = str(exc)

    from scripts.country_registry import required_preflight_countries

    required = required_preflight_countries()
    req_statuses = [(countries.get(c) or {}).get("status") for c in required]
    status = (
        "ok"
        if req_statuses and all(x == "ok" for x in req_statuses)
        else "partial"
        if any(x == "ok" for x in req_statuses)
        else "unavailable"
    )
    return {
        "status": status,
        "countries": countries,
        "sources": sources,
        "futures_basis": futures_basis,
        "method": {
            "model_calls": 0,
            "credentials_required": [],
            "purpose": "policy expectations context before sovereign-curve/RV trade construction",
        },
    }


def build_tradable_rate_curves(policy_paths: dict[str, Any]) -> dict[str, Any]:
    """Select the three curve families the paper traders can actually trade.

    Policy-path instruments remain context. This block is the rates trading universe:
    USD = CME SR3, CAD = MX CRA, AUD overnight = ASX IB, AUD 90-day bank bills = ASX IR.
    AONIA stays the AU preflight curve. BBSW is an additional curve.
    """
    countries = policy_paths.get("countries") or {}
    sources = policy_paths.get("sources") or {}
    specs = {
        "SOFR": ("US", "contracts_3m", "CME Three-Month SOFR futures", "SR3", 3, sources.get("US_policy", {}).get("tradable_curve_url")),
        "CORRA": ("CA", "contracts_3m", "Montréal Exchange Three-Month CORRA futures", "CRA", 3, sources.get("CA_policy", {}).get("path_url")),
        "AONIA": ("AU", "contracts_1m", "ASX 30-Day Interbank Cash Rate futures", "IB", 1, sources.get("AU_policy", {}).get("path_url")),
    }
    curves: dict[str, Any] = {}
    for curve_id, (country, family, instrument, product_code, period_months, source_url) in specs.items():
        block = countries.get(country) or {}
        rows = block.get(family) if block.get("status") in {"ok", "partial"} else None
        if not isinstance(rows, list) or not rows:
            strip_error = f"{curve_id} tradable futures strip unavailable"
            if curve_id == "SOFR":
                sr3_error = block.get("sr3_error")
                if sr3_error:
                    strip_error = str(sr3_error)
            curves[curve_id] = {
                "status": "unavailable",
                "country": country,
                "error": strip_error,
            }
            continue
        if curve_id == "SOFR" and block.get("sr3_freshness") == "stale":
            retained_as_of = None
            if isinstance(rows[0], dict):
                retained_as_of = rows[0].get("as_of") or rows[0].get("observation_date")
            curves[curve_id] = {
                "status": "stale",
                "country": country,
                "benchmark": block.get("benchmark"),
                "instrument": instrument,
                "product_code": product_code,
                "contract_period_months": period_months,
                "contracts": rows,
                "source_url": source_url,
                "mark_convention": "implied_rate = 100 - futures price",
                "as_of": retained_as_of,
                "error": str(block.get("sr3_error") or "retained SR3 marks; fetch failed"),
            }
            continue
        curve_block: dict[str, Any] = {
            "status": "ok",
            "country": country,
            "benchmark": block.get("benchmark"),
            "instrument": instrument,
            "product_code": product_code,
            "contract_period_months": period_months,
            "contracts": rows,
            "source_url": source_url,
            "mark_convention": "implied_rate = 100 - futures price",
        }
        if curve_id == "CORRA":
            curve_block["as_of"] = block.get("contracts_as_of")
            curve_block["provenance"] = block.get("contracts_source")
            curve_block["freshness"] = block.get("contracts_freshness")
            if block.get("contracts_freshness") == "unverified":
                curve_block.update(
                    status="unavailable", contracts=[], execution_eligible=False,
                    error=block.get("error") or "MX expectations-page prices have no verified trade date",
                )
            elif block.get("contracts_freshness") == "stale":
                curve_block.update(
                    status="stale", execution_eligible=False,
                    error=block.get("error") or "MX CORRA settlements are stale",
                )
        if curve_id == "AONIA" and country == "AU":
            ib_status = block.get("contracts_1m_status")
            curve_block["as_of"] = block.get("contracts_1m_as_of")
            curve_block["freshness"] = block.get("contracts_1m_freshness")
            curve_block["provenance"] = block.get("contracts_1m_provenance")
            execution_eligible = block.get("contracts_1m_execution_eligible")
            if execution_eligible is not None:
                curve_block["execution_eligible"] = bool(execution_eligible)
            if ib_status == "stale":
                curve_block["status"] = "stale"
                curve_block["execution_eligible"] = False
                curve_block["error"] = (
                    block.get("contracts_1m_error")
                    or "ASX IB settlements are stale; not today's execution price"
                )
            elif ib_status == "unavailable":
                curves[curve_id] = {
                    "status": "unavailable",
                    "country": country,
                    "error": block.get("contracts_1m_error") or "AONIA IB tradable strip unavailable",
                }
                continue
            elif ib_status == "ok" and block.get("contracts_1m_freshness") == "stale":
                curve_block["status"] = "stale"
                curve_block["execution_eligible"] = False
                curve_block["error"] = (
                    "ASX IB settlements are stale; not today's execution price"
                )
        if curve_id == "SOFR":
            missing_targets = [
                maturity
                for maturity in _SR3_TARGET_MATURITIES
                if not any(str(row.get("expiry") or "") == maturity for row in rows)
            ]
            if missing_targets:
                curve_block["missing_target_maturities"] = missing_targets
        curves[curve_id] = curve_block

    au = countries.get("AU") or {}
    ir_rows = au.get("contracts_3m") if au.get("status") in {"ok", "partial"} else None
    if not isinstance(ir_rows, list):
        ir_rows = []
    listed_ir = au.get("listed_contracts_3m") if isinstance(au.get("listed_contracts_3m"), list) else ir_rows
    ir_status = au.get("contracts_3m_status")
    ir_source = (sources.get("AU_policy") or {}).get("tradable_curve_url") or (sources.get("AU_policy") or {}).get("path_url")
    bbsw_block: dict[str, Any] = {
        "country": "AU",
        "benchmark": {
            "name": "BBSW_3M",
            "note": (
                "Canonical mark is 100 minus ASX IR settlement (90-day BBSW), "
                "not RBA F1 AONIA or IB monthly interbank cash"
            ),
        },
        "instrument": "ASX 90-Day Bank Bill futures",
        "product_code": "IR",
        "contract_period_months": 3,
        "contracts": ir_rows,
        "listed_contracts": listed_ir,
        "source_url": ir_source,
        "provenance": au.get("contracts_3m_provenance"),
        "freshness": au.get("contracts_3m_freshness"),
        "as_of": au.get("contracts_3m_as_of"),
        "execution_eligible": au.get("contracts_3m_execution_eligible"),
        "valuation": (
            "P = 1_000_000 * 365 / (365 + yield * 90/100), yield = 100 - futures index, "
            "cent-rounded; variable AUD per bp; not fixed 25 and not IB 24.66"
        ),
        "mark_convention": (
            "implied_rate = 100 - IR settlement (90-day BBSW); cash-settled bill price "
            "with variable cent-rounded tick value per contract yield"
        ),
    }
    if ir_status == "ok" and ir_rows:
        bbsw_block["status"] = "ok"
        if au.get("contracts_3m_execution_eligible") is False:
            bbsw_block["execution_eligible"] = False
    elif ir_status == "stale" and ir_rows:
        bbsw_block["status"] = "stale"
        bbsw_block["execution_eligible"] = False
        bbsw_block["error"] = (
            au.get("contracts_3m_error")
            or "ASX IR settlements are stale; not today's execution price"
        )
    else:
        bbsw_block["status"] = "unavailable"
        bbsw_block["contracts"] = ir_rows
        bbsw_block["error"] = (
            au.get("contracts_3m_error")
            or au.get("ir_error")
            or "BBSW IR tradable strip unavailable"
        )
    curves["BBSW"] = bbsw_block

    ea = countries.get("EA") or {}
    esr_rows = ea.get("contracts_3m") if isinstance(ea.get("contracts_3m"), list) else []
    esr_fresh = str(ea.get("esr_freshness") or "")
    esr_as_of = ea.get("futures_as_of")
    esr_error = ea.get("esr_error")
    esr_url = ea.get("esr_source_url") or (ea.get("sources") or {}).get("esr_curve_url")
    mark_kind = ea.get("mark_kind")

    estr_status = "unavailable"
    estr_error: str | None = None
    if esr_fresh == "fresh" and esr_rows:
        verified_official = mark_kind == "official_settlement" and any(
            row.get("trade_date_verified") is True for row in esr_rows if isinstance(row, dict)
        )
        delayed_ok = mark_kind == "delayed_quote" and any(
            row.get("trade_date_verified") is True for row in esr_rows if isinstance(row, dict)
        )
        if verified_official or delayed_ok:
            estr_status = "ok"
        else:
            estr_status = "unavailable"
            estr_error = "ESR strip lacks verified official settlement for tradable curve"
    elif esr_fresh == "stale" and esr_rows:
        estr_status = "stale"
        estr_error = (
            f"retained CME ESR marks from {esr_as_of or 'prior session'}; "
            f"fetch failed: {esr_error or 'unknown'}"
        )

    if estr_status == "unavailable" and not estr_error:
        estr_error = esr_error or "CME ESR settlements unavailable; FST3 is not the mark"

    curves["ESTR"] = {
        "status": estr_status,
        "country": "EA",
        "benchmark": ea.get("benchmark"),
        "instrument": "CME Three-Month €STR futures",
        "product_code": "ESR",
        "contract_period_months": 3,
        "contracts": esr_rows if esr_rows else [],
        "source_url": esr_url,
        "mark_convention": (
            "implied_rate = 100 - price; named-month starts the reference quarter "
            "(CME Rulebook Ch.480)"
        ),
        "paper_trading": "observe_only",
        "as_of": esr_as_of,
        "mark_kind": mark_kind,
        "error": estr_error,
    }

    jp = countries.get("JP") or {}
    jp_tradable = jp.get("tradable_curve") if isinstance(jp.get("tradable_curve"), dict) else {}
    jp_rows = jp_tradable.get("contracts") if jp_tradable.get("status") == "ok" else None
    if isinstance(jp_rows, list) and jp_rows:
        curves["TONA"] = {
            "status": "ok",
            "country": "JP",
            "benchmark": jp.get("benchmark"),
            "instrument": jp_tradable.get("instrument") or "OSE 3-Month TONA Futures",
            "product_code": jp_tradable.get("product_code") or "TOA3M",
            "contract_period_months": jp_tradable.get("contract_period_months") or 3,
            "contracts": jp_rows,
            "source_url": (jp.get("sources") or {}).get("futures_settlement_url"),
            "mark_convention": jp_tradable.get("mark_convention") or "implied_rate = 100 - settlement price",
        }
    else:
        curves["TONA"] = {
            "status": "unavailable",
            "country": "JP",
            "error": (jp_tradable.get("error") if jp_tradable else None)
            or "TONA tradable curve unavailable",
            "benchmark": jp.get("benchmark"),
            "instrument": "OSE 3-Month TONA Futures",
            "product_code": "TOA3M",
            "contract_period_months": 3,
            "contracts": [],
            "mark_convention": "implied_rate = 100 - settlement price",
        }

    us_zq = countries.get("US") if isinstance(countries.get("US"), dict) else {}
    zq_rows = us_zq.get("contracts_zq") if isinstance(us_zq.get("contracts_zq"), list) else []
    zq_fresh = str(us_zq.get("zq_freshness") or "unavailable")
    zq_mark = us_zq.get("zq_mark_kind")
    zq_verified = us_zq.get("zq_trade_date_verified") is True
    zq_source = us_zq.get("zq_source_url")
    effr_common = {
        "country": "US",
        "instrument": "CME 30-Day Federal Funds futures",
        "product_code": "ZQ",
        "contract_period_months": 1,
        "contracts": zq_rows,
        "source_url": zq_source,
        "as_of": us_zq.get("zq_as_of"),
        "freshness": zq_fresh,
        "mark_kind": zq_mark,
        "mark_convention": "implied_rate = 100 - ZQ settlement; settlement is the monthly average EFFR",
        "paper_trading": "catalog_when_official_fresh",
    }
    official_fresh = (
        zq_fresh == "fresh"
        and zq_mark == "official_settlement"
        and zq_verified
        and bool(zq_rows)
    )
    if official_fresh:
        curves["EFFR"] = {
            **effr_common,
            "status": "ok",
            "execution_eligible": True,
        }
    elif zq_rows and zq_fresh == "stale":
        curves["EFFR"] = {
            **effr_common,
            "status": "stale",
            "execution_eligible": False,
            "error": str(us_zq.get("zq_error") or "ZQ strip is stale or not an official settlement"),
        }
    else:
        curves["EFFR"] = {
            **effr_common,
            "status": "unavailable",
            "contracts": zq_rows,
            "execution_eligible": False,
            "error": str(us_zq.get("zq_error") or "CME ZQ strip unavailable"),
        }

    from scripts.country_registry import required_tradable_curve_ids

    required = required_tradable_curve_ids()
    req_statuses = [(curves.get(curve_id) or {}).get("status") for curve_id in required]
    status = (
        "ok"
        if req_statuses and all(x == "ok" for x in req_statuses)
        else "partial"
        if any(x == "ok" for x in req_statuses)
        else "unavailable"
    )
    return {
        "status": status,
        "curves": curves,
        "method": {
            "model_calls": 0,
            "credentials_required": [],
            "purpose": "tradable paper rates curves; curve family is locked at trade entry and used until close",
        },
    }


def validate_tradable_rate_curves(payload: dict[str, Any]) -> None:
    if payload.get("status") not in {"ok", "partial", "unavailable"}:
        raise ValueError("tradable_rate_curves invalid status")
    if payload.get("method", {}).get("model_calls") != 0:
        raise ValueError("tradable_rate_curves must use zero model calls")
    curves = payload.get("curves") or {}
    required = {"SOFR", "CORRA", "AONIA"}
    if not required.issubset(set(curves)):
        raise ValueError("tradable_rate_curves must contain SOFR, CORRA and AONIA")
    for curve_id, block in curves.items():
        status = block.get("status")
        if status == "unavailable":
            if not block.get("error"):
                raise ValueError(f"{curve_id} unavailable without error")
            continue
        if status == "stale":
            rows = block.get("contracts")
            if not isinstance(rows, list) or not rows:
                raise ValueError(f"{curve_id} stale without retained contracts")
            if not block.get("error"):
                raise ValueError(f"{curve_id} stale without error")
        rows = block.get("contracts")
        if status == "ok" and (not isinstance(rows, list) or not rows):
            raise ValueError(f"{curve_id} has no contracts")
        for row in rows:
            implied = _num(row.get("implied_rate"))
            if implied is None or not -2.0 < implied < 25.0:
                raise ValueError(f"{curve_id} implausible implied rate {implied}")


def validate_policy_paths(payload: dict[str, Any]) -> None:
    if payload.get("status") not in {"ok", "partial", "unavailable"}:
        raise ValueError("policy_paths invalid status")
    if payload.get("method", {}).get("model_calls") != 0:
        raise ValueError("policy_paths must use zero model calls")
    if payload.get("method", {}).get("credentials_required") not in ([], None):
        raise ValueError("policy_paths must not require credentials")
    countries = payload.get("countries") or {}
    if not {"US", "CA", "AU"}.issubset(set(countries)):
        raise ValueError("policy_paths must contain US, CA and AU")
    for country, block in countries.items():
        if block.get("status") == "unavailable":
            if not block.get("error"):
                raise ValueError(f"{country} unavailable policy path missing error")
            continue
        if block.get("status") not in {"ok", "partial"}:
            raise ValueError(f"{country} invalid policy path status")
        benchmark = block.get("benchmark") or {}
        rate = _num(benchmark.get("rate"))
        if block.get("status") == "ok":
            if rate is None or not -2.0 < rate < 25.0:
                raise ValueError(f"{country} implausible overnight benchmark {rate}")
        elif rate is not None and not -2.0 < rate < 25.0:
            raise ValueError(f"{country} implausible overnight benchmark {rate}")
        if country in {"US", "CA", "AU"}:
            contracts = list(block.get("contracts_1m") or []) + list(block.get("contracts_3m") or [])
            if block.get("status") == "ok" and not contracts:
                raise ValueError(f"{country} available policy path has no futures contracts")
            if block.get("status") == "partial" and not (
                block.get("error")
                or block.get("sr1_error")
                or block.get("sr3_error")
                or block.get("f1_error")
                or block.get("ib_error")
                or block.get("ir_error")
            ):
                raise ValueError(f"{country} partial policy path missing error")
            for row in contracts:
                implied = _num(row.get("implied_rate"))
                if implied is None or not -2.0 < implied < 25.0:
                    raise ValueError(f"{country} implausible implied policy rate {implied}")
        elif country == "JP" and block.get("status") == "ok":
            contracts = block.get("contracts_3m") or []
            if not contracts:
                raise ValueError("JP available policy path has no TONA futures contracts")
            for row in contracts:
                implied = _num(row.get("implied_rate"))
                if implied is None or not -2.0 < implied < 25.0:
                    raise ValueError(f"JP implausible implied policy rate {implied}")
