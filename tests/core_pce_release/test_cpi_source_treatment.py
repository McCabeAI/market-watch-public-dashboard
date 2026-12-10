"""CPI NSA admission and November 2026 evidence replay."""

from __future__ import annotations

import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.core_pce_release.classify import classify_source, seasonal_treatment
from scripts.core_pce_release.history import mom_percent
from scripts.core_pce_release.prepare_model import build_baseline, load_component_history, load_cpi_cache
from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.source_treatment import (
    NSA_IDENTITY_TOLERANCE_PP,
    admit_nsa_lines,
    replay_november_2026,
)
from scripts.core_pce_release.snapshot import load_snapshot

MODEL_SPEC = json.loads((ROOT / "data" / "core_pce_release" / "model_spec.json").read_text(encoding="utf-8"))
G0 = MODEL_SPEC["g0_reference_post_cpi_pre_ppi"]
RESEARCH = json.loads(
    (ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_release_research.json").read_text(
        encoding="utf-8"
    )
)
TOL = Decimal("1e-24")


class CpiSourceTreatmentTests(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.replay = replay_november_2026(ROOT)
    cls.research = RESEARCH

  def test_replay_legacy_plus_rounded_sa_central(self):
    expected = Decimal(self.research["summary"]["indicative_base_mom_percent"])
    actual = Decimal(self.replay["legacy_plus_rounded_sa_central"])
    self.assertLessEqual(abs(actual - expected), TOL)

  def test_replay_sensitivity_51(self):
    expected_central = Decimal(self.research["summary"]["indicative_after_nsa_refresh_mom_percent"])
    expected_delta_bp = Decimal(self.research["summary"]["signed_contribution_delta_bp"])
    self.assertLessEqual(abs(Decimal(self.replay["sensitivity_51_central"]) - expected_central), TOL)
    self.assertEqual(Decimal(self.replay["sensitivity_51_delta_bp"]), expected_delta_bp)
    recomputed = Decimal(0)
    for group in self.research["matched_nsa_source_groups"]:
      weight = Decimal(group["signed_weight_share"])
      nov = Decimal(group["bls_nov_mom_percent"])
      oct_bea = Decimal(group["bea_oct_mom_percent"])
      recomputed += weight * (nov - oct_bea) * Decimal(100)
    self.assertEqual(recomputed, expected_delta_bp)

  def test_replay_flat_airfare_assumption(self):
    expected = Decimal(self.research["summary"]["indicative_if_domestic_air_transport_flat_mom_percent"])
    self.assertLessEqual(abs(Decimal(self.replay["flat_airfare_on_51_sensitivity"]) - expected), TOL)
    self.assertGreater(abs(expected - Decimal(self.replay["sensitivity_51_central"])), Decimal("0.03"))

  def test_replay_corrected_model(self):
    legacy_plus = Decimal(self.replay["legacy_plus_rounded_sa_central"])
    corrected = Decimal(self.replay["corrected_central"])
    self.assertLessEqual(abs(corrected - Decimal("0.1624811522629703612679170137")), TOL)
    self.assertGreater(abs(corrected - Decimal(self.replay["sensitivity_51_central"])), Decimal("0.02"))
    self.assertLess(abs(corrected - legacy_plus), abs(legacy_plus - Decimal(self.replay["sensitivity_51_central"])))

    must_reject = {68, 139, 167, 310, 312, 313, 314}
    self.assertTrue(must_reject.issubset(set(self.replay["rejected_catalog_lines"])))

  def test_replay_admitted_line_count(self):
    self.assertGreater(len(self.replay["admitted_lines"]), 40)
    self.assertNotIn(207, self.replay["admitted_lines"])

  def test_admitted_metadata(self):
    from scripts.core_pce_release.source_treatment import _load_november_fixture_packet, _nsa_catalog_by_line

    components, history, _cpi, registry, research = _load_november_fixture_packet(ROOT)
    identity = {}
    for group in research["matched_nsa_source_groups"]:
      for line in group["bea_lines"]:
        identity[int(line)] = {
          "2026-09": str(group["bls_sep_mom_percent"]),
          "2026-10": str(group["bls_oct_mom_percent"]),
        }
    admissions = admit_nsa_lines(components, history, registry, identity, target_period="2026-11")
    catalog = _nsa_catalog_by_line(registry)
    by_line = {int(row["line"]): row for row in components}
    for line in self.replay["admitted_lines"]:
      info = admissions[line]
      self.assertTrue(info["admitted"])
      row = by_line[line]
      self.assertEqual(seasonal_treatment(row.get("seasonal_status")), "bea_uses_nsa_directly")
      series_id = info["series_id"]
      self.assertTrue(series_id.startswith("CUUR"))
      self.assertIn(line, catalog)
      self.assertLessEqual(Decimal(info["max_abs_gap_pp"]), NSA_IDENTITY_TOLERANCE_PP)
      self.assertNotEqual(row.get("policy"), "bls_sa_direct")

  def test_source_coverage(self):
    coverage = self.replay["source_coverage"]
    self.assertIsNotNone(coverage)
    signed = coverage["signed_weight"]
    self.assertGreater(Decimal(signed["carried"]), 0)
    self.assertGreater(Decimal(signed["exact_cpi_sa"]), 0)
    self.assertGreater(Decimal(signed["approximate_rounded_cpi_sa"]), 0)
    self.assertGreater(Decimal(signed["approximate_rounded_nsa_direct"]), 0)
    from scripts.core_pce_release.source_treatment import _load_november_fixture_packet

    components, *_rest = _load_november_fixture_packet(ROOT)
    component_weight_sum = sum(Decimal(row["weight_share"]) for row in components)
    coverage_sum = sum(Decimal(signed[key]) for key in signed)
    self.assertLessEqual(abs(coverage_sum - component_weight_sum), Decimal("1e-18"))

  def test_rounded_rows_have_no_fabricated_index(self):
    from scripts.core_pce_release.source_treatment import _load_november_fixture_packet
    from scripts.core_pce_release.prepare_model import build_baseline

    components, history, cpi, registry, research = _load_november_fixture_packet(ROOT)
    baseline = build_baseline(
      components,
      history,
      cpi,
      registry,
      target_period="2026-11",
      anchor_period="2026-10",
      admission="corrected",
      rounded_sa_moms={k: str(v) for k, v in research["missing_sa_series_rounded_nov_mom_percent"].items()},
      nsa_identity_moms_by_line={},
      nsa_target_moms_by_line={},
    )
    rounded = [
      row
      for row in baseline["rows"]
      if row.get("input_basis") == "approximate_rounded_mom"
    ]
    self.assertGreater(len(rounded), 0)
    for row in rounded:
      self.assertNotIn("index_level", row)

  def test_october_holdout(self):
    self.assertEqual(self.replay["october_holdout_admitted_count"], 0)

  def test_september_legacy_baseline_unchanged(self):
    snapshot = load_snapshot()
    components = snapshot["components"]
    history = load_component_history()
    cache = load_cpi_cache()
    cpi_points = cache["points"]
    registry = load_registry()
    baseline = build_baseline(
      components,
      history,
      cpi_points,
      registry,
      target_period="2026-09",
      anchor_period="2026-08",
    )
    self.assertEqual(baseline["central_mom_percent"], G0["central_mom_percent"])


class AdmitNsaLinesUnitTests(unittest.TestCase):
  def _minimal_history(self, line: int, periods: dict[str, tuple[str, str]]) -> dict:
    indexes = {period: level for period, (level, _prior) in periods.items()}
    return {
      "lines": {str(line): {"indexes": indexes}},
      "parents": {},
      "source": {
        "table": "t",
        "sheet": "s",
        "published": "p",
        "sha256": "0",
      },
    }

  def test_duplicate_series_not_admitted(self):
    registry = {
      "verified": [
        {
          "series_id": "CUUR0000TEST1",
          "role": "pce_component",
          "source_family": "CPI",
          "bls_seasonal": "U",
          "pce_lines": [999],
        },
        {
          "series_id": "CUUR0000TEST2",
          "role": "pce_component",
          "source_family": "CPI",
          "bls_seasonal": "U",
          "pce_lines": [999],
        },
      ]
    }
    components = [
      {
        "line": 999,
        "weight_share": "0.01",
        "name": "x",
        "source_text": "CPI Widgets",
        "seasonal_status": "NSA",
        "source_family": "CPI",
        "policy": "requires_explicit_seasonal_adjustment",
      }
    ]
    history = self._minimal_history(999, {"2026-09": ("101", "100"), "2026-10": ("102", "101")})
    result = admit_nsa_lines(
      components,
      history,
      registry,
      {999: {"2026-09": "1.0", "2026-10": "0.99"}},
      target_period="2026-11",
    )
    self.assertFalse(result[999]["admitted"])
    self.assertEqual(result[999]["reason"], "duplicate_series")

  def test_sa_by_bea_not_admitted(self):
    registry = {
      "verified": [
        {
          "series_id": "CUUR0000TEST1",
          "role": "pce_component",
          "source_family": "CPI",
          "bls_seasonal": "U",
          "pce_lines": [998],
        }
      ]
    }
    components = [
      {
        "line": 998,
        "weight_share": "0.01",
        "name": "x",
        "source_text": "CPI Widgets",
        "seasonal_status": "SA by BEA",
        "source_family": "CPI",
        "policy": "requires_explicit_seasonal_adjustment",
      }
    ]
    history = self._minimal_history(998, {"2026-09": ("101", "100"), "2026-10": ("102", "101")})
    self.assertEqual(seasonal_treatment("SA by BEA"), "bea_seasonally_adjusts_source")
    result = admit_nsa_lines(
      components,
      history,
      registry,
      {998: {"2026-09": "1.0", "2026-10": "0.99"}},
      target_period="2026-11",
    )
    self.assertNotIn(998, result)

  def test_mixed_or_other_seasonal_not_admitted(self):
    registry = {
      "verified": [
        {
          "series_id": "CUUR0000TEST1",
          "role": "pce_component",
          "source_family": "CPI",
          "bls_seasonal": "U",
          "pce_lines": [997],
        }
      ]
    }
    components = [
      {
        "line": 997,
        "weight_share": "0.01",
        "name": "x",
        "source_text": "CPI Widgets",
        "seasonal_status": "NSA except July",
        "source_family": "CPI",
        "policy": "requires_explicit_seasonal_adjustment",
      }
    ]
    history = self._minimal_history(997, {"2026-09": ("101", "100"), "2026-10": ("102", "101")})
    result = admit_nsa_lines(
      components,
      history,
      registry,
      {997: {"2026-09": "1.0", "2026-10": "0.99"}},
      target_period="2026-11",
    )
    self.assertNotIn(997, result)

  def test_target_month_only_identity_not_admitted(self):
    registry = {
      "verified": [
        {
          "series_id": "CUUR0000TEST1",
          "role": "pce_component",
          "source_family": "CPI",
          "bls_seasonal": "U",
          "pce_lines": [996],
        }
      ]
    }
    components = [
      {
        "line": 996,
        "weight_share": "0.01",
        "name": "x",
        "source_text": "CPI Widgets",
        "seasonal_status": "NSA",
        "source_family": "CPI",
        "policy": "requires_explicit_seasonal_adjustment",
      }
    ]
    history = self._minimal_history(996, {"2026-10": ("102", "101"), "2026-11": ("103", "102")})
    result = admit_nsa_lines(
      components,
      history,
      registry,
      {996: {"2026-11": "1.0"}},
      target_period="2026-11",
    )
    self.assertFalse(result[996]["admitted"])
    self.assertEqual(result[996]["reason"], "identity_window_short")

  def test_exact_nsa_index_observation(self):
    line = 995
    series_id = "CUUR0000SYNTH"
    registry = {
      "verified": [
        {
          "series_id": series_id,
          "role": "pce_component",
          "source_family": "CPI",
          "bls_seasonal": "U",
          "pce_lines": [line],
        }
      ]
    }
    components = [
      {
        "line": line,
        "weight_share": "0.02",
        "name": "Synthetic NSA",
        "source_text": "CPI Synthetic goods",
        "seasonal_status": "NSA",
        "source_family": "CPI",
        "policy": "requires_explicit_seasonal_adjustment",
        "ancestor_lines": [],
        "bea_series_code": None,
      }
    ]
    history = {
      "lines": {
        str(line): {
          "indexes": {
            "2026-08": "200.0",
            "2026-09": "201.0",
            "2026-10": "202.0",
          }
        }
      },
      "parents": {},
      "source": {"table": "t", "sheet": "s", "published": "p", "sha256": "0"},
    }
    sep_mom = mom_percent(Decimal("201.0"), Decimal("200.0"))
    oct_mom = mom_percent(Decimal("202.0"), Decimal("201.0"))
    identity = {
      line: {
        "2026-09": format(sep_mom, "f"),
        "2026-10": format(oct_mom, "f"),
      }
    }
    cpi_points = {
      series_id: {
        "2026-10": "400.0",
        "2026-11": "404.0",
      }
    }
    admissions = admit_nsa_lines(
      components, history, registry, identity, target_period="2026-11"
    )
    self.assertTrue(admissions[line]["admitted"])
    baseline = build_baseline(
      components,
      history,
      cpi_points,
      registry,
      target_period="2026-11",
      anchor_period="2026-10",
      admission="corrected",
      nsa_identity_moms_by_line=identity,
      nsa_target_moms_by_line={},
    )
    row = next(r for r in baseline["rows"] if r["line"] == line)
    self.assertEqual(row["method"], "observed_bls_nsa_direct")
    self.assertEqual(row["input_basis"], "exact_index")
    expected_mom = mom_percent(Decimal("404.0"), Decimal("400.0"))
    self.assertEqual(Decimal(row["mom_percent"]), expected_mom)


if __name__ == "__main__":
  unittest.main()