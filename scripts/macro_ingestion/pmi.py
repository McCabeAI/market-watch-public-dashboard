"""Collect a published composite PMI from S&P Global's public release PDFs."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from pypdf.errors import PdfReadError

from scripts.macro_ingestion.calendar import latest_due_release

_MAX_RELEASES = 4
_ACCESS_MARKERS = (b"access denied", b"cf-chl", b"challenge-platform", b"just a moment")
_CANDIDATE_TITLES = {
    "AU": "Australia",
    "CA": "Canada",
}
_LOCAL_RELEASE_HOURS = {"AU": time(9), "CA": time(9, 30)}
_TIMEZONES = {"AU": "Australia/Sydney", "CA": "America/Toronto"}


def _access_blocked(response: dict[str, Any]) -> bool:
    body = (response.get("body") or b"")[:8000].lower()
    if body.startswith(b"%pdf"):
        return False
    return response.get("http_status") in {202, 401, 403} or any(
        marker in body for marker in _ACCESS_MARKERS
    )


def _allowed_title(title: str, country: str, *, flash: bool) -> bool:
    country_name = _CANDIDATE_TITLES[country]
    if flash:
        return bool(re.search(rf"\bFlash {country_name} (?:Composite )?PMI\b", title, re.I))
    return bool(re.search(rf"\b{country_name} (?:Services|Composite) PMI\b", title, re.I)) and not re.search(
        r"\bflash\b", title, re.I
    )


def _current_release(
    parsed: dict[str, Any], country: str, *, flash: bool, now: datetime
) -> tuple[str, float, str] | None:
    """Check the PDF's own identity and embargo, independent of the listing."""
    name = _CANDIDATE_TITLES[country]
    prefix = r"(?:S&P Global|Judo Bank|HSBC)(?:®)?\s+"
    if flash:
        headline = rf"^\s*{prefix}Flash {name} (?:Composite )?PMI\b"
    else:
        headline = rf"^\s*{prefix}{name} (?:Services|Composite) PMI\b"
    # Some PDFs place the embargo and title after charts in extraction order.
    if not re.search(headline, parsed["text"][:5000], re.I | re.M):
        return None
    if flash != bool(parsed.get("is_flash")):
        return None
    period = parsed.get("reference_period")
    value = parsed.get("composite_value")
    embargo = parsed.get("release_date")
    if not period or not embargo or value is None or not 0 <= value <= 100:
        return None
    released = date.fromisoformat(embargo)
    release_month = released.replace(day=1)
    expected = release_month if flash else release_month - timedelta(days=1)
    if period != expected.strftime("%Y-%m"):
        return None
    when = datetime.combine(released, _LOCAL_RELEASE_HOURS[country], ZoneInfo(_TIMEZONES[country]))
    if now < when:
        return None
    return period, float(value), embargo


def fetch_composite_pmi(
    spec: dict[str, Any],
    *,
    opener: Callable[..., dict[str, Any]],
    now: datetime,
    timeout: float,
    country: str,
    flash: bool,
    listing_url: str,
    discover: Callable[[str], list[dict[str, str]]],
    parse: Callable[[bytes], dict[str, Any]],
) -> dict[str, Any]:
    listing = opener(listing_url, timeout=timeout)
    body = listing.get("body") or b""
    if _access_blocked(listing):
        return {
            "ok": False,
            "status": "license_gap",
            "challenge_page": True,
            "http_status": listing.get("http_status"),
            "error": "pmi_listing_challenge",
        }
    candidates = (
        discover(body.decode("utf-8", errors="replace")) if listing.get("ok") else []
    )
    urls = dict.fromkeys(
        row["source_url"] for row in candidates
        if _allowed_title(row["title"], country, flash=flash)
    )
    due = latest_due_release(spec, now)
    expected_period = str((due or {}).get("period") or "")
    latest: tuple[str, float, str, str, bytes] | None = None
    blocked_status: int | None = None
    blocked = False
    for url in list(urls)[:_MAX_RELEASES]:
        response = opener(url, timeout=timeout)
        pdf = response.get("body") or b""
        if _access_blocked(response):
            blocked = True
            blocked_status = response.get("http_status")
            break
        if not response.get("ok") or not pdf.startswith(b"%PDF"):
            continue
        try:
            reading = _current_release(parse(pdf), country, flash=flash, now=now)
        except (PdfReadError, ValueError):
            continue
        if reading and (latest is None or reading[0] > latest[0]):
            latest = (*reading, url, pdf)
        if latest is not None and expected_period and latest[0] >= expected_period:
            break

    if latest and latest[0] >= expected_period:
        period, value, embargo, url, pdf = latest
        return {
            "ok": True,
            "points": [{
                "period": period,
                "value": value,
                "transformation": spec.get("transform") or "diffusion_index",
                "release_date": embargo,
                "revision_status": "flash" if flash else "final",
                "source_url": url,
            }],
            "vintage": "latest_available",
            "raw_sha256": hashlib.sha256(pdf).hexdigest(),
            "http_status": 200,
            "body": pdf,
        }
    if blocked:
        return {
            "ok": False,
            "status": "license_gap",
            "challenge_page": True,
            "http_status": blocked_status,
            "error": "pmi_release_challenge",
        }
    if expected_period:
        held = latest[0] if latest else "unavailable"
        return {
            "ok": False,
            "status": "due_missing",
            "error": f"pmi_expected_period_missing:expected={expected_period}:observed={held}",
        }
    return {
        "ok": False,
        "status": "source_failed",
        "error": "pmi_no_verified_composite_release",
        "http_status": listing.get("http_status"),
    }
