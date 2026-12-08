"""Trusted overnight acceptance recovery planner (no network, no git writes)."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any

MAX_FAILED_RECOVERY_DISPATCHES = 2
RECOVERY_WORKFLOW = ".github/workflows/recover-overnight-acceptance.yml"
ACCEPTANCE_WORKFLOW = ".github/workflows/overnight-scheduled-output.yml"
ACTIVE_STATUSES = frozenset(
    {"queued", "in_progress", "waiting", "pending", "requested", "action_required"}
)
_COMPLETED_FAILURE_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out"})
_RECOVERY_OK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
_PAGES_RECONCILED = "pages_publication_reconciled"
_RECOVERY_TITLE = re.compile(r"^recover acceptance PR (\d+) ([0-9a-f]{40})$")


def recovery_scope_from_title(display_title: str) -> tuple[int, str] | None:
    """Parse the recovery workflow run-name. None means the run is unscoped."""
    match = _RECOVERY_TITLE.match((display_title or "").strip())
    if match is None:
        return None
    return int(match.group(1)), match.group(2)


def jobs_count_for_run(
    *,
    conclusion: str | None,
    jobs_len: int | None,
    jobs_api_ok: bool,
) -> int | None:
    """Map a jobs listing to the planner's jobs_count. Unknown stays None."""
    if not jobs_api_ok or jobs_len is None:
        return None
    if conclusion == "startup_failure" and jobs_len == 0:
        return 0
    return jobs_len


def _journal_has_review_readonly(
    repo_root: Path,
    *,
    owner_type: str,
    owner_id: str,
    kind: str,
    run_id: str,
    review_id: str,
) -> bool:
    path = repo_root / "data" / "trading" / owner_type / owner_id / "journal.json"
    if not path.is_file():
        return False
    document = json.loads(path.read_text(encoding="utf-8"))
    for event in document.get("events") or []:
        if not isinstance(event, dict):
            continue
        if event.get("kind") != kind or event.get("run_id") != run_id:
            continue
        provenance = event.get("provenance") or {}
        if isinstance(provenance, dict) and provenance.get("review_id") == review_id:
            return True
    return False


def _effects_recorded_readonly(repo_root: Path, run_id: str, review_id: str) -> bool:
    from scripts.overnight.constants import STANDING_SEATS
    from scripts.pm.constants import AUTOMATED_PM_IDS

    for seat in STANDING_SEATS:
        if not _journal_has_review_readonly(
            repo_root,
            owner_type="trader",
            owner_id=seat,
            kind="OVERNIGHT_DECISION",
            run_id=run_id,
            review_id=review_id,
        ):
            return False
    for pm_id in AUTOMATED_PM_IDS:
        if not _journal_has_review_readonly(
            repo_root,
            owner_type="pm",
            owner_id=pm_id,
            kind="PM_DECISION",
            run_id=run_id,
            review_id=review_id,
        ):
            return False
    return True


def _git_blob(repo_root: Path, git_path: str) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", f"HEAD:{git_path}"],
        cwd=repo_root,
        text=True,
    ).strip()


def _inbox_path(run_id: str) -> str:
    return f"data/overnight/inbox/{run_id}/scheduled_output.json"


