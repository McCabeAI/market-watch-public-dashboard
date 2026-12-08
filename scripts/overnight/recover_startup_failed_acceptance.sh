#!/usr/bin/env bash
# Trusted workflow_dispatch recovery for overnight acceptance startup failures.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_ROOT"

PYTHONPATH=. export PYTHONPATH

_run_planner() {
  local pr_path="$1" identity_path="$2" payload_path="$3" trusted_path="$4" runs_path="$5"
  local current_arg=()
  if [ -n "${CURRENT_RUN_ID:-}" ]; then
    current_arg=(--current-run-id "$CURRENT_RUN_ID")
  fi
  python3 -m scripts.overnight.acceptance_recovery \
    --pr "$pr_path" \
    --identity "$identity_path" \
    --payload "$payload_path" \
    --trusted "$trusted_path" \
    --runs "$runs_path" \
    --repo-root "$REPO_ROOT" \
    "${current_arg[@]}"
}

_read_plan() {
  local outfile="$1"
  shift
  set +e
  _run_planner "$@" >"$outfile"
  PLAN_EXIT=$?
  set -e
  PLAN_JSON="$(tail -n 1 "$outfile")"
  return "$PLAN_EXIT"
}

_fixture_mode() {
  local fixture_dir="${ACCEPTANCE_RECOVERY_FIXTURE_DIR}"
  [ -d "$fixture_dir" ] || { echo "::error::fixture dir missing: $fixture_dir"; exit 1; }
  WORK_DIR="$(mktemp -d)"
  cp "$fixture_dir"/{pr,identity,payload_meta,trusted,runs}.json "$WORK_DIR/"
  if [ -f "$fixture_dir/current_run_id.txt" ]; then
    CURRENT_RUN_ID="$(tr -d '[:space:]' <"$fixture_dir/current_run_id.txt")"
  fi
  _read_plan "$WORK_DIR/plan.out" \
    "$WORK_DIR/pr.json" \
    "$WORK_DIR/identity.json" \
    "$WORK_DIR/payload_meta.json" \
    "$WORK_DIR/trusted.json" \
    "$WORK_DIR/runs.json" || true
  echo "$PLAN_JSON"
  if [ "${ACCEPTANCE_RECOVERY_EXECUTE:-}" = "1" ]; then
    if [ "${ACCEPTANCE_RECOVERY_ALLOW_FIXTURE_EXECUTE:-}" != "1" ]; then
      echo "::error::fixture execute requires ACCEPTANCE_RECOVERY_ALLOW_FIXTURE_EXECUTE=1"
      exit 1
    fi
    stages="$(echo "$PLAN_JSON" | python3 -c 'import json,sys; print(" ".join(json.load(sys.stdin).get("stages") or []))')"
    for stage in $stages; do
      echo "$stage" >>"${ACCEPTANCE_RECOVERY_COMMAND_LOG:?}"
    done
  fi
  if [ "$PLAN_EXIT" -eq 0 ]; then
    exit 0
  fi
  if [ "$PLAN_EXIT" -eq 2 ]; then
    exit 2
  fi
  exit "$PLAN_EXIT"
}

_require_main_checkout() {
  if [ "${ACCEPTANCE_RECOVERY_ALLOW_NON_MAIN:-}" = "1" ]; then
    return 0
  fi
  branch="$(git rev-parse --abbrev-ref HEAD)"
  if [ "$branch" != "main" ]; then
    echo "::error::trusted recovery requires main checkout (on $branch)"
    exit 1
  fi
}

