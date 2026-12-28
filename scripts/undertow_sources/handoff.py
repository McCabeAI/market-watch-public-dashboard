"""Publish Market Watch data and read it through Undertow's existing loader."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from scripts.overnight.errors import SchemaError
from scripts.overnight.store import OvernightStore, read_json, sha256_file, sha256_json, write_json

REPOSITORY = "McCabeAI/market-watch-public-dashboard"
MARKET_ARTIFACT = "undertow-market-state"
DAILY_ARTIFACT = "undertow-history-daily"
WEEKLY_ARTIFACT = "undertow-history-weekly"
MONTHLY_ARTIFACT = "undertow-history-monthly"
QUARTERLY_ARTIFACT = "undertow-history-quarterly"
# Workflows (path, event) allowed to publish Undertow history: the live issue launch and the
# afternoon Bank of Canada refresh, which re-publishes the daily history once the Bank posts.
WORKFLOW = ".github/workflows/launch-market-watch.yml"
AFTERNOON_WORKFLOW = ".github/workflows/undertow-boc-afternoon.yml"
HISTORY_PUBLISHERS = frozenset({
    (WORKFLOW, "issues"),
    (AFTERNOON_WORKFLOW, "workflow_dispatch"),
    (AFTERNOON_WORKFLOW, "schedule"),
})
MARKET_FILE = "market-state.json"
HISTORY_FILE = "history"
MARKET_TYPE = "MARKET_WATCH_UNDERTOW_MARKET_STATE"
RUNS = Path("data/overnight/runs")
LAUNCH_ID = re.compile(r"mwl-\d{8}T\d{6}Z-[0-9a-f]{8}")
RUN_ID = re.compile(r"overnight-\d{8}")
SNAPSHOT_LIMIT = 10
MAX_ARCHIVE_BYTES = 384 * 1024 * 1024
MAX_CALENDAR_ATTEMPTS = 3
HISTORY_MANIFESTS = (
    "undertow_sources_manifest.json", "weekly-manifest.json", "monthly-manifest.json", "quarterly-manifest.json",
)
ARTIFACT_ERRORS = (ValueError, OSError, KeyError, BadZipFile, SchemaError, subprocess.SubprocessError)
NY = ZoneInfo("America/New_York")


def _validate_market(family: dict) -> None:
    data = family.get("data") or {}
    if (
        family.get("status") not in {"fresh", "stale"}
        or not data.get("generated_at")
        or not (data.get("opportunities") or {}).get("series")
        or not (data.get("tradable_rate_curves") or {}).get("curves")
    ):
        raise ValueError("Market Watch has no consumable opportunities and futures curves")
    if family.get("digest") != sha256_json(data):
        raise ValueError("Market Watch market-state digest mismatch")


def _bound_temperature_scores(
    launch_dir: Path,
    stages: dict,
    run_id: str,
    evidence: dict,
    bound_digest: str | None,
) -> tuple[dict, str]:
    """Check that the published score document belongs to this launch's evidence."""
    from scripts.market_watch_launch.lineage import staged_scores_path

    ingest_stage = stages.get("01_ingest") or {}
    if ingest_stage.get("status") != "succeeded":
        raise ValueError("no successful score ingestion receipt")
    ingest = read_json(launch_dir / "artifacts/01_ingest.json")
    ingest_digest = (ingest.get("lineage") or {}).get("score_state_sha256")
    if (
        ingest.get("mode") != "live"
        or ingest.get("overnight_run_id") != run_id
        or sha256_json(ingest) != ingest_stage.get("output_sha256")
        or evidence.get("overnight_run_id") != run_id
        or not bound_digest
        or ingest_digest != bound_digest
        or (evidence["families"].get("macro_hard") or {}).get("digest") != bound_digest
    ):
        raise ValueError("score vintage does not match the launch's ingestion and market evidence")
    staged = staged_scores_path(launch_dir)
    scores = evidence.get("temperature_scores")
    if not isinstance(scores, dict) or not isinstance(scores.get("countries"), dict) or not scores["countries"]:
        raise ValueError("no usable temperature scores in the launch evidence")
    if sha256_file(staged) != bound_digest or read_json(staged) != scores:
        raise ValueError("launch evidence temperature scores do not match the staged score file")
    return scores, bound_digest


