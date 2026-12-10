"""Projection fields on transmission_history points (presentation-only)."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.prima_pressure.presentation import (
    _transmission_history_point,
    build_presentation,
)


def _copy_launch_dirs_for_runs(root: Path, run_ids: set[str]) -> None:
    launches = ROOT / "data/market_watch_launches"
    if not launches.is_dir() or not run_ids:
        return
    dest_root = root / "data/market_watch_launches"
    for launch_dir in launches.iterdir():
        if not launch_dir.is_dir():
            continue
        binding_path = launch_dir / "freeze_binding.json"
        if not binding_path.is_file():
            continue
        try:
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if binding.get("overnight_run_id") in run_ids:
            shutil.copytree(launch_dir, dest_root / launch_dir.name, dirs_exist_ok=True)


def _presentation_root_through_run(max_run_id: str) -> Path:
    root = Path(tempfile.mkdtemp())
    runs = ROOT / "data/overnight/runs"
    copied_run_ids: set[str] = set()
    for run_dir in sorted(runs.iterdir()):
        if not run_dir.is_dir() or run_dir.name > max_run_id:
            continue
        index_path = run_dir / "reviews/index.json"
        if not index_path.is_file():
            continue
        copied_run_ids.add(run_dir.name)
        dest = root / "data/overnight/runs" / run_dir.name / "reviews"
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(index_path, dest / "index.json")
        for review_dir in run_dir.joinpath("reviews").iterdir():
            if not review_dir.is_dir():
                continue
            out = dest / review_dir.name
            out.mkdir(parents=True, exist_ok=True)
            for name in ("review.json", "evidence_snapshot.json"):
                src = review_dir / name
                if src.is_file():
                    shutil.copy2(src, out / name)
    _copy_launch_dirs_for_runs(root, copied_run_ids)
    return root


def _force_review_status(root: Path, run_id: str, status: str) -> None:
    idx_path = root / "data/overnight/runs" / run_id / "reviews/index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    row = idx["reviews"][0]
    row["status"] = status
    if status == "accepted":
        row["accepted_at"] = row.get("frozen_at")
    else:
        row.pop("accepted_at", None)
    idx_path.write_text(json.dumps(idx, indent=2), encoding="utf-8")
    rj_path = root / "data/overnight/runs" / run_id / "reviews/review-001/review.json"
    meta = json.loads(rj_path.read_text(encoding="utf-8"))
    meta["status"] = status
    if status == "accepted":
        meta["accepted_at"] = meta.get("frozen_at") or row.get("accepted_at")
    else:
        meta.pop("accepted_at", None)
    rj_path.write_text(json.dumps(meta), encoding="utf-8")

_LEGACY_HISTORY_KEYS = (
    "observed_at",
    "source_id",
    "provenance",
    "brent_usd_1m_pct",
    "usdcad_1m_pct",
    "brent_cad_1m_pct",
    "fuel_h1_3m_pp_mid",
    "usdcad_spot",
)

_NEW_HISTORY_KEYS = (
    "fuel_h1_3m_basis",
    "fuel_h1_3m_direction",
    "fuel_h1_3m_pp_low",
    "fuel_h1_3m_pp_high",
    "fuel_h1_3m_coverage",
    "fuel_h1_3m_plot",
    "fuel_h1_3m_gap_reason",
    "fuel_h3_6m_basis",
    "fuel_h3_6m_direction",
    "fuel_h3_6m_pp_mid",
    "imported_h1_3m_direction",
    "imported_h3_6m_direction",
    "food_h1_3m_direction",
    "food_h3_6m_direction",
)


def _observation(source_id: str = "run/review-001") -> dict[str, Any]:
    return {
        "observed_at": "2026-12-03T00:00:00-05:00",
        "source_id": source_id,
    }


def _minimal_tx(
    *,
    h1: dict[str, Any] | None = None,
    h3: dict[str, Any] | None = None,
    imported_h1: str | None = "neutral",
    imported_h3: str | None = "down",
    food_h1: str | None = "up",
    food_h3: str | None = "mixed",
    provenance: str = "live_observed",
    energy_notes: list[str] | None = None,
    missing_inputs: list[dict[str, Any]] | None = None,
    decomposition: dict[str, float] | None = None,
) -> dict[str, Any]:
    h1 = h1 or {}
    h3 = h3 or {}
    decomp = decomposition or {"usd_leg": -0.05, "fx_leg": 0.02, "combined": -0.03}

    def _rem(h1d: dict[str, Any], h3d: dict[str, Any]) -> dict[str, Any]:
        return {"h1_3m": h1d, "h3_6m": h3d}

    def _ch(direction_h1: str | None, direction_h3: str | None) -> dict[str, Any]:
        out: dict[str, Any] = {"remaining": _rem({}, {})}
        if direction_h1 is not None:
            out["remaining"]["h1_3m"] = {"direction": direction_h1}
        if direction_h3 is not None:
            out["remaining"]["h3_6m"] = {"direction": direction_h3}
        return out

    energy: dict[str, Any] = {
        "observed_change": {"decomposition": decomp},
        "remaining": _rem(h1, h3),
    }
    if energy_notes:
        energy["notes"] = list(energy_notes)

    tx: dict[str, Any] = {
        "provenance": provenance,
        "channels": {
            "energy_direct_fuel": energy,
            "imported_non_energy_goods": _ch(imported_h1, imported_h3),
            "food_and_non_energy_inputs": _ch(food_h1, food_h3),
        },
    }
    if missing_inputs is not None:
        tx["missing_inputs"] = missing_inputs
    return tx


def _history_row(pres: dict[str, Any], source_id: str) -> dict[str, Any]:
    for row in pres.get("transmission_history") or []:
        if row.get("source_id") == source_id:
            return row
    raise AssertionError(f"no transmission_history row for {source_id}")


class TransmissionHistoryProjectionSyntheticTest(unittest.TestCase):
    def test_numeric_range_low_not_equal_high(self) -> None:
        tx = _minimal_tx(
            h1={
                "basis": "range",
                "direction": "down",
                "pp_low": -0.10,
                "pp_mid": -0.08,
                "pp_high": -0.06,
                "coverage": "full",
            },
            h3={"basis": "numerical", "direction": "down", "pp_mid": -0.12},
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "numeric")
        self.assertIsNone(row["fuel_h1_3m_gap_reason"])
        self.assertEqual(row["fuel_h1_3m_basis"], "range")
        self.assertAlmostEqual(row["fuel_h1_3m_pp_mid"], -0.08)
        self.assertAlmostEqual(row["fuel_h1_3m_pp_low"], -0.10)
        self.assertAlmostEqual(row["fuel_h1_3m_pp_high"], -0.06)
        self.assertAlmostEqual(row["fuel_h3_6m_pp_mid"], -0.12)

    def test_numerical_point_equal_bounds(self) -> None:
        tx = _minimal_tx(
            h1={
                "basis": "numerical",
                "direction": "up",
                "pp_low": 0.05,
                "pp_mid": 0.05,
                "pp_high": 0.05,
            },
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "numeric")
        self.assertAlmostEqual(row["fuel_h1_3m_pp_low"], 0.05)
        self.assertAlmostEqual(row["fuel_h1_3m_pp_mid"], 0.05)
        self.assertAlmostEqual(row["fuel_h1_3m_pp_high"], 0.05)

    def test_directional_only(self) -> None:
        tx = _minimal_tx(
            h1={"basis": "directional", "direction": "down", "pp_mid": None},
            provenance="reconstructed_from_frozen_v1",
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "gap")
        self.assertEqual(row["fuel_h1_3m_gap_reason"], "directional_only")
        self.assertIsNone(row["fuel_h1_3m_pp_mid"])
        self.assertIsNone(row["fuel_h1_3m_pp_low"])

    def test_missing_unavailable(self) -> None:
        tx = _minimal_tx(h1={"basis": "unavailable", "direction": "unavailable"})
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "gap")
        self.assertEqual(row["fuel_h1_3m_gap_reason"], "missing")

    def test_invalid_futures_note(self) -> None:
        tx = _minimal_tx(
            h1={
                "basis": "range",
                "direction": "down",
                "pp_low": -0.1,
                "pp_mid": -0.08,
                "pp_high": -0.06,
            },
            energy_notes=["invalid_futures_inputs"],
            missing_inputs=[{"input": "energy_direct_fuel", "reason": "invalid_futures_inputs"}],
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "gap")
        self.assertEqual(row["fuel_h1_3m_gap_reason"], "invalid")
        self.assertIsNone(row["fuel_h1_3m_pp_low"])
        self.assertIsNone(row["fuel_h1_3m_pp_high"])
        # Legacy mid follows guarded transmission (still numeric in raw dict until guard strips).
        self.assertAlmostEqual(row["fuel_h1_3m_pp_mid"], -0.08)

    def test_mixed_direction_with_numeric_range(self) -> None:
        tx = _minimal_tx(
            h1={
                "basis": "range",
                "direction": "mixed",
                "pp_low": -0.2,
                "pp_mid": -0.15,
                "pp_high": -0.1,
            },
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "numeric")
        self.assertEqual(row["fuel_h1_3m_direction"], "mixed")

    def test_bool_pp_values_rejected_on_new_keys(self) -> None:
        tx = _minimal_tx(
            h1={
                "basis": "range",
                "direction": "down",
                "pp_low": True,
                "pp_mid": -0.05,
                "pp_high": False,
            },
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["fuel_h1_3m_plot"], "numeric")
        self.assertIsNone(row["fuel_h1_3m_pp_low"])
        self.assertIsNone(row["fuel_h1_3m_pp_high"])

    def test_h3_directional_does_not_set_pp_mid(self) -> None:
        tx = _minimal_tx(
            h1={"basis": "numerical", "direction": "down", "pp_mid": -0.04},
            h3={"basis": "directional", "direction": "up", "pp_mid": 0.2},
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertIsNone(row["fuel_h3_6m_pp_mid"])
        self.assertEqual(row["fuel_h3_6m_direction"], "up")

    def test_channel_directions_not_from_decomposition(self) -> None:
        tx = _minimal_tx(
            h1={"basis": "numerical", "direction": "down", "pp_mid": -0.01},
            imported_h1=None,
            food_h1="neutral",
        )
        row = _transmission_history_point(_observation(), tx, None)
        self.assertEqual(row["imported_h1_3m_direction"], "unavailable")
        self.assertEqual(row["food_h1_3m_direction"], "neutral")


class TransmissionHistoryProjectionIntegrationTest(unittest.TestCase):
    def _accept_through(self, max_run_id: str) -> dict[str, Any]:
        tmp_root = _presentation_root_through_run(max_run_id)
        try:
            if max_run_id >= "overnight-20261203":
                _force_review_status(tmp_root, "overnight-20261203", "accepted")
            return build_presentation(tmp_root)
        finally:
            shutil.rmtree(tmp_root)

    def test_through_dec03_accepted_numeric_row(self) -> None:
        pres = self._accept_through("overnight-20261203")
        row = _history_row(pres, "overnight-20261203/review-001")
        self.assertEqual(row["provenance"], "live_observed")
        self.assertEqual(row["fuel_h1_3m_plot"], "numeric")
        self.assertEqual(row["fuel_h1_3m_basis"], "range")
        self.assertEqual(row["fuel_h1_3m_direction"], "down")
        self.assertAlmostEqual(row["fuel_h1_3m_pp_mid"], -0.085, delta=0.02)
        self.assertAlmostEqual(row["fuel_h1_3m_pp_low"], -0.104, delta=0.02)
        self.assertAlmostEqual(row["fuel_h1_3m_pp_high"], -0.067, delta=0.02)

    def test_through_nov30_accepted_directional_only(self) -> None:
        tmp_root = _presentation_root_through_run("overnight-20261130")
        try:
            pres = build_presentation(tmp_root)
        finally:
            shutil.rmtree(tmp_root)
        row = _history_row(pres, "overnight-20261130/review-001")
        self.assertEqual(row["fuel_h1_3m_plot"], "gap")
        self.assertEqual(row["fuel_h1_3m_gap_reason"], "directional_only")
        self.assertIsNone(row["fuel_h1_3m_pp_mid"])
        self.assertEqual(row["fuel_h1_3m_direction"], "down")

    def test_no_future_leakage_dec03_row(self) -> None:
        pres_early = self._accept_through("overnight-20261203")
        pres_late = self._accept_through("overnight-20261210")
        early = _history_row(pres_early, "overnight-20261203/review-001")
        late = _history_row(pres_late, "overnight-20261203/review-001")
        self.assertAlmostEqual(early["fuel_h1_3m_pp_mid"], late["fuel_h1_3m_pp_mid"])
        self.assertAlmostEqual(early["fuel_h1_3m_pp_low"], late["fuel_h1_3m_pp_low"])
        self.assertAlmostEqual(early["fuel_h1_3m_pp_high"], late["fuel_h1_3m_pp_high"])

    def test_pending_frozen_then_accepted_dec03(self) -> None:
        tmp_root = _presentation_root_through_run("overnight-20261203")
        try:
            _force_review_status(tmp_root, "overnight-20261203", "frozen")
            pres_frozen = build_presentation(tmp_root)
            hist_frozen = [p["source_id"] for p in pres_frozen.get("transmission_history") or []]
            self.assertNotIn("overnight-20261203/review-001", hist_frozen)
            _force_review_status(tmp_root, "overnight-20261203", "accepted")
            pres_accepted = build_presentation(tmp_root)
        finally:
            shutil.rmtree(tmp_root)
        hist_accepted = [p["source_id"] for p in pres_accepted.get("transmission_history") or []]
        self.assertEqual(hist_accepted.count("overnight-20261203/review-001"), 1)

    def test_legacy_keys_on_real_row(self) -> None:
        pres = self._accept_through("overnight-20261203")
        row = _history_row(pres, "overnight-20261203/review-001")
        for key in _LEGACY_HISTORY_KEYS:
            self.assertIn(key, row)
        for key in _NEW_HISTORY_KEYS:
            self.assertIn(key, row)


if __name__ == "__main__":
    unittest.main()