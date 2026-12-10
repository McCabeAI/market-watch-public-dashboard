"""Validate and parse official rounded CPI MoM tables for approximate fill."""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser

_ROUNDED_MOM = re.compile(r"^-?\d+\.\d$")
_RATE_TOKEN = re.compile(r"^-?\d+(\.\d)?$")
_FOOTNOTE_PAREN = re.compile(r"\([^)]*\)")
_FOOTNOTE_BRACKET = re.compile(r"\([\u3010][^)]*[\u3011]\)")

BLS_CPI_SA_TABLE_URL = "https://www.bls.gov/news.release/cpi.t01.htm"
BLS_CPI_NSA_TABLE_URL = "https://www.bls.gov/news.release/cpi.t02.htm"


def _normalize_label(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


def _strip_footnotes(label: str) -> str:
    cleaned = str(label or "")
    cleaned = _FOOTNOTE_BRACKET.sub("", cleaned)
    cleaned = _FOOTNOTE_PAREN.sub("", cleaned)
    return " ".join(cleaned.split())


def _release_month_triplet(release: str) -> tuple[str, str, str]:
    from scripts.core_pce_release.history import shift_month

    anchor = shift_month(release, -1)
    return shift_month(anchor, -1), anchor, release


def _months_from_header_cells(headers: list[str], release: str) -> list[str] | None:
    from scripts.core_pce_release.history import shift_month

    anchor = shift_month(release, -1)
    target_year = int(release[:4])
    target_month = int(release[5:7])
    prior_year = int(anchor[:4])
    prior_month = int(anchor[5:7])
    m2_year = prior_year if prior_month > 1 else prior_year - 1
    m2_month = prior_month - 1 if prior_month > 1 else 12
    month_names = {
        "jan": 1,
        "january": 1,
        "feb": 2,
        "february": 2,
        "mar": 3,
        "march": 3,
        "apr": 4,
        "april": 4,
        "may": 5,
        "jun": 6,
        "june": 6,
        "jul": 7,
        "july": 7,
        "aug": 8,
        "august": 8,
        "sep": 9,
        "sept": 9,
        "september": 9,
        "oct": 10,
        "october": 10,
        "nov": 11,
        "november": 11,
        "dec": 12,
        "december": 12,
    }
    mapped: list[str | None] = []
    for raw in headers:
        text = html_lib.unescape(str(raw or "")).strip()
        if not text or "%" in text.lower() or "importance" in text.casefold():
            mapped.append(None)
            continue
        low = text.casefold()
        month = None
        year = None
        for name, number in month_names.items():
            if name in low:
                month = number
                break
        for token in re.findall(r"\d{4}", text):
            year = int(token)
        if month is None:
            mapped.append(None)
            continue
        if year is None:
            if month == target_month:
                year = target_year
            elif month == prior_month:
                year = prior_year
            elif month == m2_month:
                year = m2_year
            else:
                mapped.append(None)
                continue
        mapped.append(f"{year:04d}-{month:02d}")
    wanted = _release_month_triplet(release)
    if not all(period in mapped for period in wanted):
        return None
    indices = [mapped.index(period) for period in wanted]
    if len(set(indices)) != 3:
        return None
    return indices


class _SimpleTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._current_table: list[list[str]] | None = None
        self._current_row: list[str] | None = None
        self._cell_parts: list[str] = []
        self.caption = ""
        self._in_caption = False

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        attrs_map = dict(attrs)
        if tag == "table":
            self._in_table = True
            self._current_table = []
            self.caption = ""
        elif tag == "caption" and self._in_table:
            self._in_caption = True
        elif tag == "tr" and self._in_table:
            self._in_row = True
            self._current_row = []
        elif tag in {"td", "th"} and self._in_row:
            self._in_cell = True
            self._cell_parts = []
        if tag == "table" and attrs_map.get("data-seasonal-basis"):
            self.caption = str(attrs_map["data-seasonal-basis"])

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag == "caption":
            self._in_caption = False
        elif tag in {"td", "th"} and self._in_cell and self._current_row is not None:
            text = " ".join(self._cell_parts).strip()
            self._current_row.append(text)
            self._in_cell = False
            self._cell_parts = []
        elif tag == "tr" and self._in_row and self._current_table is not None and self._current_row is not None:
            if any(cell.strip() for cell in self._current_row):
                self._current_table.append(self._current_row)
            self._in_row = False
            self._current_row = None
        elif tag == "table" and self._in_table:
            if self._current_table:
                self.tables.append(self._current_table)
            self._in_table = False
            self._current_table = None

    def handle_data(self, data):  # noqa: ANN001
        if self._in_caption:
            self.caption += str(data)
        if self._in_cell:
            self._cell_parts.append(str(data))


def _pipe_row_tuple(line: str, release: str) -> tuple[str, dict[str, str]] | None:
    if "|" not in line:
        return None
    parts = [part.strip() for part in line.split("|")]
    if len(parts) < 4:
        return None
    label = _strip_footnotes(parts[0])
    if not label:
        return None
    rates: list[str] = []
    for token in parts[2:]:
        if token in {"", "-"}:
            continue
        if _RATE_TOKEN.fullmatch(token):
            rates.append(token)
    if len(rates) < 3:
        return None
    last_three = rates[-3:]
    m2, m1, m0 = _release_month_triplet(release)
    moms = {m2: last_three[0], m1: last_three[1], m0: last_three[2]}
    return label, moms


def _detect_seasonal_basis(text: str) -> str | None:
    low = text.casefold()
    if "not seasonally adjusted" in low or "data-seasonal-basis=\"nsa\"" in low:
        return "NSA"
    if "seasonally adjusted" in low and "not seasonally adjusted" not in low:
        return "SA"
    if "data-seasonal-basis=\"sa\"" in low:
        return "SA"
    return None


def parse_official_bls_percent_table(
    content: str | bytes,
    *,
    release: str,
    seasonal_basis: str,
) -> dict:
    """Parse BLS CPI release percent-change rows for one seasonal basis."""
    if isinstance(content, bytes):
        text = content.decode("utf-8", errors="replace")
    else:
        text = str(content)
    basis = seasonal_basis.upper()
    if basis not in {"SA", "NSA"}:
        return {
            "release": release,
            "seasonal_basis": seasonal_basis,
            "rows": [],
            "status": "official_table_unparsed",
            "reason": "seasonal_mismatch",
        }
    labeled: list[tuple[str, dict[str, str]]] = []
    if "|" in text and "<table" not in text.casefold():
        for line in text.splitlines():
            parsed = _pipe_row_tuple(line, release)
            if parsed is not None:
                labeled.append(parsed)
    elif "<table" in text.casefold():
        parser = _SimpleTableParser()
        parser.feed(text)
        detected = _detect_seasonal_basis(text) or _detect_seasonal_basis(parser.caption)
        if detected and detected != basis:
            return {
                "release": release,
                "seasonal_basis": basis,
                "rows": [],
                "status": "official_table_unparsed",
                "reason": "seasonal_mismatch",
            }
        for table in parser.tables:
            if not table:
                continue
            header = table[0]
            header_indices = _months_from_header_cells(header[1:], release)
            if header_indices is None:
                continue
            m2, m1, m0 = _release_month_triplet(release)
            for body_row in table[1:]:
                if not body_row:
                    continue
                label = _strip_footnotes(body_row[0])
                if not label:
                    continue
                cells = body_row[1:]
                try:
                    moms = {
                        m2: cells[header_indices[0]].strip(),
                        m1: cells[header_indices[1]].strip(),
                        m0: cells[header_indices[2]].strip(),
                    }
                except IndexError:
                    continue
                if any(v in {"", "-"} or not _RATE_TOKEN.fullmatch(v) for v in moms.values()):
                    continue
                labeled.append((label, moms))
            if labeled:
                break
    else:
        for line in text.splitlines():
            parsed = _pipe_row_tuple(line, release)
            if parsed is not None:
                labeled.append(parsed)

    if not labeled:
        return {
            "release": release,
            "seasonal_basis": basis,
            "rows": [],
            "status": "official_table_unparsed",
            "reason": "no_rows",
        }

    rows = [
        {
            "label": label,
            "mom_percent": moms[release],
            "moms_by_period": dict(moms),
        }
        for label, moms in labeled
    ]
    return {
        "release": release,
        "seasonal_basis": basis,
        "rows": rows,
        "status": "ok",
        "reason": None,
    }


def parse_bls_table2_fixture_rows(raw_rows: dict[str, str], *, release: str) -> dict:
    body = "\n".join(str(value) for value in raw_rows.values())
    return parse_official_bls_percent_table(body, release=release, seasonal_basis="NSA")


def sa_table_document_for_validator(parsed_table: dict) -> dict | None:
    if not parsed_table or parsed_table.get("status") != "ok":
        return None
    return {
        "release": parsed_table.get("release"),
        "seasonal_basis": "SA",
        "rows": [
            {"label": row["label"], "mom_percent": row["mom_percent"], "series_id": row.get("series_id", "")}
            for row in parsed_table.get("rows") or []
            if row.get("series_id")
        ],
    }


def validate_official_rounded_table(
    document: dict,
    *,
    release: str,
    expected_seasonal: str,
    expected_labels_by_series: dict[str, str],
) -> dict:
    if document.get("release") != release:
        return {"accepted": {}, "rejected": [{"reason": "month_mismatch"}], "table_reason": "month_mismatch"}
    if document.get("seasonal_basis") != expected_seasonal:
        return {
            "accepted": {},
            "rejected": [{"reason": "seasonal_mismatch"}],
            "table_reason": "seasonal_mismatch",
        }

    accepted: dict[str, str] = {}
    rejected: list[dict] = []
    for row in document.get("rows") or []:
        series_id = str(row.get("series_id") or "")
        label = str(row.get("label") or "")
        mom = str(row.get("mom_percent") or "")
        if series_id not in expected_labels_by_series:
            rejected.append({"series_id": series_id, "reason": "identity_mismatch"})
            continue
        expected_label = _normalize_label(expected_labels_by_series[series_id])
        if _normalize_label(label) != expected_label:
            rejected.append({"series_id": series_id, "reason": "identity_mismatch"})
            continue
        if not _ROUNDED_MOM.fullmatch(mom.strip()):
            rejected.append({"series_id": series_id, "reason": "non_rounded"})
            continue
        accepted[series_id] = mom.strip()

    return {"accepted": accepted, "rejected": rejected, "table_reason": None}


def attach_sa_series_ids(parsed_table: dict, labels_by_series: dict[str, str]) -> dict:
    """Map registry item_name labels onto parsed SA rows and return validator document."""
    if parsed_table.get("status") != "ok":
        return parsed_table
    by_label = {_normalize_label(label): series_id for series_id, label in labels_by_series.items()}
    rows: list[dict] = []
    for row in parsed_table.get("rows") or []:
        series_id = by_label.get(_normalize_label(row.get("label") or ""))
        if not series_id:
            continue
        rows.append(
            {
                "series_id": series_id,
                "label": labels_by_series[series_id],
                "mom_percent": row["mom_percent"],
            }
        )
    document = {
        "release": parsed_table.get("release"),
        "seasonal_basis": "SA",
        "rows": rows,
    }
    return document