def export_market(root: Path, launch_id: str, output: Path) -> bool:
    """Read this launch's own acquisition or frozen evidence without mutating either."""
    if not LAUNCH_ID.fullmatch(launch_id):
        raise ValueError("invalid launch id")
    launch_dir = root / "data/market_watch_launches" / launch_id
    launch = read_json(launch_dir / "launch.json")
    request = launch.get("request") or {}
    if request.get("mode") != "live" or request.get("provider") != "acp":
        return False
    stages = launch["stages"]
    if stages["00_authenticate"]["status"] != "succeeded" or stages["02_acquire"]["status"] != "succeeded":
        return False
    session = date.fromisoformat(launch["session_date"])
    run_id = f"overnight-{session:%Y%m%d}"
    if launch["launch_id"] != launch_id or launch["overnight_run_id"] != run_id:
        raise ValueError("daily market-state export launch identity mismatch")

    store = OvernightStore(root=root, state_root=root)
    if stages["04_freeze"]["status"] == "succeeded":
        from scripts.overnight.evidence import require_snapshot

        packet = require_snapshot(store, run_id, launch["review_id"])
        if packet["packet_sha256"] != launch["base_packet_sha256"]:
            raise ValueError("frozen packet does not belong to this launch")
        document = packet
        score_digest = (stages["04_freeze"].get("details") or {}).get("score_state_sha256")
        evidence = {"stage": "04_freeze", "packet_sha256": packet["packet_sha256"]}
    else:
        receipt = read_json(launch_dir / "artifacts/02_acquire.json")
        if (
            receipt.get("offline") is not False
            or receipt.get("overnight_run_id") != run_id
            or sha256_json(receipt) != stages["02_acquire"]["output_sha256"]
        ):
            raise ValueError("acquisition receipt does not belong to this live launch")
        document = store.read_artifact(run_id, "collect.json")
        if receipt["families"]["market_state"]["digest"] != document["families"]["market_state"].get("digest"):
            raise ValueError("collected market state does not match the launch receipt")
        score_digest = (receipt["families"].get("macro_hard") or {}).get("digest")
        evidence = {"stage": "02_acquire", "receipt_sha256": stages["02_acquire"]["output_sha256"]}

    family = document["families"]["market_state"]
    _validate_market(family)
    core = {"market_state": {key: family[key] for key in ("status", "as_of", "digest", "data")}}
    try:
        scores, staged_digest = _bound_temperature_scores(launch_dir, stages, run_id, document, score_digest)
    except (OSError, SchemaError, ValueError) as problem:
        evidence["temperature_scores_status"] = "unavailable"
        print(f"Undertow temperature scores unavailable ({problem})", file=sys.stderr)
    else:
        core["temperature_scores"] = scores
        evidence.update({
            "temperature_scores_status": "available",
            "score_state_sha256": staged_digest,
            "temperature_scores_sha256": sha256_json(scores),
        })
    write_json(output, {
        "schema_version": 1,
        "type": MARKET_TYPE,
        "launch_id": launch_id,
        "session_date": session.isoformat(),
        "overnight_run_id": run_id,
        "source": evidence,
        "core": core,
    })
    return True


def _gh_json(endpoint: str) -> dict:
    return json.loads(subprocess.check_output(["gh", "api", endpoint], timeout=30))


def _artifact_recency(item: dict) -> tuple[datetime, int]:
    """Compare upload times across cadences. Artifact IDs are not chronological."""
    try:
        stamp = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("missing time zone")
        stamp = stamp.astimezone(timezone.utc)
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        # Only consider undated artifacts after all valid dated candidates.
        stamp = datetime.min.replace(tzinfo=timezone.utc)
    return stamp, int(item["id"])


def _artifacts(repository: str, names: tuple[str, ...]) -> list[dict]:
    artifacts = []
    for name in names:
        listing = _gh_json(f"repos/{repository}/actions/artifacts?name={name}&per_page=100")
        for artifact in listing["artifacts"]:
            run = artifact.get("workflow_run") or {}
            if (
                artifact["name"] == name
                and not artifact["expired"]
                and run.get("head_branch") == "main"
                and run.get("head_repository_id") == run.get("repository_id")
                and run.get("repository_id")
            ):
                artifacts.append(artifact)
    return sorted(artifacts, key=_artifact_recency, reverse=True)


