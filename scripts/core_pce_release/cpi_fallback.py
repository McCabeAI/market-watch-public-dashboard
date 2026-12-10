"""Validate official rounded CPI MoM tables for approximate fill."""

from __future__ import annotations

import re

_ROUNDED_MOM = re.compile(r"^-?\d+\.\d$")


def _normalize_label(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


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