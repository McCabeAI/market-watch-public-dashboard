"""Regression coverage for zero-job acceptance startup failure recovery."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from copy import deepcopy
from pathlib import Path

import yaml

from scripts.overnight.acceptance_recovery import (
    MAX_FAILED_RECOVERY_DISPATCHES,
    collect_trusted_facts,
    jobs_count_for_run,
    plan_acceptance_recovery,
    recovery_scope_from_title,
)
from scripts.overnight.constants import ROOT

HEAD_SHA = "dd84af9a0557f1d6a82772730174f97d23f25d8d"
PR_NUMBER = 394
INBOX_FILE = "data/overnight/inbox/overnight-20261208/scheduled_output.json"
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "overnight_acceptance_recovery" / "dec8"
PAYLOAD_SHA256 = "4be52221bd88cb01dcb2153dc36833fe15679d886e7b5d5180720815e88494ac"
PACKET_SHA256 = "bff0ee49874a77b7c98f39abe54b3e648df08854e65a304f9e46ac9c720be20e"


def _run(cmd: list[str], *, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(cmd, cwd=cwd, env=merged, text=True, capture_output=True, check=False)


def _read_fixture(name: str):
    path = FIXTURE_DIR / name
    return json.loads(path.read_text(encoding="utf-8"))


def load_dec8_fixture() -> dict:
    """Load Dec 8 fixtures; each test should mutate its own deep copy."""
    return {
        "pr": _read_fixture("pr.json"),
        "identity": _read_fixture("identity.json"),
        "payload": _read_fixture("payload_meta.json"),
        "trusted": _read_fixture("trusted.json"),
        "runs": _read_fixture("runs.json"),
    }


def plan_from_bundle(
    bundle: dict,
    *,
    runs: list[dict] | None = None,
    current_run_id: int | None = None,
) -> dict:
    return plan_acceptance_recovery(
        pr=deepcopy(bundle["pr"]),
        identity=deepcopy(bundle["identity"]),
        payload=deepcopy(bundle["payload"]),
        trusted=deepcopy(bundle["trusted"]),
        runs=deepcopy(runs if runs is not None else bundle["runs"]),
        current_run_id=current_run_id,
    )


def _acceptance_run(
    *,
    run_id: int,
    status: str = "completed",
    conclusion: str | None = "startup_failure",
    jobs_count: int | None = 0,
    rerun_status: int | None = 403,
) -> dict:
    return {
        "workflow": "acceptance",
        "id": run_id,
        "event": "pull_request_target",
        "status": status,
        "conclusion": conclusion,
        "jobs_count": jobs_count,
        "head_sha": HEAD_SHA,
        "pr_number": PR_NUMBER,
        "rerun_failed_jobs_http_status": rerun_status,
        "html_url": f"https://github.com/McCabeAI/market-watch-public-dashboard/actions/runs/{run_id}",
    }


def _recovery_run(
    *,
    run_id: int,
    status: str = "completed",
    conclusion: str = "failure",
    jobs_count: int | None = 1,
    pr_number: int | None = PR_NUMBER,
) -> dict:
    return {
        "workflow": "recovery",
        "id": run_id,
        "event": "workflow_dispatch",
        "status": status,
        "conclusion": conclusion,
        "jobs_count": jobs_count,
        "head_sha": HEAD_SHA,
        "pr_number": pr_number,
        "rerun_failed_jobs_http_status": None,
        "html_url": f"https://github.com/McCabeAI/market-watch-public-dashboard/actions/runs/{run_id}",
    }


def _accepted_inbox_trusted(trusted: dict) -> dict:
    trusted["review_status"] = "accepted"
    trusted["inbox_on_main"] = True
    trusted["inbox_sha256"] = PAYLOAD_SHA256
    return trusted


class OvernightAcceptanceRecoveryPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = load_dec8_fixture()
        self.baseline_accept = plan_from_bundle(self.fixture)

    def test_dec8_fixture_plans_eligible_accept(self) -> None:
        plan = self.baseline_accept
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["action"], "accept")
        self.assertEqual(plan["reason"], "startup_failed_zero_jobs")
        self.assertEqual(plan["stages"], ["accept", "finalize", "publish"])
        self.assertTrue(plan["retry"]["unretryable_http_403"])
        self.assertEqual(plan["retry"]["recovery_dispatches_failed"], 0)
        self.assertEqual(plan["retry"]["max_failed_recovery_dispatches"], 2)
        self.assertTrue(plan["retry"]["bounded"])
        self.assertEqual(plan["retry"]["rerun_failed_jobs"], "forbidden")
        startup_ids = set(plan["runs"]["startup_failure_run_ids"])
        self.assertEqual(startup_ids, {48050617840, 48174377411})

    def test_max_failed_recovery_dispatches_constant(self) -> None:
        self.assertEqual(MAX_FAILED_RECOVERY_DISPATCHES, 2)

    def test_no_runs_plans_acceptance_missing(self) -> None:
        plan = plan_from_bundle(self.fixture, runs=[])
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["action"], "accept")
        self.assertEqual(plan["reason"], "acceptance_missing")
        self.assertIn("accept", plan["stages"])

    def test_queued_acceptance_run_refuses_active_acceptance(self) -> None:
        runs = [_acceptance_run(run_id=9000, status="queued", conclusion=None, jobs_count=None)]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertFalse(plan["eligible"])
        self.assertEqual(plan["reason"], "active_acceptance")
        self.assertEqual(plan["stages"], [])

    def test_in_progress_acceptance_run_refuses_active_acceptance(self) -> None:
        runs = [_acceptance_run(run_id=9000, status="in_progress", conclusion=None, jobs_count=None)]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertEqual(plan["reason"], "active_acceptance")

    def test_in_progress_recovery_run_refuses_active_acceptance(self) -> None:
        runs = self.fixture["runs"] + [_recovery_run(run_id=9100, status="in_progress", conclusion=None)]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertEqual(plan["reason"], "active_acceptance")

    def test_current_run_id_excludes_self_from_active_recovery_refusal(self) -> None:
        runs = self.fixture["runs"] + [_recovery_run(run_id=9100, status="in_progress", conclusion=None)]
        plan = plan_from_bundle(self.fixture, runs=runs, current_run_id=9100)
        self.assertEqual(plan["reason"], "startup_failed_zero_jobs")

    def test_second_in_progress_recovery_still_refuses(self) -> None:
        runs = self.fixture["runs"] + [
            _recovery_run(run_id=9100, status="in_progress", conclusion=None),
            _recovery_run(run_id=9101, status="in_progress", conclusion=None),
        ]
        plan = plan_from_bundle(self.fixture, runs=runs, current_run_id=9100)
        self.assertEqual(plan["reason"], "active_acceptance")

    def test_succeeded_acceptance_with_accepted_review_finalizes_only(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"] = _accepted_inbox_trusted(bundle["trusted"])
        runs = [
            _acceptance_run(
                run_id=1,
                status="completed",
                conclusion="success",
                jobs_count=4,
                rerun_status=None,
            )
        ]
        plan = plan_from_bundle(bundle, runs=runs)
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["action"], "finalize")
        self.assertEqual(plan["reason"], "accepted_not_finalized")
        self.assertEqual(plan["stages"], ["finalize", "publish"])
        self.assertNotIn("accept", plan["stages"])

    def test_stage_06_succeeded_stage_07_pending_finalizes(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"] = _accepted_inbox_trusted(bundle["trusted"])
        bundle["trusted"]["stage_06"] = "succeeded"
        bundle["trusted"]["stage_07"] = "pending"
        runs = [
            _acceptance_run(
                run_id=1,
                status="completed",
                conclusion="success",
                jobs_count=3,
                rerun_status=None,
            )
        ]
        plan = plan_from_bundle(bundle, runs=runs)
        self.assertEqual(plan["action"], "finalize")
        self.assertEqual(plan["stages"], ["finalize", "publish"])

    def test_finalized_stages_publish_only(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"] = _accepted_inbox_trusted(bundle["trusted"])
        bundle["trusted"]["stage_06"] = "succeeded"
        bundle["trusted"]["stage_07"] = "succeeded"
        bundle["trusted"]["may_publish"] = True
        runs = [
            _acceptance_run(
                run_id=1,
                status="completed",
                conclusion="success",
                jobs_count=3,
                rerun_status=None,
            )
        ]
        plan = plan_from_bundle(bundle, runs=runs)
        self.assertEqual(plan["action"], "publish")
        self.assertEqual(plan["reason"], "finalized_pages_pending")
        self.assertEqual(plan["stages"], ["publish"])

    def test_production_published_reconciles(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["production_published"] = True
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["action"], "reconcile")
        self.assertEqual(plan["reason"], "already_published")
        self.assertEqual(plan["stages"], [])

    def test_pages_dispatch_confirmed_reconciles_despite_startup_failure(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["pages_dispatch_confirmed"] = True
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["action"], "reconcile")
        self.assertEqual(plan["reason"], "pages_dispatch_already_confirmed")
        self.assertEqual(plan["stages"], [])

    def test_duplicate_startup_failures_single_accept_plan(self) -> None:
        first = plan_from_bundle(self.fixture)
        second = plan_from_bundle(self.fixture)
        self.assertEqual(first["action"], "accept")
        self.assertEqual(second["action"], "accept")
        self.assertEqual(first["reason"], second["reason"])
        self.assertEqual(first["stages"], second["stages"])

    def test_one_failed_recovery_dispatch_still_accepts(self) -> None:
        runs = self.fixture["runs"] + [_recovery_run(run_id=9200, status="completed", conclusion="failure")]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertEqual(plan["reason"], "startup_failed_zero_jobs")
        self.assertEqual(plan["retry"]["recovery_dispatches_failed"], 1)

    def test_two_failed_recovery_dispatches_refuse_retry_bound(self) -> None:
        runs = self.fixture["runs"] + [
            _recovery_run(run_id=9200, status="completed", conclusion="failure"),
            _recovery_run(run_id=9201, status="completed", conclusion="cancelled"),
        ]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertEqual(plan["reason"], "retry_bound")
        self.assertEqual(plan["retry"]["recovery_dispatches_failed"], 2)

    def test_published_at_retry_bound_still_reconciles(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["production_published"] = True
        runs = bundle["runs"] + [
            _recovery_run(run_id=9200, status="completed", conclusion="failure"),
            _recovery_run(run_id=9201, status="completed", conclusion="failure"),
        ]
        plan = plan_from_bundle(bundle, runs=runs)
        self.assertEqual(plan["reason"], "already_published")

    def test_stale_head_sha_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["pr"]["head_sha"] = "0" * 40
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "stale_head")

    def test_payload_packet_mismatch_refuses_identity_mismatch(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["payload"]["launch_id"] = "mwl-other"
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "identity_mismatch")

    def test_freeze_packet_mismatch_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["freeze_packet_sha256"] = "0" * 64
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "freeze_mismatch")

    def test_trader_refusal_refuses_superseded(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["trader_refusal"] = "superseded_by_newer_launch"
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "superseded")

    def test_superseded_by_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["superseded_by"] = "mwl-newer"
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "superseded")

    def test_later_review_accepted_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["later_review_accepted"] = True
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "later_review_accepted")

    def test_competing_open_output_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["competing_open_prs"] = [
            {"number": 395, "files": [INBOX_FILE], "state": "open"}
        ]
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "competing_open_output")

    def test_validated_blob_drift_refuses_canonical_books_moved(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["validated_trader_book_blob"] = "de681d2e3098ccbb9251337a4bdc8ec99f60801f"
        bundle["trusted"]["validated_pm_book_blob"] = "e852a42ffce44710b5df44ab9d5dd079b12cf627"
        bundle["trusted"]["trader_book_blob"] = "a" * 40
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "canonical_books_moved")

    def test_starting_books_match_false_on_frozen_review_refuses_stale_books(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["starting_books_match"] = False
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "stale_books")

    def test_failed_with_jobs_refuses(self) -> None:
        runs = [
            _acceptance_run(
                run_id=7000,
                status="completed",
                conclusion="failure",
                jobs_count=2,
                rerun_status=None,
            )
        ]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertEqual(plan["reason"], "failed_with_jobs")

    def test_startup_failure_jobs_count_none_refuses_jobs_unknown(self) -> None:
        runs = [
            _acceptance_run(
                run_id=7001,
                status="completed",
                conclusion="startup_failure",
                jobs_count=None,
                rerun_status=403,
            )
        ]
        plan = plan_from_bundle(self.fixture, runs=runs)
        self.assertEqual(plan["reason"], "jobs_unknown")

    def test_closed_unmerged_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["pr"]["state"] = "closed"
        bundle["pr"]["merged"] = False
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "closed_unmerged")

    def test_untrusted_head_repo_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["pr"]["head_repo"] = "evil/fork"
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "untrusted_head_repo")

    def test_replay_conflict_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["review_status"] = "accepted"
        bundle["trusted"]["review_packet_sha256"] = "0" * 64
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "replay_conflict")

    def test_merged_without_acceptance_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["pr"]["merged"] = True
        bundle["pr"]["state"] = "closed"
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "merged_without_acceptance")

    def test_resume_interrupted_accept(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["review_status"] = "accepting"
        bundle["trusted"]["starting_books_match"] = True
        plan = plan_from_bundle(bundle, runs=[])
        self.assertEqual(plan["reason"], "resume_interrupted_accept")
        self.assertEqual(plan["stages"], ["accept", "finalize", "publish"])

    def test_interrupted_books_diverged_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"]["review_status"] = "accepting"
        bundle["trusted"]["starting_books_match"] = False
        bundle["trusted"]["effects_recorded"] = False
        plan = plan_from_bundle(bundle, runs=[])
        self.assertEqual(plan["reason"], "interrupted_books_diverged")

    def test_publication_not_authorized_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["trusted"] = _accepted_inbox_trusted(bundle["trusted"])
        bundle["trusted"]["stage_06"] = "succeeded"
        bundle["trusted"]["stage_07"] = "succeeded"
        bundle["trusted"]["may_publish"] = False
        plan = plan_from_bundle(bundle, runs=[])
        self.assertEqual(plan["reason"], "publication_not_authorized")

    def test_unexpected_files_refuses(self) -> None:
        bundle = deepcopy(self.fixture)
        bundle["pr"]["files"] = [INBOX_FILE, "README.md"]
        plan = plan_from_bundle(bundle)
        self.assertEqual(plan["reason"], "unexpected_files")


class OvernightAcceptanceRecoveryLiveTreeTests(unittest.TestCase):
    def test_collect_trusted_facts_refuses_superseded_dec8_launch(self) -> None:
        """Dec 8 output is not recoverable once a newer freeze is on main.

        The checked-in fixture still describes the morning of Dec 8, before
        mwl-20261209T090307Z-3c1b7053. Live facts must refuse that launch.
        """
        fixture = load_dec8_fixture()
        collected = collect_trusted_facts(ROOT, fixture["payload"])
        self.assertEqual(collected["freeze_status"], "succeeded")
        self.assertEqual(collected["provider"], "acp")
        self.assertEqual(collected["review_packet_sha256"], PACKET_SHA256)
        self.assertEqual(collected["review_status"], "frozen")
        superseded = collected.get("superseded_by") or {}
        self.assertEqual(superseded.get("launch_id"), "mwl-20261209T090307Z-3c1b7053")
        self.assertTrue(collected.get("trader_refusal"))
        collected["competing_open_prs"] = []
        plan = plan_acceptance_recovery(
            pr=fixture["pr"],
            identity=fixture["identity"],
            payload=fixture["payload"],
            trusted=collected,
            runs=fixture["runs"],
        )
        self.assertFalse(plan["eligible"])
        self.assertEqual(plan["action"], "refuse")
        self.assertEqual(plan["reason"], "superseded")
        self.assertEqual(plan["stages"], [])


class RecoverStartupFailedAcceptanceShellTests(unittest.TestCase):
    def test_collect_trusted_facts_does_not_dirty_the_worktree(self) -> None:
        before = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True)
        collect_trusted_facts(ROOT, load_dec8_fixture()["payload"])
        after = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True)
        self.assertEqual(before, after)

    def test_recovery_scope_from_title_and_zero_job_count(self) -> None:
        self.assertEqual(
            recovery_scope_from_title(
                "recover acceptance PR 394 dd84af9a0557f1d6a82772730174f97d23f25d8d"
            ),
            (394, HEAD_SHA),
        )
        self.assertIsNone(recovery_scope_from_title("Recover startup-failed overnight acceptance"))
        self.assertEqual(
            jobs_count_for_run(conclusion="startup_failure", jobs_len=0, jobs_api_ok=True),
            0,
        )
        self.assertIsNone(jobs_count_for_run(conclusion="startup_failure", jobs_len=None, jobs_api_ok=False))

    def test_merge_pins_the_validated_head_sha(self) -> None:
        script = ROOT / "scripts" / "overnight" / "merge_accepted_output.sh"
        import stat
        import tempfile
        import textwrap

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        log_path = root / "gh.log"
        state = root / "state"
        state.write_text("OPEN\n", encoding="utf-8")
        draft = root / "draft"
        draft.write_text("false\n", encoding="utf-8")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                set -euo pipefail
                printf '%s\\n' "$*" >> {log_path}
                if [[ "$1" == "pr" && "$2" == "view" && "$*" == *isDraft* ]]; then
                  printf 'false\\n'
                  exit 0
                fi
                if [[ "$1" == "pr" && "$2" == "view" && "$*" == *state* ]]; then
                  tr -d '[:space:]' < {state}
                  printf '\\n'
                  exit 0
                fi
                if [[ "$1" == "pr" && "$2" == "merge" ]]; then
                  printf 'MERGED\\n' > {state}
                  exit 0
                fi
                echo "unexpected gh invocation: $*" >&2
                exit 1
                """
            ),
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PR_URL": "https://example.test/pull/394",
            "MW_PAGES_REQUIRE_LAUNCH": "1",
            "MW_MATCH_HEAD_COMMIT": HEAD_SHA,
        }
        result = _run(["bash", str(script)], cwd=root, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line.strip() for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertIn(
            f"pr merge https://example.test/pull/394 --squash --delete-branch --match-head-commit {HEAD_SHA}",
            calls,
        )
        self.assertNotIn("workflow run deploy-pages.yml --ref main", calls)

    def test_shell_lists_recovery_runs_without_pr_head_filter(self) -> None:
        text = (ROOT / "scripts" / "overnight" / "recover_startup_failed_acceptance.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("def list_recovery_runs", text)
        recovery = text.split("def list_recovery_runs", 1)[1].split("def list_acceptance_runs", 1)[0]
        self.assertNotIn("head_sha=", recovery)
        self.assertIn("recovery_scope_from_title", recovery)
        acceptance = text.split("def list_acceptance_runs", 1)[1].split("def list_recovery_runs", 1)[0]
        self.assertIn("head_sha={head_sha}", acceptance)
        self.assertNotIn("baseRepository", text)
        self.assertIn("MW_MATCH_HEAD_COMMIT", text)
        self.assertLess(text.index("pulls/$PR_NUMBER"), text.index("merge_accepted_output.sh"))
        apply_at = text.index("scheduled_output.py apply")
        merge_at = text.index("merge_accepted_output.sh")
        window = text[apply_at:merge_at]
        self.assertNotIn("collect_trusted_facts", window)
        self.assertIn("validated_trader_book_blob", window)

    def test_fixture_dry_run_prints_accept_plan_and_is_idempotent(self) -> None:
        script = ROOT / "scripts" / "overnight" / "recover_startup_failed_acceptance.sh"
        env = {
            "ACCEPTANCE_RECOVERY_FIXTURE_DIR": "tests/fixtures/overnight_acceptance_recovery/dec8",
            "ACCEPTANCE_RECOVERY_EXECUTE": "0",
        }
        first = _run(["bash", str(script)], cwd=ROOT, env=env)
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertNotIn("gh pr merge", first.stdout)
        plan = json.loads(first.stdout.strip().splitlines()[-1])
        self.assertEqual(plan["action"], "accept")
        self.assertEqual(plan["reason"], "startup_failed_zero_jobs")

        second = _run(["bash", str(script)], cwd=ROOT, env=env)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        plan2 = json.loads(second.stdout.strip().splitlines()[-1])
        self.assertEqual(plan2["action"], "accept")
        self.assertEqual(plan2["reason"], "startup_failed_zero_jobs")


class RecoverOvernightAcceptanceWorkflowContractTests(unittest.TestCase):
    def test_recover_overnight_acceptance_workflow_contract(self) -> None:
        path = ROOT / ".github" / "workflows" / "recover-overnight-acceptance.yml"
        text = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        on_block = doc.get("on") or doc.get(True) or {}
        triggers = set(on_block.keys()) if isinstance(on_block, dict) else set()
        self.assertIn("workflow_dispatch", triggers)
        for forbidden in ("pull_request", "pull_request_target", "schedule", "workflow_run"):
            self.assertNotIn(forbidden, triggers)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("cron:", text)
        self.assertIn("recover acceptance PR", str(doc.get("run-name", "")))
        concurrency = doc.get("concurrency") or {}
        self.assertIn("overnight-accept-", str(concurrency.get("group", "")))
        self.assertFalse(concurrency.get("cancel-in-progress"))
        inputs = (on_block.get("workflow_dispatch") or {}).get("inputs") or {}
        for name in (
            "pr_number",
            "expected_head_sha",
            "expected_launch_id",
            "expected_review_id",
            "expected_run_id",
            "expected_packet_sha256",
        ):
            self.assertTrue(inputs[name].get("required"), name)
        permissions = doc.get("permissions") or {}
        for forbidden_perm in ("id-token", "administration", "secrets"):
            self.assertNotIn(forbidden_perm, permissions)
        self.assertTrue(permissions)
        self.assertTrue(all(value == "read" for value in permissions.values()))
        jobs = doc.get("jobs") or {}
        preflight_perms = (jobs.get("preflight") or {}).get("permissions") or {}
        self.assertTrue(preflight_perms)
        self.assertTrue(all(value == "read" for value in preflight_perms.values()))
        recover_perms = (jobs.get("recover") or {}).get("permissions") or {}
        for forbidden_perm in ("id-token", "administration", "secrets"):
            self.assertNotIn(forbidden_perm, recover_perms)
        mutate_keys = {k for k, v in recover_perms.items() if v == "write"}
        self.assertEqual(mutate_keys, {"contents", "pull-requests", "actions"})
        blob = yaml.dump(doc)
        self.assertIn("ref: main", blob)
        self.assertNotIn("github.event.pull_request.head.sha", text)
        self.assertIn("ACCEPTANCE_RECOVERY_EXECUTE", text)

    def test_deterministic_pipeline_has_no_schedule_to_discover_output_prs(self) -> None:
        text = (ROOT / ".github" / "workflows" / "overnight-pipeline.yml").read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        on_block = doc.get("on") or doc.get(True) or {}
        triggers = set(on_block.keys()) if isinstance(on_block, dict) else set()
        self.assertNotIn("schedule", triggers)
        self.assertNotIn("cron:", text)
        self.assertIn("github.event_name == 'schedule'", text)
        self.assertIn("workflow_dispatch", triggers)


class OvernightScheduledOutputWorkflowStillIntactTests(unittest.TestCase):
    def test_existing_overnight_scheduled_output_workflow_unchanged(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "overnight-scheduled-output.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("pull_request_target", workflow)
        self.assertIn("accept-scheduled-output:", workflow)
        self.assertIn("finalize-and-dispatch:", workflow)
        self.assertEqual(workflow.count("merge_accepted_output.sh"), 1)
        self.assertEqual(workflow.count("recover_accepted_finalization.sh"), 1)
        self.assertIn("ref: main", workflow)
        self.assertNotIn("schedule:", workflow)
        self.assertNotIn("cron:", workflow)


if __name__ == "__main__":
    unittest.main()