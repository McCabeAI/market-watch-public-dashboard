"""Offline tests. No live dispatch, provider call or publication."""
import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from scripts.market_watch_scheduler import clock
from scripts.market_watch_launch import acp_handshake, identity

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
DAY = "2026-12-24"
NOW = datetime.fromisoformat("2026-12-24T09:00:00+00:00")
ENV = dict(GITHUB_REF="refs/heads/main", GITHUB_ACTOR_ID="41898282", GITHUB_ACTOR="github-actions[bot]",
           GITHUB_REPOSITORY=clock.REPO, GITHUB_RUN_ATTEMPT="1", GITHUB_EVENT_NAME="workflow_dispatch")


class SchedulerTests(unittest.TestCase):
    def test_time_and_dst(self):
        for kind, date, delay in [
            ("research", "2026-12-24T05:17:00+00:00", 13380),
            ("research", "2026-12-24T11:38:00+00:00", 0),
            ("research", "2026-03-08T05:17:00+00:00", 9780),
            ("research", "2026-11-01T04:17:00+00:00", 16980),
            ("boc", "2026-07-01T16:55:00+00:00", 300),
            ("boc", "2026-12-24T13:17:00+00:00", 16980),
            ("boc", "2026-12-24T21:17:00+00:00", 0),
            ("boc", "2026-12-24T18:00:00+00:00", 0),
        ]:
            self.assertEqual(clock.window(kind, datetime.fromisoformat(date)), (date[:10], delay))
        self.assertIsNone(clock.window("boc", datetime.fromisoformat("2026-12-26T18:00:00+00:00")))
        self.assertIsNone(clock.window("boc", NOW))
        self.assertIsNone(clock.window("research", datetime.fromisoformat("2026-12-24T17:00:00+00:00")))

    @patch.object(clock, "api")
    def test_dispatch_payload(self, api):
        clock.send("research", DAY)
        api.assert_called_once_with("/actions/workflows/launch-market-watch.yml/dispatches",
                                    {"ref": "main", "inputs": {"session_date": DAY, "mode": "live",
                                                              "provider": "acp", "rerun": "false"}})
        clock.send("boc", DAY)
        api.assert_called_with("/actions/workflows/undertow-boc-afternoon.yml/dispatches",
                               {"ref": "main", "inputs": {"session_date": DAY}})

    @patch.object(clock, "api")
    def test_watchdog_checks_actual_job(self, api):
        for kind, title in (("research", "[launch-market-watch] "), ("research", "Market Watch research "),
                            ("boc", "Market Watch BoC ")):
            for status, conclusion, expected in [("in_progress", None, "started"),
                                                  ("completed", "failure", "failed"),
                                                  ("completed", "success", "started")]:
                runs = [{"id": 1, "display_title": title + DAY, "actor": {"id": 41898282}, "status": status,
                         "event": "issues" if title.startswith("[") else "workflow_dispatch"}]
                jobs = [{"name": "Guard launch origin", "status": "completed", "conclusion": "success"},
                        {"name": clock.SLOTS[kind][3], "status": status,
                         "conclusion": conclusion, "started_at": "now"}]
                responses = [{"workflow_runs": runs}, {"jobs": jobs}]
                if kind == "boc" and conclusion == "success":
                    jobs[-1]["steps"] = [{"name": name, "conclusion": "success"} for name in
                                         ("Publish refreshed daily history", "Re-pull Bank of Canada daily files")]
                    responses.append({"artifacts": [dict(name="undertow-history-daily", expired=False,
                                                         size_in_bytes=10, id=123)]})
                    expected = "delivered"
                api.side_effect = responses
                self.assertEqual(clock.state(kind, DAY), expected)
        runs[0]["status"] = "queued"
        api.side_effect = [{"workflow_runs": runs}, {"jobs": []}]
        self.assertEqual(clock.state("boc", DAY), "queued")

    @patch.object(clock, "recorded", return_value=False)
    @patch.object(clock, "send")
    @patch.object(clock, "state")
    def test_no_repeat(self, state, send, recorded):
        for status in ("queued", "started", "failed", "missing"):
            state.return_value = status
            if status in ("queued", "failed"):
                with self.assertRaises(RuntimeError):
                    clock.run("research", NOW)
            else:
                recorded.return_value = True
                clock.run("research", NOW)
        send.assert_not_called()

    @patch.object(clock.time, "sleep")
    @patch.object(clock, "recorded", return_value=False)
    @patch.object(clock, "send")
    @patch.object(clock, "state", side_effect=["missing", "missing", "started"])
    def test_one_backup_for_missing_dispatch(self, state, send, recorded, sleep):
        clock.run("research", datetime.fromisoformat("2026-12-24T08:59:00+00:00"))
        self.assertEqual(send.call_count, 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [60, 300, 90])

    @patch.object(clock, "api")
    def test_boc_upload_required(self, api):
        job = {"steps": [{"name": name, "conclusion": "success"} for name in
                         ("Publish refreshed daily history", "Re-pull Bank of Canada daily files",
                          "Restore the latest published history")]}
        for name, expired, size in [("other", False, 1), ("undertow-history-daily", True, 1),
                                    ("undertow-history-daily", False, 0)]:
            api.return_value = {"artifacts": [dict(name=name, expired=expired, size_in_bytes=size)]}
            self.assertEqual(clock.boc_delivery(1, job), "failed")
        api.return_value = {"artifacts": []}
        self.assertEqual(clock.boc_delivery(1, job), "failed")
        job["steps"][0]["conclusion"] = "skipped"
        self.assertEqual(clock.boc_delivery(1, job), "failed")
        job["steps"][1]["conclusion"] = "skipped"
        self.assertEqual(clock.boc_delivery(1, job), "recorded")

    @patch.object(clock.time, "sleep")
    @patch.object(clock, "send")
    @patch.object(clock, "state")
    def test_boc_waits_for_delivery_without_redispatch(self, state, send, sleep):
        late = datetime.fromisoformat("2026-12-24T21:17:00+00:00")
        state.side_effect = ["missing", "queued", "started", "delivered"]
        clock.run("boc", late)
        send.assert_called_once_with("boc", DAY)
        send.reset_mock()
        state.side_effect = None
        for status in ("queued", "started", "failed"):
            state.return_value = status
            with self.assertRaises(RuntimeError):
                clock.run("boc", late)
        send.assert_not_called()

    def test_boc_both_benchmarks_must_match(self):
        wf = (WORKFLOWS / "undertow-boc-afternoon.yml").read_text()
        block = wf[wf.index('              if name == "boc_yields.csv":'):wf.index("              observed[name]")]
        for day, short, valid in [(29, "3.27", True), (29, "", False), (29, ".", False), (24, "3.24", False)]:
            args = dict(name="boc_yields.csv", header=["BD.CDN.2YR.DQ.YLD"], rows={day: [short]},
                        day=day, expected=29, sys=__import__("sys"))
            if valid:
                exec(textwrap.dedent(block), args)
            else:
                with self.assertRaises(SystemExit):
                    exec(textwrap.dedent(block), args)

    def test_guard(self):
        wf = (WORKFLOWS / "launch-market-watch.yml").read_text()
        script = textwrap.dedent(wf.split("id: decide", 1)[1].split("run: |\n", 1)[1].split("      - name:", 1)[0])
        preamble = """
        date() { if [[ "$1" == +%H ]]; then echo 04; else echo 2026-12-24; fi; }
        gh() { if [[ "$2" == -H ]]; then echo "$INDEX"; else echo write; fi; }
        """
        def guard(prior=False, **kwargs):
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "out"
                env = dict(os.environ, **ENV)
                env.update(GITHUB_OUTPUT=str(output), EVENT_NAME="workflow_dispatch", SENDER_TYPE="Bot",
                           INPUT_SESSION_DATE=DAY, INPUT_RERUN="false", INPUT_MODE="live", INPUT_PROVIDER="acp",
                           INDEX=json.dumps({"launches": [{"session_date": DAY}] if prior else []}))
                env.update(kwargs)
                subprocess.run(["bash", "-c", preamble + script], env=env, check=True)
                return dict(line.split("=", 1) for line in output.read_text().splitlines())
        result = guard()
        self.assertEqual((result["proceed"], result["actor_type"], result["rerun"]), ("true", "Bot", "false"))
        self.assertEqual(guard(prior=True)["proceed"], "false")
        self.assertEqual(guard(GITHUB_ACTOR_ID="7")["proceed"], "false")
        for bad in ({"GITHUB_REF": "refs/heads/x"}, {"INPUT_RERUN": "true"}, {"GITHUB_RUN_ATTEMPT": "2"},
                    {"INPUT_SESSION_DATE": "2026-12-23"}, {"INPUT_MODE": "fixture"}, {"INPUT_PROVIDER": "stub"}):
            with self.assertRaises(subprocess.CalledProcessError):
                guard(**bad)

    def test_bot_is_schedule_only(self):
        request = dict(source="github_timer", actor=ENV["GITHUB_ACTOR"], actor_type="Bot", mode="live", provider="acp")
        with patch.dict(os.environ, ENV):
            self.assertTrue(identity.authenticate_origin(request)[0])
            for bad in ({"source": "github_issue"}, {"source": "workflow_dispatch"}, {"rerun": True}):
                self.assertFalse(identity.authenticate_origin({**request, **bad})[0])
        with patch.dict(os.environ, {"GITHUB_ACTOR_ID": "8"}):
            self.assertFalse(identity.authenticate_origin(request)[0])

    def test_afternoon_fallback(self):
        wf = (WORKFLOWS / "undertow-boc-afternoon.yml").read_text()
        script = textwrap.dedent(wf.split("<<'PYTHON'\n", 1)[1].split("\n          PYTHON", 1)[0])
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "boc-afternoon-manifest.json"
            for hour, previous, expected in [(11, None, "skip=true"), (13, None, ""), (13, DAY, "skip=true")]:
                marker.write_text(json.dumps({"verified_afternoon_date": previous}))
                code = script.replace('datetime.now(ZoneInfo("America/New_York"))', f'datetime(2026, 12, 24, {hour})')
                self.assertEqual(subprocess.check_output(["python", "-c", code, str(marker)], text=True).strip(), expected)

    def test_no_delegation_or_paid_calls(self):
        launch = {"request": {"source": "github_timer", "provider": "acp"},
                  "stages": {key: {"status": "succeeded"} for key in ("03_quality_gate", "04_freeze")}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(acp_handshake, "build_delegation_request") as build, \
                patch.object(acp_handshake, "research_required", return_value=True), \
                patch.object(acp_handshake, "research_publication", return_value={"verified": True}):
            receipt = acp_handshake.run(launch, {"launch_dir": tmp})
            self.assertEqual(receipt["reason"], "scheduled_research_only")
            self.assertFalse(receipt["details"]["delegation_request_written"])
            self.assertEqual(receipt["details"]["live_model_calls"], 0)
            build.assert_not_called()
            self.assertFalse(list(Path(tmp).iterdir()))
