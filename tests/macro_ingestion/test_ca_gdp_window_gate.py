"""Regression tests for the one-response rule on Canadian monthly GDP.

Two defects found in review of PR 411:

1. An incomplete Statistics Canada response could be completed silently by
   older stored prints of the missing months and scored as fully observed.
2. A figure revised from A to B and back to A stayed at B, because the old A
   row made the new A print look like a duplicate.
"""

from __future__ import annotations

import copy
import json
import threading
import unittest
from datetime import datetime
from pathlib import Path

from scripts.macro_ingestion.canonical_bridge import merge_scored_points
from scripts.macro_ingestion.score_bridge import points_from_observation_stores
from scripts.macro_ingestion.vintage import append_observation, save_store
from scripts.temperature_level import (
    load_calibration,
    load_history,
    raw_values_by_period,
    score_component,
)

ROOT = Path(__file__).resolve().parents[2]
CALIBRATION_PATH = ROOT / "data" / "temperature_calibration.json"
HISTORY_DIR = ROOT / "data" / "temperature_history"

CATALOG_ID = "CA.Activity.gdp_domestic_demand"
HISTORY_KEY = "Activity.gdp_domestic_demand"
COMBINED = "monthly_v65201210;quarterly_v1594571783"
COMPOUND_TF = "mom_sa_pct_and_qoq_sa_pct"
SCORE_SERIES = "GDP_monthly_all_industries_v65201210"
CHECKED_AT = "2027-01-05T15:00:00Z"
CUTOFF = "2027-01"


def _point(period: str, value: float, *, sha: str | None, retrieved_at: str, aliases=()) -> dict:
    point = {
        "country": "CA",
        "catalog_id": CATALOG_ID,
        "role": "scored",
        "series_id": COMBINED,
        "period": period,
        "value": value,
        "transformation": COMPOUND_TF,
        "revision_status": "final",
        "retrieved_at": retrieved_at,
    }
    if sha:
        point["raw_sha256"] = sha
    if aliases:
        point["raw_sha256_aliases"] = list(aliases)
    return point


def _response(values: dict[str, float], *, sha: str, retrieved_at: str) -> list[dict]:
    return [_point(p, v, sha=sha, retrieved_at=retrieved_at) for p, v in values.items()]


class CaGdpWindowGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cal = load_calibration(CALIBRATION_PATH)
        self.spec = self.cal["components"][CATALOG_ID]
        self.assertTrue(self.spec["require_complete_window"])
        self.assertEqual(self.spec["revision_policy"], "newest_retrieval_wins")
        self.histories = copy.deepcopy(load_history(HISTORY_DIR))

    def _values(self, histories: dict) -> dict[str, float]:
        return raw_values_by_period(histories["CA"], self.spec, CUTOFF)

    def _score(self, histories: dict):
        return score_component(histories["CA"], self.spec, self.cal, CUTOFF, 0.6)

    # ---- defect 1: incomplete responses -------------------------------------

    def test_complete_response_is_applied_whole(self) -> None:
        new = {"2026-05": 0.30, "2026-06": 0.40, "2026-07": 0.10,
               "2026-08": 0.05, "2026-09": -0.20, "2026-10": 0.20}
        points = _response(new, sha="b" * 64, retrieved_at="2027-01-04T13:30:00Z")
        result = merge_scored_points(self.histories, self.cal, points, checked_at=CHECKED_AT)
        self.assertEqual(len(result["appended"]), 6)
        values = self._values(self.histories)
        for period, value in new.items():
            self.assertAlmostEqual(values[period], value)
        self.assertTrue(self._score(self.histories).observed)

    def test_response_missing_a_middle_month_is_not_filled_from_history(self) -> None:
        """History holds 2026-08 from an older vintage. It must not complete the window."""
        before = self._values(self.histories)
        score_before = self._score(self.histories)
        incomplete = {"2026-05": 0.30, "2026-06": 0.40, "2026-07": 0.10,
                      "2026-09": -0.20, "2026-10": 0.20}  # 2026-08 missing
        points = _response(incomplete, sha="c" * 64, retrieved_at="2027-01-04T13:30:00Z")
        result = merge_scored_points(self.histories, self.cal, points, checked_at=CHECKED_AT)
        self.assertEqual(result["appended"], [])
        self.assertEqual(
            {s["reason"] for s in result["skipped"]}, {"incomplete_window_not_applied"}
        )
        # Nothing moved: no new month, no revised month, no mixed window.
        self.assertEqual(self._values(self.histories), before)
        self.assertNotIn("2026-10", self._values(self.histories))
        after = self._score(self.histories)
        self.assertEqual(after, score_before)

    def test_single_new_month_does_not_extend_the_window(self) -> None:
        point = _point("2026-10", 0.2, sha="d" * 64, retrieved_at="2027-01-04T13:30:00Z")
        result = merge_scored_points(self.histories, self.cal, [point], checked_at=CHECKED_AT)
        self.assertEqual(result["appended"], [])
        self.assertEqual(result["skipped"][0]["reason"], "incomplete_window_not_applied")

    def test_older_stored_response_cannot_complete_a_newer_incomplete_one(self) -> None:
        """The store keeps every response. Only the newest one counts as the response."""
        old = _response(
            {"2026-05": 0.31, "2026-06": 0.41, "2026-07": 0.11,
             "2026-08": 0.06, "2026-09": -0.21, "2026-10": 0.21},
            sha="e" * 64, retrieved_at="2027-01-02T13:30:00Z",
        )
        newer_incomplete = _response(
            {"2026-06": 0.45, "2026-07": 0.15, "2026-09": -0.25,
             "2026-10": 0.25, "2026-11": 0.10},  # 2026-08 missing
            sha="f" * 64, retrieved_at="2027-01-04T13:30:00Z",
        )
        before = self._values(self.histories)
        result = merge_scored_points(
            self.histories, self.cal, old + newer_incomplete, checked_at=CHECKED_AT
        )
        self.assertEqual(result["appended"], [])
        self.assertEqual(self._values(self.histories), before)

    def test_unchanged_months_count_as_part_of_the_newest_response(self) -> None:
        """The store aliases an unchanged value to the later payload that repeats it."""
        old_sha, new_sha = "1" * 64, "2" * 64
        points = [
            # Unchanged since the older payload, repeated in the newest one.
            _point("2026-05", 0.30, sha=old_sha, retrieved_at="2026-12-20T13:30:00Z", aliases=[new_sha]),
            _point("2026-06", 0.40, sha=old_sha, retrieved_at="2026-12-20T13:30:00Z", aliases=[new_sha]),
            _point("2026-07", 0.10, sha=old_sha, retrieved_at="2026-12-20T13:30:00Z", aliases=[new_sha]),
            # Revised in the newest payload: the older print stays behind.
            _point("2026-08", 0.05, sha=old_sha, retrieved_at="2026-12-20T13:30:00Z"),
            _point("2026-08", 0.15, sha=new_sha, retrieved_at="2027-01-04T13:30:00Z"),
            _point("2026-09", -0.20, sha=new_sha, retrieved_at="2027-01-04T13:30:00Z"),
            _point("2026-10", 0.20, sha=new_sha, retrieved_at="2027-01-04T13:30:00Z"),
        ]
        result = merge_scored_points(self.histories, self.cal, points, checked_at=CHECKED_AT)
        reasons = [s["reason"] for s in result["skipped"]]
        self.assertEqual(reasons.count("older_vintage_not_applied"), 1)
        self.assertNotIn("incomplete_window_not_applied", reasons)
        values = self._values(self.histories)
        self.assertAlmostEqual(values["2026-08"], 0.15)
        self.assertAlmostEqual(values["2026-10"], 0.20)

    def test_store_round_trip_incomplete_release(self) -> None:
        """End to end through the observation store, as a launch does it."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            obs_dir = Path(tmp)
            store = {"country": "CA", "observations": []}
            url = self._catalog_endpoint()

            def put(values: dict[str, float], sha: str, when: str) -> None:
                for period, value in values.items():
                    append_observation(
                        store, series_id=COMBINED, period=period, transformation=COMPOUND_TF,
                        value=value, raw_sha256=sha, retrieved_at=when,
                        revision_status="final", source_url=url,
                    )

            complete = {"2026-05": 0.30, "2026-06": 0.40, "2026-07": 0.10,
                        "2026-08": 0.05, "2026-09": -0.20, "2026-10": 0.20}
            put(complete, "3" * 64, "2027-01-02T13:30:00Z")
            save_store(store, obs_dir)
            points = points_from_observation_stores(observations_dir=obs_dir, checked_at=CHECKED_AT)
            points = [p for p in points if p["catalog_id"] == CATALOG_ID]
            first = merge_scored_points(self.histories, self.cal, points, checked_at=CHECKED_AT)
            self.assertEqual(len(first["appended"]), 6)
            settled = self._values(self.histories)

            # Next release: 2026-11 arrives, 2026-09 is missing from the payload,
            # 2026-08 is revised. The store still holds the old 2026-09.
            partial = {"2026-06": 0.40, "2026-07": 0.10, "2026-08": 0.25,
                       "2026-10": 0.20, "2026-11": 0.30}
            put(partial, "4" * 64, "2027-02-01T13:30:00Z")
            save_store(store, obs_dir)
            points = points_from_observation_stores(observations_dir=obs_dir, checked_at="2027-02-01T15:00:00Z")
            points = [p for p in points if p["catalog_id"] == CATALOG_ID]
            second = merge_scored_points(self.histories, self.cal, points, checked_at="2027-02-01T15:00:00Z")
            self.assertEqual(second["appended"], [])
            self.assertEqual(self._values(self.histories), settled)

            # The following complete payload heals it.
            healed = {"2026-06": 0.40, "2026-07": 0.10, "2026-08": 0.25,
                      "2026-09": -0.15, "2026-10": 0.20, "2026-11": 0.30}
            put(healed, "5" * 64, "2027-02-02T13:30:00Z")
            save_store(store, obs_dir)
            points = points_from_observation_stores(observations_dir=obs_dir, checked_at="2027-02-02T15:00:00Z")
            points = [p for p in points if p["catalog_id"] == CATALOG_ID]
            third = merge_scored_points(self.histories, self.cal, points, checked_at="2027-02-02T15:00:00Z")
            self.assertEqual(
                sorted(a["reference_period"] for a in third["appended"]),
                ["2026-08", "2026-09", "2026-11"],
            )
            values = self._values(self.histories)
            for period, value in healed.items():
                self.assertAlmostEqual(values[period], value)

    def _catalog_endpoint(self) -> str:
        from scripts.macro_ingestion.contract import load_catalog

        for row in load_catalog()["series"]:
            if row["id"] == CATALOG_ID:
                return str(row["endpoint"])
        raise AssertionError("catalog row missing")

    # ---- defect 2: revised and revised back ---------------------------------

    def _window(self, august: float) -> dict[str, float]:
        return {"2026-05": 0.30, "2026-06": 0.40, "2026-07": 0.10,
                "2026-08": august, "2026-09": -0.20, "2026-10": 0.20}

    def test_revision_back_to_an_earlier_value_is_applied(self) -> None:
        a, b = 0.05, 0.25
        steps = [
            (a, "6" * 64, "2027-01-04T13:30:00Z", "2027-01-04T15:00:00Z"),
            (b, "7" * 64, "2027-02-01T13:30:00Z", "2027-02-01T15:00:00Z"),
            (a, "8" * 64, "2027-03-01T13:30:00Z", "2027-03-01T15:00:00Z"),
        ]
        seen: list[float] = []
        for august, sha, retrieved, checked in steps:
            points = _response(self._window(august), sha=sha, retrieved_at=retrieved)
            merge_scored_points(self.histories, self.cal, points, checked_at=checked)
            seen.append(raw_values_by_period(self.histories["CA"], self.spec, "2027-03")["2026-08"])
        self.assertAlmostEqual(seen[0], a)
        self.assertAlmostEqual(seen[1], b)
        self.assertAlmostEqual(seen[2], a)  # was left at b before the fix

    def test_revision_back_survives_a_full_store_replay(self) -> None:
        """Each launch re-reads every stored print: A, B and the later A together."""
        a, b = 0.05, 0.25
        first = _response(self._window(a), sha="6" * 64, retrieved_at="2027-01-04T13:30:00Z")
        merge_scored_points(self.histories, self.cal, first, checked_at="2027-01-04T15:00:00Z")
        second = _response(self._window(b), sha="7" * 64, retrieved_at="2027-02-01T13:30:00Z")
        merge_scored_points(self.histories, self.cal, first + second, checked_at="2027-02-01T15:00:00Z")
        third = _response(self._window(a), sha="8" * 64, retrieved_at="2027-03-01T13:30:00Z")
        everything = first + second + third
        for checked in ("2027-03-01T15:00:00Z", "2027-03-02T15:00:00Z"):
            merge_scored_points(self.histories, self.cal, copy.deepcopy(everything), checked_at=checked)
            value = raw_values_by_period(self.histories["CA"], self.spec, "2027-03")["2026-08"]
            self.assertAlmostEqual(value, a)
        rows = [
            r for r in self.histories["CA"]["components"][HISTORY_KEY]["observations"]
            if r.get("reference_period") == "2026-08" and r.get("series_id") == SCORE_SERIES
        ]
        # Idempotent: the replay does not keep adding rows.
        self.assertEqual([round(float(r["value"]), 2) for r in rows[-3:]], [a, b, a])

    def test_other_components_keep_any_row_duplicate_rule(self) -> None:
        """The narrower duplicate test is scoped to the newest-retrieval policy."""
        for catalog_id, spec in self.cal["components"].items():
            if catalog_id != CATALOG_ID:
                self.assertNotEqual(spec.get("revision_policy"), "newest_retrieval_wins", catalog_id)


class CaGdpLaunchStagingTests(unittest.TestCase):
    """The four release cases, through the launch's own staging step.

    An incomplete Statistics Canada response must hold the last complete window
    and let the launch publish; a later complete response must be scored whether
    or not it revises the month the incomplete one lacked.
    """

    PRIOR_PERIODS = ("2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09")

    def setUp(self) -> None:
        import tempfile

        from scripts.macro_ingestion.contract import load_catalog

        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.source = next(r for r in load_catalog()["series"] if r["id"] == CATALOG_ID)
        cal = load_calibration(CALIBRATION_PATH)
        self.cal_as_of = cal["as_of"]
        spec = cal["components"][CATALOG_ID]
        stored = raw_values_by_period(load_history(HISTORY_DIR)["CA"], spec, CUTOFF)
        self.assertEqual(max(stored), "2026-09")
        self.prior = {p: stored[p] for p in self.PRIOR_PERIODS}
        # The next release, 2026-10, with 2026-08 missing from the payload.
        self.incomplete = {p: stored[p] for p in ("2026-05", "2026-06", "2026-07", "2026-09")}
        self.incomplete["2026-10"] = 0.2

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stage(self, name: str, responses: list[tuple[dict, str, str]], checked_at: str) -> dict:
        from scripts.macro_ingestion.runner import _fetch_once, offline_opener
        from scripts.macro_ingestion.vintage import load_store
        from scripts.market_watch_launch.lineage import stage_verified_lineage

        obs_dir = self.tmp / name / "observations"
        obs_dir.mkdir(parents=True)
        # Reload between fetches. Only the runner may decide to persist a retry.
        for values, sha, when in responses:
            payload = {
                "ok": True,
                "raw_sha256": sha,
                "points": [
                    {"period": period, "value": value, "transformation": COMPOUND_TF,
                     "revision_status": "final", "source_url": self.source["endpoint"]}
                    for period, value in values.items()
                ],
            }
            _fetch_once(
                self.source, fetch_fn=lambda *args, response=payload, **kwargs: response,
                opener=offline_opener,
                now=datetime.fromisoformat(when.replace("Z", "+00:00")), timeout_seconds=10,
                rows=[], rows_lock=threading.Lock(), checked_at=when,
                cal_as_of=self.cal_as_of, cutoff="pre_freeze",
                mode="live", raw_dir=None, country="CA", store=load_store("CA", obs_dir),
                store_lock=threading.Lock(), obs_dir=obs_dir, post_freeze_changes=[],
            )
        launch_dir = self.tmp / name / "launch"
        launch_dir.mkdir()
        return stage_verified_lineage(
            launch_dir=launch_dir,
            checked_at=checked_at,
            canonical_history_dir=HISTORY_DIR,
            observations_dir=obs_dir,
        )

    def _as_of(self, result: dict) -> str:
        from scripts.market_watch_launch.lineage import _component_metric

        state = json.loads(Path(result["lineage_dir"], "temperature_scores.json").read_text())
        return str(_component_metric(state, CATALOG_ID)["as_of"])

    def _prior(self) -> tuple[dict, str, str]:
        return (self.prior, "0" * 64, "2026-11-30T13:30:00Z")

    def test_complete_release_publishes_new_month(self) -> None:
        complete = dict(self.incomplete, **{"2026-08": self.prior["2026-08"]})
        result = self._stage(
            "complete", [self._prior(), (complete, "1" * 64, "2026-12-23T13:30:00Z")],
            "2026-12-23T15:00:00Z",
        )
        self.assertTrue(result["ok"], result.get("rejections"))
        self.assertEqual(self._as_of(result), "2026-10")

    def test_incomplete_release_holds_last_window_and_launch_proceeds(self) -> None:
        result = self._stage(
            "incomplete", [self._prior(), (self.incomplete, "2" * 64, "2026-12-23T13:30:00Z")],
            "2026-12-23T15:00:00Z",
        )
        self.assertTrue(result["ok"], result.get("rejections"))
        self.assertEqual(self._as_of(result), "2026-09")
        held = [w for w in result["availability_warnings"] if w["catalog_id"] == CATALOG_ID]
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["reason"], "incomplete_window_not_applied")
        self.assertEqual(held[0]["source_period"], "2026-10")

    def test_complete_retry_with_unchanged_missing_month(self) -> None:
        """The retry repeats every stored value, so the store holds it only as aliases."""
        retry = dict(self.incomplete, **{"2026-08": self.prior["2026-08"]})
        result = self._stage(
            "retry_same",
            [
                self._prior(),
                (self.incomplete, "2" * 64, "2026-12-23T13:30:00Z"),
                (retry, "3" * 64, "2026-12-24T13:30:00Z"),
            ],
            "2026-12-24T15:00:00Z",
        )
        self.assertTrue(result["ok"], result.get("rejections"))
        self.assertEqual(self._as_of(result), "2026-10")
        self.assertFalse(any(
            w["reason"] == "incomplete_window_not_applied" and w["catalog_id"] == CATALOG_ID
            for w in result["availability_warnings"]
        ))

    def test_complete_retry_with_revised_missing_month(self) -> None:
        retry = dict(self.incomplete, **{"2026-08": self.prior["2026-08"] + 0.1})
        result = self._stage(
            "retry_revised",
            [
                self._prior(),
                (self.incomplete, "2" * 64, "2026-12-23T13:30:00Z"),
                (retry, "4" * 64, "2026-12-24T13:30:00Z"),
            ],
            "2026-12-24T15:00:00Z",
        )
        self.assertTrue(result["ok"], result.get("rejections"))
        self.assertEqual(self._as_of(result), "2026-10")


if __name__ == "__main__":
    unittest.main()
