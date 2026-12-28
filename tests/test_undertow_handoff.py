"""The daily consumer handoff is independent of acceptance and supplementary sources."""

from contextlib import contextmanager
from datetime import date
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts.overnight.store import read_json, sha256_file, sha256_json, write_json
from scripts.undertow_sources import handoff

LAUNCH = "mwl-20261215T090244Z-1c49f22f"
RUN = "overnight-20261215"
PRIOR_RUN = "overnight-20261214"


class UndertowHandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scratch = Path(tmp.name)
        self.repo = self.scratch / "repo"
        self.launch_dir = self.repo / "data/market_watch_launches" / LAUNCH
        self.run_dir = self.repo / handoff.RUNS / RUN
        self.market = {
            "generated_at": "2026-12-15T09:18:07Z",
            "opportunities": {"series": [{"id": "US_2Y", "history": [["2026-12-14", 3.6]]}]},
            "tradable_rate_curves": {"curves": {"SR3": {"contracts": [{"implied_rate": 3.5}]}}},
        }
        self.family = {
            "status": "fresh", "as_of": self.market["generated_at"],
            "digest": sha256_json(self.market), "data": self.market,
            "notes": ["acquisition note only"],
        }
        self.scores = {
            "as_of": "2026-09-21",
            "calibration_anchor_date": "2026-09-21",
            "score_inputs_last_ingested_at": "2026-12-15T09:02:44Z",
            "countries": {"US": {"Inflation": {"score": 58}}},
        }
        staged_scores = self.launch_dir / "lineage/temperature_scores.json"
        write_json(staged_scores, self.scores)
        self.score_digest = sha256_file(staged_scores)
        ingest = {
            "stage": "01_ingest", "status": "succeeded", "mode": "live", "overnight_run_id": RUN,
            "lineage": {"score_state_sha256": self.score_digest},
        }
        written = {
            "stage": "02_acquire", "status": "succeeded", "offline": False,
            "overnight_run_id": RUN,
            "families": {
                "market_state": {"digest": self.family["digest"]},
                "macro_hard": {"digest": self.score_digest},
            },
        }
        self.launch = {
            "launch_id": LAUNCH, "overnight_run_id": RUN, "session_date": "2026-12-15",
            "request": {"mode": "live", "provider": "acp"},
            "stages": {
                "00_authenticate": {"status": "succeeded"},
                "01_ingest": {"status": "succeeded", "output_sha256": sha256_json(ingest)},
                "02_acquire": {"status": "succeeded", "output_sha256": sha256_json(written)},
                "03_quality_gate": {"status": "blocked"},
                "04_freeze": {"status": "pending"},
            },
        }
        write_json(self.launch_dir / "artifacts/01_ingest.json", ingest)
        write_json(self.launch_dir / "artifacts/02_acquire.json", written)
        write_json(self.launch_dir / "launch.json", self.launch)
        write_json(self.run_dir / "collect.json", {
            "overnight_run_id": RUN,
            "families": {
                "market_state": self.family, "macro_hard": {"digest": self.score_digest},
                "research": {"restricted": "private research"},
            },
            "temperature_scores": self.scores,
        })

    def export(self):
        output = self.scratch / handoff.MARKET_FILE
        self.assertTrue(handoff.export_market(self.repo, LAUNCH, output))
        return read_json(output)

    def test_export_when_quality_gates_block_the_launch(self):
        snapshot = self.export()
        self.assertEqual(snapshot["type"], handoff.MARKET_TYPE)
        self.assertEqual(snapshot["source"]["stage"], "02_acquire")
        self.assertEqual(snapshot["core"]["market_state"]["data"], self.market)
        self.assertEqual(snapshot["core"]["temperature_scores"], self.scores)
        self.assertEqual(snapshot["source"]["score_state_sha256"], self.score_digest)
        self.assertEqual(snapshot["source"]["temperature_scores_sha256"], sha256_json(self.scores))
        self.assertNotIn("notes", snapshot["core"]["market_state"])
        self.assertNotIn("private research", str(snapshot))
        self.assertFalse((self.run_dir / "assembled_dataset.json").exists())

    def test_export_uses_frozen_scores_when_collected_copy_differs(self):
        collected = read_json(self.run_dir / "collect.json")
        frozen = {
            "type": "OVERNIGHT_EVIDENCE_SNAPSHOT", "review_id": "review-001",
            "overnight_run_id": RUN, "families": collected["families"],
            "temperature_scores": self.scores, "prior_books": {"private": "books"},
        }
        frozen["packet_sha256"] = sha256_json(frozen)
        write_json(self.run_dir / "reviews/review-001/evidence_snapshot.json", frozen)
        self.launch["review_id"] = "review-001"
        self.launch["base_packet_sha256"] = frozen["packet_sha256"]
        self.launch["stages"]["04_freeze"] = {
            "status": "succeeded", "details": {"score_state_sha256": self.score_digest},
        }
        write_json(self.launch_dir / "launch.json", self.launch)
        collected["temperature_scores"]["score_inputs_last_ingested_at"] = "2026-12-14T09:02:44Z"
        write_json(self.run_dir / "collect.json", collected)
        snapshot = self.export()
        self.assertEqual(snapshot["source"]["stage"], "04_freeze")
        self.assertEqual(snapshot["core"]["temperature_scores"], self.scores)
        self.assertNotIn("prior_books", snapshot["core"])

    def test_market_remains_available_when_score_copy_is_from_a_different_launch(self):
        collect = self.run_dir / "collect.json"
        collected = read_json(collect)
        collected["temperature_scores"]["score_inputs_last_ingested_at"] = "2026-12-14T09:02:44Z"
        write_json(collect, collected)
        snapshot = self.export()
        self.assertEqual(snapshot["source"]["temperature_scores_status"], "unavailable")
        self.assertNotIn("temperature_scores", snapshot["core"])
        self.assertEqual(snapshot["core"]["market_state"]["data"], self.market)

    def test_market_archive_rejects_tampered_temperature_scores(self):
        snapshot = self.export()
        snapshot["core"]["temperature_scores"]["countries"]["US"]["Inflation"]["score"] = 70
        with self.assertRaisesRegex(ValueError, "invalid temperature score"):
            handoff._valid_snapshot(snapshot)

    def test_export_refuses_fixture_or_unbound_market_data(self):
        output = self.scratch / handoff.MARKET_FILE
        self.launch["request"]["mode"] = "fixture"
        write_json(self.launch_dir / "launch.json", self.launch)
        self.assertFalse(handoff.export_market(self.repo, LAUNCH, output))
        self.launch["request"]["mode"] = "live"
        write_json(self.launch_dir / "launch.json", self.launch)
        self.family["digest"] = "different acquisition"
        write_json(self.run_dir / "collect.json", {"families": {"market_state": self.family}})
        with self.assertRaisesRegex(ValueError, "does not match the launch receipt"):
            handoff.export_market(self.repo, LAUNCH, output)

    def test_overlay_adds_unaccepted_market_view_and_retains_existing_runs(self):
        snapshot = self.export()
        prior = self.repo / handoff.RUNS / PRIOR_RUN / "assembled_dataset.json"
        write_json(prior, {"type": "accepted"})
        write_json(self.repo / "data" / "policy_meetings.json", {"banks": {}})
        overlay = self.scratch / "overlay"
        handoff.build_market_overlay(self.repo, overlay, [snapshot])
        self.assertEqual(read_json(overlay / handoff.RUNS / RUN / "assembled_dataset.json"), snapshot)
        self.assertEqual(read_json(overlay / prior.relative_to(self.repo)), {"type": "accepted"})
        self.assertEqual(read_json(overlay / "data/policy_meetings.json"), {"banks": {}})
        self.assertFalse((self.run_dir / "assembled_dataset.json").exists())
        accepted = {"type": "accepted", "core": {"market_state": self.family}}
        write_json(self.run_dir / "assembled_dataset.json", accepted)
        second = self.scratch / "with-acceptance"
        handoff.build_market_overlay(self.repo, second, [snapshot])
        self.assertEqual(read_json(second / handoff.RUNS / RUN / "assembled_dataset.json"), accepted)

    def test_history_falls_back_and_rejects_archive_paths_outside_destination(self):
        @contextmanager
        def download(_, artifact):
            buf = io.BytesIO()
            with ZipFile(buf, "w") as z:
                if artifact["id"] == 2:
                    z.writestr("../escaped", "unexpected")
                else:
                    z.writestr("undertow_sources_manifest.json", '{"cadence":"daily","results":{"x":"written"}}')
                    z.writestr("fx/spot.csv", "date,value")
            with ZipFile(buf) as z:
                yield z

        with patch.object(handoff, "_artifacts", return_value=[{"id": 2}, {"id": 1}]), patch.object(
            handoff, "_download", side_effect=download,
        ):
            destination = self.scratch / "history"
            restored = handoff.restore_history("owner/repo", destination)
        self.assertEqual(restored["id"], 1)
        self.assertTrue((destination / "fx/spot.csv").is_file())
        self.assertFalse((self.scratch / "escaped").exists())

    def test_no_history_does_not_block_market_overlay(self):
        snapshot = self.export()
        with patch.object(handoff, "download_market", return_value=[snapshot]), patch.object(
            handoff, "restore_history", side_effect=ValueError("invalid archive"),
        ):
            result = handoff.materialize("owner/repo", self.repo, self.scratch / "read")
        self.assertIsNone(result["history"])
        self.assertTrue(Path(result["market_watch"], handoff.RUNS, RUN, "assembled_dataset.json").exists())

    def test_history_plan_bootstraps_and_respects_all_cadences(self):
        history = self.scratch / "history"
        self.assertEqual(
            handoff.history_plan(history, date(2026, 12, 15)),
            {"daily": True, "daily_retry": False, "weekly": True, "weekly_retry": False, "monthly": True, "monthly_retry": False,
             "quarterly": True, "quarterly_retry": False},
        )
        for manifest in ("undertow_sources_manifest", "weekly-manifest", "monthly-manifest", "quarterly-manifest"):
            write_json(history / f"{manifest}.json", {"started": "2026-12-16T02:20:00Z", "completed": {}})
        self.assertEqual(
            handoff.history_plan(history, date(2026, 12, 15)),
            dict.fromkeys(("daily", "daily_retry", "weekly", "weekly_retry", "monthly", "monthly_retry", "quarterly", "quarterly_retry"), False),
        )
        self.assertTrue(handoff.history_plan(history, date(2026, 12, 16))["weekly"])
        weekly = history / "weekly-manifest.json"
        write_json(weekly, {"started": "2026-12-16T02:20:00Z", "interrupted": True, "completed": {}})
        self.assertTrue(handoff.history_plan(history, date(2026, 12, 15))["weekly"])
        plan = handoff.history_plan(history, date(2026, 12, 22))
        self.assertEqual(plan, {"daily": True, "daily_retry": False, "weekly": True, "weekly_retry": False, "monthly": False, "monthly_retry": False,
                                "quarterly": False, "quarterly_retry": False})
        plan = handoff.history_plan(history, date(2027, 1, 2))
        self.assertTrue(all(plan[key] for key in ("daily", "weekly", "monthly", "quarterly")))

    def test_weekly_same_day_retry_only_for_catalog_failures(self):
        history = self.scratch / "history"
        path = history / "weekly-manifest.json"
        manifest = {"started": "2026-12-16T02:20:00Z", "completed": {},
                    "results": {"success.csv": "written", "regime/ca": "partial"}}
        write_json(path, manifest)
        self.assertFalse(handoff.history_plan(history, date(2026, 12, 15))["weekly"])
        manifest["results"]["failure.csv"] = "failed: timed out"
        write_json(path, manifest)
        plan = handoff.history_plan(history, date(2026, 12, 15))
        self.assertTrue(plan["weekly"])
        self.assertTrue(plan["weekly_retry"])
        self.assertFalse(handoff.history_plan(history, date(2026, 12, 16))["weekly_retry"])


    def test_fred_same_day_retry_recovers_daily_and_regime_outputs(self):
        history = self.scratch / "history"
        for name, source in (
            ("undertow_sources_manifest.json", "fred_DGS10.csv"),
            ("weekly-manifest.json", "regime/us/fred_DGS2"),
        ):
            write_json(history / name, {
                "started": "2026-12-16T02:20:00Z", "completed": {},
                "results": {source: "failed: HTTP 403", "success.csv": "written"},
            })
        plan = handoff.history_plan(history, date(2026, 12, 15))
        self.assertTrue(all(plan[key] for key in ("daily", "daily_retry", "weekly", "weekly_retry")))
        next_day = handoff.history_plan(history, date(2026, 12, 16))
        self.assertFalse(next_day["daily_retry"])
        self.assertFalse(next_day["weekly_retry"])

    def test_retry_only_on_later_ny_date_and_within_calendar_budget(self):
        history = self.scratch / "history"
        path = history / "monthly-manifest.json"
        manifest = {"started": "2026-12-16T02:20:00Z", "results": {"ready": "written", "vintage": "failed: timed out"}}
        write_json(path, manifest)
        self.assertFalse(handoff.history_plan(history, date(2026, 12, 15))["monthly"])
        self.assertTrue(handoff.history_plan(history, date(2026, 12, 16))["monthly_retry"])
        write_json(path, {**manifest, "attempt": 3})
        self.assertFalse(handoff.history_plan(history, date(2026, 12, 18))["monthly"])
        self.assertTrue(handoff.history_plan(history, date(2027, 1, 1))["monthly"])
        self.assertFalse(handoff.history_plan(history, date(2027, 1, 1))["monthly_retry"])

    def test_install_history_preserves_other_private_files(self):
        history = self.scratch / "downloaded"
        dest = self.scratch / "private/history"
        write_json(dest / "private_cache.json", {"private": "preserved"})
        write_json(dest.parent / "ledger/ledger.json", {"private": "trades"})
        write_json(history / "macro/new-source.json", {"public": [1, 2, 3]})
        handoff.install_history(history, dest)
        self.assertEqual(read_json(dest / "private_cache.json"), {"private": "preserved"})
        self.assertEqual(read_json(dest.parent / "ledger/ledger.json"), {"private": "trades"})
        self.assertEqual(read_json(dest / "macro/new-source.json"), {"public": [1, 2, 3]})


