"""Release input guards and mixed forecast checks."""
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.cpi_acquire import acquire_cpi_release, prioritized_cpi_series
from scripts.core_pce_release.estimates import apply_observations
from scripts.core_pce_release.forecast_policy import POLICY_VERSION, rule_for_component
from scripts.core_pce_release.history import shift_month
from scripts.core_pce_release.prepare_model import build_baseline
from scripts.core_pce_release.self_prepare import build_cpi_packet, run_ppi_trigger
from scripts.core_pce_release.snapshot import load_snapshot
from scripts.core_pce_release.supplemental import (
    AIR, AIR_METHOD, CPI_ALIASES, air_projection, cpi_plan, ppi_plan, verified_alias,
)
from tests.core_pce_release.test_self_prepare import _november_sources, make_stub_workbook

TARGET = "2026-11"
ROWS = {c["line"]: c for c in load_snapshot()["components"]}


class ReleaseInputTests(unittest.TestCase):
    def test_references_and_aliases_survive_blocked_tables(self):
        sources = _november_sources()
        sources.official_cpi_tables = {"nsa": {"status": "blocked"}, "sa": {"status": "blocked"}}
        sid = "CUUR0000SEGD04"
        sources.cpi_points[sid] = dict(sources.cpi_points["CUUR0000SEAG01"], **{TARGET: "101"})
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            self.assertEqual(build_cpi_packet(TARGET, sources, path)["status"], "READY")
            rows = json.loads((path / "cpi_time_baseline.json").read_text())["rows"]
            by_line = {r["line"]: r for r in rows}
            for line in (65, 310, 313, 314):
                self.assertEqual(by_line[line]["method"], "observed_bls_nsa_direct")
            self.assertEqual(Decimal(by_line[310]["mom_percent"]), 1)
            del sources.cpi_points[sid]
            del sources.cpi_points["CUUR0000SEAG01"]
            self.assertEqual(build_cpi_packet(TARGET, sources, path)["status"], "PROVISIONAL")
            audit = json.loads((path / "source_audit.json").read_text())
            self.assertEqual(audit["nsa_coverage_reason"], "no_verified_nsa_observations")

    def test_alias_identity_and_series_vetoes(self):
        matches = 0
        for row in ROWS.values():
            if row.get("nipa_code") not in CPI_ALIASES:
                continue
            matches += 1
            sid = CPI_ALIASES[row["nipa_code"]][0]
            indexes = {shift_month(TARGET, -j): "100" for j in (1, 2, 3)}
            points = {sid: {**indexes, TARGET: "102"}}
            self.assertEqual(verified_alias(row, indexes, points, TARGET), (sid, Decimal("2")))
            for key in ("source_family", "source_text", "seasonal_status"):
                self.assertIsNone(verified_alias({**row, key: "other"}, indexes, points, TARGET))
            for bad in ("NaN", "Infinity", "-", "0", "99"):
                points[sid]["2026-08"] = bad
                self.assertIsNone(verified_alias(row, indexes, points, TARGET))
        self.assertEqual(matches, 11)

    def test_sparse_first_chunk_does_not_starve_final_chunk(self):
        plan = cpi_plan(prioritized_cpi_series(load_registry()), TARGET)
        self.assertLessEqual(len(plan), 100)
        calls = []

        def fetch(ids, **kwargs):
            calls.append(ids)
            return {"requests_made": len(calls), "points": {sid: {TARGET: "101"} for sid in ids[1:]}}

        acquire_cpi_release(plan, release=TARGET, anchor="2026-10", fetch=fetch)
        self.assertEqual(len(calls), 4)
        self.assertEqual(sum(calls, []), plan)
        self.assertEqual(ppi_plan(["prior"], "2026-10"), ["prior"])

    def test_strict_prior_window(self):
        for line, rule in ((346, "trailing_mean_12"), (347, "trailing_mean_12"), (285, "trailing_median_12")):
            component = {**ROWS[line], "weight_share": "1"}
            indexes = {shift_month(TARGET, -j): "100" for j in range(1, 14)}
            indexes[TARGET] = "200"
            indexes["2026-10"] = "112"

            def forecast():
                history = {
                    "lines": {str(line): {"indexes": indexes}},
                    "source": {"table": "t", "sheet": "s", "published": "p", "sha256": "0"},
                }
                return build_baseline(
                    [component], history, {}, {}, target_period=TARGET, anchor_period="2026-10",
                    admission="corrected", forecast_policy=POLICY_VERSION,
                )["rows"][0]

            row = forecast()
            self.assertEqual(row["forecast_rule"], rule)
            self.assertEqual(Decimal(row["mom_percent"]), 0 if line == 285 else 1)
            del indexes["2026-01"]
            self.assertEqual(forecast()["input_status"], "carried_insufficient_history")
        for line in (50, 349):
            self.assertEqual(rule_for_component(ROWS[line]), "last_published_mom")

    def test_air_calendar_effect_and_missing_history(self):
        bea, ppi = {}, {"2027-01": "102", "2026-12": "100"}
        for year, value in [(2024, "99"), (2025, "101"), (2026, "105")]:
            prior, current = f"{year - 1}-12", f"{year}-01"
            ppi[prior] = ppi[current] = bea[prior] = "100"
            bea[current] = value
        projected = air_projection(ROWS[207], bea, ppi, "2027-01")
        self.assertEqual(Decimal(projected["mom_percent"]), Decimal("3.02"))
        self.assertIsNone(air_projection(ROWS[50], bea, ppi, "2027-01"))
        del ppi["2023-12"]
        self.assertIsNone(air_projection(ROWS[207], bea, ppi, "2027-01"))

    def test_ppi_one_shot_and_no_raw_air_substitution(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            packet = out / "cpi_packet"
            sources = _november_sources()
            sources.bea_body = make_stub_workbook(
                monthly_through="2026-10", quarterly_through="2026Q4", component_start="2022-10",
                core_pce_line_levels={shift_month(TARGET, -k): "100" for k in range(1, 50)},
            )
            build_cpi_packet(TARGET, sources, packet)
            saved = (packet / "cpi_time_baseline.json").read_bytes()
            baseline = json.loads(saved)
            points = {shift_month(TARGET, -j): "100" for j in (1, 12, 13, 24, 25, 36, 37)}
            points[TARGET] = "102"
            path = out / "air.json"
            path.write_text(json.dumps({"release": TARGET, "points": {AIR: points}}))
            run_ppi_trigger(TARGET, out, ppi_points_path=path)
            result = json.loads((out / "detailed.json").read_text())
            air = next(r for r in result["components"] if r["line"] == 207)
            self.assertEqual(air["method"], AIR_METHOD)
            self.assertEqual(air["input_status"], "transformed")
            self.assertEqual(Decimal(air["mom_percent"]), 2)
            self.assertEqual(saved, (packet / "cpi_time_baseline.json").read_bytes())
            obs = {"series_id": AIR, "line": 207, "period": TARGET, "mom_percent": "2",
                   "source_family": "PPI", "role": "raw_bls_reference", "seasonal_status": "BLS_NSA"}
            rejected = apply_observations(baseline, list(ROWS.values()), [obs], target_period=TARGET)
            self.assertEqual(rejected["central_mom_percent"], baseline["central_mom_percent"])
            self.assertEqual(rejected["attribution"], [])
