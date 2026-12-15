"""Run and preview a macro-only refresh outside the Trader Room launch."""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from scripts.macro_ingestion.cli import ROOT, _parse_countries
from scripts.macro_ingestion.contract import COUNTRY_CODES, load_catalog
from scripts.macro_ingestion.ledger import load_latest
from scripts.macro_ingestion.runner import run_ingestion
from scripts.macro_ingestion.score_bridge import (
    points_from_observation_stores,
    recompute_scores_after_observation,
)
from scripts.macro_source_health import verify_component_releases
from scripts.market_watch_launch.ingest import _enrich_row
from scripts.temperature_level import load_history, validate_state

_ROUTINE_SCORE_SKIPS = {
    "duplicate_value",
    "context_not_scored",
    "not_a_forward_observation",
    "older_vintage_not_applied",
    "final_not_superseded_by_flash",
}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def refresh(
    *,
    root: Path,
    output_dir: Path,
    mode: str,
    countries: list[str],
    run_id: str | None = None,
    series_ids: set[str] | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    output_dir = output_dir.resolve()
    if output_dir.is_relative_to(root):
        raise ValueError("Refresh reports must be written outside the repository")

    if mode not in {"offline", "live-preview", "live"}:
        raise ValueError(f"Unknown refresh mode: {mode}")
    publish = mode == "live"
    data = root / "data"
    canonical = data / "macro_ingestion"
    catalog = load_catalog(
        baseline_path=canonical / "baseline_catalog.json",
        fragments_dir=canonical / "fragments",
    )
    selected = {
        spec["id"]: spec
        for spec in catalog["series"]
        if spec["country"] in countries and (series_ids is None or spec["id"] in series_ids)
    }
    if not selected or (series_ids is not None and set(selected) != series_ids):
        raise ValueError("Unknown series or series outside the selected countries")
    when = datetime.now(timezone.utc)
    history_dir = data / "temperature_history"
    output_dir.mkdir(parents=True, exist_ok=True)

    # Stage all data before validating. A collection or scoring exception leaves
    # the checkout available for diagnostics without partial canonical updates.
    with TemporaryDirectory(prefix="macro-refresh-", dir=output_dir) as temporary:
        staging = Path(temporary)
        macro = staging / "macro_ingestion"
        health = canonical / "health"
        prior_rows = load_latest(health).get("rows") or []
        if publish and (health / "events.jsonl").exists():
            (macro / "health").mkdir(parents=True)
            shutil.copy2(health / "events.jsonl", macro / "health/events.jsonl")
        collected = run_ingestion(
            mode="offline" if mode == "offline" else "live",
            countries=countries,
            now=when,
            run_id=run_id,
            catalog=catalog,
            persist_canonical=False,
            observations_dir=macro / "observations",
            health_dir=macro / "health",
            raw_dir=macro / "raw" if mode != "offline" else None,
            seed_observations_from=canonical / "observations",
            prior_rows=prior_rows,
            only_series_ids=series_ids,
        )
        score_path = staging / "temperature_scores.json"
        staged_history = staging / "temperature_history"
        paths_path = staged_history / "score_paths.json"
        prior_paths = history_dir / paths_path.name
        if publish and prior_paths.is_file():
            staged_history.mkdir()
            shutil.copy2(prior_paths, paths_path)
        points = points_from_observation_stores(
            observations_dir=macro / "observations",
            catalog=catalog,
            checked_at=collected["checked_at"],
        )
        scoring = recompute_scores_after_observation(
            persist_history=publish,
            persist_scores=publish,
            histories=load_history(history_dir),
            history_dir=staged_history,
            calibration_path=data / "temperature_calibration.json",
            points=[point for point in points if point["catalog_id"] in selected],
            observations_dir=macro / "observations",
            scores_path=score_path,
            paths_path=paths_path,
            checked_at=collected["checked_at"],
        )
        if not scoring.ok or scoring.state is None:
            raise RuntimeError(f"Score recomputation failed: {scoring.score_recompute}")
        validate_state(scoring.state)

        by_id = {row["series_id"]: row for row in collected["rows"]}
        merge = scoring.merge or {}
        score_skips = [
            item for item in merge.get("skipped", []) if item["reason"] not in _ROUTINE_SCORE_SKIPS
        ]
        score_held = {item["id"] for item in score_skips}
        scored_rows = [
            _enrich_row(
                by_id.get(sid, {"status": "unchecked"}),
                spec,
                when=when,
                observations_dir=macro / "observations",
            )
            for sid, spec in selected.items()
            if spec["role"] == "scored"
        ]
        scored = verify_component_releases(scored_rows, scoring.state)
        for row in scored:
            if row["release_verification"] == "current" and row["series_id"] in score_held:
                row["release_verification"] = "score_merge_hold"
                row["research_status"] = "previous release retained"
            row["verified"] = mode != "offline" and row["release_verification"] == "current"
        report = {
            "mode": mode,
            "checked_at": collected["checked_at"],
            "countries": countries,
            "scope": "selected_series" if series_ids is not None else "selected_countries",
            "scored_components": scored,
            "unverified_scored_components": [row["series_id"] for row in scored if not row["verified"]],
            "appended_score_points": merge.get("appended", []),
            "score_merge_skips": score_skips,
            "rows": collected["rows"],
        }
        _write_json(output_dir / "refresh_report.json", report)
        _write_json(output_dir / "temperature_scores.json", scoring.state)
        if publish:
            shutil.copytree(macro, canonical, dirs_exist_ok=True)
            if score_path.is_file():
                shutil.copytree(staged_history, history_dir, dirs_exist_ok=True)
                shutil.copy2(score_path, data / "temperature_scores.json")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("offline", "live-preview", "live"), default="offline")
    parser.add_argument("--country", default="all", help="Country codes separated by commas or 'all'")
    parser.add_argument("--series", default="", help="Optional comma-separated catalog series IDs")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--run-id")
    args = parser.parse_args(argv)
    countries = _parse_countries(args.country)
    if not countries or any(country not in COUNTRY_CODES for country in countries):
        parser.error("Invalid country selection")
    series_ids = {value.strip() for value in args.series.split(",") if value.strip()} or None
    try:
        report = refresh(
            root=ROOT,
            mode=args.mode,
            output_dir=args.output_dir,
            countries=countries,
            run_id=args.run_id,
            series_ids=series_ids,
        )
    except ValueError as exc:
        parser.error(str(exc))

    checked = len(report["scored_components"])
    unverified = report["unverified_scored_components"]
    print(f"Verified scored components: {checked - len(unverified)}/{checked}")
    for sid in unverified:
        print(f"  Unverified: {sid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