@contextmanager
def _download(repository: str, artifact: dict):
    """An artifact is usable as soon as its upload completes, even if the workflow fails."""
    run = _gh_json(f"repos/{repository}/actions/runs/{artifact['workflow_run']['id']}")
    origin = (run["path"].split("@")[0], run["event"])
    # Timer dispatches are the only additional launch origin. Ordinary manual
    # dispatches, fork runs and non-main branches stay outside the trust boundary.
    timer = (
        origin == (WORKFLOW, "workflow_dispatch")
        and run.get("head_branch") == "main"
        and (run.get("actor") or {}).get("id") == 41898282
        and re.fullmatch(r"Market Watch research \d{4}-\d{2}-\d{2}", run.get("display_title") or "")
    )
    if (not timer and origin not in HISTORY_PUBLISHERS) or (
        origin[0] == AFTERNOON_WORKFLOW
        and (artifact.get("name") != DAILY_ARTIFACT or run.get("head_branch") != "main")
    ):
        raise ValueError("artifact was not uploaded by a Market Watch workflow authorized for its artifact name")
    with TemporaryDirectory(prefix="undertow-artifact-") as temp:
        archive = Path(temp) / "artifact.zip"
        with archive.open("wb") as out:
            subprocess.run(
                ["gh", "api", f"repos/{repository}/actions/artifacts/{artifact['id']}/zip"],
                stdout=out, timeout=120, check=True,
            )
        digest = artifact.get("digest")
        if digest:
            with archive.open("rb") as infile:
                actual = hashlib.file_digest(infile, "sha256").hexdigest()
            if digest != f"sha256:{actual}":
                raise ValueError("GitHub artifact digest mismatch")
        with ZipFile(archive) as zipped:
            yield zipped


def _extract_history(archive: ZipFile, destination: Path) -> None:
    members = archive.infolist()
    if sum(member.file_size for member in members) > MAX_ARCHIVE_BYTES:
        raise ValueError("Undertow history artifact exceeds its uncompressed size limit")
    if not members:
        raise ValueError("empty Undertow history artifact")
    paths = set()
    for member in members:
        path = PurePosixPath(member.filename)
        if (not path.parts or path.is_absolute() or ".." in path.parts or "\\" in member.filename
                or path in paths or stat.S_ISLNK(member.external_attr >> 16)):
            raise ValueError("invalid or duplicate path in Undertow history")
        paths.add(path)
        if member.is_dir():
            continue
        output = destination.joinpath(*path.parts)
        output.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member) as infile, output.open("wb") as outfile:
            shutil.copyfileobj(infile, outfile)
    daily = read_json(destination / "undertow_sources_manifest.json")
    if daily.get("cadence") != "daily" or not daily.get("results"):
        raise ValueError("history artifact has no completed daily manifest")


def restore_history(repository: str, destination: Path) -> dict | None:
    """Restore the newest readable published history, leaving the destination intact on error."""
    if destination.exists():
        raise ValueError("choose a new Undertow history directory")
    artifacts = _artifacts(repository, (
        DAILY_ARTIFACT, WEEKLY_ARTIFACT, MONTHLY_ARTIFACT, QUARTERLY_ARTIFACT,
    ))
    if not artifacts:
        return None
    destination.parent.mkdir(parents=True, exist_ok=True)
    for artifact in artifacts[:5]:
        try:
            with TemporaryDirectory(dir=destination.parent, prefix=".undertow-restore-") as temp:
                stage = Path(temp) / HISTORY_FILE
                with _download(repository, artifact) as archive:
                    _extract_history(archive, stage)
                stage.rename(destination)
        except ARTIFACT_ERRORS as exc:
            print(f"History artifact {artifact['id']} could not be restored ({exc})", file=sys.stderr)
            continue
        return artifact
    raise ValueError("no usable Undertow history artifact was restored")


def _link_children(source: Path, destination: Path, skip: set[str]) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for path in source.iterdir():
        if path.name not in skip:
            (destination / path.name).symlink_to(path, target_is_directory=path.is_dir())


def build_market_overlay(market_watch: Path, destination: Path, snapshots: list[dict]) -> None:
    """Adapt market-only snapshots to mwload.py in an isolated view of the repo."""
    market_watch = market_watch.resolve(strict=True)
    destination = destination.resolve()
    if destination.is_relative_to(market_watch):
        raise ValueError("create the Undertow overlay outside the Market Watch checkout")
    if not snapshots or any(not _valid_snapshot(snapshot) for snapshot in snapshots):
        raise ValueError("no validated Market Watch market-state snapshot")
    destination.mkdir(parents=True)
    _link_children(market_watch, destination, {"data", ".git"})
    _link_children(market_watch / "data", destination / "data", {"overnight"})
    _link_children(market_watch / "data/overnight", destination / "data/overnight", {"runs"})

    accepted_runs = market_watch / RUNS
    overlay_runs = destination / RUNS
    supplemental = {}
    for snapshot in sorted(snapshots, key=lambda row: row["core"]["market_state"]["as_of"]):
        supplemental[snapshot["overnight_run_id"]] = snapshot
    for run_id in list(supplemental):
        if (accepted_runs / run_id / "assembled_dataset.json").is_file():
            supplemental.pop(run_id)
    _link_children(accepted_runs, overlay_runs, set(supplemental))

    for run_id, snapshot in supplemental.items():
        real_run = accepted_runs / run_id
        if real_run.is_dir():
            _link_children(real_run, overlay_runs / run_id, {"assembled_dataset.json"})
        # Private reader compatibility. This path is only in the scratch overlay;
        # the record retains its market-only type and launch evidence lineage.
        write_json(overlay_runs / run_id / "assembled_dataset.json", snapshot)


