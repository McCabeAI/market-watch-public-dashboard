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


_MONTH_NAMES = {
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
_CAPTION_MONTH = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{4})\b",
    re.IGNORECASE,
)
_MONTH_YEAR = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s*(\d{4})\b",
    re.IGNORECASE,
)
_FOOTNOTE_LINK = re.compile(r"cpipress\d+\.f\.(\d+)", re.IGNORECASE)
_MAIN_TABLE = re.compile(r'<table[^>]*\bid="(cpipress\d+)"', re.IGNORECASE)


def _caption_release_month(caption: str) -> str | None:
    match = _CAPTION_MONTH.search(str(caption or ""))
    if not match:
        return None
    month = _MONTH_NAMES.get(match.group(1).casefold())
    if month is None:
        return None
    return f"{int(match.group(2)):04d}-{month:02d}"


def _month_year_token(text: str) -> tuple[int, int] | None:
    match = _MONTH_YEAR.search(str(text or ""))
    if not match:
        return None
    month = _MONTH_NAMES.get(match.group(1).casefold().rstrip("."))
    if month is None:
        return None
    return int(match.group(2)), month


def _period_code(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _shift_month_code(period: str, delta: int) -> str:
    from scripts.core_pce_release.history import shift_month

    return shift_month(period, delta)


def _months_apart(start: tuple[int, int], end: tuple[int, int]) -> int:
    return (end[0] - start[0]) * 12 + (end[1] - start[1])


def _classify_period_header(text: str) -> dict | None:
    raw = html_lib.unescape(str(text or ""))
    raw = " ".join(raw.split())
    pairs = [_month_year_token(part) for part in re.split(r"\s*-\s*", raw)]
    pairs = [p for p in pairs if p is not None]
    if len(pairs) == 1:
        year, month = pairs[0]
        return {"kind": "index", "end": _period_code(year, month)}
    if len(pairs) != 2:
        return None
    span = _months_apart(pairs[0], pairs[1])
    end = _period_code(pairs[1][0], pairs[1][1])
    start = _period_code(pairs[0][0], pairs[0][1])
    if span == 0:
        return {"kind": "index", "end": end}
    if span == 1:
        return {"kind": "mom", "start": start, "end": end}
    if 11 <= span <= 13:
        return {"kind": "yoy", "start": start, "end": end}
    return {"kind": "ambiguous"}


def _group_kind_from_label(text: str) -> str | None:
    low = " ".join(html_lib.unescape(text or "").casefold().split())
    if "relative" in low and "importance" in low:
        return "relative_importance"
    if "unadjusted indexes" in low or "unadjusted index" in low:
        return "unadjusted_index"
    if "unadjusted percent" in low:
        return "unadjusted_percent"
    if "seasonally adjusted percent" in low:
        return "seasonally_adjusted_percent"
    if low.startswith("expenditure category"):
        return "label"
    return None


def _normalize_rate_token(raw: str) -> str | None:
    token = html_lib.unescape(str(raw or "")).strip()
    if token in {"", "-"}:
        return None
    if not _RATE_TOKEN.fullmatch(token):
        return None
    if "." not in token:
        token = f"{token}.0"
    return token


def _label_footnote_ids(label_html: str) -> set[int]:
    footnotes: set[int] = set()
    for match in _FOOTNOTE_LINK.finditer(str(label_html or "")):
        footnotes.add(int(match.group(1)))
    return footnotes


class _BlsCpiHtmlExtractor(HTMLParser):
    """Extract one BLS CPI release table (cpipressN) with header ids and row footnotes."""

    def __init__(self) -> None:
        super().__init__()
        self.caption = ""
        self.table_id = ""
        self._capture = False
        self._in_caption = False
        self._in_thead = False
        self._in_tbody = False
        self._in_row = False
        self._in_cell = False
        self._cell_tag = ""
        self._cell_attrs: dict[str, str] = {}
        self._cell_html_parts: list[str] = []
        self._cell_text_parts: list[str] = []
        self._current_row: dict | None = None
        self.header_rows: list[list[dict]] = []
        self.body_rows: list[dict] = []
        self._header_row: list[dict] | None = None

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        attrs_map = {k: v for k, v in attrs}
        if tag == "table":
            table_id = str(attrs_map.get("id") or "")
            if table_id.lower().startswith("cpipress") and not self._capture:
                self._capture = True
                self.table_id = table_id
        if not self._capture:
            return
        if tag == "caption":
            self._in_caption = True
            self.caption = ""
        elif tag == "thead":
            self._in_thead = True
        elif tag == "tbody":
            self._in_tbody = True
        elif tag == "tr" and (self._in_thead or self._in_tbody):
            self._in_row = True
            if self._in_thead:
                self._header_row = []
            elif self._in_tbody:
                self._current_row = {"label_html": "", "label_text": "", "footnote_ids": set(), "cells": []}
        elif tag in {"td", "th"} and self._in_row:
            self._in_cell = True
            self._cell_tag = tag
            self._cell_attrs = attrs_map
            self._cell_html_parts = []
            self._cell_text_parts = []
        elif self._in_cell:
            attrs_text = "".join(
                f' {k}="{html_lib.escape(str(v or ""), quote=True)}"' for k, v in attrs_map.items()
            )
            self._cell_html_parts.append(f"<{tag}{attrs_text}>")

    def handle_endtag(self, tag):  # noqa: ANN001
        if not self._capture:
            return
        if tag == "caption":
            self._in_caption = False
        elif tag in {"td", "th"} and self._in_cell:
            html_frag = "".join(self._cell_html_parts)
            if self._cell_tag == "th" and self._in_tbody and self._current_row is not None:
                combined = html_frag + "".join(self._cell_text_parts)
                self._current_row["label_html"] = combined
                self._current_row["label_text"] = " ".join(self._cell_text_parts).strip()
                self._current_row["footnote_ids"] = _label_footnote_ids(combined)
            elif self._cell_tag == "td" and self._in_tbody and self._current_row is not None:
                self._current_row["cells"].append(
                    {
                        "headers": str(self._cell_attrs.get("headers") or ""),
                        "text": " ".join(self._cell_text_parts).strip(),
                    }
                )
            elif self._in_thead and self._header_row is not None:
                text = " ".join(self._cell_text_parts).strip()
                self._header_row.append(
                    {
                        "id": str(self._cell_attrs.get("id") or ""),
                        "headers": str(self._cell_attrs.get("headers") or ""),
                        "rowspan": int(self._cell_attrs.get("rowspan") or 1),
                        "colspan": int(self._cell_attrs.get("colspan") or 1),
                        "text": text,
                    }
                )
            self._in_cell = False
        elif tag == "tr" and self._in_row:
            if self._in_thead and self._header_row is not None:
                self.header_rows.append(self._header_row)
                self._header_row = None
            elif self._in_tbody and self._current_row is not None:
                if self._current_row.get("label_text"):
                    self.body_rows.append(self._current_row)
                self._current_row = None
            self._in_row = False
        elif tag == "thead":
            self._in_thead = False
        elif tag == "tbody":
            self._in_tbody = False
        elif tag == "table":
            self._capture = False

    def handle_data(self, data):  # noqa: ANN001
        if not self._capture:
            return
        if self._in_caption:
            self.caption += str(data)
        if self._in_cell:
            self._cell_text_parts.append(str(data))


def _header_layout_grid(header_rows: list[list[dict]]) -> list[list[dict | None]]:
    if not header_rows:
        return []
    width = sum(int(cell.get("colspan") or 1) for cell in header_rows[0])
    grid: list[list[dict | None]] = [[None] * width for _ in header_rows]
    for row_idx, row in enumerate(header_rows):
        col_idx = 0
        for cell in row:
            while col_idx < width and grid[row_idx][col_idx] is not None:
                col_idx += 1
            rowspan = int(cell.get("rowspan") or 1)
            colspan = int(cell.get("colspan") or 1)
            for down in range(rowspan):
                for across in range(colspan):
                    target_row = row_idx + down
                    while len(grid) <= target_row:
                        grid.append([None] * width)
                    grid[target_row][col_idx + across] = cell
            col_idx += colspan
    return grid


def _header_specs(header_rows: list[list[dict]]) -> dict[str, dict]:
    if not header_rows:
        return {}
    specs: dict[str, dict] = {}
    grid = _header_layout_grid(header_rows)
    for row in header_rows:
        for cell in row:
            cell_id = str(cell.get("id") or "")
            if not cell_id:
                continue
            kind = _group_kind_from_label(cell.get("text") or "")
            if kind:
                specs.setdefault(cell_id, {})["group_kind"] = kind
    leaf = header_rows[-1]
    top = grid[0] if grid else []
    for index, cell in enumerate(leaf):
        cell_id = str(cell.get("id") or "")
        if not cell_id:
            continue
        column_index = None
        for col_idx, occupied in enumerate(grid[-1]):
            if occupied is cell:
                column_index = col_idx
                break
        group_cell = top[column_index] if column_index is not None and column_index < len(top) else {}
        group_kind = _group_kind_from_label(group_cell.get("text") or "") or specs.get(cell_id, {}).get("group_kind")
        period = _classify_period_header(cell.get("text") or "")
        entry = specs.setdefault(cell_id, {})
        if group_kind:
            entry["group_kind"] = group_kind
        if period is None or period.get("kind") == "ambiguous":
            entry["period"] = period or {"kind": "ambiguous"}
        else:
            entry["period"] = period
    return specs


def _parse_rate_cells(row: dict, header_specs: dict[str, dict]) -> dict:
    unadjusted_moms: dict[str, str] = {}
    sa_moms: dict[str, str] = {}
    conflict = False
    for cell in row.get("cells") or []:
        header_ids = [token for token in str(cell.get("headers") or "").split() if token]
        period_id = next((hid for hid in header_ids if re.fullmatch(r"cpipress\d+-1-\d+", hid)), None)
        group_id = next((hid for hid in header_ids if re.fullmatch(r"cpipress\d+-0-\d+", hid)), None)
        spec = header_specs.get(period_id or "", {})
        group_kind = spec.get("group_kind")
        if group_id and group_id in header_specs and group_kind is None:
            group_kind = header_specs[group_id].get("group_kind")
        period = spec.get("period") or {}
        if group_kind in {"relative_importance", "unadjusted_index", "label"}:
            continue
        if period.get("kind") in {None, "ambiguous", "index", "yoy"}:
            continue
        rate = _normalize_rate_token(cell.get("text") or "")
        if rate is None:
            continue
        end = str(period.get("end") or "")
        if not end:
            continue
        if group_kind == "unadjusted_percent":
            prior = unadjusted_moms.get(end)
            if prior is not None and prior != rate:
                conflict = True
            else:
                unadjusted_moms[end] = rate
        elif group_kind == "seasonally_adjusted_percent":
            prior = sa_moms.get(end)
            if prior is not None and prior != rate:
                conflict = True
            else:
                sa_moms[end] = rate
    return {
        "unadjusted_moms": unadjusted_moms,
        "sa_moms": sa_moms,
        "conflict": conflict,
    }


def _finalize_row_label(label_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(label_text or ""))
    text = html_lib.unescape(text)
    return _strip_footnotes(" ".join(text.split()))


def _rows_conflict(existing: dict[str, str], new: dict[str, str]) -> bool:
    for period, rate in new.items():
        prior = existing.get(period)
        if prior is not None and prior != rate:
            return True
    return False


def _merge_row_maps(rows: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    rejected: set[str] = set()
    for row in rows:
        label = _normalize_label(row.get("label") or "")
        if not label or label in rejected:
            continue
        moms = {str(k): str(v) for k, v in (row.get("moms_by_period") or {}).items()}
        if label not in merged:
            merged[label] = {
                "label": row.get("label"),
                "mom_percent": row.get("mom_percent"),
                "moms_by_period": dict(moms),
            }
            continue
        current = merged[label]
        current_moms = current.setdefault("moms_by_period", {})
        mom_conflict = (
            row.get("mom_percent")
            and current.get("mom_percent")
            and current["mom_percent"] != row["mom_percent"]
        )
        if _rows_conflict(current_moms, moms) or mom_conflict:
            merged.pop(label, None)
            rejected.add(label)
            continue
        for period, rate in moms.items():
            current_moms.setdefault(period, rate)
        if row.get("mom_percent") and not current.get("mom_percent"):
            current["mom_percent"] = row["mom_percent"]
    return [row for row in merged.values() if row.get("label")]


def _build_basis_rows(body_rows: list[dict], header_specs: dict[str, dict], caption_release: str, *, basis: str) -> list[dict]:
    output: list[dict] = []
    for row in body_rows:
        label = _finalize_row_label(row.get("label_text") or row.get("label_html") or "")
        if not label:
            continue
        parsed = _parse_rate_cells(row, header_specs)
        if parsed.get("conflict"):
            continue
        has_fn1 = 1 in (row.get("footnote_ids") or set())
        moms: dict[str, str] = {}
        mom_percent: str | None = None
        unadjusted = parsed["unadjusted_moms"]
        if basis == "SA":
            if has_fn1:
                continue
            moms = dict(parsed["sa_moms"])
            mom_percent = moms.get(caption_release)
            if mom_percent is None:
                continue
        else:
            if has_fn1:
                moms = dict(parsed["sa_moms"])
                conflict = False
                for period, rate in unadjusted.items():
                    prior = moms.get(period)
                    if prior is not None and prior != rate:
                        conflict = True
                        break
                    moms.setdefault(period, rate)
                if conflict or caption_release not in moms:
                    continue
                mom_percent = moms[caption_release]
            else:
                if caption_release not in unadjusted:
                    continue
                moms = dict(unadjusted)
                mom_percent = unadjusted[caption_release]
        if mom_percent is None:
            continue
        output.append({"label": label, "mom_percent": mom_percent, "moms_by_period": moms})
    return _merge_row_maps(output)


def _unparsed_document(release: str, basis: str, reason: str) -> dict:
    return {
        "release": release,
        "seasonal_basis": basis,
        "rows": [],
        "status": "official_table_unparsed",
        "reason": reason,
    }


def parse_official_bls_html_page(content: str | bytes, *, release: str) -> dict:
    """Parse one official BLS CPI HTML page into separate SA and NSA table documents."""
    if isinstance(content, bytes):
        text = content.decode("utf-8", errors="replace")
    else:
        text = str(content)
    if "<table" not in text.casefold():
        return {
            "caption_release": None,
            "sa": _unparsed_document(release, "SA", "no_rows"),
            "nsa": _unparsed_document(release, "NSA", "no_rows"),
        }
    if not _MAIN_TABLE.search(text):
        return {
            "caption_release": None,
            "sa": _unparsed_document(release, "SA", "no_rows"),
            "nsa": _unparsed_document(release, "NSA", "no_rows"),
        }
    parser = _BlsCpiHtmlExtractor()
    parser.feed(text)
    caption_release = _caption_release_month(parser.caption)
    if caption_release is None:
        return {
            "caption_release": None,
            "sa": _unparsed_document(release, "SA", "no_rows"),
            "nsa": _unparsed_document(release, "NSA", "no_rows"),
        }
    if caption_release != release:
        return {
            "caption_release": caption_release,
            "sa": _unparsed_document(release, "SA", "month_mismatch"),
            "nsa": _unparsed_document(release, "NSA", "month_mismatch"),
        }
    header_specs = _header_specs(parser.header_rows)
    sa_rows = _build_basis_rows(parser.body_rows, header_specs, caption_release, basis="SA")
    nsa_rows = _build_basis_rows(parser.body_rows, header_specs, caption_release, basis="NSA")
    sa_doc = {
        "release": caption_release,
        "seasonal_basis": "SA",
        "rows": sa_rows,
        "status": "ok" if sa_rows else "official_table_unparsed",
        "reason": None if sa_rows else "no_rows",
    }
    nsa_doc = {
        "release": caption_release,
        "seasonal_basis": "NSA",
        "rows": nsa_rows,
        "status": "ok" if nsa_rows else "official_table_unparsed",
        "reason": None if nsa_rows else "no_rows",
    }
    return {"caption_release": caption_release, "sa": sa_doc, "nsa": nsa_doc}


def merge_official_bls_table_documents(documents: list[dict]) -> dict:
    """Merge compatible parsed official table documents that share release and seasonal basis."""
    usable = [doc for doc in documents if doc.get("status") == "ok"]
    if not usable:
        first = documents[0] if documents else _unparsed_document("", "SA", "no_rows")
        return {
            "release": first.get("release"),
            "seasonal_basis": first.get("seasonal_basis"),
            "rows": [],
            "status": "official_table_unparsed",
            "reason": first.get("reason") or "no_rows",
        }
    basis = str(usable[0].get("seasonal_basis") or "SA")
    release = str(usable[0].get("release") or "")
    merged_rows = _merge_row_maps([row for doc in usable for row in (doc.get("rows") or [])])
    return {
        "release": release,
        "seasonal_basis": basis,
        "rows": merged_rows,
        "status": "ok" if merged_rows else "official_table_unparsed",
        "reason": None if merged_rows else "no_rows",
    }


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
        return _unparsed_document(release, seasonal_basis, "seasonal_mismatch")
    if "<table" in text.casefold():
        page = parse_official_bls_html_page(text, release=release)
        return page["sa"] if basis == "SA" else page["nsa"]
    labeled: list[tuple[str, dict[str, str]]] = []
    if "|" in text:
        for line in text.splitlines():
            parsed = _pipe_row_tuple(line, release)
            if parsed is not None:
                labeled.append(parsed)
    else:
        for line in text.splitlines():
            parsed = _pipe_row_tuple(line, release)
            if parsed is not None:
                labeled.append(parsed)

    if not labeled:
        return _unparsed_document(release, basis, "no_rows")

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