_live_collect() {
  : "${GH_TOKEN:?GH_TOKEN is required}"
  : "${PR_NUMBER:?PR_NUMBER is required}"
  : "${EXPECTED_HEAD_SHA:?EXPECTED_HEAD_SHA is required}"
  : "${EXPECTED_LAUNCH_ID:?EXPECTED_LAUNCH_ID is required}"
  : "${EXPECTED_REVIEW_ID:?EXPECTED_REVIEW_ID is required}"
  : "${EXPECTED_RUN_ID:?EXPECTED_RUN_ID is required}"
  : "${EXPECTED_PACKET_SHA256:?EXPECTED_PACKET_SHA256 is required}"

  REPO="${GITHUB_REPOSITORY:-McCabeAI/market-watch-public-dashboard}"
  WORK_DIR="$(mktemp -d)"
  CURRENT_RUN_ID="${GITHUB_RUN_ID:-}"

  # REST pull object. gh pr view's JSON field set omits the base repository,
  # so a missing field must not be copied from the head.
  gh api "repos/$REPO/pulls/$PR_NUMBER" >"$WORK_DIR/pull.json"
  python3 - <<'PY' "$WORK_DIR/pull.json" "$WORK_DIR/pr.json"
import json, sys
from pathlib import Path
raw = json.loads(Path(sys.argv[1]).read_text())
head = raw.get("head") or {}
base = raw.get("base") or {}
head_repo = ((head.get("repo") or {}).get("full_name")) or ""
base_repo = ((base.get("repo") or {}).get("full_name")) or ""
if not head_repo or not base_repo:
    raise SystemExit("PR head or base repository is missing; refusing")
pr = {
    "number": raw["number"],
    "state": str(raw.get("state") or "").lower(),
    "merged": bool(raw.get("merged")),
    "draft": bool(raw.get("draft")),
    "title": raw.get("title") or "",
    "base_ref": base.get("ref") or "",
    "head_sha": head.get("sha") or "",
    "head_repo": head_repo,
    "base_repo": base_repo,
    "files": [],
}
Path(sys.argv[2]).write_text(json.dumps(pr))
PY

  # gh pr view files may need separate call
  mapfile -t PR_FILES < <(gh api "repos/$REPO/pulls/$PR_NUMBER/files?per_page=100" --paginate --jq '.[].filename')
  python3 - <<'PY' "$WORK_DIR/pr.json" "${PR_FILES[@]}"
import json, sys
from pathlib import Path
pr = json.loads(Path(sys.argv[1]).read_text())
pr["files"] = sys.argv[2:]
Path(sys.argv[1]).write_text(json.dumps(pr))
PY

  gh api "repos/$REPO/contents/data/overnight/inbox/$EXPECTED_RUN_ID/scheduled_output.json?ref=$EXPECTED_HEAD_SHA" \
    --jq '.content' | tr -d '\n' | base64 -d >"$WORK_DIR/scheduled_output.json"

  python3 - <<'PY' "$WORK_DIR/scheduled_output.json" "$WORK_DIR/payload_meta.json" \
    "$EXPECTED_LAUNCH_ID" "$EXPECTED_REVIEW_ID" "$EXPECTED_RUN_ID" "$EXPECTED_PACKET_SHA256"
import hashlib, json, sys
from pathlib import Path
raw = Path(sys.argv[1]).read_bytes()
payload_file = json.loads(raw.decode())
digest = hashlib.sha256(raw).hexdigest()
meta = {
    "launch_id": payload_file["launch_id"],
    "review_id": payload_file["review_id"],
    "overnight_run_id": payload_file["overnight_run_id"],
    "base_packet_sha256": payload_file["base_packet_sha256"],
    "sha256": digest,
}
for key, expected in (
    ("launch_id", sys.argv[3]),
    ("review_id", sys.argv[4]),
    ("overnight_run_id", sys.argv[5]),
    ("base_packet_sha256", sys.argv[6]),
):
    if str(meta[key]) != expected:
        raise SystemExit(f"payload field {key} does not match operator input")
Path(sys.argv[2]).write_text(json.dumps(meta))
PY

  identity_json="$(python3 - <<'PY'
import json, os
print(json.dumps({
    "pr_number": int(os.environ["PR_NUMBER"]),
    "head_sha": os.environ["EXPECTED_HEAD_SHA"],
    "launch_id": os.environ["EXPECTED_LAUNCH_ID"],
    "review_id": os.environ["EXPECTED_REVIEW_ID"],
    "overnight_run_id": os.environ["EXPECTED_RUN_ID"],
    "base_packet_sha256": os.environ["EXPECTED_PACKET_SHA256"],
}))
PY
)"
  echo "$identity_json" >"$WORK_DIR/identity.json"

  python3 - <<'PY' "$WORK_DIR"