def _valid_snapshot(snapshot: dict) -> bool:
    if snapshot.get("type") != MARKET_TYPE or snapshot.get("schema_version") != 1:
        return False
    run_id = snapshot.get("overnight_run_id", "")
    if not RUN_ID.fullmatch(run_id) or not LAUNCH_ID.fullmatch(snapshot.get("launch_id", "")):
        return False
    if run_id != f"overnight-{date.fromisoformat(snapshot['session_date']):%Y%m%d}":
        return False
    core = snapshot["core"]
    _validate_market(core["market_state"])
    source = snapshot.get("source") or {}
    scores = core.get("temperature_scores")
    if scores is not None or source.get("temperature_scores_status") == "available":
        if (
            not isinstance(scores, dict)
            or not isinstance(scores.get("countries"), dict)
            or not scores["countries"]
            or source.get("temperature_scores_status") != "available"
            or not re.fullmatch(r"[0-9a-f]{64}", str(source.get("score_state_sha256") or ""))
            or source.get("temperature_scores_sha256") != sha256_json(scores)
        ):
            raise ValueError("market-state artifact has invalid temperature score lineage or digest")
    return True


def _read_market(archive: ZipFile) -> dict:
    if archive.getinfo(MARKET_FILE).file_size > 16 * 1024 * 1024:
        raise ValueError("market-state snapshot exceeds its size limit")
    payload = json.loads(archive.read(MARKET_FILE))
    if not _valid_snapshot(payload):
        raise ValueError("invalid market-state snapshot")
    return payload


def download_market(repository: str) -> list[dict]:
    snapshots = []
    seen = set()
    for artifact in _artifacts(repository, (MARKET_ARTIFACT,))[:SNAPSHOT_LIMIT * 2]:
        try:
            with _download(repository, artifact) as archive:
                payload = _read_market(archive)
        except ARTIFACT_ERRORS as exc:
            print(f"Market artifact {artifact['id']} could not be read ({exc})", file=sys.stderr)
            continue
        session = payload["session_date"]
        if session not in seen:
            snapshots.append(payload)
            seen.add(session)
        if len(snapshots) == SNAPSHOT_LIMIT:
            break
    return snapshots


def install_history(history: Path, destination: Path) -> None:
    """Merge the downloaded files into an existing private history directory."""
    destination = destination.resolve(strict=True)

    def latest_refresh(root: Path) -> str:
        times = (
            read_json(root / name).get("finished") or "" for name in HISTORY_MANIFESTS if (root / name).is_file()
        )
        return max(times, default="")

    if latest_refresh(history) < latest_refresh(destination):
        raise ValueError("restored history predates the installed Market Watch history")
    for path in sorted(history.rglob("*")):
        if not path.is_file():
            continue
        target = destination / path.relative_to(history)
        if not target.resolve().is_relative_to(destination) or target.is_symlink():
            raise ValueError(f"history path points outside its destination: {path.relative_to(history)}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, prefix=".undertow-", delete=False) as tmp:
            staged = Path(tmp.name)
        try:
            shutil.copy2(path, staged)
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)


