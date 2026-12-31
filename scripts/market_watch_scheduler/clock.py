"""One GitHub-only clock for two independent, serialized collection workflows."""
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
REPO = "McCabeAI/market-watch-public-dashboard"
SLOTS = {
    "research": (4, "launch-market-watch.yml", "Market Watch research", "Orchestrate Market Watch launch"),
    "boc": (13, "undertow-boc-afternoon.yml", "Market Watch BoC", "Re-pull Bank of Canada rates for Undertow"),
}


def api(path, body=None):
    args = ["gh", "api", "repos/" + REPO + path]
    if body is not None:
        args.extend(["--method", "POST", "--input", "-"])
    raw = subprocess.check_output(args, input=None if body is None else json.dumps(body).encode(), timeout=40)
    return json.loads(raw) if raw.strip() else {}


def window(kind, now):
    hour = SLOTS[kind][0]
    local = now.astimezone(NY)
    if kind == "boc" and local.weekday() >= 5:
        return None
    target = local.replace(hour=hour, minute=0, second=0, microsecond=0, fold=0)
    # Reject spillovers from an earlier day. Subtract UTC instants across DST.
    earliest = 8 if kind == "boc" else hour - 4
    if not earliest <= local.hour < hour + 8:
        return None
    return target.date().isoformat(), max(0, target.timestamp() - now.timestamp())


def boc_delivery(run_id, job):
    """A completed run must have uploaded daily history or verified an earlier delivery."""
    steps = {s["name"]: s["conclusion"] for s in job.get("steps", [])}
    upload = steps.get("Publish refreshed daily history")
    if upload == "skipped" and steps.get("Restore the latest published history") == "success" and (
        steps.get("Re-pull Bank of Canada daily files") == "skipped"
    ):
        # The timer guard and restored same-day verified manifest suppress duplicates.
        return "recorded"
    if upload != "success" or steps.get("Re-pull Bank of Canada daily files") != "success":
        return "failed"
    listing = api(f"/actions/runs/{run_id}/artifacts?name=undertow-history-daily")
    for artifact in listing["artifacts"]:
        if (artifact["name"] == "undertow-history-daily" and not artifact["expired"]
                and artifact["size_in_bytes"] > 0):
            print(f"Verified Bank of Canada history artifact {artifact['id']}", flush=True)
            return "delivered"
    return "failed"


def state(kind, day):
    _, workflow, prefix, job_name = SLOTS[kind]
    midnight = datetime.fromisoformat(day).replace(tzinfo=NY).astimezone(timezone.utc)
    query = urlencode({"branch": "main", "created": ">=" + midnight.strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "per_page": 100})
    pending = False
    for page in range(1, 11):
        runs = api(f"/actions/workflows/{workflow}/runs?{query}&page={page}")["workflow_runs"]
        for run in runs:
            title = run["display_title"]
            automatic = (run["event"] == "workflow_dispatch" and run["actor"]["id"] == 41898282
                         and title == f"{prefix} {day}")
            manual = (kind == "research" and run["event"] == "issues" and
                      title in {f"[launch-market-watch] {day}", f"[launch-market-watch] {day} rerun"})
            if not automatic and not manual:
                continue
            jobs = api(f"/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            for job in jobs:
                if job["name"] != job_name:
                    continue
                if kind == "boc" and job["conclusion"] == "success":
                    return boc_delivery(run["id"], job)
                if job["status"] == "in_progress" or job["conclusion"] == "success":
                    return "started"
                if job["conclusion"] not in (None, "skipped") and job.get("started_at"):
                    return "failed"
            if automatic:
                if run["status"] == "completed":
                    # Includes a failed guard or a run skipped because the session exists.
                    if run["conclusion"] == "success" and kind == "research" and recorded(day):
                        return "recorded"
                    return "failed"
                pending = True
        if len(runs) < 100:
            return "queued" if pending else "missing"
    raise RuntimeError("Could not establish today's run history")


def recorded(day):
    raw = subprocess.check_output([
        "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
        f"repos/{REPO}/contents/data/market_watch_launches/index.json?ref=main",
    ], timeout=40)
    return any(row["session_date"] == day for row in json.loads(raw)["launches"])


def send(kind, day):
    inputs = {"session_date": day}
    if kind == "research":
        inputs.update(mode="live", provider="acp", rerun="false")
    print(f"Requesting {kind} for {day}", flush=True)
    api(f"/actions/workflows/{SLOTS[kind][1]}/dispatches", {"ref": "main", "inputs": inputs})


def run(kind, now):
    plan = window(kind, now)
    if plan is None:
        print("Outside the allowed New York window. No dispatch.")
        return
    day, delay = plan
    if delay:
        print(f"Waiting {delay:.0f}s for {kind} on {day}", flush=True)
        time.sleep(delay)
    status = state(kind, day)
    if status == "missing" and kind == "research" and recorded(day):
        status = "recorded"
    if status == "missing":
        send(kind, day)
        time.sleep(300)
        status = state(kind, day)
        if status == "missing":
            # Retry a missing signal only. Never repeat a queued or failed collection.
            if kind == "research" and recorded(day):
                status = "recorded"
            else:
                send(kind, day)
                time.sleep(90)
                status = state(kind, day)
    if kind == "boc":
        # Wait for the existing 15-minute refresh. Never retry an observed run.
        for _ in range(16):
            if status not in ("queued", "started"):
                break
            time.sleep(60)
            status = state(kind, day)
        if status not in ("delivered", "recorded"):
            raise RuntimeError(f"BoC history delivery for {day} is {status}. Check Actions before any retry.")
    elif status not in ("started", "recorded"):
        raise RuntimeError(f"{kind} {day} is {status}. Check Actions before any manual retry.")
    print(f"{kind} for {day}: {status}")


if __name__ == "__main__":
    run(os.environ["SLOT"], datetime.now(timezone.utc))