import json, sys
from pathlib import Path
from scripts.overnight.acceptance_recovery import collect_trusted_facts
work = Path(sys.argv[1])
payload = json.loads((work / "payload_meta.json").read_text())
trusted = collect_trusted_facts(Path("."), payload)
(work / "trusted.json").write_text(json.dumps(trusted))
PY

  competing="$(gh pr list --repo "$REPO" --state open --json number,headRefOid,title,files --limit 200)" || {
    echo "::error::failed to list open PRs"
    exit 1
  }
  python3 - <<'PY' "$WORK_DIR/trusted.json" "$competing" "$PR_NUMBER"
import json, sys
from pathlib import Path
trusted = json.loads(Path(sys.argv[1]).read_text())
rows = json.loads(sys.argv[2])
if len(rows) >= 200:
    raise SystemExit("open PR list reached the scan cap; refusing")
self_num = int(sys.argv[3])
competing = []
for row in rows:
    if row.get("number") == self_num:
        continue
    files = [f.get("path") for f in (row.get("files") or [])]
    competing.append({
        "number": row["number"],
        "head_sha": row.get("headRefOid") or "",
        "title": row.get("title") or "",
        "files": files,
    })
trusted["competing_open_prs"] = competing
Path(sys.argv[1]).write_text(json.dumps(trusted))
PY

  python3 - <<'PY' "$REPO" "$EXPECTED_HEAD_SHA" "$PR_NUMBER" "$WORK_DIR/runs.json"
import json, subprocess, sys
from scripts.overnight.acceptance_recovery import jobs_count_for_run, recovery_scope_from_title

repo, head_sha, pr_number, out_path = sys.argv[1:5]
pr_number = int(pr_number)
runs = []

def workflow_id(workflow_file: str) -> str:
    leaf = workflow_file.rsplit("/", 1)[-1]
    data = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/actions/workflows/{leaf}"],
        text=True,
    )
    return str(json.loads(data)["id"])

def jobs_count(row: dict) -> int | None:
    try:
        jobs = json.loads(
            subprocess.check_output(
                ["gh", "api", f"repos/{repo}/actions/runs/{row['id']}/jobs", "-f", "per_page=100"],
                text=True,
            )
        ).get("jobs") or []
    except subprocess.CalledProcessError:
        return jobs_count_for_run(conclusion=row.get("conclusion"), jobs_len=None, jobs_api_ok=False)
    return jobs_count_for_run(
        conclusion=row.get("conclusion"),
        jobs_len=len(jobs),
        jobs_api_ok=True,
    )

def list_acceptance_runs() -> None:
    # pull_request_target runs carry the PR head SHA. Filter on that SHA only.
    wid = workflow_id(".github/workflows/overnight-scheduled-output.yml")
    raw = subprocess.check_output(
        [
            "gh", "api", f"repos/{repo}/actions/workflows/{wid}/runs",
            "-f", f"head_sha={head_sha}", "-f", "per_page=100",
        ],
        text=True,
    )
    for row in json.loads(raw).get("workflow_runs") or []:
        if row.get("head_sha") != head_sha:
            continue
        runs.append({
            "workflow": "acceptance",
            "id": row["id"],
            "event": row.get("event") or "",
            "status": row.get("status") or "",
            "conclusion": row.get("conclusion"),
            "jobs_count": jobs_count(row),
            "head_sha": row.get("head_sha") or "",
            "pr_number": pr_number,
            "rerun_failed_jobs_http_status": None,
            "html_url": row.get("html_url") or "",
        })

