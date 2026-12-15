"""Quarantine single-observation lineage mismatches without rolling back siblings."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.market_watch_launch.lineage import (
    apply_lineage_to_macro_hard,
    stage_verified_lineage,
)
from scripts.market_watch_launch.quality_gate import (
    _minimal_passing_market_families,
    evaluate_gate,
    fold_observation_quarantines,
    run as quality_gate_run,
)
from scripts.temperature_level import build_score_state, compute_state, load_calibration, load_history
from tests.dec1_lineage_fixture import (
    CALIBRATION_PATH as FIXTURE_CALIBRATION_PATH,
    HISTORY_DIR as FIXTURE_HISTORY_DIR,
    verify_fixture,
)

HISTORY_DIR = ROOT / "data" / "temperature_history"
SCORES_PATH = ROOT / "data" / "temperature_scores.json"
CHECKED_AT = "2026-12-01T10:00:00Z"

def _sha256_dir(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.glob("*.json")):
        out[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _assert_canonical_unchanged(test: unittest.TestCase, before: dict[str, str]) -> None:
    after_hist = _sha256_dir(HISTORY_DIR)
    test.assertEqual(after_hist, before["history"])
    test.assertEqual(
        hashlib.sha256(SCORES_PATH.read_bytes()).hexdigest(),
        before["scores"],
    )


def _ca_unemployment_as_of(scores: dict) -> str | None:
    try:
        return scores["countries"]["CA"]["Labor"]["component_state"]["unemployment"]["as_of"]
    except (KeyError, TypeError):
        return None


def _history_has_period(
    history_dir: Path,
    *,
    country: str,
    component: str,
    period: str,
    series_id: str | None = None,
) -> bool:
    doc = json.loads((history_dir / f"{country.lower()}.json").read_text(encoding="utf-8"))
    for obs in doc["components"][component]["observations"]:
        if str(obs.get("reference_period") or obs.get("period")) != period:
            continue
        if series_id is not None and str(obs.get("series_id") or "") != series_id:
            continue
        return True
    return False


class ObservationQuarantineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # November is deliberately a new release in these scenarios. The
        # pinned Dec 1 fixture ends in October for both unemployment series.
        # Verify the snapshot rather than copying an advancing live history.
        verify_fixture()
        cls.canonical_before = {
            "history": _sha256_dir(HISTORY_DIR),
            "scores": hashlib.sha256(SCORES_PATH.read_bytes()).hexdigest(),
        }

    @classmethod
    def tearDownClass(cls) -> None:
        verify_fixture()

    def test_wrong_series_quarantines_ca_retains_us_append(self) -> None:
        cal = load_calibration(FIXTURE_CALIBRATION_PATH)
        baseline_hist = load_history(FIXTURE_HISTORY_DIR)
        baseline_scores = build_score_state(cal, compute_state(cal, baseline_hist))
        ca_as_of_before = _ca_unemployment_as_of(baseline_scores)

        bad_ca = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "series_id": "wrong_series",
            "period": "2026-11",
            "value": 6.5,
            "transformation": "percent",
        }
        good_us = {
            "country": "US",
            "catalog_id": "US.Labor.unemployment",
            "role": "scored",
            "series_id": "UNRATE",
            "period": "2026-11",
            "value": 4.3,
            "transformation": "percent",
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            shutil.copytree(FIXTURE_HISTORY_DIR, canonical)
            launch_dir = tmp_path / "launch"
            launch_dir.mkdir()

            result = stage_verified_lineage(
                launch_dir=launch_dir,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=[bad_ca, good_us],
                mode="fixture",
            )

            self.assertTrue(result["ok"], result)
            self.assertIsNone(result.get("error"))
            self.assertEqual(result.get("rejections"), [])
            self.assertTrue(result.get("partial"))
            self.assertEqual(result["partial_series"], ["CA.Labor.unemployment"])
            self.assertEqual(len(result.get("quarantines") or []), 1)
            q = result["quarantines"][0]
            self.assertEqual(q["id"], "CA.Labor.unemployment")
            self.assertEqual(q["reason"], "partial_series_mismatch")
            self.assertEqual(q["disposition"], "quarantined")
            self.assertTrue(q["stale"])
            self.assertEqual(q["preserved_period"], "2026-10")
            self.assertAlmostEqual(float(q["preserved_value"]), 6.7)
            self.assertEqual(q["preserved_series_id"], "LFS_unemployment_rate_v2062815")

            scores_path = launch_dir / "lineage" / "temperature_scores.json"
            self.assertTrue(scores_path.is_file())
            staged_scores = json.loads(scores_path.read_text(encoding="utf-8"))
            self.assertEqual(_ca_unemployment_as_of(staged_scores), ca_as_of_before)
            self.assertEqual(_ca_unemployment_as_of(staged_scores), q["preserved_period"])

            staged_hist = launch_dir / "lineage" / "history"
            self.assertFalse(
                _history_has_period(
                    staged_hist,
                    country="CA",
                    component="Labor.unemployment",
                    period="2026-11",
                    series_id="wrong_series",
                )
            )
            self.assertTrue(
                _history_has_period(
                    staged_hist,
                    country="US",
                    component="Labor.unemployment",
                    period="2026-11",
                    series_id="UNRATE",
                )
            )

            appended_ids = {p["catalog_id"] for p in result["appended_points"]}
            self.assertIn("US.Labor.unemployment", appended_ids)
            self.assertNotIn("CA.Labor.unemployment", appended_ids)
            us_rows = [p for p in result["appended_points"] if p["catalog_id"] == "US.Labor.unemployment"]
            self.assertEqual(us_rows[0]["period"], "2026-11")

            warn = [w for w in result.get("availability_warnings") or [] if w.get("reason") == "quarantined_observation"]
            self.assertEqual(len(warn), 1)
            self.assertEqual(warn[0]["rejection_reason"], "partial_series_mismatch")

            _assert_canonical_unchanged(self, self.canonical_before)

    def test_wrong_transform_quarantines_sibling_retained(self) -> None:
        bad_ca = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "series_id": "LFS_unemployment_rate_v2062815",
            "period": "2026-11",
            "value": 6.5,
            "transformation": "yoy_pct",
        }
        good_us = {
            "country": "US",
            "catalog_id": "US.Labor.unemployment",
            "role": "scored",
            "series_id": "UNRATE",
            "period": "2026-11",
            "value": 4.25,
            "transformation": "percent",
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            shutil.copytree(FIXTURE_HISTORY_DIR, canonical)
            launch_dir = tmp_path / "launch"
            launch_dir.mkdir()
            result = stage_verified_lineage(
                launch_dir=launch_dir,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=[bad_ca, good_us],
                mode="fixture",
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["quarantines"][0]["reason"], "partial_transform_mismatch")
            self.assertIn("US.Labor.unemployment", {p["catalog_id"] for p in result["appended_points"]})
            _assert_canonical_unchanged(self, self.canonical_before)

    def test_idempotency_and_second_merge(self) -> None:
        bad_ca = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "series_id": "wrong_series",
            "period": "2026-11",
            "value": 6.5,
            "transformation": "percent",
        }
        good_us = {
            "country": "US",
            "catalog_id": "US.Labor.unemployment",
            "role": "scored",
            "series_id": "UNRATE",
            "period": "2026-11",
            "value": 4.3,
            "transformation": "percent",
        }
        points = [bad_ca, good_us]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            shutil.copytree(FIXTURE_HISTORY_DIR, canonical)
            canonical_frozen = _sha256_dir(canonical)

            launch1 = tmp_path / "launch1"
            launch1.mkdir()
            first = stage_verified_lineage(
                launch_dir=launch1,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=points,
                mode="fixture",
            )
            self.assertTrue(first["ok"])
            self.assertEqual(first["quarantines"][0]["period"], "2026-11")

            launch2 = tmp_path / "launch2"
            launch2.mkdir()
            second = stage_verified_lineage(
                launch_dir=launch2,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=points,
                mode="fixture",
            )
            self.assertTrue(second["ok"])
            self.assertEqual(second["quarantines"][0]["reason"], first["quarantines"][0]["reason"])
            self.assertEqual(len(first["appended_points"]), len(second["appended_points"]))
            self.assertEqual(_sha256_dir(canonical), canonical_frozen)

            canonical_after = tmp_path / "canonical_merged"
            staged_hist = launch1 / "lineage" / "history"
            shutil.copytree(staged_hist, canonical_after)

            launch3 = tmp_path / "launch3"
            launch3.mkdir()
            third = stage_verified_lineage(
                launch_dir=launch3,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical_after,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=points,
                mode="fixture",
            )
            self.assertTrue(third["ok"])
            self.assertEqual(third["quarantines"][0]["preserved_value"], first["quarantines"][0]["preserved_value"])
            us_appended = [p for p in third["appended_points"] if p["catalog_id"] == "US.Labor.unemployment"]
            self.assertEqual(len(us_appended), 0)

    def test_future_release_fails_closed_alone_and_mixed(self) -> None:
        wrong = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "series_id": "wrong_series",
            "period": "2026-11",
            "value": 6.5,
            "transformation": "percent",
        }
        future_only = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "series_id": "LFS_unemployment_rate_v2062815",
            "period": "2027-01",
            "value": 6.5,
            "transformation": "percent",
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            shutil.copytree(FIXTURE_HISTORY_DIR, canonical)

            for label, pts in (("alone", [future_only]), ("mixed", [wrong, future_only])):
                with self.subTest(case=label):
                    launch_dir = tmp_path / f"launch_{label}"
                    launch_dir.mkdir()
                    result = stage_verified_lineage(
                        launch_dir=launch_dir,
                        checked_at=CHECKED_AT,
                        canonical_history_dir=canonical,
                        calibration_path=FIXTURE_CALIBRATION_PATH,
                        points=pts,
                        mode="fixture",
                    )
                    self.assertFalse(result["ok"])
                    self.assertEqual(result.get("error"), "score_lineage_rejected")
                    self.assertEqual(result["appended_count"], 0)
                    self.assertFalse((launch_dir / "lineage" / "temperature_scores.json").is_file())
                    reasons = {(r["id"], r["period"], r["reason"]) for r in result["rejections"]}
                    self.assertIn(("CA.Labor.unemployment", "2027-01", "future_release"), reasons)
                    if label == "mixed":
                        self.assertIn(
                            ("CA.Labor.unemployment", "2026-11", "partial_series_mismatch"),
                            reasons,
                        )
            _assert_canonical_unchanged(self, self.canonical_before)

    def test_partial_malformed_fails_closed(self) -> None:
        malformed = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "period": "2026-11",
            "value": 6.5,
            "transformation": "percent",
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            shutil.copytree(FIXTURE_HISTORY_DIR, canonical)
            launch_dir = tmp_path / "launch"
            launch_dir.mkdir()
            result = stage_verified_lineage(
                launch_dir=launch_dir,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=[malformed],
                mode="fixture",
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result.get("error"), "score_lineage_rejected")
            self.assertFalse((launch_dir / "lineage" / "temperature_scores.json").is_file())
        _assert_canonical_unchanged(self, self.canonical_before)

    def test_quality_gate_fold_observation_quarantines(self) -> None:
        row = {
            "series_id": "US.Inflation.headline",
            "country": "US",
            "role": "scored",
            "weight": 1.0,
            "status": "checked_unchanged",
            "release_due": False,
            "observation_period": "2026-10",
        }
        gate = evaluate_gate(rows=[row], families=_minimal_passing_market_families())
        self.assertEqual(gate["outcome"], "PASS")
        lineage = {
            "partial_series": ["CA.Labor.unemployment"],
            "quarantines": [
                {
                    "id": "CA.Labor.unemployment",
                    "reason": "partial_series_mismatch",
                    "disposition": "quarantined",
                }
            ],
        }
        folded = fold_observation_quarantines(gate, lineage)
        self.assertEqual(folded["coverage"], "PARTIAL")
        self.assertIn("CA.Labor.unemployment", folded["partial_series"])
        self.assertEqual(len(folded["observation_quarantines"]), 1)
        self.assertEqual(folded["outcome"], "PASS")

        launch = {
            "stages": {
                "01_ingest": {
                    "status": "succeeded",
                    "details": {
                        "rows": [row],
                        "lineage": lineage,
                    },
                },
                "02_acquire": {"status": "succeeded", "details": {}},
            }
        }
        ctx = {"root": str(ROOT), "overnight_store_root": str(ROOT / "data" / "overnight")}
        receipt = quality_gate_run(launch, ctx)
        details = receipt.get("details") or {}
        self.assertEqual(details.get("coverage"), "PARTIAL")
        self.assertIn("CA.Labor.unemployment", details.get("partial_series") or [])
        self.assertIsNotNone(details.get("observation_quarantines"))
        self.assertNotEqual(details.get("outcome"), "BLOCKED")

    def test_quarantine_does_not_hide_dropped_eligible_print(self) -> None:
        """A wrong id on a series must not hide a newer eligible print of that series."""
        bad_us = {
            "country": "US",
            "catalog_id": "US.Labor.unemployment",
            "role": "scored",
            "series_id": "wrong_series",
            "period": "2026-11",
            "value": 9.0,
            "transformation": "percent",
        }
        good_ca = {
            "country": "CA",
            "catalog_id": "CA.Labor.unemployment",
            "role": "scored",
            "series_id": "LFS_unemployment_rate_v2062815",
            "period": "2026-11",
            "value": 6.6,
            "transformation": "percent",
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            canonical = tmp_path / "canonical"
            shutil.copytree(FIXTURE_HISTORY_DIR, canonical)
            obs = tmp_path / "observations"
            obs.mkdir()
            (obs / "us.json").write_text(
                json.dumps(
                    {
                        "country": "US",
                        "observations": [
                            {
                                "series_id": "UNRATE",
                                "period": "2026-11",
                                "transformation": "percent",
                                "value": 4.4,
                                "role": "scored",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            launch_dir = tmp_path / "launch"
            launch_dir.mkdir()
            result = stage_verified_lineage(
                launch_dir=launch_dir,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION_PATH,
                points=[bad_us, good_ca],
                observations_dir=obs,
                mode="fixture",
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result.get("error"), "score_lineage_rejected")
            self.assertEqual(result["appended_count"], 0)
            self.assertFalse((launch_dir / "lineage" / "temperature_scores.json").is_file())
            reasons = {(row.get("id"), row.get("reason")) for row in result.get("rejections") or []}
            self.assertIn(("US.Labor.unemployment", "newer_source_not_scored"), reasons)
            self.assertIn(("US.Labor.unemployment", "partial_series_mismatch"), reasons)
            self.assertFalse(
                _history_has_period(
                    launch_dir / "lineage" / "history",
                    country="CA",
                    component="Labor.unemployment",
                    period="2026-11",
                )
            )
            _assert_canonical_unchanged(self, self.canonical_before)

    def test_apply_lineage_to_macro_hard_copies_quarantines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            launch_dir = Path(tmp) / "launch"
            lineage_dir = launch_dir / "lineage"
            lineage_dir.mkdir(parents=True)
            scores = {"version": 3, "countries": {}}
            (lineage_dir / "temperature_scores.json").write_text(
                json.dumps(scores) + "\n",
                encoding="utf-8",
            )
            summary = {
                "provenance_sha256": "abc",
                "checked_at": CHECKED_AT,
                "appended_points": [],
                "partial": True,
                "partial_series": ["CA.Labor.unemployment"],
                "quarantines": [{"id": "CA.Labor.unemployment", "reason": "partial_series_mismatch"}],
            }
            out = apply_lineage_to_macro_hard({}, launch_dir, summary)
            sl = out["macro_hard"]["extra"]["score_lineage"]
            self.assertEqual(sl["quarantines"], summary["quarantines"])
            self.assertEqual(sl["partial_series"], summary["partial_series"])
            self.assertTrue(sl["partial"])


if __name__ == "__main__":
    unittest.main()
