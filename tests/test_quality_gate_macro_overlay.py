from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scripts.country_detail.render import _render_release_check_notice
from scripts.macro_source_health import release_verification
from scripts.market_watch_launch.ingest import _enrich_row, _row_fetch_attempts
from scripts.market_watch_launch.quality_gate import apply_macro_overlay


class QualityGateMacroOverlayTests(unittest.TestCase):
    def test_partial_country_failures_surface_in_aggregate(self) -> None:
        rows = [
            {
                "series_id": "US.Inflation.core_pce",
                "country": "US",
                "role": "scored",
                "weight": 1.0,
                "status": "source_failed",
                "release_due": False,
            },
            {
                "series_id": "CA.Inflation.underlying",
                "country": "CA",
                "role": "scored",
                "weight": 1.0,
                "status": "checked_unchanged",
                "release_due": False,
                "observation_period": "2026-08",
                "due_period": None,
            },
        ]
        families = {"macro_hard": {"status": "stale", "notes": []}}
        macro = apply_macro_overlay(families, rows)["macro_hard"]
        self.assertEqual(macro["status"], "stale")
        self.assertIn("CA", macro["fresh_countries"])
        self.assertIn("US", macro["research_coverage_countries"])
        self.assertIn("US", macro["stale_countries"])

    def test_stored_print_older_than_due_release_is_visible(self) -> None:
        rows = [
            {
                "series_id": "AU.Labor.unemployment",
                "country": "AU",
                "role": "scored",
                "weight": 0.7,
                "status": "checked_unchanged",
                "release_due": True,
                "observation_period": "2026-07",
                "due_period": "2026-08",
            },
            {
                "series_id": "CA.Inflation.underlying",
                "country": "CA",
                "role": "scored",
                "weight": 1.0,
                "status": "checked_unchanged",
                "release_due": False,
                "observation_period": "2026-08",
                "due_period": None,
            },
        ]
        macro = apply_macro_overlay({"macro_hard": {"notes": []}}, rows)["macro_hard"]
        self.assertIn("AU", macro["research_coverage_countries"])
        self.assertIn("CA", macro["fresh_countries"])
        self.assertIn("AU", macro["stale_countries"])
        self.assertEqual(macro["status"], "stale")
        self.assertEqual(macro["components"][0]["release_verification"], "missing_release")
        self.assertEqual(macro["components"][0]["research_status"], "previous release retained")

    def test_december_14_old_cpi_workbook_does_not_confirm_current_release(self) -> None:
        row = _enrich_row(
            {"status": "checked_unchanged", "source_period": "2026-09"},
            {
                "id": "AU.Inflation.headline",
                "country": "AU",
                "cadence": "monthly",
                "release_rule": {
                    "kind": "explicit_timestamp",
                    "dates": ["2026-10-28T11:30:00+11:00"],
                    "expected_periods": {"2026-10-28T11:30:00+11:00": "2026-09"},
                },
            },
            when=datetime(2026, 12, 14, 9, tzinfo=timezone.utc),
            observations_dir=None,
            observation_period="2026-09",
        )
        self.assertTrue(row["release_schedule_exhausted"])
        self.assertEqual(release_verification(row), "unverified_schedule")
        confirmed = {
            **row,
            "observation_period": "2026-10",
            "source_period": "2026-10",
            "publisher_due_period": "2026-10",
        }
        self.assertEqual(release_verification(confirmed), "current")

    def test_december_14_gdp_distinguishes_fetch_from_calendar_result(self) -> None:
        row = {
            "status": "calendar_unparsed",
            "source_period": "2026-Q2",
            "observation_period": "2026-Q2",
            "attempts": 1,
        }
        self.assertEqual(_row_fetch_attempts(row), 1)
        self.assertEqual(release_verification(row), "unverified_schedule")
        overdue = {**row, "publisher_due_period": "2026-Q3"}
        self.assertEqual(release_verification(overdue), "missing_release")
        self.assertEqual(release_verification({
            "status": "source_failed", "due_period": "2026-Q3", "release_due": True,
        }), "missing_release")

    def test_release_period_defines_freshness_even_when_value_is_unchanged(self) -> None:
        row = {
            "series_id": "AU.Inflation.headline",
            "country": "AU",
            "role": "scored",
            "status": "checked_unchanged",
            "release_due": True,
            "due_period": "2026-10",
            "observation_period": "2026-10",
            "source_period": "2026-10",
            "checked_at": "2026-12-14T09:00:00Z",
        }
        score = {"countries": {"AU": {"Inflation": {"component_state": {
            "headline": {"observed": True, "as_of": "2026-09", "release_date": "2026-10-28"}
        }}}}}
        output = apply_macro_overlay({"macro_hard": {"temperature_scores": score}}, [row])
        checks = output["macro_hard"]["components"]
        self.assertEqual(checks[0]["scored_period"], "2026-09")
        self.assertEqual(checks[0]["scored_release_date"], "2026-10-28")
        self.assertEqual(checks[0]["release_verification"], "score_behind")
        notice = _render_release_check_notice("AU", score, checks)
        self.assertIn("Macro release checks incomplete (1)", notice)
        self.assertIn("New release missing from score", notice)
        score["countries"]["AU"]["Inflation"]["component_state"]["headline"]["as_of"] = "2026-10"
        self.assertEqual(_render_release_check_notice("AU", score, checks), "")
        latest = apply_macro_overlay({"macro_hard": {"temperature_scores": score}}, [row])
        self.assertEqual(latest["macro_hard"]["components"][0]["release_verification"], "current")

    def test_october_employment_remains_current_before_november_release(self) -> None:
        row = _enrich_row(
            {"status": "checked_unchanged", "source_period": "2026-10"},
            {
                "id": "AU.Labor.employment",
                "country": "AU",
                "cadence": "monthly",
                "release_rule": {
                    "kind": "explicit_timestamp",
                    "dates": ["2026-11-19T11:30:00+11:00", "2026-12-17T11:30:00+11:00"],
                    "expected_periods": {
                        "2026-11-19T11:30:00+11:00": "2026-10",
                        "2026-12-17T11:30:00+11:00": "2026-11",
                    },
                },
            },
            when=datetime(2026, 12, 14, 9, tzinfo=timezone.utc),
            observations_dir=None,
            observation_period="2026-10",
        )
        self.assertEqual(release_verification(row), "current")
        self.assertEqual(row["next_release_at"], "2026-12-17T00:30:00Z")
        self.assertEqual(row["next_release_period"], "2026-11")


if __name__ == "__main__":
    unittest.main()