def list_recovery_runs() -> None:
    # workflow_dispatch runs are on main, not the PR head. Do not filter by head_sha.
    wid = workflow_id(".github/workflows/recover-overnight-acceptance.yml")
    scanned = 0
    total = None
    for page in range(1, 21):
        raw = json.loads(subprocess.check_output(
            [
                "gh", "api", f"repos/{repo}/actions/workflows/{wid}/runs",
                "-f", "per_page=100", "-f", f"page={page}",
            ],
            text=True,
        ))
        if total is None:
            total = int(raw.get("total_count") or 0)
        batch = raw.get("workflow_runs") or []
        scanned += len(batch)
        for row in batch:
            display = row.get("display_title") or row.get("name") or ""
            scope = recovery_scope_from_title(display)
            entry = {
                "workflow": "recovery",
                "id": row["id"],
                "event": row.get("event") or "",
                "status": row.get("status") or "",
                "conclusion": row.get("conclusion"),
                # Retry accounting uses status and conclusion, not job counts.
                "jobs_count": None,
                "head_sha": row.get("head_sha") or "",
                "pr_number": None,
                "rerun_failed_jobs_http_status": None,
                "html_url": row.get("html_url") or "",
            }
            if scope is not None:
                entry["pr_number"], entry["head_sha"] = scope
            runs.append(entry)
        if not batch or scanned >= total:
            break
    else:
        raise SystemExit("recovery workflow run history exceeded the bounded scan; refusing")
    if total is not None and scanned < total:
        raise SystemExit("recovery workflow run history was truncated; refusing")

list_acceptance_runs()
list_recovery_runs()
from pathlib import Path
Path(out_path).write_text(json.dumps(runs))
PY

  OUTPUT_WORK_DIR="$WORK_DIR"
}

_live_restore_overlay() {
  local run_id="$EXPECTED_RUN_ID"
  local review_id="$EXPECTED_REVIEW_ID"
  PYTHONPATH=. python3 - <<'PY'
import os
from scripts.overnight.reviews import restore_assembly_stale_overlay_for_acceptance
from scripts.overnight.store import OvernightStore
store = OvernightStore()
changed = restore_assembly_stale_overlay_for_acceptance(
    store, run_id=os.environ["EXPECTED_RUN_ID"], review_id=os.environ["EXPECTED_REVIEW_ID"]
)
print("Trusted runner-local freeze-bound book restore:", "performed" if changed else "not needed")
PY
  python3 - <<'PY' "$OUTPUT_WORK_DIR"
import json, sys
from pathlib import Path
from scripts.overnight.acceptance_recovery import collect_trusted_facts
work = Path(sys.argv[1])
payload = json.loads((work / "payload_meta.json").read_text())
trusted = collect_trusted_facts(Path("."), payload)
existing = json.loads((work / "trusted.json").read_text())
trusted["competing_open_prs"] = existing.get("competing_open_prs") or []
(work / "trusted.json").write_text(json.dumps(trusted))
PY
}

_stage_in_plan() {
  local stage="$1"
  echo "$PLAN_JSON" | python3 -c 'import json,sys; stages=json.load(sys.stdin).get("stages") or []; sys.exit(0 if sys.argv[1] in stages else 1)' "$stage"
}

