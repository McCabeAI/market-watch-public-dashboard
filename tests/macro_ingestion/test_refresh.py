"""Macro refresh preview, promotion, and report regression tests."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from scripts.macro_ingestion import refresh
from scripts.macro_ingestion.score_bridge import ScoreRecomputeResult

ROOT = Path(__file__).resolve().parents[2]
SERIES = "AU.Inflation.underlying"
PERIOD = "2026-10"
CHECKED_AT = "2026-12-14T20:00:00Z"


class MacroRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.output = Path(tmp.name) / "output"
        data = self.root / "data"
        self.macro = data / "macro_ingestion"
        self.history = data / "temperature_history"
        self.scores = data / "temperature_scores.json"
        self.frozen = data / "overnight/runs/run/reviews/review-001/evidence_snapshot.json"

        self.macro.mkdir(parents=True)
        self.history.mkdir()
        shutil.copy2(ROOT / "data/macro_ingestion/baseline_catalog.json", self.macro)
        shutil.copytree(ROOT / "data/macro_ingestion/fragments", self.macro / "fragments")
        shutil.copy2(ROOT / "data/temperature_calibration.json", data)
        shutil.copy2(ROOT / "data/temperature_scores.json", self.scores)
        for country in ("au", "ca", "ea", "jp", "nz", "us"):
            shutil.copy2(ROOT / f"data/temperature_history/{country}.json", self.history)
        # Establish the held September score independent of future repo refreshes.
        history_file = self.history / "au.json"
        history = json.loads(history_file.read_text(encoding="utf-8"))
        underlying = history["components"]["Inflation.underlying"]
        underlying["observations"] = [
            row for row in underlying["observations"] if row["reference_period"] < PERIOD
        ]
        history_file.write_text(json.dumps(history), encoding="utf-8")
        self.snapshots = [{"as_of": "2026-12-11", "fixture": "prior published snapshot"}]
        (self.history / "score_paths.json").write_text(
            json.dumps({"published_snapshots": self.snapshots}), encoding="utf-8"
        )
        self.frozen.parent.mkdir(parents=True)
        self.frozen.write_bytes(b"frozen test packet")
        # Use the fixture's clock so future calendars cannot alter the scenario.
        clock = patch.object(refresh, "datetime", wraps=datetime)
        clock.start().now.return_value = datetime.fromisoformat(CHECKED_AT)
        self.addCleanup(clock.stop)
        self.before = self.contents()

    def contents(self) -> dict[Path, bytes]:
        return {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def collect(self, **options):
        self.assertEqual(options["mode"], "live")
        self.assertFalse(options["persist_canonical"])
        self.assertEqual(options["only_series_ids"], {SERIES})
        obs = options["observations_dir"]
        obs.mkdir(parents=True)
        (obs / "au.json").write_text(
            json.dumps({
                "country": "AU",
                "observations": [{
                    "series_id": "A130400382R",
                    "period": PERIOD,
                    "transformation": "yoy_pct",
                    "value": 3.8,
                    "retrieved_at": CHECKED_AT,
                    "release_date": "2026-11-25",
                    "vintage": "latest_available",
                    "revision_status": "final",
                    "raw_sha256": hashlib.sha256(b"CPI fixture").hexdigest(),
                    "source_url": "https://www.abs.gov.au/example/test-fixture",
                }],
            }),
            encoding="utf-8",
        )
        return {"checked_at": CHECKED_AT, "rows": [{
            "series_id": SERIES,
            "status": "new_observation",
            "source_period": PERIOD,
            "source_release_date": "2026-11-25",
            "checked_at": CHECKED_AT,
            "attempts": 1,
        }]}

    def perform(self, mode):
        with patch.object(refresh, "run_ingestion", side_effect=self.collect):
            return refresh.refresh(
                root=self.root, output_dir=self.output, mode=mode, countries=["AU"], series_ids={SERIES}
            )

    def test_preview_shows_new_scored_period_without_writing_checkout(self) -> None:
        payload = self.perform("live-preview")
        self.assertEqual(self.contents(), self.before)
        self.assertEqual(payload["unverified_scored_components"], [])
        row, = payload["scored_components"]
        self.assertEqual(row["scored_period"], PERIOD)
        self.assertEqual(row["observation_period"], PERIOD)
        self.assertEqual(row["scored_release_date"], "2026-11-25")
        self.assertTrue((self.output / "temperature_scores.json").is_file())

    def test_live_promotes_observation_history_and_scores_together(self) -> None:
        self.perform("live")
        self.assertTrue((self.macro / "observations/au.json").is_file())
        paths = json.loads((self.history / "score_paths.json").read_text(encoding="utf-8"))
        prior, refreshed = paths["published_snapshots"]
        self.assertEqual([prior], self.snapshots)
        self.assertEqual(refreshed["last_refresh_date"], json.loads(self.scores.read_bytes())["last_refresh_date"])
        self.assertIn("paths", paths)
        self.assertNotEqual((self.history / "au.json").read_bytes(), self.before[Path("data/temperature_history/au.json")])
        self.assertEqual(self.scores.read_bytes(), (self.output / "temperature_scores.json").read_bytes())
        self.assertEqual(self.frozen.read_bytes(), b"frozen test packet")

    def test_failed_scoring_leaves_checkout_unchanged(self) -> None:
        with patch.object(
            refresh,
            "recompute_scores_after_observation",
            return_value=ScoreRecomputeResult(ok=False, score_recompute="test_failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "test_failure"):
                self.perform("live")
        self.assertEqual(self.contents(), self.before)

    def test_missing_release_is_reported_even_with_retained_score(self) -> None:
        result = {
            "checked_at": CHECKED_AT,
            "rows": [{"series_id": SERIES, "status": "source_failed", "error": "fixture outage"}],
        }
        with patch.object(refresh, "run_ingestion", return_value=result):
            payload = refresh.refresh(
                root=self.root,
                output_dir=self.output,
                mode="live-preview",
                countries=["AU"],
                series_ids={SERIES},
            )
        self.assertEqual(payload["unverified_scored_components"], [SERIES])
        row, = payload["scored_components"]
        self.assertTrue(row["scored_period"])
        self.assertEqual(row["error"], "fixture outage")
        self.assertEqual(self.contents(), self.before)

    def test_source_ahead_of_scored_history_is_unverified(self) -> None:
        def hold_score(**options):
            return refresh_score(**{**options, "points": []})

        refresh_score = refresh.recompute_scores_after_observation
        with patch.object(refresh, "recompute_scores_after_observation", side_effect=hold_score):
            payload = self.perform("live-preview")
        row, = payload["scored_components"]
        self.assertEqual(payload["unverified_scored_components"], [SERIES])
        self.assertEqual(row["source_period"], PERIOD)
        self.assertLess(row["scored_period"], PERIOD)
        self.assertEqual(row["release_verification"], "score_behind")
        self.assertEqual(self.contents(), self.before)

    def test_scored_release_with_merge_hold_is_unverified(self) -> None:
        def hold_revision(**options):
            result = refresh_score(**options)
            result.merge["skipped"].append({"id": SERIES, "reason": "incomplete_window_not_applied"})
            return result

        refresh_score = refresh.recompute_scores_after_observation
        with patch.object(refresh, "recompute_scores_after_observation", side_effect=hold_revision):
            payload = self.perform("live-preview")
        row, = payload["scored_components"]
        self.assertEqual(payload["unverified_scored_components"], [SERIES])
        self.assertEqual(row["release_verification"], "score_merge_hold")
        self.assertEqual(self.contents(), self.before)

    def test_expired_schedule_cannot_verify_repeated_print(self) -> None:
        def old_catalog(**options):
            result = real_load_catalog(**options)
            spec = next(spec for spec in result["series"] if spec["id"] == SERIES)
            bound = "2026-10-28T11:30:00+11:00"
            spec["release_rule"]["dates"] = [bound]
            spec["release_rule"]["expected_periods"] = {bound: "2026-09"}
            return result

        def repeat_old_print(**options):
            result = self.collect(**options)
            obs_file = options["observations_dir"] / "au.json"
            store = json.loads(obs_file.read_text(encoding="utf-8"))
            store["observations"][0]["period"] = "2026-09"
            obs_file.write_text(json.dumps(store), encoding="utf-8")
            result["rows"][0].update(source_period="2026-09", status="checked_unchanged")
            return result

        real_load_catalog = refresh.load_catalog
        with patch.object(refresh, "load_catalog", side_effect=old_catalog), patch.object(
            refresh, "run_ingestion", side_effect=repeat_old_print
        ):
            payload = refresh.refresh(
                root=self.root, output_dir=self.output, mode="live-preview", countries=["AU"], series_ids={SERIES}
            )
        row, = payload["scored_components"]
        self.assertEqual(row["release_verification"], "unverified_schedule")
        self.assertEqual(payload["unverified_scored_components"], [SERIES])
        self.assertEqual(self.contents(), self.before)