def materialize(
    repository: str,
    market_watch: Path,
    output: Path,
    history: Path | None = None,
    *,
    market_zip: Path | None = None,
    history_zip: Path | None = None,
) -> dict:
    output = output.resolve()
    market_watch = market_watch.resolve(strict=True)
    if output.is_relative_to(market_watch):
        raise ValueError("choose an output directory outside the Market Watch checkout")
    if output.exists():
        raise ValueError("choose a new Undertow output directory")
    if history is not None and history.resolve().is_relative_to(market_watch):
        raise ValueError("install Undertow source files outside the Market Watch checkout")
    try:
        if market_zip is not None:
            with ZipFile(market_zip) as archive:
                snapshots = [_read_market(archive)]
        else:
            snapshots = download_market(repository)
    except ARTIFACT_ERRORS as exc:
        print(f"Market-state snapshots could not be restored ({exc})", file=sys.stderr)
        snapshots = []
    output.mkdir(parents=True)
    overlay = output / "market-watch"
    if snapshots:
        try:
            build_market_overlay(market_watch, overlay, snapshots)
        except Exception:
            shutil.rmtree(output)
            raise
    artifact = None
    try:
        if history_zip is not None:
            with TemporaryDirectory(dir=output, prefix=".undertow-restore-") as temp:
                stage = Path(temp) / HISTORY_FILE
                with ZipFile(history_zip) as archive:
                    _extract_history(archive, stage)
                stage.rename(output / HISTORY_FILE)
            artifact = {"id": None}
        else:
            artifact = restore_history(repository, output / HISTORY_FILE)
    except ARTIFACT_ERRORS as exc:
        print(f"Public-source history could not be restored ({exc})", file=sys.stderr)
    if not snapshots and not artifact:
        output.rmdir()
        raise ValueError("no Undertow market snapshots or public-source history are available")
    installed = None
    if artifact and history is not None:
        try:
            install_history(output / HISTORY_FILE, history)
            installed = str(history.resolve())
        except (ValueError, OSError, SchemaError) as exc:
            print(f"Market Watch history was downloaded but could not be installed ({exc})", file=sys.stderr)
    return {
        "market_watch": str(overlay) if snapshots else None,
        "market_sessions": sorted(row["session_date"] for row in snapshots),
        "history": str(output / HISTORY_FILE) if artifact else None,
        "history_installed": installed,
        "history_artifact_id": artifact["id"] if artifact else None,
    }


def _manifest_day(manifest: dict) -> date:
    started = manifest.get("started")
    return datetime.fromisoformat(started).astimezone(NY).date() if started else date.min


def _manifest_summary(manifest: dict) -> tuple[int, int]:
    from scripts.undertow_sources.collect import ISSUES

    results = manifest.get("results") or {}
    failures = sum(str(status).startswith(ISSUES) for status in results.values())
    return len(results), failures