_execute_live() {
  local work="$OUTPUT_WORK_DIR"
  local pr_url="https://github.com/${GITHUB_REPOSITORY:-McCabeAI/market-watch-public-dashboard}/pull/$PR_NUMBER"
  mkdir -p /tmp/mw-output /tmp/mw-generated

  _redicide() {
    _read_plan "$work/plan.out" \
      "$work/pr.json" "$work/identity.json" "$work/payload_meta.json" "$work/trusted.json" "$work/runs.json" || true
    action="$(echo "$PLAN_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("action"))')"
    if [ "$action" = "refuse" ]; then
      echo "$PLAN_JSON"
      exit 2
    fi
    if [ "$action" = "reconcile" ]; then
      echo "$PLAN_JSON"
      exit 0
    fi
  }

  _maybe_accept() {
    _redicide
    _stage_in_plan accept || return 0
    TRADER_BOOK_BLOB="$(git rev-parse HEAD:data/overnight/books/latest.json)"
    PM_BOOK_BLOB="$(git rev-parse HEAD:data/pm/books/latest.json)"

    PYTHONPATH=. python3 scripts/overnight/scheduled_output.py validate --input "$work/scheduled_output.json"
    PYTHONPATH=. python3 -m unittest \
      tests.test_overnight_pipeline \
      tests.test_overnight_scheduled_output \
      tests.test_overnight_acceptance_handoff \
      tests.test_overnight_acceptance_recovery \
      tests.test_pm_scheduled_output \
      tests.test_pm_overnight_packets \
      tests.test_pm_portfolio \
      tests.test_trading_memory -v

    PYTHONPATH=. python3 scripts/overnight/scheduled_output.py apply --input "$work/scheduled_output.json"
    mkdir -p /tmp/mw-generated
    cp -a data/overnight/books /tmp/mw-generated/
    mkdir -p "/tmp/mw-generated/runs/$EXPECTED_RUN_ID"
    cp "data/overnight/runs/$EXPECTED_RUN_ID/run.json" "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/run.json"
    if [ -d "data/overnight/runs/$EXPECTED_RUN_ID/reviews" ]; then
      mkdir -p "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/reviews"
      cp -a "data/overnight/runs/$EXPECTED_RUN_ID/reviews/." "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/reviews/"
    fi
    if [ -d data/pm ]; then
      mkdir -p /tmp/mw-generated/pm
      for name in books review_packets public data_requests; do
        if [ -e "data/pm/$name" ]; then
          cp -a "data/pm/$name" "/tmp/mw-generated/pm/$name"
        fi
      done
    fi
    if [ -d data/trading ]; then
      mkdir -p /tmp/mw-generated/trading
      cp -a data/trading/. /tmp/mw-generated/trading/
    fi
    if [ -d "data/overnight/runs/$EXPECTED_RUN_ID/memory" ]; then
      mkdir -p "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/memory"
      cp -a "data/overnight/runs/$EXPECTED_RUN_ID/memory/." "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/memory/"
    fi
    if [ -d "data/overnight/runs/$EXPECTED_RUN_ID/pm_memory" ]; then
      mkdir -p "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/pm_memory"
      cp -a "data/overnight/runs/$EXPECTED_RUN_ID/pm_memory/." "/tmp/mw-generated/runs/$EXPECTED_RUN_ID/pm_memory/"
    fi

    git fetch origin main
    CURRENT_TRADER="$(git rev-parse origin/main:data/overnight/books/latest.json)"
    CURRENT_PM="$(git rev-parse origin/main:data/pm/books/latest.json)"
    if [ "$CURRENT_TRADER" != "$TRADER_BOOK_BLOB" ] || [ "$CURRENT_PM" != "$PM_BOOK_BLOB" ]; then
      echo "::error::Canonical books on main changed after validation"
      exit 1
    fi

    python3 - <<'PY' "$work/trusted.json" "$TRADER_BOOK_BLOB" "$PM_BOOK_BLOB"
import json, subprocess, sys
from pathlib import Path
from scripts.overnight.acceptance_recovery import collect_trusted_facts
work = Path(sys.argv[1]).parent
payload = json.loads((work / "payload_meta.json").read_text())
trusted = collect_trusted_facts(Path("."), payload)
trusted["validated_trader_book_blob"] = sys.argv[2]
trusted["validated_pm_book_blob"] = sys.argv[3]
trusted["trader_book_blob"] = subprocess.check_output(
    ["git", "rev-parse", "origin/main:data/overnight/books/latest.json"], text=True
).strip()
trusted["pm_book_blob"] = subprocess.check_output(
    ["git", "rev-parse", "origin/main:data/pm/books/latest.json"], text=True
).strip()
existing = json.loads(Path(sys.argv[1]).read_text())
trusted["competing_open_prs"] = existing.get("competing_open_prs") or []
Path(sys.argv[1]).write_text(json.dumps(trusted))
PY

    _read_plan "$work/plan.out" \
      "$work/pr.json" "$work/identity.json" "$work/payload_meta.json" "$work/trusted.json" "$work/runs.json" || {
      echo "$PLAN_JSON"
      exit 2
    }

    # Re-read the live PR after the long validate/apply window. A new head SHA
    # fails the planner before merge. GitHub also rejects the squash unless the
    # head is still the SHA whose inbox bytes were validated.
    gh api "repos/$REPO/pulls/$PR_NUMBER" >"$work/pull.json"
    mapfile -t PIN_FILES < <(gh api "repos/$REPO/pulls/$PR_NUMBER/files?per_page=100" --paginate --jq '.[].filename')
    python3 - <<'PY' "$work/pr.json" "$work/pull.json" "${PIN_FILES[@]}"
import json, sys
from pathlib import Path
pr = json.loads(Path(sys.argv[1]).read_text())
raw = json.loads(Path(sys.argv[2]).read_text())
head = raw.get("head") or {}
base = raw.get("base") or {}
pr.update({
    "state": str(raw.get("state") or "").lower(),
    "merged": bool(raw.get("merged")),
    "draft": bool(raw.get("draft")),
    "title": raw.get("title") or "",
    "base_ref": base.get("ref") or "",
    "head_sha": head.get("sha") or "",
    "head_repo": ((head.get("repo") or {}).get("full_name")) or "",
    "base_repo": ((base.get("repo") or {}).get("full_name")) or "",
    "files": list(sys.argv[3:]),
})
if not pr["head_repo"] or not pr["base_repo"]:
    raise SystemExit("PR head or base repository is missing; refusing")
Path(sys.argv[1]).write_text(json.dumps(pr))
PY
    _read_plan "$work/plan.out" \
      "$work/pr.json" "$work/identity.json" "$work/payload_meta.json" "$work/trusted.json" "$work/runs.json" || {
      echo "$PLAN_JSON"
      exit 2
    }
    pin_action="$(echo "$PLAN_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("action"))')"
    if [ "$pin_action" != "accept" ]; then
      echo "$PLAN_JSON"
      exit 2
    fi

    GH_TOKEN="${GH_TOKEN}" PR_URL="$pr_url" MW_PAGES_REQUIRE_LAUNCH=1 MW_PAGES_OUTPUT="$work/scheduled_output.json" \
      MW_MATCH_HEAD_COMMIT="$EXPECTED_HEAD_SHA" \
      bash scripts/overnight/merge_accepted_output.sh

    HEAD_REF=main RUN_ID="$EXPECTED_RUN_ID" GENERATED_DIR=/tmp/mw-generated \
      bash scripts/overnight/append_generated_state.sh

    python3 - <<'PY' "$work/scheduled_output.json" "$EXPECTED_RUN_ID"
