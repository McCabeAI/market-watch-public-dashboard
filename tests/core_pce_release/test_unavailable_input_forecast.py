"""Frozen unavailable-input forecast policy tests."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from unittest import mock
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.calculator import calculate
from scripts.core_pce_release.cpi_fallback import parse_bls_table2_fixture_rows
from scripts.core_pce_release.estimates import apply_observations
from scripts.core_pce_release.forecast_policy import (
    CARRY_REFERENCE_RELEASES,
    FROZEN_RULES,
    FULL_WINDOW,
    BASE_POLICY_VERSION,
    POLICY_VERSION,
    load_forecast_history_fixture,
    overlay_forecast_history,
    population_for_source_family,
    predict_full_window,
    prior_mom_count,
)
from scripts.core_pce_release.history import mom_percent, shift_month
from scripts.core_pce_release.prepare_model import OFFSET_PRIMARY, build_baseline
from scripts.core_pce_release.report import render_flash
from scripts.core_pce_release.self_prepare import LOCKED_BASELINE_RELEASES, _baseline_call_kwargs
from scripts.core_pce_release.source_treatment import _load_november_fixture_packet, release_observation_maps
from scripts.core_pce_release.snapshot import load_snapshot

RESEARCH = json.loads(
    (ROOT / "tests" / "core_pce_release" / "fixtures" / "unavailable_input_forecast_research.json").read_text(
        encoding="utf-8"
    )
)
TOL = Decimal("1e-24")
CARRY_REF = Decimal("0.1624811522629703612679170135")
POLICY_REF = Decimal("0.2092044781869387277928839169")


def _november_corrected_kwargs(components, registry, cpi, research):
    target = "2026-11"
    rounded_sa = {str(k): str(v) for k, v in research["missing_sa_series_rounded_nov_mom_percent"].items()}
    nsa_table = parse_bls_table2_fixture_rows(research["raw_bls_table2_rows"], release=target)
    maps = release_observation_maps(
        components, registry, cpi, target, nsa_table=nsa_table, rounded_sa_overrides=rounded_sa
    )
    return {
        "admission": "corrected",
        "rounded_sa_moms": rounded_sa,
        "nsa_identity_moms_by_line": maps["nsa_identity_moms_by_line"],
        "nsa_target_moms_by_line": maps["nsa_target_moms_by_line"],
    }


def _flat_index_series(start: str, n: int, *, step: str = "0") -> dict[str, str]:
    indexes: dict[str, str] = {}
    level = Decimal("100")
    step_d = Decimal(step)
    period = start
    for _ in range(n):
        indexes[period] = format(level, "f")
        level += step_d
        period = shift_month(period, 1)
    return indexes


class UnavailableInputForecastTests(unittest.TestCase):
    def test_frozen_rules_match_research_fixture(self):
        self.assertEqual(RESEARCH["frozen_policy"]["version"], BASE_POLICY_VERSION)
        for key, rule in FROZEN_RULES.items():
            self.assertEqual(RESEARCH["frozen_policy"][key], rule)
        self.assertEqual(FROZEN_RULES["mixed_composite"], "last_published_mom")
        self.assertEqual(FROZEN_RULES["cpi_acquisition_gap"], "last_published_mom")

    def test_no_lookahead_on_target_month_poison(self):
        base = _flat_index_series("2023-01", 40, step="0.1")
        poisoned = dict(base)
        poisoned["2026-11"] = "999999"
        target = "2026-11"
        clean = predict_full_window(base, target_period=target, rule="robust_median_36")
        dirty = predict_full_window(poisoned, target_period=target, rule="robust_median_36")
        self.assertIsNotNone(clean)
        self.assertEqual(clean, dirty)

    def test_common_support_window_lengths(self):
        target = "2026-11"
        indexes_35_moms = _flat_index_series("2023-01", 36, step="0.05")
        self.assertEqual(prior_mom_count(indexes_35_moms, target_period=target), 35)
        self.assertIsNone(predict_full_window(indexes_35_moms, target_period=target, rule="robust_median_36"))
        indexes_36_moms = _flat_index_series("2023-01", 37, step="0.05")
        self.assertEqual(prior_mom_count(indexes_36_moms, target_period=target), 36)
        self.assertIsNotNone(predict_full_window(indexes_36_moms, target_period=target, rule="robust_median_36"))
        short12 = _flat_index_series("2025-10", 12, step="0.05")
        self.assertEqual(prior_mom_count(short12, target_period=target), 11)
        self.assertIsNone(predict_full_window(short12, target_period=target, rule="trailing_median_12"))
        long12 = _flat_index_series("2025-10", 13, step="0.05")
        self.assertEqual(prior_mom_count(long12, target_period=target), 12)
        self.assertIsNotNone(predict_full_window(long12, target_period=target, rule="trailing_median_12"))

    def test_negative_offset_uses_primary_forecast_contribution(self):
        primary = 184
        offset = 359
        assert OFFSET_PRIMARY[offset] == primary
        history = {
            "lines": {
                str(primary): {"indexes": _flat_index_series("2022-01", 58, step="1")},
                str(offset): {"indexes": _flat_index_series("2022-01", 58, step="0")},
            },
            "parents": {},
            "source": {"table": "t", "sheet": "s", "published": "p", "sha256": "0"},
        }
        components = [
            {
                "line": primary,
                "name": "Hospitals physician services",
                "weight_share": "0.10",
                "source_family": "PPI",
                "policy": "bls_sa_direct",
                "source_text": "PPI Hospitals physician services",
                "bea_series_code": "DHCIVR",
            },
            {
                "line": offset,
                "name": "Physician offset",
                "weight_share": "-0.10",
                "source_family": "PPI",
                "policy": "bls_sa_direct",
                "source_text": "PPI Hospitals physician services",
                "bea_series_code": "DHCIVR",
            },
        ]
        registry = {"verified": []}
        baseline = build_baseline(
            components,
            history,
            {},
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            admission="corrected",
            forecast_policy=POLICY_VERSION,
        )
        primary_row = next(r for r in baseline["rows"] if int(r["line"]) == primary)
        offset_row = next(r for r in baseline["rows"] if int(r["line"]) == offset)
        self.assertEqual(primary_row.get("input_status"), "forecast")
        forecast_mom = Decimal(primary_row["mom_percent"])
        offset_contrib = Decimal(offset_row["contribution_percent"])
        self.assertEqual(offset_contrib, Decimal("-0.10") * forecast_mom)

    def test_missing_family_and_cpi_carry(self):
        self.assertEqual(population_for_source_family("MISSING"), "implicit_and_other")
        self.assertEqual(population_for_source_family("CPI"), "cpi_acquisition_gap")
        history = {
            "lines": {
                "36": {"indexes": _flat_index_series("2022-01", 58, step="0.2")},
                "268": {"indexes": _flat_index_series("2022-01", 58, step="0.1")},
            },
            "parents": {},
            "source": {"table": "t", "sheet": "s", "published": "p", "sha256": "0"},
        }
        components = [
            {
                "line": 36,
                "name": "CPI line",
                "weight_share": "0.01",
                "source_family": "CPI",
                "policy": "bls_sa_direct",
                "source_text": "CPI foo",
            },
            {
                "line": 268,
                "name": "Missing source",
                "weight_share": "0.01",
                "source_family": "MISSING",
                "policy": "missing_source",
                "source_text": "",
            },
        ]
        registry = {"verified": []}
        carry = build_baseline(
            components,
            history,
            {},
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            admission="corrected",
        )
        policy = build_baseline(
            components,
            history,
            {},
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            admission="corrected",
            forecast_policy=POLICY_VERSION,
        )
        cpi_carry = next(r for r in carry["rows"] if int(r["line"]) == 36)
        cpi_policy = next(r for r in policy["rows"] if int(r["line"]) == 36)
        self.assertEqual(cpi_policy["mom_percent"], cpi_carry["mom_percent"])
        self.assertEqual(cpi_policy.get("input_status"), "carried_acquisition_gap")

    def test_policy_persistence_on_november_fixture(self):
        components, history, cpi, registry, research = _load_november_fixture_packet(ROOT)
        kwargs = _november_corrected_kwargs(components, registry, cpi, research)
        merged = overlay_forecast_history(history, load_forecast_history_fixture())
        first = build_baseline(
            components,
            merged,
            cpi,
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            forecast_policy=POLICY_VERSION,
            **kwargs,
        )
        second = build_baseline(
            components,
            merged,
            cpi,
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            forecast_policy=POLICY_VERSION,
            **kwargs,
        )
        self.assertEqual(first["forecast_policy"]["version"], POLICY_VERSION)
        self.assertTrue(any(r.get("input_status") == "forecast" for r in first["rows"]))
        self.assertEqual(first, second)

    def test_november_reference_carry_and_policy(self):
        components, history, cpi, registry, research = _load_november_fixture_packet(ROOT)
        kwargs = _november_corrected_kwargs(components, registry, cpi, research)
        carry = build_baseline(
            components,
            history,
            cpi,
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            **kwargs,
        )
        merged = overlay_forecast_history(history, load_forecast_history_fixture())
        policy = build_baseline(
            components,
            merged,
            cpi,
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            forecast_policy=POLICY_VERSION,
            **kwargs,
        )
        self.assertEqual(Decimal(carry["central_mom_percent"]), CARRY_REF)
        self.assertEqual(Decimal(policy["central_mom_percent"]), POLICY_REF)
        for line in (156, 277):
            self.assertEqual(next(r["method"] for r in policy["rows"] if r["line"] == line), "observed_bls_sa")
        # Keep the archived v1 regression independently reproducible.
        with mock.patch("scripts.core_pce_release.supplemental.EXTRA_CPI", {}), mock.patch(
            "scripts.core_pce_release.forecast_policy.rule_for_component",
            side_effect=lambda c: FROZEN_RULES[population_for_source_family(c.get("source_family"))],
        ):
            v1 = build_baseline(
                components, merged, cpi, registry, target_period="2026-11", anchor_period="2026-10",
                forecast_policy=POLICY_VERSION, **kwargs,
            )
        self.assertEqual(Decimal(v1["central_mom_percent"]), Decimal("0.2291808128823447408519867739"))

        carry_by_line = {int(r["line"]): r for r in carry["rows"]}
        policy_by_line = {int(r["line"]): r for r in policy["rows"]}
        for line, row in carry_by_line.items():
            if str(row.get("method", "")).startswith("observed_bls"):
                self.assertEqual(row["mom_percent"], policy_by_line[line]["mom_percent"])
        self.assertEqual(policy_by_line[36]["mom_percent"], carry_by_line[36]["mom_percent"])
        mixed = next(r for r in policy["rows"] if int(r["line"]) == 50)
        self.assertEqual(mixed["mom_percent"], carry_by_line[50]["mom_percent"])
        self.assertEqual(policy_by_line[359]["mom_percent"], policy_by_line[184]["mom_percent"])
        self.assertEqual(policy_by_line[207]["method"], "forecast_robust_median_36")
        self.assertNotEqual(policy_by_line[207]["mom_percent"], carry_by_line[207]["mom_percent"])

    def test_provisional_legacy_and_baseline_kwargs(self):
        registry = load_registry()
        components = [{"line": 1, "name": "x", "weight_share": "1", "source_family": "PPI", "policy": "x", "source_text": "PPI x"}]
        legacy_kwargs = _baseline_call_kwargs(
            "2026-09",
            components=components,
            registry=registry,
            cpi_points={},
        )
        self.assertEqual(legacy_kwargs.get("admission"), "legacy")
        self.assertNotIn("forecast_policy", legacy_kwargs)

        # Anchor for 2026-11 is 2026-10; NSA depth looks at 2026-09 and 2026-08.
        nov_cpi = {"CUUR0000SA0": {"2026-08": "100", "2026-09": "100", "2026-10": "101"}}
        nov_kwargs = _baseline_call_kwargs(
            "2026-11",
            components=components,
            registry=registry,
            cpi_points=nov_cpi,
        )
        self.assertEqual(nov_kwargs.get("admission"), "corrected")
        self.assertEqual(nov_kwargs.get("forecast_policy"), POLICY_VERSION)

        # Anchor for 2027-01 is 2026-12; depth looks at 2026-11 and 2026-10.
        future_cpi = {"CUUR0000SA0": {"2026-10": "100", "2026-11": "100", "2026-12": "101"}}
        future_kwargs = _baseline_call_kwargs(
            "2027-01",
            components=components,
            registry=registry,
            cpi_points=future_cpi,
        )
        self.assertEqual(future_kwargs.get("admission"), "corrected")
        self.assertEqual(future_kwargs.get("forecast_policy"), POLICY_VERSION)

        from scripts.core_pce_release.prepare_model import load_component_history, load_cpi_cache

        snapshot = load_snapshot()
        sept = build_baseline(
            snapshot["components"],
            load_component_history(),
            load_cpi_cache()["points"],
            registry,
            target_period="2026-09",
            anchor_period="2026-08",
            admission="legacy",
            forecast_policy=POLICY_VERSION,
        )
        self.assertNotIn("forecast_policy", sept)

    def test_ppi_replacement_uses_forecast_baseline_mom(self):
        components, history, cpi, registry, research = _load_november_fixture_packet(ROOT)
        kwargs = _november_corrected_kwargs(components, registry, cpi, research)
        merged = overlay_forecast_history(history, load_forecast_history_fixture())
        baseline = build_baseline(
            components,
            merged,
            cpi,
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
            forecast_policy=POLICY_VERSION,
            **kwargs,
        )
        row207 = next(r for r in baseline["rows"] if int(r["line"]) == 207)
        self.assertEqual(row207.get("input_status"), "forecast")
        forecast_mom = Decimal("0.3726873044156825")
        carry_mom = Decimal("-3.504335260115606936416184970")
        weight = Decimal("0.01134974577658338843557812524")
        self.assertEqual(Decimal(row207["mom_percent"]), forecast_mom)
        self.assertEqual(Decimal(row207["carry_mom_percent"]), carry_mom)
        self.assertEqual(Decimal(row207["weight_share"]), weight)
        initial_forecast_weight = Decimal("0.2572569291586487260701488266")
        self.assertEqual(Decimal(baseline["forecast_policy"]["forecast_signed_weight"]), initial_forecast_weight)
        updated_mom = Decimal("1.5")
        obs = {
            "series_id": "PCUTEST207",
            "line": 207,
            "period": "2026-11",
            "mom_percent": format(updated_mom, "f"),
            "source_family": "PPI",
        }
        guarded = apply_observations(baseline, components, [obs], target_period="2026-11")
        self.assertEqual(guarded["central_mom_percent"], baseline["central_mom_percent"])
        self.assertEqual(guarded["rejected_observations"][0]["reason"], "unverified_release_source")
        # Test the legacy synthetic bridge independently of v3 source admission.
        baseline.pop("review_inputs")
        first = apply_observations(baseline, components, [obs], target_period="2026-11")
        self.assertAlmostEqual(Decimal(first["central_mom_percent"]),
                               POLICY_REF + weight * (updated_mom - forecast_mom), places=24)
        attr = first["attribution"][0]
        self.assertEqual(Decimal(attr["baseline_mom_percent"]), forecast_mom)
        self.assertEqual(Decimal(attr["contribution_delta_percent"]), weight * (updated_mom - forecast_mom))
        row207_after = next(r for r in first["rows"] if int(r["line"]) == 207)
        self.assertTrue(row207_after["replaced_by_observation"])
        self.assertEqual(row207_after["input_status"], "proxy")
        self.assertEqual(row207_after["method"], "current_raw_proxy_not_bea_sa")
        self.assertEqual(row207_after["reliability"], "proxy")
        self.assertEqual(Decimal(row207_after["cpi_time_mom_percent"]), forecast_mom)
        self.assertEqual(Decimal(row207_after["carry_mom_percent"]), carry_mom)
        line207_signed = weight
        self.assertEqual(
            Decimal(first["forecast_policy"]["forecast_signed_weight"]),
            initial_forecast_weight - line207_signed,
        )
        contrib_sum = sum(Decimal(r["weight_share"]) * Decimal(r["mom_percent"]) for r in first["rows"])
        self.assertEqual(contrib_sum, Decimal(first["central_mom_percent"]))
        levels = {shift_month("2026-11", -i): Decimal("100") for i in range(1, 13)}
        flash_result = calculate(components, levels, "2026-11", [obs], baseline=first)
        flash = render_flash(flash_result)
        self.assertIn("CPI-time forecast signed weight", flash)
        self.assertIn("current forecast signed weight", flash)
        rounded_row = next(r for r in baseline["rows"] if r.get("method") == "observed_bls_sa_rounded")
        rounded_obs = {
            "series_id": "CUSR0000ROUNDED",
            "line": int(rounded_row["line"]),
            "period": "2026-11",
            "mom_percent": "9.9",
            "source_family": "PPI",
        }
        rounded_guard = apply_observations(first, components, [rounded_obs], target_period="2026-11")
        guarded = next(r for r in rounded_guard["rows"] if int(r["line"]) == int(rounded_row["line"]))
        self.assertEqual(guarded["mom_percent"], rounded_row["mom_percent"])
        second = apply_observations(first, components, [obs], target_period="2026-11")
        self.assertEqual(second["central_mom_percent"], first["central_mom_percent"])
        self.assertEqual(len(second["attribution"]), 0)
        bridge_obs = [
            {
                "series_id": "PCUTEST207",
                "line": 207,
                "period": "2026-11",
                "mom_percent": "1.5",
                "source_family": "PPI",
            },
            {
                "series_id": "PCUTEST207",
                "line": 207,
                "period": "2026-10",
                "mom_percent": "-2.5",
                "source_family": "PPI",
            },
        ]
        bridged = apply_observations(baseline, components, bridge_obs, target_period="2026-11")
        bridged207 = next(r for r in bridged["rows"] if int(r["line"]) == 207)
        updated_line = carry_mom + (Decimal("1.5") - Decimal("-2.5"))
        self.assertEqual(Decimal(bridged207["mom_percent"]), updated_line)
        self.assertNotEqual(updated_line, forecast_mom + (Decimal("1.5") - Decimal("-2.5")))
        self.assertEqual(bridged207["input_status"], "transformed")
        self.assertEqual(bridged207["method"], "source_news_bridge")
        self.assertEqual(bridged207["seasonal_status_output"], "modeled_not_bea_sa")
        bridge_attr = bridged["attribution"][0]
        self.assertEqual(Decimal(bridge_attr["baseline_mom_percent"]), forecast_mom)
        self.assertEqual(
            Decimal(bridge_attr["contribution_delta_percent"]),
            weight * (updated_line - forecast_mom),
        )

    def test_calculate_and_render_flash_surface_policy(self):
        baseline = {
            "method_version": "nowcast_repair_v1",
            "central_mom_percent": "0.10",
            "low_mom_percent": "0.08",
            "high_mom_percent": "0.12",
            "rows": [
                {
                    "line": 1,
                    "name": "Synthetic",
                    "weight_share": "1",
                    "method": "forecast_trailing_median_12",
                    "reliability": "carried",
                    "mom_percent": "0.10",
                    "low_mom_percent": "0.08",
                    "high_mom_percent": "0.12",
                    "contribution_percent": "0.10",
                }
            ],
            "reliability_abs_weight": {"observed": "0", "transformed": "0", "carried": "1", "proxy": "0", "baseline": "0"},
            "integrity": {"blocked": False, "reasons": []},
            "forecast_policy": {
                "version": POLICY_VERSION,
                "forecast_signed_weight": "1",
                "carried_signed_weight": "0",
            },
        }
        levels = {shift_month("2026-11", -i): Decimal("100") for i in range(1, 13)}
        levels[shift_month("2026-11", -10)] = Decimal("98")
        result = calculate(
            [{"line": 1, "name": "Synthetic", "weight_share": "1", "source_family": "OTHER"}],
            levels,
            "2026-11",
            [],
            baseline=baseline,
        )
        self.assertEqual(result["forecast_policy"]["version"], POLICY_VERSION)
        flash = render_flash(result)
        self.assertIn("awaiting current PPI", flash)
        self.assertIn("not released BEA data", flash)

    def test_malformed_and_future_history_ignored(self):
        indexes = _flat_index_series("2023-01", 40, step="0.1")
        indexes["2026-09"] = "not-a-number"
        indexes["2027-01"] = "500"
        target = "2026-11"
        self.assertGreaterEqual(prior_mom_count(indexes, target_period=target), FULL_WINDOW["robust_median_36"])
        pred = predict_full_window(indexes, target_period=target, rule="robust_median_36")
        self.assertIsNotNone(pred)

    def test_determinism(self):
        history = {
            "lines": {"207": {"indexes": _flat_index_series("2022-01", 58, step="0.2")}},
            "parents": {},
            "source": {"table": "t", "sheet": "s", "published": "p", "sha256": "0"},
        }
        components = [
            {
                "line": 207,
                "name": "Domestic scheduled airline fares",
                "weight_share": "0.05",
                "source_family": "PPI",
                "policy": "bls_sa_direct",
                "source_text": "PPI Domestic scheduled airline fares",
            }
        ]
        registry = {"verified": []}
        kwargs = dict(
            components=components,
            history=history,
            cpi_points={},
            registry=registry,
            target_period="2026-11",
            anchor_period="2026-10",
            admission="corrected",
            forecast_policy=POLICY_VERSION,
        )
        self.assertEqual(build_baseline(**kwargs), build_baseline(**kwargs))


if __name__ == "__main__":
    unittest.main()
