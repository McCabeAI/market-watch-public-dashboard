"""Replay the saved 1 Dec 2026 ingestion without touching canonical state.

The launch mwl-20261201T104631Z-2af4dd48 failed before freeze because the
Canadian household income and spending prints kept their source ids. This
replay uses the observation stores and temperature histories pinned from
commit a874c4cf5f0ad0191f36a84fc600c333c700d2f7, copied into scratch
directories, and builds the research evidence packet through the offline
fixture freeze. It does not read the live history or the live launch store.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from scripts.dashboard_repair.source_health import build_source_health_snapshot
from scripts.macro_ingestion.score_bridge import points_from_observation_stores
from scripts.market_watch_launch.lineage import apply_lineage_to_macro_hard, stage_verified_lineage
from scripts.market_watch_launch.quality_gate import fold_observation_quarantines
from scripts.overnight.clock import parse_iso
from scripts.overnight.constants import FIXTURE_MARKET_STATE, ROOT
from scripts.overnight.evidence import freeze_snapshot
from scripts.overnight.pipeline import run_stage
from scripts.overnight.store import OvernightStore, sha256_json
from scripts.temperature_level import (
    HISTORY_DIR,
    STATE_PATH,
    build_score_state,
    compute_state,
    load_history,
)
from tests.dec1_lineage_fixture import (
    CALIBRATION_PATH as FIXTURE_CALIBRATION,
    CHECKED_AT,
    HISTORY_DIR as FIXTURE_HISTORY,
    OBSERVATIONS_DIR as OBS_DIR,
    SOURCE_COMMIT,
    load_dec1_catalog,
    verify_fixture,
)

LAUNCH_ID = "mwl-20261201T104631Z-2af4dd48"
LAUNCH_DIR = ROOT / "data" / "market_watch_launches" / LAUNCH_ID
WHEN = parse_iso(CHECKED_AT)
INCOME_SCORE = "household_disposable_income_v62305981"
SPENDING_SCORE = "household_final_consumption_qq_v1594571755"
INCOME_Q3 = 0.3280831485729774
SPENDING_Q3 = 0.5


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _history_shas() -> dict[str, str]:
    return {path.name: _sha(path) for path in sorted(HISTORY_DIR.glob("*.json"))}


def _component_rows(history_dir: Path, country: str, component: str) -> list[dict]:
    doc = json.loads((history_dir / f"{country.lower()}.json").read_text(encoding="utf-8"))
    return list(doc["components"][component]["observations"])


def _row(rows: list[dict], period: str, series_id: str) -> dict | None:
    for row in rows:
        if row.get("reference_period") == period and row.get("series_id") == series_id:
            return row
    return None


class Dec1ConsumerLineageReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        verify_fixture()
        self.history_before = _history_shas()
        self.scores_before = _sha(STATE_PATH)
        self.launch_before = _sha(LAUNCH_DIR / "launch.json")
        self.catalog = load_dec1_catalog()

    def tearDown(self) -> None:
        self.assertEqual(_history_shas(), self.history_before)
        self.assertEqual(_sha(STATE_PATH), self.scores_before)
        self.assertEqual(_sha(LAUNCH_DIR / "launch.json"), self.launch_before)

    def _stage(self, root: Path, *, observations: Path | None = None, points: list | None = None, canonical: Path | None = None):
        if canonical is None:
            canonical = root / "canonical"
            shutil.copytree(FIXTURE_HISTORY, canonical)
        launch_dir = root / "launch"
        launch_dir.mkdir()
        with mock.patch(
            "scripts.market_watch_launch.lineage.load_catalog",
            return_value=self.catalog,
        ):
            result = stage_verified_lineage(
                launch_dir=launch_dir,
                checked_at=CHECKED_AT,
                canonical_history_dir=canonical,
                calibration_path=FIXTURE_CALIBRATION,
                observations_dir=observations,
                points=points,
                mode="fixture",
            )
        return result, launch_dir

    def _points(self) -> list:
        return points_from_observation_stores(
            observations_dir=OBS_DIR,
            catalog=self.catalog,
            checked_at=CHECKED_AT,
        )

    def test_saved_dec1_observations_merge_q3_and_keep_other_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result, launch_dir = self._stage(root, observations=OBS_DIR)
            self.assertTrue(result["ok"], result.get("rejections") or result.get("error"))
            self.assertFalse(result.get("partial"))
            self.assertEqual(result.get("rejections"), [])
            self.assertEqual(result.get("quarantines"), [])
            appended = {(row["catalog_id"], row["period"], row["value"]) for row in result["appended_points"]}
            self.assertIn(("CA.Consumer.income", "2026-Q3", INCOME_Q3), appended)
            self.assertIn(("CA.Consumer.spending", "2026-Q3", SPENDING_Q3), appended)
            self.assertIn(("CA.Activity.gdp_domestic_demand", "2026-Q3", 0.5), appended)
            self.assertIn(("EA.Inflation.headline", "2026-11", 3.7), appended)
            self.assertIn(("EA.Inflation.underlying", "2026-11", 2.4), appended)
            self.assertEqual(len(appended), 5)

            staged = launch_dir / "lineage" / "history"
            income = _row(_component_rows(staged, "CA", "Consumer.income"), "2026-Q3", INCOME_SCORE)
            spending = _row(_component_rows(staged, "CA", "Consumer.spending"), "2026-Q3", SPENDING_SCORE)
            self.assertIsNotNone(income)
            self.assertIsNotNone(spending)
            assert income is not None and spending is not None
            self.assertEqual(income["source_series_id"], "v62305981_derived_qq")
            self.assertEqual(income["transformation"], "qoq_sa_pct")
            self.assertEqual(income["revision_status"], "final")
            self.assertEqual(income["vintage"], "latest_available:7723896f401c")
            self.assertNotIn("release_date", income)
            self.assertEqual(spending["source_series_id"], "v1594571755")
            self.assertEqual(spending["transformation"], "qoq_sa_pct")
            self.assertEqual(spending["vintage"], "latest_available:04ed0a0323a0")
            self.assertNotIn("release_date", spending)
            q2_income = _row(_component_rows(staged, "CA", "Consumer.income"), "2026-Q2", INCOME_SCORE)
            q2_spending = _row(_component_rows(staged, "CA", "Consumer.spending"), "2026-Q2", SPENDING_SCORE)
            self.assertEqual(q2_income["value"], 2.12)
            self.assertEqual(q2_income["release_date"], "2026-08-28")
            self.assertEqual(q2_spending["value"], 0.8)

            scores = json.loads((launch_dir / "lineage" / "temperature_scores.json").read_text(encoding="utf-8"))
            pinned_cal = json.loads(FIXTURE_CALIBRATION.read_text(encoding="utf-8"))
            recomputed = build_score_state(pinned_cal, compute_state(pinned_cal, load_history(staged)))
            for component, value, as_of in (
                ("income", 0.3281, "2026-Q3"),
                ("spending", 0.5, "2026-Q3"),
            ):
                staged_block = scores["countries"]["CA"]["Consumer"]["component_state"][component]
                fresh_block = recomputed["countries"]["CA"]["Consumer"]["component_state"][component]
                self.assertEqual(staged_block["as_of"], as_of)
                self.assertEqual(staged_block["transform_value"], value)
                for key in ("level", "impulse", "transform_value", "as_of"):
                    self.assertEqual(staged_block[key], fresh_block[key])

            canonical_input = root / "canonical" / "ca.json"
            self.assertEqual(_sha(canonical_input), _sha(FIXTURE_HISTORY / "ca.json"))
            self.assertEqual(SOURCE_COMMIT, "a874c4cf5f0ad0191f36a84fc600c333c700d2f7")

            again_root = root / "again"
            again_root.mkdir()
            again, _ = self._stage(again_root, observations=OBS_DIR)
            again_keys = {(row["catalog_id"], row["period"], row["value"]) for row in again["appended_points"]}
            self.assertEqual(again_keys, appended)

            staged_as_canonical = root / "from_staged"
            staged_as_canonical.mkdir()
            second, _ = self._stage(staged_as_canonical, observations=OBS_DIR, canonical=staged)
            self.assertTrue(second["ok"], second.get("rejections") or second.get("error"))
            self.assertEqual(second["appended_count"], 0)

            packet = self._freeze_packet(root, launch_dir, result)
            self.assertEqual(packet["type"], "OVERNIGHT_EVIDENCE_SNAPSHOT")
            self.assertFalse(packet["acquisition_allowed"])
            digest = sha256_json({k: v for k, v in packet.items() if k != "packet_sha256"})
            self.assertEqual(packet["packet_sha256"], digest)
            packet_income = packet["temperature_scores"]["countries"]["CA"]["Consumer"]["component_state"]["income"]
            self.assertEqual(packet_income["as_of"], "2026-Q3")
            self.assertEqual(packet_income["transform_value"], 0.3281)
            lineage = packet["families"]["macro_hard"]["extra"]["score_lineage"]
            self.assertEqual(lineage["partial"], False)
            self.assertEqual(
                sorted((row["catalog_id"], row["period"]) for row in lineage["appended"]),
                sorted((row["catalog_id"], row["period"]) for row in result["appended_points"]),
            )

    def test_wrong_identity_is_quarantined_and_other_updates_remain(self) -> None:
        points = self._points()
        income = next(
            point
            for point in points
            if point.get("catalog_id") == "CA.Consumer.income" and point.get("period") == "2026-Q3"
        )
        income["series_id"] = "wrong_series"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result, launch_dir = self._stage(root, points=points)
            self.assertTrue(result["ok"], result.get("rejections") or result.get("error"))
            self.assertEqual(result.get("rejections"), [])
            self.assertTrue(result["partial"])
            self.assertEqual(result["partial_series"], ["CA.Consumer.income"])
            quarantine = result["quarantines"][0]
            self.assertEqual(quarantine["reason"], "partial_series_mismatch")
            self.assertEqual(quarantine["disposition"], "quarantined")
            self.assertTrue(quarantine["stale"])
            self.assertEqual(quarantine["preserved_period"], "2026-Q2")
            self.assertEqual(quarantine["preserved_value"], 2.12)
            self.assertEqual(quarantine["preserved_series_id"], INCOME_SCORE)
            appended = {(row["catalog_id"], row["period"]) for row in result["appended_points"]}
            self.assertNotIn(("CA.Consumer.income", "2026-Q3"), appended)
            self.assertIn(("CA.Consumer.spending", "2026-Q3"), appended)
            self.assertIn(("CA.Activity.gdp_domestic_demand", "2026-Q3"), appended)
            self.assertIn(("EA.Inflation.headline", "2026-11"), appended)
            self.assertIn(("EA.Inflation.underlying", "2026-11"), appended)
            scores = json.loads((launch_dir / "lineage" / "temperature_scores.json").read_text(encoding="utf-8"))
            income_score = scores["countries"]["CA"]["Consumer"]["component_state"]["income"]
            spending_score = scores["countries"]["CA"]["Consumer"]["component_state"]["spending"]
            self.assertEqual(income_score["as_of"], "2026-Q2")
            self.assertEqual(income_score["transform_value"], 2.12)
            self.assertEqual(income_score["level"], 66.8)
            self.assertEqual(income_score["impulse"], 15.0)
            self.assertEqual(spending_score["as_of"], "2026-Q3")
            self.assertEqual(spending_score["transform_value"], 0.5)

            gate = fold_observation_quarantines(
                {"outcome": "PASS", "coverage": "COMPLETE", "eligible": True, "partial_series": []},
                {"partial_series": result["partial_series"], "quarantines": result["quarantines"]},
            )
            self.assertEqual(gate["outcome"], "PASS")
            self.assertEqual(gate["coverage"], "PARTIAL")
            self.assertTrue(gate["eligible"])
            self.assertEqual(gate["partial_series"], ["CA.Consumer.income"])
            self.assertEqual(gate["observation_quarantines"][0]["reason"], "partial_series_mismatch")

            families = apply_lineage_to_macro_hard(
                {"macro_hard": {"status": "fresh", "extra": {}}},
                launch_dir,
                result,
            )
            visible = families["macro_hard"]["extra"]["score_lineage"]
            self.assertTrue(visible["partial"])
            self.assertEqual(visible["partial_series"], ["CA.Consumer.income"])
            self.assertEqual(visible["quarantines"][0]["preserved_period"], "2026-Q2")

            health = build_source_health_snapshot(
                [
                    {
                        "id": "CA.Consumer.income",
                        "country": "CA",
                        "dimension": "Consumer",
                        "component": "income",
                    }
                ],
                {
                    "checked_at": CHECKED_AT,
                    "rows": [
                        {
                            "series_id": "CA.Consumer.income",
                            "status": "checked",
                            "observation_period": "2026-Q3",
                        }
                    ],
                    "quality": {"partial_series": gate["partial_series"], "blocked_sources": []},
                },
            )
            self.assertEqual(health["rows"][0]["bucket"], "partial")

            packet = self._freeze_packet(root, launch_dir, result)
            packet_lineage = packet["families"]["macro_hard"]["extra"]["score_lineage"]
            self.assertEqual(packet_lineage["partial_series"], ["CA.Consumer.income"])
            packet_income = packet["temperature_scores"]["countries"]["CA"]["Consumer"]["component_state"]["income"]
            self.assertEqual(packet_income["as_of"], "2026-Q2")
            self.assertEqual(packet_income["transform_value"], 2.12)

            staged = launch_dir / "lineage" / "history"
            replay_root = root / "replay"
            replay_root.mkdir()
            second, _ = self._stage(replay_root, points=points, canonical=staged)
            self.assertTrue(second["ok"], second.get("rejections") or second.get("error"))
            self.assertEqual(second["appended_count"], 0)
            self.assertEqual(second["quarantines"][0]["preserved_period"], "2026-Q2")
            self.assertEqual(second["quarantines"][0]["preserved_value"], 2.12)

    def test_wrong_transform_quarantines_without_scoring(self) -> None:
        points = self._points()
        income = next(
            point
            for point in points
            if point.get("catalog_id") == "CA.Consumer.income" and point.get("period") == "2026-Q3"
        )
        income["transformation"] = "yoy_pct"
        with tempfile.TemporaryDirectory() as tmp:
            result, launch_dir = self._stage(Path(tmp), points=points)
            self.assertTrue(result["ok"], result.get("rejections") or result.get("error"))
            self.assertEqual(result["quarantines"][0]["reason"], "partial_transform_mismatch")
            self.assertEqual(result["quarantines"][0]["preserved_value"], 2.12)
            scores = json.loads((launch_dir / "lineage" / "temperature_scores.json").read_text(encoding="utf-8"))
            income_score = scores["countries"]["CA"]["Consumer"]["component_state"]["income"]
            self.assertEqual(income_score["as_of"], "2026-Q2")
            self.assertEqual(income_score["transform_value"], 2.12)
            self.assertIn(
                "CA.Consumer.spending",
                {row["catalog_id"] for row in result["appended_points"]},
            )

    def _freeze_packet(self, root: Path, launch_dir: Path, lineage: dict) -> dict:
        state_root = root / "overnight"
        state_root.mkdir()
        run_id = "overnight-20261201-replay"
        market_state = ROOT / FIXTURE_MARKET_STATE
        run_stage(
            "collect",
            root=ROOT,
            state_root=state_root,
            run_id=run_id,
            when=WHEN,
            dry_run=True,
            offline=True,
            market_state_path=market_state,
        )
        run_stage(
            "pre_trader_delta",
            root=ROOT,
            state_root=state_root,
            run_id=run_id,
            when=WHEN,
            dry_run=True,
            offline=True,
            market_state_path=market_state,
        )
        store = OvernightStore(root=ROOT, state_root=state_root)
        staged_scores = json.loads((launch_dir / "lineage" / "temperature_scores.json").read_text(encoding="utf-8"))
        collect = store.read_artifact(run_id, "collect.json")
        families = apply_lineage_to_macro_hard(collect.get("families") or {}, launch_dir, lineage)
        macro = dict(families.get("macro_hard") or {})
        macro["temperature_scores"] = staged_scores
        families = {**families, "macro_hard": macro}
        collect = {**collect, "families": families, "temperature_scores": staged_scores}
        store.write_artifact(run_id, "collect.json", collect)
        delta = store.read_artifact(run_id, "pre_trader_delta.json")
        delta_families = apply_lineage_to_macro_hard(delta.get("families") or {}, launch_dir, lineage)
        delta_macro = dict(delta_families.get("macro_hard") or {})
        delta_macro["temperature_scores"] = staged_scores
        delta_families = {**delta_families, "macro_hard": delta_macro}
        delta = {**delta, "families": delta_families}
        store.write_artifact(run_id, "pre_trader_delta.json", delta)
        packet = freeze_snapshot(store, run_id=run_id, when=WHEN, reuse_open=False)
        self.assertEqual(packet["temperature_scores"], staged_scores)
        return packet


if __name__ == "__main__":
    unittest.main()
