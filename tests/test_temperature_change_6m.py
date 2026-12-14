from __future__ import annotations

import copy
import subprocess
import json
import unittest
from pathlib import Path

from scripts.temperature_level import (
    CHANGE_MONTHS,
    build_score_state,
    calibration_with_staged_weights,
    change_direction,
    compute_state,
    load_calibration,
    load_history,
    load_state,
    months_before,
    scores_match_staged,
    unemployment_turn,
    validate_state,
)

_NEW_KEYS = ("change_6m", "direction_6m", "change_6m_from", "unemployment_turn")


def _history(values: dict[str, float]) -> dict:
    return {
        "components": {
            "Labor.unemployment": {
                "observations": [
                    {"reference_period": p, "value": v, "transformation": "percent", "series_id": "UNRATE"}
                    for p, v in values.items()
                ]
            }
        }
    }


def _months(start_year: int, start_month: int, values: list[float]) -> dict[str, float]:
    out: dict[str, float] = {}
    y, m = start_year, start_month
    for v in values:
        out[f"{y}-{m:02d}"] = v
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


class SixMonthChangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cal = load_calibration()
        cls.histories = load_history()
        cls.computed = compute_state(cls.cal, cls.histories)

    def test_months_before_steps_calendar_months(self) -> None:
        self.assertEqual(months_before("2026-12", 6), "2026-06")
        self.assertEqual(months_before("2026-03", 6), "2025-09")
        self.assertEqual(months_before("2026-01", 1), "2025-12")

    def test_direction_thresholds(self) -> None:
        self.assertIsNone(change_direction(None, self.cal))
        self.assertEqual(change_direction(5.0, self.cal), "warming")
        self.assertEqual(change_direction(-5.0, self.cal), "cooling")
        self.assertEqual(change_direction(4.99, self.cal), "static")
        self.assertEqual(change_direction(-4.99, self.cal), "static")

    def test_change_is_level_minus_replayed_level(self) -> None:
        cutoff = self.computed["cutoff"]
        prior_cutoff = months_before(cutoff, CHANGE_MONTHS)
        prior = compute_state(self.cal, self.histories, prior_cutoff, with_change=False)
        seen = 0
        for country, dims in self.computed["countries"].items():
            for dimension, dim in dims.items():
                before = prior["countries"][country][dimension]
                if dim["change_6m"] is None:
                    self.assertIsNone(dim["direction_6m"])
                    self.assertIsNone(dim["change_6m_from"])
                    continue
                seen += 1
                self.assertEqual(dim["coverage"], before["coverage"])
                self.assertAlmostEqual(dim["change_6m"], round(dim["level"] - before["level"], 2), places=2)
                self.assertEqual(dim["change_6m_from"], prior_cutoff)
                self.assertEqual(dim["direction_6m"], change_direction(dim["change_6m"], self.cal))
        self.assertGreater(seen, 0)

    def test_new_readings_never_move_level_impulse_or_direction(self) -> None:
        plain = compute_state(self.cal, self.histories, with_change=False)
        for country, dims in self.computed["countries"].items():
            for dimension, dim in dims.items():
                stripped = {k: v for k, v in dim.items() if k not in _NEW_KEYS}
                self.assertEqual(stripped, plain["countries"][country][dimension])

    def test_state_carries_new_readings_and_matches_staged(self) -> None:
        state = build_score_state(self.cal, self.computed)
        validate_state(state)
        for dims in state["countries"].values():
            for dimension, entry in dims.items():
                for key in _NEW_KEYS[:3]:
                    self.assertIn(key, entry)
                self.assertEqual("unemployment_turn" in entry, dimension == "Labor")
        self.assertIsNone(scores_match_staged(load_state(), state))

    def test_state_without_new_fields_still_validates(self) -> None:
        state = copy.deepcopy(build_score_state(self.cal, self.computed))
        for dims in state["countries"].values():
            for entry in dims.values():
                for key in _NEW_KEYS:
                    entry.pop(key, None)
        validate_state(state)

    def test_staged_state_from_before_the_readings_still_matches(self) -> None:
        state = build_score_state(self.cal, self.computed)
        older = copy.deepcopy(state)
        for dims in older["countries"].values():
            for entry in dims.values():
                for key in _NEW_KEYS:
                    entry.pop(key, None)
        self.assertIsNone(scores_match_staged(older, state))

    def test_staged_reading_is_still_compared_strictly(self) -> None:
        state = build_score_state(self.cal, self.computed)
        tampered = copy.deepcopy(state)
        tampered["countries"]["US"]["Inflation"]["change_6m"] = 999.0
        self.assertIn("change_6m", scores_match_staged(tampered, state) or "")

    def test_existing_scores_unchanged_against_main(self) -> None:
        """Everything that was in the committed state on the base branch is still there, byte for byte in value."""
        repo = Path(__file__).resolve().parents[1]
        shown = subprocess.run(
            ["git", "show", "origin/main:data/temperature_scores.json"], cwd=repo, capture_output=True, text=True
        )
        if shown.returncode != 0:
            self.skipTest("origin/main not available")
        base = json.loads(shown.stdout)
        # Compare under the weights the base branch recorded, so this holds
        # across a weights change as well.
        cal = calibration_with_staged_weights(self.cal, base)
        state = copy.deepcopy(build_score_state(cal, compute_state(cal, self.histories)))
        for dims in state["countries"].values():
            for entry in dims.values():
                for key in _NEW_KEYS:
                    entry.pop(key, None)
        if base.get("score_inputs_last_ingested_at") != state.get("score_inputs_last_ingested_at"):
            self.skipTest("base branch scored different inputs")
        self.assertIsNone(scores_match_staged(base, state))


class UnemploymentTurnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cal = load_calibration()

    def test_flat_unemployment_is_steady(self) -> None:
        hist = _history(_months(2025, 1, [4.0] * 16))
        out = unemployment_turn(self.cal, hist, "US", "2026-04")
        self.assertEqual(out["gap"], 0.0)
        self.assertEqual(out["state"], "steady")
        self.assertEqual(out["sahm_gap"], 0.0)
        self.assertFalse(out["sahm_triggered"])
        self.assertEqual(out["missing_months"], [])

    def test_rising_unemployment_is_worsening_and_matches_hand_arithmetic(self) -> None:
        values = [4.0] * 12 + [4.2, 4.4, 4.6, 4.8]
        hist = _history(_months(2025, 1, values))
        out = unemployment_turn(self.cal, hist, "US", "2026-04")
        avg3 = (4.4 + 4.6 + 4.8) / 3
        prior12 = sum(values[3:15]) / 12
        self.assertAlmostEqual(out["gap"], round(avg3 - prior12, 2), places=2)
        self.assertEqual(out["state"], "worsening")
        self.assertEqual(out["as_of"], "2026-04")
        self.assertTrue(out["sahm_triggered"])

    def test_falling_unemployment_is_improving(self) -> None:
        hist = _history(_months(2025, 1, [5.0] * 12 + [4.8, 4.6, 4.4, 4.2]))
        out = unemployment_turn(self.cal, hist, "US", "2026-04")
        self.assertEqual(out["state"], "improving")
        self.assertFalse(out["sahm_triggered"])

    def test_one_missing_month_is_tolerated_and_reported(self) -> None:
        values = _months(2025, 1, [4.0] * 12 + [4.2, 4.4, 4.6, 4.8])
        del values["2026-02"]
        out = unemployment_turn(self.cal, _history(values), "US", "2026-04")
        self.assertEqual(out["missing_months"], ["2026-02"])
        self.assertEqual(out["state"], "worsening")
        self.assertIsNone(out["sahm_gap"])

    def test_two_missing_months_or_short_history_return_none(self) -> None:
        values = _months(2025, 1, [4.0] * 16)
        del values["2026-02"]
        del values["2025-11"]
        self.assertIsNone(unemployment_turn(self.cal, _history(values), "US", "2026-04"))
        self.assertIsNone(unemployment_turn(self.cal, _history(_months(2026, 1, [4.0] * 6)), "US", "2026-06"))

    def test_cutoff_hides_later_prints(self) -> None:
        hist = _history(_months(2025, 1, [4.0] * 13 + [5.0, 5.0, 5.0]))
        out = unemployment_turn(self.cal, hist, "US", "2026-01")
        self.assertEqual(out["as_of"], "2026-01")
        self.assertEqual(out["state"], "steady")


if __name__ == "__main__":
    unittest.main()
