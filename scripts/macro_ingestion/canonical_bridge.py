"""Merge macro-ingestion observations into temperature history for scoring."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from scripts.country_registry import history_files
from scripts.macro_freshness import values_close
from scripts.macro_ingestion.ca_score_identity import _latest_scored_gate, prepare_ca_score_point
from scripts.temperature_level import (
    build_paths,
    build_score_state,
    compute_state,
    load_calibration,
    parse_period,
    period_sort_key,
    validate_state,
)

_FLASH_REVISION = frozenset({"flash", "preliminary", "prelim"})
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ANNOTATION_PERIOD_TOKENS = frozenset(
    {
        "n/a",
        "na",
        "none",
        "null",
        "not applicable",
        "not_applicable",
        "-",
    }
)
# Per-print facts of the template row. A new print must not inherit them.
_PER_PRINT_FIELDS = (
    "release_date",
    "release_date_status",
    "raw_level",
    "latest_release_vintage",
    "earliest_release_vintage",
)
_ZERO_WEIGHT_ROLES = frozenset({"context", "registry_unweighted", "explanatory_alias"})


def period_after(period: str) -> str:
    kind, year, num = parse_period(period)
    if kind == "Q":
        quarter = num // 3
        if quarter >= 4:
            return f"{year + 1}-Q1"
        return f"{year}-Q{quarter + 1}"
    if num >= 12:
        return f"{year + 1}-01"
    return f"{year}-{num + 1:02d}"


def _finite_value(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value


def _component_weight(calibration: dict[str, Any], catalog_id: str) -> float:
    parts = catalog_id.split(".")
    if len(parts) != 3:
        return 0.0
    country, dimension, component = parts
    try:
        return float(calibration["weights"][country][dimension][component])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _series_allowed(spec: dict[str, Any], series_id: str | None) -> bool:
    if not series_id:
        return False
    if "series_ids" in spec:
        return series_id in spec["series_ids"]
    expected = spec.get("series_id")
    if expected is None:
        return True
    return series_id == expected


def _matching_rows(
    observations: list[dict[str, Any]], *, transformation: str, series_id: str
) -> list[dict[str, Any]]:
    return [
        obs
        for obs in observations
        if obs.get("transformation") == transformation and obs.get("series_id") == series_id
    ]


def _observation_matches_series(
    obs: dict[str, Any], *, transformation: str, point_series_id: str, spec: dict[str, Any]
) -> bool:
    if obs.get("transformation") != transformation:
        return False
    if "series_ids" in spec:
        return obs.get("series_id") in spec["series_ids"]
    expected = spec.get("series_id")
    if expected is not None:
        return obs.get("series_id") == expected
    obs_sid = obs.get("series_id")
    return obs_sid in (None, "") or obs_sid == point_series_id


def _matching_rows_for_point(
    observations: list[dict[str, Any]],
    *,
    transformation: str,
    point_series_id: str,
    spec: dict[str, Any],
) -> list[dict[str, Any]]:
    return [
        obs
        for obs in observations
        if _observation_matches_series(
            obs, transformation=transformation, point_series_id=point_series_id, spec=spec
        )
    ]


def _latest_template_for_point(
    observations: list[dict[str, Any]],
    *,
    transformation: str,
    point_series_id: str,
    spec: dict[str, Any],
) -> dict[str, Any] | None:
    template: dict[str, Any] | None = None
    for obs in observations:
        if _observation_matches_series(
            obs, transformation=transformation, point_series_id=point_series_id, spec=spec
        ):
            template = obs
    return template


def _latest_period_for_point(
    observations: list[dict[str, Any]],
    *,
    transformation: str,
    point_series_id: str,
    spec: dict[str, Any],
) -> str | None:
    rows = _matching_rows_for_point(
        observations,
        transformation=transformation,
        point_series_id=point_series_id,
        spec=spec,
    )
    if not rows:
        return None
    return max((str(r["reference_period"]) for r in rows), key=period_sort_key)


def _latest_template(
    observations: list[dict[str, Any]], *, transformation: str, series_id: str
) -> dict[str, Any] | None:
    template: dict[str, Any] | None = None
    for obs in observations:
        if obs.get("transformation") == transformation and obs.get("series_id") == series_id:
            template = obs
    return template


def _latest_period(
    observations: list[dict[str, Any]], *, transformation: str, series_id: str
) -> str | None:
    rows = _matching_rows(observations, transformation=transformation, series_id=series_id)
    if not rows:
        return None
    return max((str(r["reference_period"]) for r in rows), key=period_sort_key)


def _break_period(item: Any, *, quarterly: bool) -> str | None:
    """Boundary of one methodology break as a period key, or None when unusable.

    A break recorded with an ISO ``date`` instead of a ``period`` falls in that
    date's month, or in the quarter containing it for a quarterly print.
    """
    if not isinstance(item, dict):
        return None
    period = item.get("period")
    if period:
        return str(period)
    raw = item.get("date")
    text = raw.strip() if isinstance(raw, str) else ""
    if _ISO_DATE.fullmatch(text):
        year, month = int(text[:4]), int(text[5:7])
        if quarterly:
            return f"{year}-Q{(month - 1) // 3 + 1}"
        return f"{year}-{month:02d}"
    return None


def _methodology_break_is_annotation_only(item: Any) -> bool:
    """True when a break entry documents history only and must not block scoring."""
    if not isinstance(item, dict):
        return False
    raw_date = item.get("date")
    if isinstance(raw_date, str) and raw_date.strip():
        return False
    period = item.get("period")
    if period is None or (isinstance(period, str) and not str(period).strip()):
        return True
    token = str(period).strip().lower().replace(" ", "_")
    if token in _ANNOTATION_PERIOD_TOKENS:
        return True
    return str(period).strip().lower() in _ANNOTATION_PERIOD_TOKENS


def _methodology_blocks(comp: dict[str, Any], period: str) -> bool:
    """Block a print that crosses an unresolved or not-yet-continued break.

    A historical break that the stored series already continues past does not
    block a later print on the same series.
    """
    breaks = comp.get("methodology_breaks")
    if not isinstance(breaks, list) or not breaks:
        return False
    quarterly = "-Q" in period
    break_keys: list[tuple[int, int]] = []
    for item in breaks:
        if not isinstance(item, dict):
            return True
        if _methodology_break_is_annotation_only(item):
            continue
        boundary = _break_period(item, quarterly=quarterly)
        if boundary is None:
            return True
        try:
            break_keys.append(period_sort_key(boundary))
        except ValueError:
            return True
    if not break_keys:
        return False
    try:
        incoming = period_sort_key(period)
    except ValueError:
        return True
    if any(incoming <= key for key in break_keys):
        return True
    latest_break = max(break_keys)
    for row in comp.get("observations") or []:
        ref = row.get("reference_period")
        if not isinstance(ref, str):
            continue
        try:
            if period_sort_key(ref) > latest_break:
                return False
        except ValueError:
            continue
    return True


def _skip_id(point: dict[str, Any]) -> str:
    return str(point.get("catalog_id") or point.get("id") or "unknown")


def merge_scored_points(
    histories: dict[str, dict[str, Any]],
    calibration: dict[str, Any],
    points: list[dict[str, Any]],
    *,
    checked_at: str,
) -> dict[str, Any]:
    cal_as_of = str(calibration.get("as_of") or "")
    appended: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    countries_changed: set[str] = set()
    # Latest period before this merge, per scored series. A later month appended
    # first must not hide an earlier month the history had not reached yet.
    baseline_latest: dict[tuple[int, str, str], str | None] = {}
    # Forward-only source rewrite uses history as this merge started, so a
    # newer month appended first does not freeze the previous new month out.
    retail_gates: dict[str, tuple[str | None, float | None] | None] = {}
    # One-response rule for components scored on a complete window under
    # "newest_retrieval_wins": only the newest source response may write, and
    # only when it carries the whole window by itself.
    window_gate = _complete_window_gate(points, calibration)

    for point in points:
        point_id = _skip_id(point)
        gate_reason = window_gate.get(id(point))
        if gate_reason is not None:
            skipped.append({"id": point_id, "reason": gate_reason})
            continue
        catalog_for_gate = str(point.get("catalog_id") or point.get("id") or "")
        if catalog_for_gate not in retail_gates:
            retail_gates[catalog_for_gate] = _latest_scored_gate(
                histories, calibration, catalog_for_gate
            )
        ca_block = prepare_ca_score_point(
            point,
            checked_at=checked_at,
            histories=histories,
            calibration=calibration,
            scored_gate=retail_gates[catalog_for_gate],
            use_supplied_gate=True,
        )
        if ca_block is not None:
            skipped.append({"id": point_id, "reason": ca_block})
            continue
        role = str(point.get("role") or "")
        catalog_id = str(point.get("catalog_id") or point_id)
        weight = _component_weight(calibration, catalog_id)
        if role != "scored" or weight == 0.0:
            skipped.append({"id": point_id, "reason": "context_not_scored"})
            continue
        if catalog_id == "US.Inflation.mapped_bridge":
            skipped.append({"id": point_id, "reason": "context_not_scored"})
            continue

        spec = calibration.get("components", {}).get(catalog_id)
        if not isinstance(spec, dict):
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue
        if spec.get("observed") is False:
            skipped.append({"id": point_id, "reason": "retired_unobserved"})
            continue

        country = str(point.get("country") or catalog_id.split(".", 1)[0])
        history = histories.get(country)
        if not isinstance(history, dict):
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue

        history_key = spec.get("history_key")
        comp = (history.get("components") or {}).get(history_key)
        if not isinstance(comp, dict):
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue

        period = point.get("period")
        if not isinstance(period, str):
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue
        try:
            parse_period(period)
        except ValueError:
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue

        if _methodology_blocks(comp, period):
            skipped.append({"id": point_id, "reason": "methodology_break_guard"})
            continue

        value = _finite_value(point.get("value"))
        if value is None:
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue

        series_id = point.get("series_id")
        if not isinstance(series_id, str) or not series_id:
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue

        src_tf = str(spec.get("source_transformation") or "")
        transformation = str(point.get("transformation") or "")
        if transformation != src_tf:
            skipped.append({"id": point_id, "reason": "partial_transform_mismatch"})
            continue

        if not _series_allowed(spec, series_id):
            skipped.append({"id": point_id, "reason": "partial_series_mismatch"})
            continue

        if catalog_id == "NZ.Consumer.confidence":
            if str(point.get("period_binding") or "") != "verified":
                skipped.append({"id": point_id, "reason": "ambiguous_confidence_period"})
                continue

        observations = comp.setdefault("observations", [])
        matching = _matching_rows_for_point(
            observations,
            transformation=transformation,
            point_series_id=series_id,
            spec=spec,
        )
        same_period = [r for r in matching if r.get("reference_period") == period]

        if same_period:
            # Under "newest_retrieval_wins" only the value in force (the last
            # row, the one scoring reads) can make a print a duplicate. An
            # earlier superseded row with the same value must not: a figure
            # revised from A to B and back to A has to end at A.
            duplicate_against = (
                same_period[-1:]
                if spec.get("revision_policy") == "newest_retrieval_wins"
                else same_period
            )
            for row in duplicate_against:
                existing_value = _finite_value(row.get("value"))
                if existing_value is not None and values_close(existing_value, value):
                    skipped.append({"id": point_id, "reason": "duplicate_value"})
                    break
            else:
              if _older_vintage_than_history(spec, point, same_period):
                # Revision policy "newest_retrieval_wins": a print retrieved from
                # the source before the row already in history is an older
                # vintage (a replayed launch, a stale store row). It must not
                # be appended on top of the newer one, or one scoring window
                # would mix vintages.
                skipped.append({"id": point_id, "reason": "older_vintage_not_applied"})
              else:
                  incoming_rev = str(point.get("revision_status") or "")
                  if incoming_rev in _FLASH_REVISION and any(
                      str(r.get("revision_status") or "") == "final" for r in same_period
                  ):
                      skipped.append({"id": point_id, "reason": "final_not_superseded_by_flash"})
                  else:
                      template = _latest_template_for_point(
                          observations,
                          transformation=transformation,
                          point_series_id=series_id,
                          spec=spec,
                      )
                      if template is None:
                          skipped.append({"id": point_id, "reason": "partial_malformed"})
                      else:
                          _append_row(
                              observations,
                              template=template,
                              point=point,
                              period=period,
                              value=value,
                              series_id=series_id,
                              transformation=transformation,
                              checked_at=checked_at,
                              cal_as_of=cal_as_of,
                          )
                          entry = {
                              "id": catalog_id,
                              "country": country,
                              "history_key": history_key,
                              "reference_period": period,
                              "series_id": series_id,
                              "transformation": transformation,
                          }
                          appended.append(entry)
                          countries_changed.add(country)
            continue

        latest = _latest_period_for_point(
            observations,
            transformation=transformation,
            point_series_id=series_id,
            spec=spec,
        )
        if latest is None:
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue
        baseline_key = (id(observations), transformation, series_id)
        if baseline_key not in baseline_latest:
            baseline_latest[baseline_key] = latest
        baseline = baseline_latest[baseline_key]
        if period_sort_key(period) <= period_sort_key(latest):
            # Still a forward print relative to history as this merge started.
            # A newer month already appended in this pass must not block it.
            if baseline is None or period_sort_key(period) <= period_sort_key(baseline):
                skipped.append({"id": point_id, "reason": "not_a_forward_observation"})
                continue

        template = _latest_template_for_point(
            observations,
            transformation=transformation,
            point_series_id=series_id,
            spec=spec,
        )
        if template is None:
            skipped.append({"id": point_id, "reason": "partial_malformed"})
            continue

        _append_row(
            observations,
            template=template,
            point=point,
            period=period,
            value=value,
            series_id=series_id,
            transformation=transformation,
            checked_at=checked_at,
            cal_as_of=cal_as_of,
        )
        entry = {
            "id": catalog_id,
            "country": country,
            "history_key": history_key,
            "reference_period": period,
            "series_id": series_id,
            "transformation": transformation,
        }
        appended.append(entry)
        countries_changed.add(country)

    for country in countries_changed:
        history = histories.get(country)
        if not isinstance(history, dict):
            continue
        existing = str(history.get("retrieved_at") or "")
        if not existing or checked_at > existing:
            history["retrieved_at"] = checked_at

    return {
        "appended": appended,
        "skipped": skipped,
        "countries_changed": sorted(countries_changed),
    }


def _response_ids(point: dict[str, Any]) -> set[str]:
    """Raw-payload hashes this print was seen in (its own and later aliases)."""
    ids: set[str] = set()
    sha = point.get("raw_sha256")
    if isinstance(sha, str) and sha:
        ids.add(sha)
    for alias in point.get("raw_sha256_aliases") or []:
        if isinstance(alias, str) and alias:
            ids.add(alias)
    return ids


def _approved_identity(
    point: dict[str, Any], catalog_id: str, spec: dict[str, Any], calibration: dict[str, Any]
) -> bool:
    """True when the print carries the approved source or score identity."""
    from scripts.run_state.identity import projection_for

    series_id = str(point.get("series_id") or "")
    transformation = str(point.get("transformation") or "")
    pairs = {(str(spec.get("series_id") or ""), str(spec.get("source_transformation") or ""))}
    projection = projection_for(catalog_id, calibration)
    if projection is not None:
        pairs.add((projection.source_series_id or "", projection.source_transformation))
        pairs.add((projection.score_series_id or "", projection.score_transformation))
    return (series_id, transformation) in pairs


def _newest_response_id(points: list[dict[str, Any]]) -> str | None:
    """The raw-payload hash of the most recently retrieved source response.

    A response that repeats every stored value creates no row of its own: the
    store only adds its hash as an alias on the rows it repeats, and aliases
    carry no retrieval time. So a payload's time is bounded below by the
    retrieval time of every row that names it (its own rows and the rows it is
    an alias on), and ties are broken by order of sight: an alias was seen
    after the row's own payload and after every alias listed before it. Only a
    later response can beat an earlier one this way, never the reverse.
    """
    bound: dict[str, str] = {}
    later: set[tuple[str, str]] = set()  # (a, b): a was seen after b
    for point in points:
        stamp = str(point.get("retrieved_at") or "")
        chain: list[str] = []
        sha = point.get("raw_sha256")
        if isinstance(sha, str) and sha:
            chain.append(sha)
        for alias in point.get("raw_sha256_aliases") or []:
            if isinstance(alias, str) and alias and alias not in chain:
                chain.append(alias)
        for i, rid in enumerate(chain):
            if stamp > bound.get(rid, ""):
                bound[rid] = stamp
            else:
                bound.setdefault(rid, stamp)
            for earlier in chain[:i]:
                later.add((rid, earlier))
    if not bound:
        return None
    top = max(bound.values())
    tied = sorted(rid for rid, stamp in bound.items() if stamp == top)
    unbeaten = [rid for rid in tied if not any((other, rid) in later for other in tied)]
    if len(unbeaten) == 1:
        return unbeaten[0]
    # Undecidable from the store alone: keep the newest row's own payload.
    newest = max(
        enumerate(points), key=lambda item: (str(item[1].get("retrieved_at") or ""), item[0])
    )[1]
    sha = newest.get("raw_sha256")
    return str(sha) if isinstance(sha, str) and sha else None


def _complete_window_gate(
    points: list[dict[str, Any]], calibration: dict[str, Any]
) -> dict[int, str]:
    """Skip reasons, keyed by ``id(point)``, for prints the one-response rule bars.

    Applies to components whose calibration sets both ``require_complete_window``
    and ``revision_policy: newest_retrieval_wins`` (Canadian monthly GDP).

    The points handed to the merge are every print the observation store holds,
    from many source responses. Left alone, a newest response that lacks a
    month would be completed silently by an older response's print of that
    month, and the window would be scored as fully observed. So:

    * the newest response is the one that holds the most recently retrieved
      print. Its members are the prints seen in that same raw payload (the
      store aliases an unchanged value to each later payload that repeats it),
      or, for prints with no payload hash, the prints of the same retrieval;
    * if those members do not cover every month of the scoring window, ending
      at the response's own latest month, nothing from this component is
      applied (``incomplete_window_not_applied``): history keeps the last
      complete vintage rather than mixing two;
    * otherwise only the members are applied; prints from earlier responses
      are ``older_vintage_not_applied``.
    """
    from scripts.temperature_level import _n_periods_for_transform, month_before

    out: dict[int, str] = {}
    by_catalog: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, point in enumerate(points):
        catalog_id = str(point.get("catalog_id") or point.get("id") or "")
        spec = calibration.get("components", {}).get(catalog_id)
        if not isinstance(spec, dict):
            continue
        if not spec.get("require_complete_window"):
            continue
        if spec.get("revision_policy") != "newest_retrieval_wins":
            continue
        period = point.get("period")
        if not isinstance(period, str):
            continue
        try:
            kind = parse_period(period)[0]
        except ValueError:
            continue
        scored_kind = "M" if int(spec.get("periods_per_year", 12)) == 12 else "Q"
        if kind != scored_kind:
            continue  # the other frequency of a split is context, not scored
        if not _approved_identity(point, catalog_id, spec, calibration):
            continue  # mislabelled prints keep their own mismatch reasons
        by_catalog.setdefault(catalog_id, []).append((index, point))

    for catalog_id, indexed in by_catalog.items():
        spec = calibration["components"][catalog_id]
        want = _n_periods_for_transform(str(spec.get("scoring_transform") or ""), spec)
        _, newest = max(
            indexed, key=lambda item: (str(item[1].get("retrieved_at") or ""), item[0])
        )
        response_id = (
            _newest_response_id([p for _, p in indexed]) if newest.get("raw_sha256") else None
        )
        if response_id is not None:
            members = [p for _, p in indexed if response_id in _response_ids(p)]
        else:
            stamp = str(newest.get("retrieved_at") or "")
            members = [
                p
                for _, p in indexed
                if not _response_ids(p) and str(p.get("retrieved_at") or "") == stamp
            ]
        periods = {str(p["period"]) for p in members}
        cursor: str | None = max(periods, key=period_sort_key)
        covered = 0
        while cursor is not None and cursor in periods and covered < want:
            covered += 1
            cursor = month_before(cursor)
        member_ids = {id(p) for p in members}
        for _, point in indexed:
            if covered < want:
                out[id(point)] = "incomplete_window_not_applied"
            elif id(point) not in member_ids:
                out[id(point)] = "older_vintage_not_applied"
    return out


def _older_vintage_than_history(
    spec: dict[str, Any], point: dict[str, Any], same_period: list[dict[str, Any]]
) -> bool:
    """True when the spec asks for newest-retrieval-wins and the point is older."""
    if spec.get("revision_policy") != "newest_retrieval_wins":
        return False
    incoming = str(point.get("retrieved_at") or "")
    if not incoming:
        return False
    existing = max((str(r.get("retrieved_at") or "") for r in same_period), default="")
    return bool(existing) and incoming < existing


def _append_row(
    observations: list[dict[str, Any]],
    *,
    template: dict[str, Any],
    point: dict[str, Any],
    period: str,
    value: float,
    series_id: str,
    transformation: str,
    checked_at: str,
    cal_as_of: str,
) -> None:
    row = dict(template)
    for key in _PER_PRINT_FIELDS:
        row.pop(key, None)
    row.pop("calibration_lookback", None)
    row.pop("notes", None)
    row.pop("source_series_id", None)
    row.pop("source_transformation", None)
    row["reference_period"] = period
    row["value"] = value
    row["series_id"] = series_id
    row["transformation"] = transformation
    row["retrieved_at"] = checked_at
    vintage = point.get("vintage")
    if not isinstance(vintage, str) or not vintage or vintage == cal_as_of:
        vintage = "latest_available"
    row["vintage"] = vintage
    rev = point.get("revision_status")
    if rev is not None:
        row["revision_status"] = rev
    source_url = point.get("source_url")
    if isinstance(source_url, str) and source_url:
        row["source_url"] = source_url
    rev_status = str(point.get("revision_status") or "")
    release_date = point.get("release_date")
    # A revised vintage date is not the first release, even if the caller also
    # put it on release_date.
    if rev_status == "revised":
        release_date = None
    if isinstance(release_date, str) and release_date and release_date != cal_as_of:
        row["release_date"] = release_date
    latest_vintage = point.get("latest_release_vintage")
    if isinstance(latest_vintage, str) and latest_vintage:
        vintage_day = latest_vintage[:10]
        if vintage_day and vintage_day != row.get("release_date"):
            row["latest_release_vintage"] = vintage_day
    src_series = point.get("source_series_id")
    if isinstance(src_series, str) and src_series and src_series != series_id:
        row["source_series_id"] = src_series
    src_tf = point.get("source_transformation")
    if isinstance(src_tf, str) and src_tf and src_tf != transformation:
        row["source_transformation"] = src_tf
    observations.append(row)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def persist_if_changed(
    histories: dict[str, dict[str, Any]],
    *,
    appended: list[dict[str, Any]],
    history_dir: Path,
    scores_path: Path,
    paths_path: Path | None,
    calibration_path: Path,
) -> dict[str, Any]:
    if not appended:
        return {"persisted": False}

    cal_before = calibration_path.read_bytes()
    names = history_files()
    countries = sorted({str(item["country"]) for item in appended})
    for country in countries:
        filename = names.get(country)
        if not filename:
            continue
        _write_json(history_dir / filename, histories[country])

    cal_mid = calibration_path.read_bytes()
    if cal_mid != cal_before:
        raise RuntimeError("calibration bytes changed after history write")

    cal = load_calibration(calibration_path)
    computed = compute_state(cal, histories)
    state = build_score_state(cal, computed)
    validate_state(state)
    _write_json(scores_path, state)

    if paths_path is not None:
        prior_paths = json.loads(paths_path.read_text(encoding="utf-8")) if paths_path.is_file() else {}
        paths_doc = build_paths(cal, histories)
        if "published_snapshots" in prior_paths:
            paths_doc["published_snapshots"] = prior_paths["published_snapshots"]
        _write_json(paths_path, paths_doc)

    cal_after = calibration_path.read_bytes()
    if cal_after != cal_before:
        raise RuntimeError("calibration bytes changed after score persist")

    return {"persisted": True, "countries": countries}