def history_plan(history: Path, today: date) -> dict[str, bool]:
    def manifest(name: str) -> dict:
        path = history / name
        return read_json(path) if path.is_file() else {}

    def calendar_due(cadence: str, partition) -> tuple[bool, bool]:
        state = manifest(f"{cadence}-manifest.json")
        started = _manifest_day(state)
        if partition(started) < partition(today) or state.get("interrupted"):
            return True, False
        _, failures = _manifest_summary(state)
        retry = started < today and failures > 0 and state.get("attempt", 1) < MAX_CALENDAR_ATTEMPTS
        return retry, retry

    daily = manifest("undertow_sources_manifest.json")
    # Keep the existing weekly artifact name. Regime inputs refresh daily,
    # while weekly catalog sources retain their per-file seven-day cadence.
    weekly = manifest("weekly-manifest.json")
    fresh_weekly = _manifest_day(weekly) < today or bool(weekly.get("interrupted")) or "completed" not in weekly
    from scripts.undertow_sources.collect import ISSUES
    from scripts.undertow_sources.fred import failed_series

    fresh_daily = _manifest_day(daily) < today or bool(daily.get("interrupted"))
    daily_retry = not fresh_daily and bool(failed_series(daily.get("results", {})))
    weekly_retry = not fresh_weekly and any(
        status.startswith(ISSUES) for path, status in weekly.get("results", {}).items()
        if path != "collector" and not path.startswith("regime/")
    )
    weekly_retry = weekly_retry or (not fresh_weekly and bool(failed_series(weekly.get("results", {}))))
    monthly, retry_monthly = calendar_due("monthly", lambda d: (d.year, d.month))
    quarterly, retry_quarterly = calendar_due("quarterly", lambda d: (d.year, (d.month - 1) // 3))
    return {
        "daily": fresh_daily or daily_retry,
        "daily_retry": daily_retry,
        "weekly": fresh_weekly or weekly_retry,
        "weekly_retry": weekly_retry,
        "monthly": monthly,
        "monthly_retry": retry_monthly,
        "quarterly": quarterly,
        "quarterly_retry": retry_quarterly,
    }


def history_summary(history: Path) -> str:
    lines = ["### Undertow public-source history", ""]
    for name in HISTORY_MANIFESTS:
        path = history / name
        if path.is_file():
            manifest = read_json(path)
            total, failures = _manifest_summary(manifest)
            lines.append(f"- {manifest['cadence'].capitalize()} check on {_manifest_day(manifest)} saw "
                         f"{failures} source problems among {total} outcomes ({name}).")
        else:
            lines.append(f"- No completed {name} is available.")
    return "\n".join(lines)



def verify_fred_history(history: Path) -> int:
    """Report broad failures after artifacts are safely uploaded."""
    from scripts.undertow_sources.fred import failed_series

    unavailable = set()
    stale = set()
    regime_failed = False
    for name in HISTORY_MANIFESTS[:2]:
        path = history / name
        if path.is_file():
            results = read_json(path).get("results", {})
            unavailable.update(failed_series(results))
            stale.update(failed_series(results, history=history))
            regime_failed |= str(results.get("regime/us", "")).startswith("failed")
    detail = f"{len(unavailable)} failed FRED series, {len(stale)} relying on last-good files."
    if len(stale) >= 10 or regime_failed:
        print(f"::error::Undertow data coverage degraded. {detail}")
        return 1
    if unavailable:
        print(f"::warning::Undertow source gaps. {detail}")
    return 0

def append_staged_fx(history: Path, staged: Path) -> None:
    """Add a later CME mark on a same-day rerun without refreshing other sources."""
    from scripts.rates.cme_fx import append_history, read_staged_settlements
    from scripts.undertow_sources.collect import ISSUES

    manifest_path = history / HISTORY_MANIFESTS[0]
    manifest = read_json(manifest_path)
    relative_path = "fx/cme_fx_futures.csv"
    status = append_history(str(history / relative_path), read_staged_settlements(staged))
    results = manifest["results"]
    results[relative_path] = status
    problems = sum(value.startswith(ISSUES) for value in results.values())
    manifest.update(
        finished=datetime.now(NY).isoformat(timespec="seconds"),
        checked=len(results),
        problems=problems + bool(manifest.get("interrupted")),
        status="partial" if problems or manifest.get("interrupted") else "complete",
    )
    write_json(manifest_path, manifest)
    print(f"{relative_path}: {status}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export-market")
    export.add_argument("--root", type=Path, default=Path("."))
    export.add_argument("--launch-id", required=True)
    export.add_argument("--out", type=Path, required=True)
    restore = commands.add_parser("restore-history")
    restore.add_argument("--repository", default=REPOSITORY)
    restore.add_argument("--out", type=Path, required=True)
    fx = commands.add_parser("append-staged-fx")
    fx.add_argument("--history", type=Path, required=True)
    fx.add_argument("--staged", type=Path, required=True)
    plan = commands.add_parser("history-plan")
    plan.add_argument("--history", type=Path, required=True)
    summary = commands.add_parser("history-summary")
    summary.add_argument("--history", type=Path, required=True)
    health = commands.add_parser("verify-fred-history")
    health.add_argument("--history", type=Path, required=True)
    read = commands.add_parser("materialize")
    read.add_argument("--repository", default=REPOSITORY)
    read.add_argument("--market-watch", type=Path, required=True)
    read.add_argument("--out", type=Path, required=True)
    read.add_argument("--install-history", type=Path, help="merge sources into this existing Undertow history directory")
    read.add_argument("--market-zip", type=Path, help="use an existing Market Watch snapshot artifact ZIP")
    read.add_argument("--history-zip", type=Path, help="use an existing Market Watch history artifact ZIP")
    args = parser.parse_args(argv)

    if args.command == "export-market":
        if not export_market(args.root, args.launch_id, args.out):
            print("No live market acquisition for this launch.")
    elif args.command == "restore-history":
        artifact = restore_history(args.repository, args.out)
        print(json.dumps({"artifact_id": artifact["id"] if artifact else None}))
    elif args.command == "verify-fred-history":
        return verify_fred_history(args.history)
    elif args.command == "append-staged-fx":
        append_staged_fx(args.history, args.staged)
    elif args.command == "history-plan":
        for cadence, due in history_plan(args.history, datetime.now(NY).date()).items():
            print(f"{cadence}={str(due).lower()}")
    elif args.command == "history-summary":
        print(history_summary(args.history))
    else:
        print(json.dumps(materialize(
            args.repository, args.market_watch, args.out, args.install_history,
            market_zip=args.market_zip, history_zip=args.history_zip,
        )))
    return 0


if __name__ == "__main__":
    sys.exit(main())

