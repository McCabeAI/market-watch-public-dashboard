"""Tests for component carry-rule research (isolated; not wired to calculator)."""

from __future__ import annotations

import json
import statistics
import sys
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.core_pce_release import component_forecast as component_forecast_mod  # noqa: E402
from scripts.core_pce_release.component_forecast import (  # noqa: E402
    GROUP_NAMES,
    MIN_EXPANDING_TARGETS,
    MIN_HOLDOUT_TARGETS,
    RULE_LAST_PUBLISHED,
    RULE_SEASONAL_YOY,
    _expenditure_weight_map,
    _official_target_months,
    _pick_official_rule,
    _pick_rule,
    _score_population_aggregate,
    build_history_from_workbook,
    calendar_quarter_for_month,
    carried_mean_sensitivity,
    evaluation_tables,
    group_for_component,
    mom_percent,
    mom_series_from_indexes,
    november_research_central,
    predict_carried_mom,
    research_leader,
    selected_rule,
    shift_month,
)

FIXTURE_ZIP = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
WORKBOOK_SUMMARY = ROOT / "tests" / "core_pce_release" / "fixtures" / "bea_workbook_research_summary.json"


def _reset_component_forecast_caches() -> None:
    component_forecast_mod._eval_cache = None
    component_forecast_mod._official_eval_cache = None
    component_forecast_mod._selection_cache = None


class ComponentForecastTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_component_forecast_caches()

    def tearDown(self) -> None:
        _reset_component_forecast_caches()
    def test_synthetic_rules_match_hand_computed(self):
        indexes = {
            "2025-05": Decimal("98"),
            "2025-06": Decimal("99"),
            "2026-04": Decimal("100"),
            "2026-05": Decimal("101"),
            "2026-06": Decimal("103"),
            "2026-07": Decimal("102"),
            "2026-08": Decimal("104"),
            "2026-09": Decimal("105"),
        }
        target = "2026-09"
        moms = mom_series_from_indexes(indexes)
        before = [moms[p] for p in sorted(moms) if p < target]
        self.assertEqual(
            predict_carried_mom(indexes, target_period=target, rule=RULE_LAST_PUBLISHED),
            before[-1],
        )
        tail3 = before[-3:]
        mean3 = Decimal(str(statistics.mean([float(x) for x in tail3])))
        self.assertEqual(
            predict_carried_mom(indexes, target_period=target, rule="trailing_mean_3"),
            mean3,
        )
        med3_expected = Decimal(str(statistics.median([float(x) for x in tail3])))
        self.assertEqual(
            predict_carried_mom(indexes, target_period=target, rule="trailing_median_3"),
            med3_expected,
        )
        m25_06 = mom_percent(indexes["2025-06"], indexes["2025-05"])
        seasonal_target = "2026-06"
        self.assertEqual(
            predict_carried_mom(indexes, target_period=seasonal_target, rule=RULE_SEASONAL_YOY),
            m25_06,
        )

    def test_no_lookahead_for_target_month(self):
        base = {
            "2026-07": Decimal("100"),
            "2026-08": Decimal("101"),
            "2026-09": Decimal("102"),
        }
        poisoned = dict(base)
        poisoned["2026-10"] = Decimal("999")
        poisoned["2026-11"] = Decimal("999")
        target = "2026-10"
        rules = (
            RULE_LAST_PUBLISHED,
            "trailing_mean_3",
            "trailing_median_6",
            RULE_SEASONAL_YOY,
        )
        for rule in rules:
            clean = predict_carried_mom(base, target_period=target, rule=rule)
            dirty = predict_carried_mom(poisoned, target_period=target, rule=rule)
            self.assertEqual(clean, dirty)

    @mock.patch("scripts.core_pce_release.component_forecast.official_workbook_path", return_value=None)
    def test_short_sample_keeps_last_month(self, _mock_workbook: mock.MagicMock):
        tables = evaluation_tables()
        decision = _pick_rule(
            tables["per_rule"],
            n_expanding=tables["n_expanding_targets"],
            n_holdout=tables["n_holdout_targets"],
        )
        self.assertLess(tables["n_expanding_targets"], MIN_EXPANDING_TARGETS)
        self.assertLess(tables["n_holdout_targets"], MIN_HOLDOUT_TARGETS)
        self.assertEqual(tables["n_index_months"], 16)
        self.assertEqual(decision["selected_rule"], RULE_LAST_PUBLISHED)
        self.assertFalse(decision["non_carry_adopted"])
        self.assertEqual(decision["research_leader"], "robust_median_36")
        self.assertEqual(tables["selected_rule"], RULE_LAST_PUBLISHED)
        self.assertFalse(tables["non_carry_adopted"])
        self.assertEqual(tables["research_leader"], "robust_median_36")
        self.assertIn("oos_sample_too_short", tables["adoption_blocked_reason"])
        self.assertEqual(selected_rule(), RULE_LAST_PUBLISHED)
        self.assertEqual(research_leader(), "robust_median_36")

    def test_expenditure_weights_do_not_use_future_quarter(self):
        population = {7, 8}
        quarterly = {
            7: {"quarters": {"2026Q2": "50", "2026Q3": "100"}},
            8: {"quarters": {"2026Q2": "80", "2026Q3": "200"}},
        }
        frozen = {7: Decimal("0.01"), 8: Decimal("0.02")}
        signs = {7: Decimal("1"), 8: Decimal("1")}
        weights, label = _expenditure_weight_map(
            population=population,
            target_period="2026-10",
            quarterly=quarterly,
            frozen_weights=frozen,
            signs=signs,
        )
        self.assertIn("2026Q3", label)
        self.assertNotIn("2026Q4", label)
        self.assertEqual(weights[7] + weights[8], frozen[7] + frozen[8])

    def test_synthetic_history_selection_and_holdout_split(self):
        periods = [shift_month("2021-01", idx) for idx in range(72)]
        lines = (101, 102, 103)
        history_lines: dict[str, dict] = {}
        line_indexes: dict[int, dict[str, Decimal]] = {}
        line_moms: dict[int, dict[str, Decimal]] = {}
        for line in lines:
            indexes: dict[str, Decimal] = {}
            level = Decimal("100")
            for index, period in enumerate(periods):
                bump = Decimal("0.05") + Decimal(index) * Decimal("0.002") + Decimal(line) * Decimal("0.001")
                level = level * (Decimal(1) + bump / Decimal(100))
                indexes[period] = level
            line_indexes[line] = indexes
            line_moms[line] = mom_series_from_indexes(indexes)
            history_lines[str(line)] = {"indexes": {p: str(v) for p, v in indexes.items()}}

        history = {"included_periods": periods, "lines": history_lines}
        selection, holdout = _official_target_months(periods)
        self.assertEqual(len(holdout), 3)
        self.assertEqual(holdout[-1], periods[-1])
        self.assertTrue(all(target < holdout[0] for target in selection))
        self.assertGreaterEqual(len(selection), MIN_EXPANDING_TARGETS)

        population = set(lines)
        frozen = {line: Decimal("0.1") for line in lines}
        signs = {line: Decimal("1") for line in lines}
        meta = {line: ("Synthetic", "") for line in lines}

        def weights_for_target(_target: str) -> tuple[dict[int, Decimal], str]:
            return frozen, "frozen_packet"

        per_rule_scores: dict[str, dict] = {}
        for rule in component_forecast_mod.CANDIDATE_RULES:
            per_rule_scores[rule] = {
                "selection": _score_population_aggregate(
                    rule=rule,
                    population=population,
                    target_months=selection,
                    line_moms=line_moms,
                    line_indexes=line_indexes,
                    weights_for_target=weights_for_target,
                    meta_by_line=meta,
                ),
                "holdout": _score_population_aggregate(
                    rule=rule,
                    population=population,
                    target_months=holdout,
                    line_moms=line_moms,
                    line_indexes=line_indexes,
                    weights_for_target=weights_for_target,
                    meta_by_line=meta,
                ),
            }
        global_rule = min(
            component_forecast_mod.CANDIDATE_RULES,
            key=lambda rule: per_rule_scores[rule]["selection"]["mean_abs_aggregate"],
        )
        self.assertIn(global_rule, component_forecast_mod.CANDIDATE_RULES)
        decision = _pick_official_rule(
            per_rule_scores,
            n_selection=len(selection),
            n_holdout=len(holdout),
            n_index_months=len(periods),
        )
        self.assertGreaterEqual(decision.get("holdout_groups_worse_than_carry", 0), 0)

    def test_official_bar_adopts_when_holdout_beats_carry_by_ten_percent(self):
        group_scores = {name: Decimal("0.01") for name in GROUP_NAMES}
        per_rule_scores = {}
        for rule in component_forecast_mod.CANDIDATE_RULES:
            per_rule_scores[rule] = {
                "selection": {
                    "mean_abs_aggregate": Decimal("1.0"),
                    "group_mean_abs_aggregate": dict(group_scores),
                },
                "holdout": {
                    "mean_abs_aggregate": Decimal("1.0"),
                    "group_mean_abs_aggregate": dict(group_scores),
                },
            }
        per_rule_scores["trailing_mean_12"]["selection"]["mean_abs_aggregate"] = Decimal("0.4")
        per_rule_scores["trailing_mean_12"]["holdout"]["mean_abs_aggregate"] = Decimal("0.85")
        decision = _pick_official_rule(
            per_rule_scores,
            n_selection=20,
            n_holdout=3,
            n_index_months=72,
        )
        self.assertTrue(decision["non_carry_adopted"])
        self.assertEqual(decision["selected_rule"], "trailing_mean_12")

    def test_official_summary_fixture_matches_workbook_contract(self):
        summary = json.loads(WORKBOOK_SUMMARY.read_text(encoding="utf-8"))
        self.assertEqual(len(summary["workbook_sha256"]), 64)
        self.assertEqual(summary["sheet_names"], ["U20404-M", "U20405-Q"])
        self.assertEqual(calendar_quarter_for_month("2026-10"), "2026Q4")

    def test_build_history_from_workbook_keeps_long_window(self):
        parsed = {
            "monthly": {
                7: {
                    "series_code": "LINE07",
                    "indexes": {shift_month("2020-01", idx): "100.0" for idx in range(80)},
                }
            }
        }
        history = build_history_from_workbook(parsed, component_lines={7})
        self.assertEqual(len(history["included_periods"]), 80)
        self.assertIn("7", history["lines"])

    def test_group_assignment_covers_november_snapshot_once(self):
        with zipfile.ZipFile(FIXTURE_ZIP) as zf:
            components = json.loads(zf.read("cpi_packet/snapshot/components.json"))
        seen: dict[int, str] = {}
        for row in components["components"]:
            line = int(row["line"])
            group = group_for_component(row["name"], row.get("source_text"))
            self.assertIn(group, GROUP_NAMES)
            self.assertNotIn(line, seen)
            seen[line] = group
        self.assertEqual(len(seen), len(components["components"]))

    def test_carried_mean_sensitivity_skips_observed_bls_sa(self):
        history = {
            "lines": {
                "1": {
                    "indexes": {
                        "2026-07": "100",
                        "2026-08": "101",
                        "2026-09": "102",
                        "2026-10": "104",
                    }
                },
                "2": {
                    "indexes": {
                        "2026-05": "190",
                        "2026-06": "194",
                        "2026-07": "200",
                        "2026-08": "204",
                        "2026-09": "208",
                        "2026-10": "212",
                    }
                },
            }
        }
        rows = [
            {
                "line": 1,
                "name": "Observed line",
                "weight_share": "0.6",
                "method": "observed_bls_sa",
                "reliability": "observed",
                "mom_percent": "0.2500",
            },
            {
                "line": 2,
                "name": "Carried line",
                "weight_share": "0.4",
                "method": "baseline_last_published_mom",
                "reliability": "carried",
                "mom_percent": "2.0000",
            },
        ]
        release = {"target_period": "2026-10"}
        original_central = Decimal("0.6") * Decimal("0.25") + Decimal("0.4") * Decimal("2")
        sens = carried_mean_sensitivity(rows, history, release, windows=(3,))
        new_central = sens[3]["central_mom_percent"]
        observed_only = Decimal("0.6") * Decimal("0.25")
        carried_mean = predict_carried_mom(
            {p: Decimal(v) for p, v in history["lines"]["2"]["indexes"].items()},
            target_period="2026-10",
            rule="trailing_mean_3",
        )
        expected = observed_only + Decimal("0.4") * carried_mean
        self.assertEqual(new_central, expected)
        self.assertNotEqual(new_central, original_central)

    def test_november_research_central_leaves_other_lines_on_their_mom(self):
        indexes = {
            "2026-07": Decimal("100"),
            "2026-08": Decimal("101"),
            "2026-09": Decimal("103"),
            "2026-10": Decimal("104"),
        }
        history = {
            "included_periods": list(indexes),
            "lines": {"2": {"indexes": {k: str(v) for k, v in indexes.items()}}},
        }
        rows = [
            {
                "line": 1,
                "name": "Observed",
                "weight_share": "0.5",
                "method": "observed_bls_sa",
                "mom_percent": "1",
            },
            {
                "line": 2,
                "name": "CPI carried",
                "weight_share": "0.3",
                "method": "baseline_last_published_mom",
                "mom_percent": "0",
            },
            {
                "line": 3,
                "name": "PPI pending",
                "weight_share": "0.2",
                "method": "baseline_last_published_mom",
                "mom_percent": "4",
            },
        ]
        predicted = predict_carried_mom(indexes, target_period="2026-11", rule="trailing_median_3")
        self.assertIsNotNone(predicted)
        central = november_research_central(
            rows=rows,
            history=history,
            rule="trailing_median_3",
            eligible_lines={2},
            target_period="2026-11",
        )
        expected = Decimal("0.5") * Decimal("1") + Decimal("0.3") * predicted + Decimal("0.2") * Decimal("4")
        self.assertEqual(central, expected)
        untouched = november_research_central(
            rows=rows,
            history=history,
            rule="trailing_median_3",
            eligible_lines=set(),
            target_period="2026-11",
        )
        self.assertEqual(
            untouched,
            Decimal("0.5") * Decimal("1") + Decimal("0.2") * Decimal("4"),
        )


if __name__ == "__main__":
    unittest.main()