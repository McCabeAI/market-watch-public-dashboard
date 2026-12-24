"""Offline tests for the NY timer, issue guard, and research-only boundary."""
import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.market_watch_scheduler import aws
from scripts.market_watch_launch import acp_handshake

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
DAY = "2026-12-24"


class SchedulerTests(unittest.TestCase):
    def test_dst_and_calendar(self):
        for timestamp, expected in [
            ("2026-12-24T09:00:00Z", ("research", DAY, False)),
            ("2026-12-24T18:05:00Z", ("boc", DAY, True)),
            ("2026-03-08T08:05:00Z", ("research", "2026-03-08", True)),
            ("2026-11-01T09:00:00Z", ("research", "2026-11-01", False)),
            ("2026-07-01T17:00:00Z", ("boc", "2026-07-01", False)),
        ]:
            now = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            self.assertEqual(aws.slot(timestamp, now), expected)
        for bad in ("2026-12-26T18:00:00Z", "2026-12-24T10:05:00Z"):
            with self.assertRaises(ValueError):
                aws.slot(bad, datetime.fromisoformat(bad.replace("Z", "+00:00")))
        with self.assertRaises(ValueError):
            aws.slot("2026-12-24T09:00:00Z", datetime(2026, 12, 24, 9, 5, tzinfo=timezone.utc))

    def test_template(self):
        resources = aws.template()["Resources"]
        timers = [r["Properties"] for r in resources.values() if r["Type"] == "AWS::Scheduler::Schedule"]
        self.assertEqual({t["ScheduleExpression"] for t in timers}, {
            "cron(0 4 * * ? *)", "cron(5 4 * * ? *)", "cron(0 13 ? * MON-FRI *)", "cron(5 13 ? * MON-FRI *)"})
        for t in timers:
            self.assertEqual(t["ScheduleExpressionTimezone"], "America/New_York")
            self.assertEqual(t["FlexibleTimeWindow"]["Mode"], "OFF")
            self.assertEqual(json.loads(t["Target"]["Input"]), {"scheduled": "<aws.scheduler.scheduled-time>"})
        source = resources["Worker"]["Properties"]["Code"]["ZipFile"]
        exec(compile(source, "index.py", "exec"), {})
        self.assertNotIn("getpass", source)

    def test_watchdog_checks_actual_job(self):
        for kind, title in (("research", "[launch-market-watch] "), ("research", "[mw-research] "),
                            ("boc", "[mw-boc] ")):
            for status, conclusion, expected in [("in_progress", None, "started"),
                                                  ("queued", None, "queued"),
                                                  ("completed", "failure", "failed"),
                                                  ("completed", "success", "started")]:
                runs = [{"id": 1, "display_title": title + DAY, "actor": {"id": aws.OWNER}, "status": status}]
                jobs = [{"name": "Guard launch origin", "status": "completed", "conclusion": "success"},
                        {"name": "prefix / " + aws.JOBS[kind], "status": status,
                         "conclusion": conclusion, "started_at": "now"}]
                api = Mock(side_effect=[{"workflow_runs": runs}, {"jobs": jobs}])
                self.assertEqual(aws.run_state(api, kind, DAY), expected)

    @patch.object(aws, "run_state")
    def test_no_repeat_for_pending_started_failed_or_duplicate(self, state):
        api = Mock()
        for status in ("queued", "started", "failed", "missing"):
            state.return_value = status
            if status in ("queued", "failed"):
                with self.assertRaises(RuntimeError):
                    aws.dispatch(api, Mock(return_value=True), "research", DAY, True)
            else:
                aws.dispatch(api, Mock(return_value=False), "research", DAY, True)
        api.assert_not_called()

    @patch.object(aws.time, "sleep")
    @patch.object(aws, "run_state", side_effect=["missing", "missing", "started"])
    def test_missing_signal_one_backup(self, state, sleep):
        api = Mock(return_value={"number": 1})
        claim = Mock(return_value=True)
        self.assertEqual(aws.dispatch(api, claim, "boc", DAY, False), "sent")
        self.assertEqual(aws.dispatch(api, claim, "boc", DAY, True), "recovered")
        self.assertEqual([c.args[0] for c in claim.call_args_list], ["boc/" + DAY + "/primary", "boc/" + DAY + "/check"])
        for call in api.call_args_list:
            self.assertEqual(call.args[0], "/issues")
            self.assertEqual(call.args[1]["title"], "[mw-boc] " + DAY)

    def test_guard(self):
        wf = (WORKFLOWS / "launch-market-watch.yml").read_text()
        script = textwrap.dedent(wf.split("id: decide", 1)[1].split("run: |\n", 1)[1].split("      - name:", 1)[0])
        preamble = """
        date() { if [[ "$1" == +%u ]]; then echo 4; else echo 2026-12-24; fi; }
        gh() { if [[ "$2" == -H ]]; then echo "$INDEX"; else echo write; fi; }
        """
        def guard(title, actor=aws.OWNER, prior=False):
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "out"
                env = dict(os.environ, GITHUB_OUTPUT=str(output), EVENT_NAME="issues", ISSUE_TITLE=title,
                           GITHUB_REF="refs/heads/main", ISSUE_USER_TYPE="User", SENDER_TYPE="User",
                           ISSUE_USER_ID=str(actor), SENDER_ID=str(actor), ISSUE_USER_LOGIN="owner",
                           SENDER_LOGIN="owner", ISSUE_NUMBER="1", ISSUE_URL="test", GITHUB_REPOSITORY=aws.REPO,
                           ISSUE_BODY='{"provider":"stub","rerun":true,"mode":"fixture"}',
                           INDEX=json.dumps({"launches": [{"session_date": DAY}] if prior else []}))
                subprocess.run(["bash", "-c", preamble + script], env=env, check=True)
                return dict(line.split("=", 1) for line in output.read_text().splitlines())
        title = "[mw-research] " + DAY
        result = guard(title)
        self.assertEqual((result["proceed"], result["mode"], result["rerun"], result["provider"]),
                         ("true", "live", "false", "acp"))
        for result in [guard(title, actor=42), guard(title, prior=True), guard(title + " rerun"),
                       guard("[mw-research] 2026-12-23")]:
            self.assertEqual(result["proceed"], "false")
        boc = guard("[mw-boc] " + DAY)
        self.assertEqual((boc["boc"], boc["proceed"]), ("true", "false"))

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
        launch = {"request": {"issue_title": "[mw-research] " + DAY, "provider": "acp"},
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
