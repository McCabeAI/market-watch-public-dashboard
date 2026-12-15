from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.harvest_ca_pmi import parse_composite_output_index, parse_embargo_release_date
from scripts.macro_ingestion.adapters import au, ca
from scripts.macro_ingestion.contract import load_catalog

DEC_14 = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
GUIDS = ["a" * 32, "b" * 32, "c" * 32]
FIXTURES = Path(__file__).resolve().parents[2] / "data" / "temperature_history" / "raw"


def _spec(country: str) -> dict:
    return next(
        spec for spec in load_catalog()["series"]
        if spec["id"] == f"{country}.Activity.business_surveys"
    )


def _opener(title, *payloads):
    rows = "".join(
        f'<span class="releaseDate">2026-12-03</span>'
        f'<span class="releaseTitle">S&amp;P Global {title}</span>'
        f'<span class="greenListItem"><a href="/Public/Home/PressRelease/{guid}">'
        for guid in GUIDS[:len(payloads)]
    ).encode()
    linked = dict(zip(GUIDS, payloads))

    def fetch(url, *, timeout):
        body = linked[url.split("/")[-1]] if "/PressRelease/" in url else rows
        return {"ok": True, "http_status": 200, "body": body}

    return fetch


def _new_au_release() -> dict:
    return {
        "text": "S&P Global Australia Services PMI",
        "release_date": "2026-12-03",
        "reference_period": "2026-11",
        "composite_value": 46.3,
        "is_flash": False,
    }


class LiveCompositePmiTest(unittest.TestCase):
    def test_australia_accepts_november_beyond_historical_window(self) -> None:
        with patch.object(au, "parse_release_artifact", return_value=_new_au_release()):
            result = au.fetch_series(
                _spec("AU"), opener=_opener("Australia Services PMI", b"%PDF"), now=DEC_14,
            )
        self.assertEqual(result["points"][0]["period"], "2026-11")
        self.assertEqual(result["points"][0]["value"], 46.3)
        self.assertEqual(result["points"][0]["release_date"], "2026-12-03")
        self.assertEqual(result["points"][0]["revision_status"], "final")

    def test_pdf_embargo_and_country_identity_apply_even_with_valid_listing(self) -> None:
        for changes, now in (
            ({}, datetime(2026, 12, 2, 21, 59, tzinfo=timezone.utc)),
            ({"text": "S&P Global Canada Services PMI"}, DEC_14),
            ({"text": "S&P Global Flash Australia PMI", "is_flash": True}, DEC_14),
        ):
            with self.subTest(changes=changes), patch.object(
                au, "parse_release_artifact", return_value=_new_au_release() | changes,
            ):
                result = au.fetch_series(
                    _spec("AU"), opener=_opener("Australia Services PMI", b"%PDF"), now=now,
                )
            self.assertFalse(result["ok"])

    def test_final_stale_pdf_does_not_confirm_expected_period(self) -> None:
        pdf = (FIXTURES / "au" / "sp_australia_composite_2026-08.pdf").read_bytes()
        result = au.fetch_series(
            _spec("AU"), opener=_opener("Australia Services PMI", pdf), now=DEC_14,
        )
        self.assertEqual(result["status"], "due_missing")
        self.assertIn("observed=2026-08", result["error"])

    def test_australia_flash_pdf_remains_context_and_is_labeled_flash(self) -> None:
        pdf = (FIXTURES / "au" / "sp_australia_flash_composite_2026-05.pdf").read_bytes()
        spec = _spec("AU") | {"id": "AU.Activity.flash_composite_pmi", "release_rule": {}}
        result = au.fetch_series(spec, opener=_opener("Flash Australia PMI", pdf), now=DEC_14)
        self.assertEqual(result["points"][0]["period"], "2026-05")
        self.assertEqual(result["points"][0]["revision_status"], "flash")

    def test_canada_skips_invalid_pdf_and_retains_final_with_embargo(self) -> None:
        pdf = (FIXTURES / "ca" / "sp_canada_composite_2026-08.pdf").read_bytes()
        result = ca.fetch_series(
            _spec("CA") | {"release_rule": {}},
            opener=_opener("Canada Services PMI", b"<html>Unavailable</html>", pdf),
            now=DEC_14,
        )
        self.assertEqual(result["points"][0]["value"], 47.8)
        self.assertEqual(result["points"][0]["period"], "2026-08")
        self.assertEqual(result["points"][0]["release_date"], "2026-09-03")

    def test_canada_can_parse_new_winter_composite_phrasing(self) -> None:
        self.assertEqual(
            parse_embargo_release_date("Embargoed until 0930 EST 3 December 2026"),
            "2026-12-03",
        )
        self.assertEqual(
            parse_composite_output_index(
                "Services Business Activity Index fell to 47.5 in November. "
                "Canadian Composite. S&P Global Canada Composite PMI® Output Index "
                "fell from 48.1 in October to 47.7 in November."
            ),
            47.7,
        )
        self.assertIsNone(parse_composite_output_index(
            "The S&P Global Canada Composite PMI section follows. "
            "The Services Business Activity Index fell to 48.1 in November."
        ))
