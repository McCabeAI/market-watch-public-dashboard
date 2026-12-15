"""Regression against the 215-line audit, plus partial-release safety checks."""
import copy
import json
import unittest
from decimal import Decimal
from pathlib import Path

from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.bls import _points
from scripts.core_pce_release.estimates import apply_observations
from scripts.core_pce_release.normalize import build_observations
from scripts.core_pce_release.oneshot import _observation_ok
from scripts.core_pce_release.reviewed_inputs import (
    DEALERS, LABS, PHYSICIANS, SERIES_LINE, SOFTWARE, WIRELESS, ppi_registry,
)
from scripts.core_pce_release.self_prepare import (
    _calculate_cpi_time, _cpi_time_baseline_policy_failure, prioritized_cpi_series, run_ppi_trigger,
)
from scripts.core_pce_release.snapshot import load_snapshot
from scripts.core_pce_release.supplemental import cpi_plan
from tests.core_pce_release import test_live_cpi_packet_path as live

PERIOD = "2026-11"
FIXTURE = Path(__file__).with_name("fixtures") / "november_2026_review.json"


class ReviewedInputsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        old = live.LiveCpiPacketPathTests()
        old.setUp()
        cls.addClassCleanup(old.tearDown)
        cls.packet = old._unzip_packet()
        cls.data = json.loads(FIXTURE.read_text())
        cls.snapshot = load_snapshot(cls.packet / "snapshot")
        path = cls.packet / "snapshot" / "bea_component_history.json"
        cls.history = old._history_with_fixture_overlay(json.loads(path.read_text()))
        for line, levels in cls.data["bea_history_extension"].items():
            cls.history["lines"][line]["indexes"].update(levels)
        cls.baseline = cls.prepare(cls.data["cpi"])
        cls.original = {r["line"]: r for r in cls.baseline["rows"]}

    @classmethod
    def prepare(cls, points):
        dest = cls.packet / "cpi_time_baseline.json"
        _calculate_cpi_time(cls.snapshot, cls.history, points, load_registry(), PERIOD, baseline_out=dest)
        return json.loads(dest.read_text())

    def revise(self, points, baseline=None, extra=()):
        obs, _ = build_observations(ppi_registry(), points, PERIOD)
        rows = [dict(o, source_indexes=points[o["series_id"]]) for o in obs if o["period"] == PERIOD]
        return apply_observations(baseline or self.baseline, self.snapshot["components"],
                                  [*rows, *extra], target_period=PERIOD)

    def test_audited_release_and_signed_attribution(self):
        self.assertEqual(len(cpi_plan(prioritized_cpi_series(load_registry()), PERIOD)), 99)
        self.assertEqual(set(self.data["ppi"]), set(SERIES_LINE))
        self.assertEqual(len(SERIES_LINE), 21)
        before = self.baseline["central_mom_percent"]
        self.assertEqual(before, "0.1932692668185995399797795703")
        result = self.revise(self.data["ppi"])
        self.assertEqual(result["central_mom_percent"], "0.2498707003111388597433144054")
        self.assertEqual(result["rejected_observations"], [])
        self.assertEqual(len(result["rows"]), 215)
        for row in result["rows"]:
            expected = self.data["expected"][str(row["line"])]
            self.assertAlmostEqual(Decimal(row["mom_percent"]), Decimal(expected), places=9, msg=row["line"])
        changes = result["attribution"]
        self.assertEqual(len({item["line"] for item in changes}), 24)
        self.assertEqual({a["line"]: a["offset_of"] for a in changes if "offset_of" in a}, {359: 184, 360: 188})
        delta = sum(Decimal(item["contribution_delta_percent"]) for item in changes)
        self.assertAlmostEqual(delta, Decimal(result["central_mom_percent"]) - Decimal(before), places=24)
        again = self.revise(self.data["ppi"], result)
        self.assertEqual(again["rows"], result["rows"])
        self.assertEqual(again["attribution"], [])

    def test_one_request_frozen_handoff(self):
        base = self.prepare(self.data["cpi"])
        frozen = {"release": PERIOD, "anchor_period": "2026-10", "status": "READY",
                  "central_mom_percent": base["central_mom_percent"], "source_audit_sha256": "test",
                  "forecast_policy_version": base["forecast_policy"]["version"],
                  "carry_only_comparator_mom_percent": base["carry_only_comparator_mom_percent"]}
        (self.packet / "frozen_cpi_packet.json").write_text(json.dumps(frozen))
        calls = []

        def post(ids, start_year, end_year, timeout):
            calls.append((set(ids), str(start_year), str(end_year)))
            series = [{"seriesID": sid, "data": [
                {"year": m[:4], "period": "M" + m[-2:], "value": v}
                for m, v in self.data["ppi"][sid].items()]} for sid in ids]
            return {"status": "REQUEST_SUCCEEDED", "Results": {"series": series}}

        run_ppi_trigger(PERIOD, self.packet.parent, poster=post)
        self.assertEqual(calls, [(set(SERIES_LINE), "2023", "2026")])
        output = json.loads((self.packet.parent / "detailed.json").read_text())
        self.assertEqual(output["central_mom_percent"], "0.2498707003111388597433144054")
        self.assertEqual(base, json.loads((self.packet / "cpi_time_baseline.json").read_text()))

    def test_incomplete_composites_keep_cpi_time(self):
        for line, missing in [(174, PHYSICIANS[0]), (178, LABS[1]), (50, SOFTWARE[1])]:
            subset = {k: v for k, v in self.data["ppi"].items() if k != missing}
            revised = self.revise(subset)
            self.assertEqual(next(r for r in revised["rows"] if r["line"] == line), self.original[line])
            self.assertIn((line, "required_leg_missing"),
                          [(r.get("line"), r["reason"]) for r in revised["rejected_observations"]])
        base = self.prepare({k: v for k, v in self.data["cpi"].items() if k not in (WIRELESS[1], SOFTWARE[0])})
        self.assertEqual(next(r["method"] for r in base["rows"] if r["line"] == 285), "forecast_trailing_median_12")
        result = self.revise(self.data["ppi"], base)
        self.assertIn("software_cpi_missing", [r["reason"] for r in result["rejected_observations"]])

    def test_conflict_and_stale_history(self):
        points = copy.deepcopy(self.data["ppi"])
        points[PHYSICIANS[1]]["2025-11"] = "99"
        result = self.revise(points)
        self.assertIn("ambiguous_physician_conflict", [r["reason"] for r in result["rejected_observations"]])
        self.assertEqual(next(r for r in result["rows"] if r["line"] == 174), self.original[174])
        frozen = self.baseline["review_inputs"]
        self.assertTrue(all(m < PERIOD for levels in frozen["bea"].values() for m in levels))
        for replacement in ({}, dict(frozen, period="2026-10")):
            self.assertEqual(_cpi_time_baseline_policy_failure(PERIOD, dict(self.baseline, review_inputs=replacement)),
                             "review_inputs_missing_or_stale")
        v2 = dict(self.baseline, forecast_policy={"version": "unavailable_input_forecast_v2"})
        self.assertEqual(_cpi_time_baseline_policy_failure(PERIOD, v2), "pre_policy_cpi_packet")

    def test_dealer_outlier_requires_history_and_consistent_levels(self):
        sid = next(k for k in DEALERS if DEALERS[k] == 265)
        points = {sid: self.data["ppi"][sid]}
        obs, _ = build_observations(ppi_registry(), points, PERIOD)
        current = next(o for o in obs if o["period"] == PERIOD)
        self.assertGreater(abs(Decimal(current["mom_percent"])), 15)
        self.assertTrue(_observation_ok(current, release=PERIOD, anchor="2026-10"))
        for bad in [dict(current, index_level="1"), dict(current, series_id=LABS[0])]:
            self.assertFalse(_observation_ok(bad, release=PERIOD, anchor="2026-10"))
        base = copy.deepcopy(self.baseline)
        base["review_inputs"]["bea"]["265"]["2026-10"] = "1"
        self.assertEqual(self.revise(points, base)["rejected_observations"][0]["reason"], "dealer_move_unverified")
        extreme = {sid: dict(points[sid], **{PERIOD: "1000000"})}
        self.assertEqual(self.revise(extreme)["rows"], base["rows"])
        extra = dict(current, source_indexes=points[sid], simulated=True)
        self.assertEqual(self.revise(points, extra=[extra])["rows"], base["rows"])

    def test_conflicting_raw_levels_are_unavailable(self):
        row = {"year": "2026", "period": "M11", "value": "100"}
        self.assertEqual(_points([row, dict(row, value="100.0")])[PERIOD], "100")
        self.assertNotIn(PERIOD, _points([row, dict(row, value="101"), row]))
