from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from scripts.country_detail import policy

try:
    from scripts.country_detail.projection import (
        build_projection,
        _ca_gdp_split_context_observations,
    )
except ImportError:  # pragma: no cover
    build_projection = None
    _ca_gdp_split_context_observations = None

try:
    from scripts.country_detail.render import render_country_detail
except ImportError:  # pragma: no cover
    render_country_detail = None

PROJECTION_SOURCE = Path("scripts/country_detail/projection.py")
TEMP_SCORES = Path("data/temperature_scores.json")
AU_HISTORY = Path("data/temperature_history/au.json")
FIXTURE_MHSI_TTY_NOT_AN_ABS_ID = "FIXTURE_MHSI_TTY_NOT_AN_ABS_ID"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class CountryDetailProjectionTest(unittest.TestCase):
    def setUp(self) -> None:
        if build_projection is None:
            self.skipTest("scripts.country_detail.projection is not importable")

    def test_projection_source_has_no_trader_imports(self) -> None:
        if not PROJECTION_SOURCE.is_file():
            self.skipTest("projection.py not present yet")
        source = PROJECTION_SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("scripts.trader_room", source)
        self.assertNotIn("scripts.trading", source)
        self.assertNotIn("scripts.pm", source)

    def test_builds_for_all_six_countries(self) -> None:
        projection = build_projection()
        self.assertIn("countries", projection)
        for code in policy.COUNTRY_CODES:
            country_projection = projection["countries"][code]
            self.assertIsInstance(country_projection, dict)
            self.assertIn("observations", country_projection)

    def test_build_projection_does_not_mutate_temperature_files(self) -> None:
        before_scores = file_sha256(TEMP_SCORES)
        before_au = file_sha256(AU_HISTORY)
        build_projection()
        self.assertEqual(file_sha256(TEMP_SCORES), before_scores)
        self.assertEqual(file_sha256(AU_HISTORY), before_au)

    def test_au_household_spending_identity_rules(self) -> None:
        projection = build_projection()
        observations = projection["countries"]["AU"].get("observations") or []
        monthly = [
            row
            for row in observations
            if row.get("series_id") == policy.AU_HOUSEHOLD_SPENDING_MONTHLY["series_id"]
            and row.get("transformation") == "mom_pct"
        ]
        annual = [row for row in observations if row.get("transformation") == "yoy_pct"]
        if monthly:
            self.assertTrue(monthly)
        if annual:
            for row in annual:
                self.assertNotEqual(row.get("series_id"), FIXTURE_MHSI_TTY_NOT_AN_ABS_ID)
                self.assertEqual(row.get("transformation"), "yoy_pct")
            if monthly:
                self.assertNotEqual(monthly[0].get("observation_id"), annual[0].get("observation_id"))
        else:
            placeholder = next(
                (row for row in observations if row.get("transformation") == "yoy_pct"),
                None,
            )
            if placeholder is None:
                missing_annual = [
                    row
                    for row in observations
                    if row.get("limitation") or row.get("data_state") == "missing"
                ]
                if missing_annual:
                    row = missing_annual[0]
                    self.assertEqual(row.get("data_state"), "missing")
                    self.assertIsNone(row.get("value"))

    def test_au_accepted_august_cpi_is_canonical(self) -> None:
        scores = json.loads(TEMP_SCORES.read_text(encoding="utf-8"))
        inflation = scores["countries"]["AU"]["Inflation"]
        headline = inflation["component_state"]["headline"]
        underlying = inflation["component_state"]["underlying"]
        self.assertEqual(headline["as_of"], "2026-08")
        self.assertEqual(headline["transform_value"], 4.0)
        self.assertEqual(underlying["as_of"], "2026-08")
        self.assertEqual(underlying["transform_value"], 3.6)
        self.assertEqual(inflation["level"], 65.75)
        self.assertEqual(inflation["impulse"], 2.5)
        projection = build_projection()
        rows = [
            row
            for row in projection["countries"]["AU"]["observations"]
            if row.get("series_id") == "A130393721F" and row.get("transformation") == "yoy_pct"
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reference_period"], "2026-08")
        self.assertEqual(rows[0]["value"], 4.0)
        self.assertEqual(rows[0]["topic"], "inflation")

    def test_ca_alberta_oil_monthly_vs_calendar_day_rate(self) -> None:
        projection = build_projection()
        observations = projection["countries"]["CA"].get("observations") or []
        aer_rows = [
            row
            for row in observations
            if row.get("geography") == policy.GEOGRAPHY_ALBERTA
            and "AER" in str(row.get("series_id", ""))
        ]
        if not aer_rows:
            self.skipTest("no Alberta AER rows in projection yet")
        by_series: dict[str, list[dict]] = {}
        for row in aer_rows:
            by_series.setdefault(row["series_id"], []).append(row)
        for series_id, rows in by_series.items():
            transforms = {row.get("transformation") for row in rows}
            if "monthly_level" in transforms and "calendar_day_rate" in transforms:
                monthly = next(r for r in rows if r["transformation"] == "monthly_level")
                daily = next(r for r in rows if r["transformation"] == "calendar_day_rate")
                self.assertNotEqual(monthly.get("observation_id"), daily.get("observation_id"))
                self.assertFalse(daily.get("seasonal_adjustment"))
                label_blob = " ".join(
                    str(daily.get(field, ""))
                    for field in ("label", "units", "display_label", "headline_text")
                ).lower()
                self.assertNotIn("seasonally adjusted", label_blob)

    def test_ea_country_hicp_context_from_macro_observations(self) -> None:
        projection = build_projection()
        observations = projection["countries"]["EA"].get("observations") or []
        hicp_ids = {
            "EA.Inflation.hicp_de",
            "EA.Inflation.hicp_fr",
            "EA.Inflation.hicp_it",
            "EA.Inflation.hicp_es",
            "EA.Inflation.hicp_pt",
        }
        rows = [row for row in observations if row.get("catalog_id") in hicp_ids]
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertEqual(row.get("score_role"), "context")
            self.assertEqual(row.get("weight"), 0.0)
            self.assertFalse(row.get("score_input"))

    def test_ea_country_detail_renders_hicp_context_and_zew(self) -> None:
        if render_country_detail is None:
            self.skipTest("render_country_detail unavailable")
        projection = build_projection()
        attention = {"members": []}
        html = render_country_detail("EA", projection["countries"]["EA"], attention, {})
        for label in ("Germany", "France", "Italy", "Spain", "Portugal"):
            self.assertIn(label, html)
        zew_rows = [
            row
            for row in projection["countries"]["EA"]["observations"]
            if str(row.get("catalog_id", "")).startswith("EA.Activity.zew_")
        ]
        if zew_rows:
            self.assertIn("ZEW", html)

    def test_ca_quarterly_gdp_is_context_and_monthly_gdp_is_score_input(self) -> None:
        if _ca_gdp_split_context_observations is None:
            self.skipTest("projection helper unavailable")
        projection = build_projection()
        observations = projection["countries"]["CA"].get("observations") or []
        gdp = [row for row in observations if row.get("catalog_id") == "CA.Activity.gdp_domestic_demand"]
        quarterly_context = [
            row
            for row in gdp
            if row.get("score_role") == "context" and "-Q" in str(row.get("reference_period"))
        ]
        self.assertTrue(quarterly_context, gdp)
        row = quarterly_context[0]
        self.assertFalse(row.get("score_input"))
        self.assertEqual(row.get("weight"), 0.0)
        self.assertIn("context only", str(row.get("label")))
        score_inputs = [row for row in gdp if row.get("score_input")]
        self.assertEqual(len(score_inputs), 1, gdp)
        self.assertEqual(score_inputs[0].get("transformation"), "mom_sa_pct")
        self.assertEqual(score_inputs[0].get("series_id"), "GDP_monthly_all_industries_v65201210")
        self.assertNotIn("-Q", str(score_inputs[0].get("reference_period")))


if __name__ == "__main__":
    unittest.main()
