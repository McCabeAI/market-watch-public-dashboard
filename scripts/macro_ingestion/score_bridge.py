"""Recompute temperature LEVEL scores after verified macro observations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.macro_ingestion.ca_score_identity import expand_equal_mean_points
from scripts.macro_ingestion.canonical_bridge import merge_scored_points, persist_if_changed
from scripts.macro_ingestion.semantic_guards import (
    is_nz_employment_qoq_point,
    qoq_change_thousands_sa_plausible,
)
from scripts.macro_ingestion.contract import (
    COUNTRY_CODES,
    index_series_rows,
    load_catalog,
    lookup_series_by_observation_key,
)
from scripts.macro_ingestion.release_date_recovery import enrich_points_release_dates
from scripts.macro_ingestion.vintage import load_store
from scripts.run_state.identity import projection_for
from scripts.temperature_level import (
    CALIBRATION_PATH,
    HISTORY_DIR,
    PATHS_PATH,
    STATE_PATH,
    build_score_state,
    compute_state,
    load_calibration,
    load_history,
)

ROOT = Path(__file__).resolve().parents[2]
OBSERVATIONS_DIR = ROOT / "data/macro_ingestion/observations"


@dataclass
class ScoreRecomputeResult:
    ok: bool
    score_recompute: str | None = None
    state: dict[str, Any] | None = None
    merge: dict[str, Any] | None = None


def _utc_iso(when: datetime | None = None) -> str:
    stamp = when or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _catalog_lookup(catalog: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    return lookup_series_by_observation_key(catalog.get("series") or [])


def _scoring_point_semantically_valid(point: dict[str, Any]) -> bool:
    if not is_nz_employment_qoq_point(point):
        return True
    try:
        value = float(point["value"])
    except (KeyError, TypeError, ValueError):
        return False
    return qoq_change_thousands_sa_plausible(value)


def _filter_semantically_valid_points(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [pt for pt in points if _scoring_point_semantically_valid(pt)]


def _catalog_row_for_observation(
    country: str,
    obs: dict[str, Any],
    lookup: dict[tuple[str, str, str], dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    series_id = obs.get("series_id")
    transformation = obs.get("transformation")
    if not isinstance(series_id, str) or not isinstance(transformation, str):
        return None
    row = lookup.get((country, series_id, transformation))
    if row is not None:
        return row

    catalog_row = by_id.get(series_id)
    if catalog_row is None:
        return None
    if str(catalog_row.get("series_id") or "").strip():
        return None
    if str(catalog_row.get("country") or "") != country:
        return None
    if str(catalog_row.get("transform") or "") != transformation:
        return None
    obs_source = obs.get("source_url")
    catalog_endpoint = catalog_row.get("endpoint")
    if not isinstance(obs_source, str) or not obs_source:
        return None
    if obs_source != catalog_endpoint:
        return None
    catalog_id = str(catalog_row["id"])
    if catalog_id == "NZ.Consumer.confidence":
        if str(obs.get("period_binding") or "") != "verified":
            return None
    return catalog_row


def _project_au_gdp_point(point: dict[str, Any]) -> None:
    """Identify the single scored series from the workbook the AU adapter read."""
    concept = "AU.Activity.gdp_domestic_demand"
    if point["catalog_id"] != concept:
        return
    projection = projection_for(concept)
    if (
        projection is None
        or point.get("series_id") != projection.source_series_id
        or point.get("transformation") != projection.source_transformation
    ):
        return
    source = urlsplit(str(point.get("source_url") or ""))
    if (
        source.scheme != "https"
        or source.netloc != "www.abs.gov.au"
        or not source.path.startswith(
            "/statistics/economy/national-accounts/"
            "australian-national-accounts-national-income-expenditure-and-product/"
        )
        or not source.path.endswith("/5206001_Key_Aggregates.xlsx")
    ):
        return
    point["source_series_id"] = point["series_id"]
    point["source_transformation"] = point["transformation"]
    point["series_id"] = projection.score_series_id
    point["transformation"] = projection.score_transformation


def points_from_observation_stores(
    *,
    observations_dir: Path,
    catalog: dict[str, Any] | None = None,
    checked_at: str,
) -> list[dict[str, Any]]:
    catalog = catalog or load_catalog()
    lookup = _catalog_lookup(catalog)
    by_id = index_series_rows(catalog["series"])
    points: list[dict[str, Any]] = []

    for country in COUNTRY_CODES:
        store = load_store(country, observations_dir)
        for obs in store.get("observations") or []:
            series_id = obs.get("series_id")
            transformation = obs.get("transformation")
            if not isinstance(series_id, str) or not isinstance(transformation, str):
                continue
            row = _catalog_row_for_observation(country, obs, lookup, by_id)
            if row is None:
                continue
            catalog_id = str(row["id"])
            spec_row = by_id.get(catalog_id, row)
            candidate = {
                "country": country,
                "catalog_id": catalog_id,
                "role": spec_row.get("role"),
                "series_id": series_id,
                "period": obs.get("period"),
                "value": obs.get("value"),
                "transformation": transformation,
                "revision_status": obs.get("revision_status"),
                "source_url": obs.get("source_url"),
                "raw_sha256": obs.get("raw_sha256"),
                "vintage": obs.get("vintage"),
                "release_date": obs.get("release_date"),
                "latest_release_vintage": obs.get("latest_release_vintage"),
                "retrieved_at": obs.get("retrieved_at") or checked_at,
            }
            aliases = obs.get("raw_sha256_aliases")
            if isinstance(aliases, list) and aliases:
                # Later payloads that repeated this value unchanged: the merge
                # uses them to tell which prints one source response carried.
                candidate["raw_sha256_aliases"] = list(aliases)
            binding = obs.get("period_binding")
            if isinstance(binding, str) and binding:
                candidate["period_binding"] = binding
            _project_au_gdp_point(candidate)
            if _scoring_point_semantically_valid(candidate):
                points.append(candidate)
    enrich_points_release_dates(points)
    return points


def recompute_scores_after_observation(
    *,
    persist_scores: bool = False,
    persist_history: bool = False,
    calibration_path: Path = CALIBRATION_PATH,
    history_dir: Path = HISTORY_DIR,
    observations_dir: Path | None = None,
    points: list[dict[str, Any]] | None = None,
    checked_at: str | None = None,
    scores_path: Path = STATE_PATH,
    paths_path: Path | None = PATHS_PATH,
    histories: dict[str, dict[str, Any]] | None = None,
) -> ScoreRecomputeResult:
    """
    Merge ingestion observations into in-memory history, then recompute scores.

    Calibration bytes are never modified here. History and score persistence are opt-in.
    """
    stamp = checked_at or _utc_iso()
    cal_before = calibration_path.read_bytes()
    cal = load_calibration(calibration_path)
    working_histories = histories if histories is not None else load_history(history_dir)

    if points is None:
        observations_dir = observations_dir or OBSERVATIONS_DIR
        points = points_from_observation_stores(observations_dir=observations_dir, checked_at=stamp)
    else:
        points = _filter_semantically_valid_points(list(points))

    if observations_dir is not None:
        points = expand_equal_mean_points(points, observations_dir=observations_dir, checked_at=stamp)

    merge_result = merge_scored_points(working_histories, cal, points, checked_at=stamp)

    if merge_result["appended"] and (persist_history or persist_scores):
        try:
            persist_if_changed(
                working_histories,
                appended=merge_result["appended"],
                history_dir=history_dir,
                scores_path=scores_path,
                paths_path=paths_path if persist_scores else None,
                calibration_path=calibration_path,
            )
        except RuntimeError as exc:
            return ScoreRecomputeResult(
                ok=False,
                score_recompute=str(exc),
                merge=merge_result,
            )

    cal_after = calibration_path.read_bytes()
    if cal_after != cal_before:
        return ScoreRecomputeResult(
            ok=False,
            score_recompute="blocked_calibration_lock",
            merge=merge_result,
        )

    computed = compute_state(cal, working_histories)
    state = build_score_state(cal, computed)

    return ScoreRecomputeResult(ok=True, state=state, merge=merge_result)
