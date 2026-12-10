"""Tests for component carry-rule research (isolated; not wired to calculator)."""

from __future__ import annotations

import json
import statistics
import sys
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.core_pce_release.component_forecast import (  # noqa: E402
    GROUP_NAMES,
    MIN_EXPANDING_TARGETS,
    MIN_HOLDOUT_TARGETS,
    RULE_LAST_PUBLISHED,
    RULE_SEASONAL_YOY,
    _pick_rule,
    carried_mean_sensitivity,
    evaluation_tables,
    group_for_component,
    mom_percent,
    mom_series_from_indexes,
    predict_carried_mom,
    research_leader,
    selected_rule,
)

FIXTURE_ZIP = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"


class ComponentForecastTests(unittest.TestCase):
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

    def test_short_sample_keeps_last_month(self):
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
        self.assertEqual(decision["research_leader"], "trailing_median_6")
        self.assertEqual(tables["selected_rule"], RULE_LAST_PUBLISHED)
        self.assertFalse(tables["non_carry_adopted"])
        self.assertEqual(tables["research_leader"], "trailing_median_6")
        self.assertIn("oos_sample_too_short", tables["adoption_blocked_reason"])
        self.assertEqual(selected_rule(), RULE_LAST_PUBLISHED)
        self.assertEqual(research_leader(), "trailing_median_6")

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


if __name__ == "__main__":
    unittest.main()