import hashlib, json, os, subprocess, sys
from pathlib import Path
run_id = os.environ["EXPECTED_RUN_ID"]
payload = json.loads(Path(sys.argv[1]).read_text())
review_id = payload["review_id"]
base_packet = payload["base_packet_sha256"]
local_sha = hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest()
remote_path = f"data/overnight/inbox/{run_id}/scheduled_output.json"
remote_bytes = subprocess.check_output(["git", "show", f"origin/main:{remote_path}"])
if hashlib.sha256(remote_bytes).hexdigest() != local_sha:
    raise SystemExit("inbox scheduled_output sha256 mismatch against origin/main")
review_path = f"data/overnight/runs/{run_id}/reviews/{review_id}/review.json"
review = json.loads(subprocess.check_output(["git", "show", f"origin/main:{review_path}"]))
if review.get("status") != "accepted":
    raise SystemExit("review is not accepted on origin/main")
if review.get("packet_sha256") != base_packet:
    raise SystemExit("review packet_sha256 does not match scheduled output payload")
PY
    git fetch origin main
  }

  _maybe_finalize() {
    _redicide
    _stage_in_plan finalize || return 0
    LAUNCH_ID="$EXPECTED_LAUNCH_ID" RUN_ID="$EXPECTED_RUN_ID" MW_DEFER_PAGES=1 \
      bash scripts/market_watch_launch/recover_accepted_finalization.sh | tee /tmp/mw-output/continuation-finalize.json
    git fetch origin main
    launch_id="$EXPECTED_LAUNCH_ID"
    git show "origin/main:data/market_watch_launches/$launch_id/launch.json" >/tmp/mw-output/remote-launch.json
    python3 -c 'import json; d=json.load(open("/tmp/mw-output/remote-launch.json")); assert d["stages"]["06_acceptance"]["status"]=="succeeded"; assert d["stages"]["07_finalize"]["status"]=="succeeded"; pub=(d["stages"]["07_finalize"].get("details") or {}).get("publication") or {}; assert pub.get("may_publish") is True'
    python3 -c 'import json,os,subprocess; latest=json.loads(subprocess.check_output(["git","show","origin/main:data/overnight/latest.json"])); assert latest["overnight_run_id"]==os.environ["EXPECTED_RUN_ID"]'
  }

  _maybe_publish() {
    _redicide
    _stage_in_plan publish || return 0
    mkdir -p /tmp/mw-output
    git fetch origin main
    git reset --hard origin/main
    launch_id="$(python3 -c 'import json, os; print(json.load(open("data/overnight/inbox/" + os.environ["EXPECTED_RUN_ID"] + "/scheduled_output.json"))["launch_id"])')"
    payload="$(python3 -c 'import json, os; d=json.load(open("data/overnight/inbox/" + os.environ["EXPECTED_RUN_ID"] + "/scheduled_output.json")); print(json.dumps({"launch_id":d["launch_id"],"review_id":d["review_id"],"base_packet_sha256":d["base_packet_sha256"]},separators=(",",":")))' )"
    LAUNCH_ID="$launch_id" CLIENT_PAYLOAD="$payload" MW_ENABLE_PAGES_DISPATCH=1 MW_CONTINUATION_DECISION=/tmp/mw-output/continuation-pages.json RUN_ID="$EXPECTED_RUN_ID" \
      PYTHONPATH=. python3 -m scripts.market_watch_launch.continuation
    python3 - <<'PY'
import json
decision = json.load(open("/tmp/mw-output/continuation-pages.json"))
confirmed = (
    decision["status"] == "pending"
    and decision["production_published"] is False
    and decision.get("dispatch_confirmed") is True
    and str(decision.get("run_id") or "").isdigit()
    and decision["reason"] in {"pages_dispatch_requested", "pages_deploy_failed"}
)
published = (
    decision["status"] == "succeeded"
    and decision["production_published"] is True
    and decision["reason"] == "pages_publication_reconciled"
)
if not (confirmed or published):
    raise SystemExit("Pages dispatch was not confirmed against an Actions run: " + json.dumps(decision))
PY
    git add "data/market_watch_launches/$launch_id" "data/market_watch_launches/index.json"
    if ! git diff --cached --quiet; then
      git -c user.name="github-actions[bot]" -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
        commit -m "chore: record market watch launch $launch_id Pages dispatch"
      git pull --rebase origin main
      git push origin HEAD:main
    fi
  }

  _maybe_accept
  _maybe_finalize
  _maybe_publish
}

if [ -n "${ACCEPTANCE_RECOVERY_FIXTURE_DIR:-}" ]; then
  _fixture_mode
fi

_require_main_checkout
_live_collect

if [ "${ACCEPTANCE_RECOVERY_EXECUTE:-}" = "1" ]; then
  _live_restore_overlay
  _read_plan "$OUTPUT_WORK_DIR/plan.out" \
    "$OUTPUT_WORK_DIR/pr.json" \
    "$OUTPUT_WORK_DIR/identity.json" \
    "$OUTPUT_WORK_DIR/payload_meta.json" \
    "$OUTPUT_WORK_DIR/trusted.json" \
    "$OUTPUT_WORK_DIR/runs.json" || true
  _execute_live
fi

_read_plan "$OUTPUT_WORK_DIR/plan.out" \
  "$OUTPUT_WORK_DIR/pr.json" \
  "$OUTPUT_WORK_DIR/identity.json" \
  "$OUTPUT_WORK_DIR/payload_meta.json" \
  "$OUTPUT_WORK_DIR/trusted.json" \
  "$OUTPUT_WORK_DIR/runs.json" || true
echo "$PLAN_JSON"
if [ "$PLAN_EXIT" -eq 0 ]; then
  exit 0
fi
exit 2