def collect_trusted_facts(repo_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    from scripts.market_watch_launch.durability import remote_freeze_verified
    from scripts.market_watch_launch.milestones import trader_acceptance_refusal
    from scripts.overnight.reviews import (
        later_review_accepted,
        load_review,
        starting_books_match,
    )
    from scripts.overnight.store import OvernightStore

    launch_id = str(payload["launch_id"])
    launch_dir = repo_root / "data" / "market_watch_launches" / launch_id
    launch = json.loads((launch_dir / "launch.json").read_text())
    request = launch.get("request") or {}
    freeze = (launch.get("stages") or {}).get("04_freeze") or {}
    freeze_details = freeze.get("details") or {}
    run_id = str(payload["overnight_run_id"])
    review_id = str(payload["review_id"])

    trader_refusal = trader_acceptance_refusal(repo_root, launch)
    superseded_by = launch.get("superseded_by")
    if superseded_by:
        trader_refusal = trader_refusal or "superseded_by_newer_launch"

    store = OvernightStore(root=repo_root, state_root=repo_root)
    review_status: str | None = None
    review_packet_sha256: str | None = None
    books_match: bool | None = None
    later_accepted = False
    effects_recorded = False
    review_path = (
        repo_root / "data" / "overnight" / "runs" / run_id / "reviews" / review_id / "review.json"
    )
    review = load_review(store, run_id, review_id) if review_path.is_file() else None
    if isinstance(review, dict):
        review_status = review.get("status")
        review_packet_sha256 = review.get("packet_sha256")
        books_match = starting_books_match(store, review)
        later_accepted = later_review_accepted(store, run_id, review_id)
        # Read journal files directly. review_effects_recorded() goes through
        # TradingStore.read_journal(), which rewrites data/trading/index.json.
        effects_recorded = _effects_recorded_readonly(repo_root, run_id, review_id)

    inbox_file = repo_root / _inbox_path(run_id)
    inbox_on_main = inbox_file.is_file()
    inbox_sha256: str | None = None
    if inbox_on_main:
        inbox_sha256 = sha256(inbox_file.read_bytes()).hexdigest()

    stages = launch.get("stages") or {}
    stage_06 = (stages.get("06_acceptance") or {}).get("status")
    stage_07 = (stages.get("07_finalize") or {}).get("status")
    stage_08 = stages.get("08_pages") or {}
    stage_08_status = stage_08.get("status")
    stage_08_details = stage_08.get("details") or {}
    finalize_details = ((stages.get("07_finalize") or {}).get("details") or {})
    publication = finalize_details.get("publication") or {}
    may_publish = publication.get("may_publish")

    production_published = (
        stage_08_status == "succeeded"
        and stage_08_details.get("production_published") is True
        and stage_08.get("reason") == _PAGES_RECONCILED
    )

    evidence = stage_08_details.get("publication_evidence") or {}
    receipt = stage_08_details.get("dispatch_receipt") or {}
    if not isinstance(evidence, dict):
        evidence = {}
    if not isinstance(receipt, dict):
        receipt = {}
    dispatch_run_id = str(evidence.get("run_id") or receipt.get("run_id") or "")
    pages_dispatch_confirmed = (
        stage_08_status == "pending"
        and stage_08_details.get("dispatch_confirmed") is True
        and stage_08_details.get("production_published") is not True
        and dispatch_run_id.isdigit()
    )

    trader_book_blob = _git_blob(repo_root, "data/overnight/books/latest.json")
    pm_book_blob = _git_blob(repo_root, "data/pm/books/latest.json")

    return {
        "freeze_status": freeze.get("status"),
        "provider": request.get("provider"),
        "mode": request.get("mode"),
        "publish_production": request.get("publish_production"),
        "freeze_review_id": freeze_details.get("review_id"),
        "freeze_packet_sha256": freeze_details.get("packet_sha256"),
        "freeze_overnight_run_id": freeze_details.get("overnight_run_id"),
        "remote_freeze_verified": remote_freeze_verified(launch_dir),
        "superseded_by": superseded_by,
        "trader_refusal": trader_refusal,
        "review_status": review_status,
        "review_packet_sha256": review_packet_sha256,
        "starting_books_match": books_match,
        "later_review_accepted": later_accepted,
        "effects_recorded": effects_recorded,
        "stage_06": stage_06,
        "stage_07": stage_07,
        "may_publish": may_publish,
        "production_published": production_published,
        "pages_dispatch_confirmed": pages_dispatch_confirmed,
        "inbox_on_main": inbox_on_main,
        "inbox_sha256": inbox_sha256,
        "trader_book_blob": trader_book_blob,
        "pm_book_blob": pm_book_blob,
        "validated_trader_book_blob": None,
        "validated_pm_book_blob": None,
        "competing_open_prs": [],
    }


def classify_acceptance_runs(
    runs: list[dict[str, Any]],
    *,
    identity: dict[str, Any],
    current_run_id: int | None = None,
) -> dict[str, Any]:
    filtered = [r for r in runs if r.get("id") != current_run_id]
    head_sha = identity["head_sha"]
    pr_number = identity["pr_number"]

    acceptance = [
        r
        for r in filtered
        if r.get("workflow") == "acceptance" and r.get("head_sha") == head_sha
    ]
    scoped_recovery = [
        r
        for r in filtered
        if r.get("workflow") == "recovery"
        and r.get("pr_number") == pr_number
        and r.get("head_sha") == head_sha
    ]
    unscoped_recovery = [
        r
        for r in filtered
        if r.get("workflow") == "recovery" and r.get("pr_number") is None
    ]

    active_run_ids: list[int] = []
    startup_failure_run_ids: list[int] = []
    success_run_ids: list[int] = []
    failed_with_jobs_run_ids: list[int] = []
    ambiguous_run_ids: list[int] = []

    for run in acceptance:
        run_id = int(run["id"])
        status = str(run.get("status") or "")
        conclusion = run.get("conclusion")
        jobs_count = run.get("jobs_count")
        if status in ACTIVE_STATUSES:
            active_run_ids.append(run_id)
            continue
        if status != "completed":
            ambiguous_run_ids.append(run_id)
            continue
        if conclusion == "success":
            success_run_ids.append(run_id)
        elif conclusion in _COMPLETED_FAILURE_CONCLUSIONS and (jobs_count or 0) > 0:
            failed_with_jobs_run_ids.append(run_id)
        elif conclusion == "startup_failure" and jobs_count == 0:
            startup_failure_run_ids.append(run_id)
        elif conclusion == "startup_failure":
            ambiguous_run_ids.append(run_id)
        else:
            ambiguous_run_ids.append(run_id)

    if active_run_ids:
        disposition = "active"
    elif success_run_ids:
        disposition = "succeeded"
    elif failed_with_jobs_run_ids:
        disposition = "failed_with_jobs"
    elif acceptance and startup_failure_run_ids and len(startup_failure_run_ids) == len(
        [r for r in acceptance if str(r.get("status")) == "completed"]
    ):
        disposition = "startup_failed"
    elif ambiguous_run_ids or any(
        str(r.get("status")) == "completed"
        and r.get("conclusion") == "startup_failure"
        and r.get("jobs_count") not in (0, None)
        for r in acceptance
    ):
        disposition = "ambiguous"
    elif not acceptance:
        disposition = "missing"
    else:
        disposition = "ambiguous"

    recovery_failed = 0
    recovery_active = 0
    unscoped_active_run_ids: list[int] = []
    for run in scoped_recovery:
        run_id = int(run["id"])
        status = str(run.get("status") or "")
        conclusion = run.get("conclusion")
        if status in ACTIVE_STATUSES:
            recovery_active += 1
        elif status == "completed" and conclusion not in _RECOVERY_OK_CONCLUSIONS:
            recovery_failed += 1
    for run in unscoped_recovery:
        run_id = int(run["id"])
        if str(run.get("status") or "") in ACTIVE_STATUSES:
            unscoped_active_run_ids.append(run_id)

    return {
        "disposition": disposition,
        "active_run_ids": active_run_ids,
        "startup_failure_run_ids": startup_failure_run_ids,
        "success_run_ids": success_run_ids,
        "failed_with_jobs_run_ids": failed_with_jobs_run_ids,
        "ambiguous_run_ids": ambiguous_run_ids,
        "recovery_failed_dispatches": recovery_failed,
        "recovery_active_dispatches": recovery_active,
        "unscoped_active_run_ids": unscoped_active_run_ids,
    }


def _refuse(reason: str, detail: str, *, classified: dict[str, Any], identity: dict[str, Any], runs: list[dict], current_run_id: int | None) -> dict[str, Any]:
    return _plan_shell(
        eligible=False,
        action="refuse",
        reason=reason,
        detail=detail,
        stages=[],
        classified=classified,
        identity=identity,
        runs=runs,
        current_run_id=current_run_id,
    )


def _plan_shell(
    *,
    eligible: bool,
    action: str,
    reason: str,
    detail: str,
    stages: list[str],
    classified: dict[str, Any],
    identity: dict[str, Any],
    runs: list[dict],
    current_run_id: int | None,
) -> dict[str, Any]:
    unretryable = any(
        r.get("workflow") == "acceptance"
        and r.get("conclusion") == "startup_failure"
        and r.get("rerun_failed_jobs_http_status") == 403
        for r in runs
        if r.get("id") != current_run_id
    )
    return {
        "eligible": eligible,
        "action": action,
        "reason": reason,
        "detail": detail,
        "stages": stages,
        "retry": {
            "recovery_dispatches_failed": classified["recovery_failed_dispatches"],
            "recovery_dispatches_active": classified["recovery_active_dispatches"],
            "max_failed_recovery_dispatches": MAX_FAILED_RECOVERY_DISPATCHES,
            "bounded": True,
            "rerun_failed_jobs": "forbidden",
            "unretryable_http_403": unretryable,
        },
        "runs": classified,
        "identity": {
            "pr_number": identity["pr_number"],
            "head_sha": identity["head_sha"],
            "launch_id": identity["launch_id"],
            "review_id": identity["review_id"],
            "overnight_run_id": identity["overnight_run_id"],
            "base_packet_sha256": identity["base_packet_sha256"],
        },
    }


def _inbox_sha_matches(payload: dict[str, Any], trusted: dict[str, Any]) -> bool:
    if not trusted.get("inbox_on_main"):
        return True
    return trusted.get("inbox_sha256") == payload.get("sha256")


def _durable_accepted_partial(trusted: dict[str, Any], payload: dict[str, Any]) -> bool:
    return (
        trusted.get("review_status") == "accepted"
        and trusted.get("inbox_on_main")
        and trusted.get("inbox_sha256") == payload.get("sha256")
    )


def _ambiguous_jobs_unknown_only(acceptance_runs: list[dict[str, Any]], classified: dict[str, Any]) -> bool:
    if classified.get("disposition") != "ambiguous":
        return False
    completed = [r for r in acceptance_runs if str(r.get("status")) == "completed"]
    if not completed:
        return False
    if classified.get("ambiguous_run_ids"):
        return all(
            r.get("conclusion") == "startup_failure" and r.get("jobs_count") is None
            for r in completed
            if int(r["id"]) in classified["ambiguous_run_ids"]
        ) and len(classified["ambiguous_run_ids"]) == len(completed)
    return all(r.get("conclusion") == "startup_failure" and r.get("jobs_count") is None for r in completed)


def plan_acceptance_recovery(
    *,
    pr: dict[str, Any],
    identity: dict[str, Any],
    payload: dict[str, Any],
    trusted: dict[str, Any],
    runs: list[dict[str, Any]],
    current_run_id: int | None = None,
) -> dict[str, Any]:
    run_id = identity["overnight_run_id"]
    expected_file = _inbox_path(run_id)
    classified = classify_acceptance_runs(runs, identity=identity, current_run_id=current_run_id)
    acceptance_runs = [
        r
        for r in runs
        if r.get("id") != current_run_id
        and r.get("workflow") == "acceptance"
        and r.get("head_sha") == identity["head_sha"]
    ]

    if pr.get("head_repo") != pr.get("base_repo"):
        return _refuse("untrusted_head_repo", "PR head is not from the base repository", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if pr.get("base_ref") != "main":
        return _refuse("base_not_main", f"base ref is {pr.get('base_ref')!r}", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if not str(pr.get("title") or "").startswith("[overnight-output]"):
        return _refuse("title_rejected", "PR title is not an overnight-output delivery", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if list(pr.get("files") or []) != [expected_file]:
        return _refuse("unexpected_files", f"expected only {expected_file}", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if pr.get("state") == "closed" and not pr.get("merged"):
        return _refuse("closed_unmerged", "PR is closed without merge", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if pr.get("head_sha") != identity["head_sha"] or pr.get("number") != identity["pr_number"]:
        return _refuse("stale_head", "PR identity does not match operator inputs", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    for key in ("launch_id", "review_id", "overnight_run_id", "base_packet_sha256"):
        if payload.get(key) != identity.get(key):
            return _refuse("identity_mismatch", f"payload {key} mismatch", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    for key, trusted_key in (
        ("review_id", "freeze_review_id"),
        ("base_packet_sha256", "freeze_packet_sha256"),
        ("overnight_run_id", "freeze_overnight_run_id"),
    ):
        if identity.get(key) != trusted.get(trusted_key):
            return _refuse("freeze_mismatch", f"freeze {key} mismatch", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if (
        trusted.get("freeze_status") != "succeeded"
        or trusted.get("provider") != "acp"
        or trusted.get("mode") != "live"
        or trusted.get("publish_production") is not True
    ):
        return _refuse("freeze_not_authorized", "launch freeze does not authorize live ACP acceptance", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if trusted.get("remote_freeze_verified") is not True:
        return _refuse("remote_freeze_unverified", "remote freeze attestation is missing", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if trusted.get("superseded_by") or trusted.get("trader_refusal"):
        detail = str(trusted.get("trader_refusal") or trusted.get("superseded_by"))
        return _refuse("superseded", detail, classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if trusted.get("later_review_accepted"):
        return _refuse("later_review_accepted", "a later review in this session is already accepted", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    for competing in trusted.get("competing_open_prs") or []:
        if competing.get("number") == identity["pr_number"]:
            continue
        if expected_file in list(competing.get("files") or []):
            return _refuse(
                "competing_open_output",
                f"open PR #{competing.get('number')} also delivers {expected_file}",
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )
    if trusted.get("review_status") == "accepted" and trusted.get("review_packet_sha256") != payload.get("base_packet_sha256"):
        return _refuse("replay_conflict", "accepted review packet does not match payload", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if trusted.get("inbox_on_main") and trusted.get("inbox_sha256") != payload.get("sha256"):
        return _refuse("inbox_sha_mismatch", "inbox on main does not match PR payload hash", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    if pr.get("merged") and trusted.get("review_status") != "accepted":
        return _refuse("merged_without_acceptance", "merged PR without accepted review on main", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
    validated_trader = trusted.get("validated_trader_book_blob")
    validated_pm = trusted.get("validated_pm_book_blob")
    if validated_trader and validated_pm:
        if (
            validated_trader != trusted.get("trader_book_blob")
            or validated_pm != trusted.get("pm_book_blob")
        ):
            return _refuse(
                "canonical_books_moved",
                "canonical book blobs on main moved after validation",
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )

    if classified["unscoped_active_run_ids"]:
        return _refuse(
            "ambiguous_recovery_scope",
            "active recovery workflow run lacks PR scope in its title",
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )
    if classified["recovery_active_dispatches"] > 0 or classified["disposition"] == "active":
        return _refuse(
            "active_acceptance",
            "acceptance or recovery workflow is still active",
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )
    if (
        classified["recovery_failed_dispatches"] >= MAX_FAILED_RECOVERY_DISPATCHES
        and not trusted.get("production_published")
    ):
        return _refuse(
            "retry_bound",
            "recovery dispatch retry budget exhausted",
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )

    disposition = classified["disposition"]
    if disposition == "failed_with_jobs" and not _durable_accepted_partial(trusted, payload):
        return _refuse(
            "failed_with_jobs",
            "acceptance workflow failed after starting jobs",
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )
    if disposition == "ambiguous" and not _durable_accepted_partial(trusted, payload):
        reason = "ambiguous_runs"
        if _ambiguous_jobs_unknown_only(acceptance_runs, classified):
            reason = "jobs_unknown"
        return _refuse(
            reason,
            "acceptance workflow runs are ambiguous",
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )

    if trusted.get("production_published"):
        return _plan_shell(
            eligible=True,
            action="reconcile",
            reason="already_published",
            detail="production publication already reconciled",
            stages=[],
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )
    if trusted.get("pages_dispatch_confirmed") and not trusted.get("production_published"):
        return _plan_shell(
            eligible=True,
            action="reconcile",
            reason="pages_dispatch_already_confirmed",
            detail="Pages dispatch already confirmed; awaiting publication reconcile",
            stages=[],
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )

    review_status = trusted.get("review_status")
    inbox_ok = _inbox_sha_matches(payload, trusted)

    if (
        trusted.get("stage_06") == "succeeded"
        and trusted.get("stage_07") == "succeeded"
        and trusted.get("may_publish") is True
    ):
        if review_status != "accepted" or not inbox_ok:
            reason = "partial_stage_without_accepted_review" if review_status != "accepted" else "inbox_sha_mismatch"
            return _refuse(reason, "finalize succeeded but review/inbox gate failed", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
        return _plan_shell(
            eligible=True,
            action="publish",
            reason="finalized_pages_pending",
            detail="stages 06/07 succeeded; Pages publication pending",
            stages=["publish"],
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )

    if trusted.get("stage_06") == "succeeded" or review_status == "accepted":
        if review_status != "accepted" or not inbox_ok:
            reason = "partial_stage_without_accepted_review" if review_status != "accepted" else "inbox_sha_mismatch"
            return _refuse(reason, "accepted review and inbox required for finalize", classified=classified, identity=identity, runs=runs, current_run_id=current_run_id)
        if trusted.get("stage_07") == "succeeded" and trusted.get("may_publish") is not True:
            return _refuse(
                "publication_not_authorized",
                "finalize succeeded without publication authorization",
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )
        return _plan_shell(
            eligible=True,
            action="finalize",
            reason="accepted_not_finalized",
            detail="review accepted; launch finalization pending",
            stages=["finalize", "publish"],
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )

    if review_status == "accepting":
        if trusted.get("starting_books_match") is True or trusted.get("effects_recorded") is True:
            return _plan_shell(
                eligible=True,
                action="accept",
                reason="resume_interrupted_accept",
                detail="resume interrupted acceptance",
                stages=["accept", "finalize", "publish"],
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )
        return _refuse(
            "interrupted_books_diverged",
            "accepting review no longer matches canonical books",
            classified=classified,
            identity=identity,
            runs=runs,
            current_run_id=current_run_id,
        )

    if review_status in (None, "frozen") and not trusted.get("inbox_on_main"):
        if trusted.get("starting_books_match") is not True:
            return _refuse(
                "stale_books",
                "canonical books do not match frozen review",
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )
        if disposition == "startup_failed":
            return _plan_shell(
                eligible=True,
                action="accept",
                reason="startup_failed_zero_jobs",
                detail="acceptance workflow startup_failed with zero jobs",
                stages=["accept", "finalize", "publish"],
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )
        if disposition == "missing":
            return _plan_shell(
                eligible=True,
                action="accept",
                reason="acceptance_missing",
                detail="no acceptance workflow run for PR head",
                stages=["accept", "finalize", "publish"],
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )
        if disposition == "succeeded":
            return _refuse(
                "unclassified_durable_state",
                "acceptance run succeeded but review was not accepted on main",
                classified=classified,
                identity=identity,
                runs=runs,
                current_run_id=current_run_id,
            )

    return _refuse(
        "unclassified_durable_state",
        "durable state does not match a known recovery path",
        classified=classified,
        identity=identity,
        runs=runs,
        current_run_id=current_run_id,
    )


def _load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _load_runs(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text())
    if not isinstance(data, list):
        raise ValueError(f"{path} must contain a JSON array")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan overnight acceptance recovery")
    parser.add_argument("--pr", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--trusted", type=Path, required=True)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--current-run-id", type=int, default=None)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    try:
        pr = _load_json(args.pr)
        identity = _load_json(args.identity)
        payload = _load_json(args.payload)
        trusted = _load_json(args.trusted)
        runs = _load_runs(args.runs)
        plan = plan_acceptance_recovery(
            pr=pr,
            identity=identity,
            payload=payload,
            trusted=trusted,
            runs=runs,
            current_run_id=args.current_run_id,
        )
    except (OSError, json.JSONDecodeError, ValueError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(plan, sort_keys=True))
    return 0 if plan.get("eligible") else 2


if __name__ == "__main__":
    raise SystemExit(main())