class HistoryPublisherTests(unittest.TestCase):
    def _open(self, path, event, name=handoff.DAILY_ARTIFACT, branch="main", **metadata):
        run = {"path": f"{path}@refs/heads/{branch}", "event": event, "head_branch": branch, **metadata}
        with patch.object(handoff, "_gh_json", return_value=run), patch.object(handoff.subprocess, "run") as fetch:
            fetch.side_effect = RuntimeError("download attempted")
            with handoff._download("o/r", {"id": 1, "name": name, "workflow_run": {"id": 2}}):
                pass

    def test_recency_across_cadences_uses_creation_time(self):
        names = ("undertow-history-daily", "undertow-history-weekly")
        run = {"head_branch": "main", "repository_id": 42, "head_repository_id": 42}

        def item(n, when, name=names[0]):
            return dict(id=n, name=name, created_at=when, expired=False, workflow_run=run)

        daily = item(18036157560, "2026-12-28T09:11:25Z")
        weekly = item(18035744227, "2026-12-28T09:13:58Z", names[1])
        bad = item(99999999999, "invalid")
        absent = item(88888888888, None)
        tied = item(5, "2026-12-28T04:13:58-05:00")
        expired = dict(bad, expired=True, created_at="2026-12-29T12:00:00Z")
        fork = dict(expired, expired=False, workflow_run=dict(run, head_repository_id=11))
        listings = [{"artifacts": [daily, bad, absent, tied, expired, fork]}, {"artifacts": [weekly]}]
        with patch.object(handoff, "_gh_json", side_effect=listings):
            ordered = handoff._artifacts("owner/repo", names)
        self.assertEqual(ordered, [weekly, tied, daily, bad, absent])

    def test_afternoon_boc_refresh_may_publish_history(self):
        for event in ("workflow_dispatch", "schedule"):
            with self.subTest(event=event), self.assertRaisesRegex(RuntimeError, "download attempted"):
                self._open(handoff.AFTERNOON_WORKFLOW, event)
        with self.assertRaisesRegex(RuntimeError, "download attempted"):
            self._open(".github/workflows/launch-market-watch.yml", "issues")

    def test_timer_requires_actions_bot_main_and_research_title(self):
        meta = {"actor": {"id": 41898282}, "display_title": "Market Watch research 2026-12-24"}
        with self.assertRaisesRegex(RuntimeError, "download attempted"):
            self._open(handoff.WORKFLOW, "workflow_dispatch", **meta)
        for bad in ({"branch": "draft"}, {"actor": {"id": 1}}, {"display_title": "test"}):
            with self.assertRaisesRegex(ValueError, "workflow authorized"):
                self._open(handoff.WORKFLOW, "workflow_dispatch", **{**meta, **bad})

    def test_other_workflows_may_not_publish_history(self):
        for path, event in ((".github/workflows/other.yml", "workflow_dispatch"),
                            (".github/workflows/other.yml", "schedule"),
                            (".github/workflows/launch-market-watch.yml", "schedule"),
                            (".github/workflows/launch-market-watch.yml", "workflow_dispatch"),
                            (handoff.AFTERNOON_WORKFLOW, "push")):
            with self.assertRaisesRegex(ValueError, "workflow authorized"):
                self._open(path, event)

    def test_afternoon_boc_refresh_may_publish_only_daily_history(self):
        for event in ("workflow_dispatch", "schedule"):
            for name in (handoff.MARKET_ARTIFACT, handoff.WEEKLY_ARTIFACT,
                         handoff.MONTHLY_ARTIFACT, handoff.QUARTERLY_ARTIFACT):
                with self.subTest(event=event, name=name), self.assertRaisesRegex(ValueError, "workflow authorized"):
                    self._open(handoff.AFTERNOON_WORKFLOW, event, name)

    def test_afternoon_boc_refresh_requires_main(self):
        for event in ("workflow_dispatch", "schedule"):
            with self.subTest(event=event), self.assertRaisesRegex(ValueError, "workflow authorized"):
                self._open(handoff.AFTERNOON_WORKFLOW, event, branch="feature")


if __name__ == "__main__":
    unittest.main()
