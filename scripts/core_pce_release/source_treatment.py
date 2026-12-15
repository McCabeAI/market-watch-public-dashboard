"""CPI NSA admission and November 2026 replay evidence."""

from __future__ import annotations

import json
import tempfile
import zipfile
from decimal import Decimal
from pathlib import Path

from scripts.core_pce_release.classify import classify_source, seasonal_treatment
from scripts.core_pce_release.history import mom_percent, shift_month
from scripts.core_pce_release.cpi_fallback import _normalize_label, attach_sa_series_ids
from scripts.core_pce_release.prepare_model import _cpi_mom, build_baseline
from scripts.core_pce_release.snapshot import REPO_ROOT

LOCKED_OLD_METHOD_RELEASES = frozenset({"2026-09", "2026-10"})
NSA_IDENTITY_TOLERANCE_PP = Decimal("0.055")
IMPLICIT_LINES = frozenset({163, 255, 268})

_FORBIDDEN_SOURCE_FRAGMENTS = (
    "ppi",
    "implicit",
    "judgment",
    "composite",
    "fixed weighted",
    "unpublished",
)

_FIXTURE_RESEARCH = (
    REPO_ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_release_research.json"
)
_FIXTURE_ZIP = (
    REPO_ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
)


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def _nsa_catalog_by_line(registry: dict) -> dict[int, list[dict]]:
    by_line: dict[int, list[dict]] = {}
    for row in registry.get("verified") or []:
        if row.get("source_family") != "CPI":
            continue
        if row.get("role") != "pce_component":
            continue
        if row.get("bls_seasonal") != "U":
            continue
        for line in row.get("pce_lines") or []:
            by_line.setdefault(int(line), []).append(row)
    return by_line


def _bea_line_mom(history: dict, line: int, period: str, prior_period: str) -> Decimal | None:
    key = str(line)
    lines = history.get("lines") or {}
    parents = history.get("parents") or {}
    bucket = lines.get(key) or parents.get(key)
    if bucket is None:
        return None
    indexes = bucket.get("indexes") or {}
    idx = indexes.get(period)
    prior = indexes.get(prior_period)
    if idx is None or prior is None:
        return None
    index = Decimal(idx)
    prior_index = Decimal(prior)
    if index <= 0 or prior_index <= 0:
        return None
    return mom_percent(index, prior_index)


def _cpi_source_candidate(row: dict) -> bool:
    source_text = str(row.get("source_text") or "")
    low = source_text.casefold()
    if not low.startswith("cpi "):
        return False
    for frag in _FORBIDDEN_SOURCE_FRAGMENTS:
        if frag in low:
            return False
    family = row.get("source_family")
    if family is None:
        family, _policy = classify_source(row.get("source_text"), row.get("seasonal_status"))
    if family != "CPI":
        return False
    if seasonal_treatment(row.get("seasonal_status")) != "bea_uses_nsa_directly":
        return False
    policy = row.get("policy")
    if policy is None:
        _family, policy = classify_source(row.get("source_text"), row.get("seasonal_status"))
    if policy == "bls_sa_direct":
        return False
    line = int(row["line"])
    if line in IMPLICIT_LINES:
        return False
    return True


def admit_nsa_lines(
    components: list[dict],
    history: dict,
    registry: dict,
    identity_moms_by_line: dict[int, dict[str, str]],
    *,
    target_period: str,
) -> dict[int, dict]:
    catalog = _nsa_catalog_by_line(registry)
    results: dict[int, dict] = {}

    for row in components:
        if not _cpi_source_candidate(row):
            continue
        line = int(row["line"])
        catalog_rows = catalog.get(line, [])
        if len(catalog_rows) == 0:
            results[line] = {
                "admitted": False,
                "reason": "catalog_series_unresolved",
                "series_id": None,
                "max_abs_gap_pp": None,
                "months_compared": 0,
            }
            continue
        if len(catalog_rows) > 1:
            results[line] = {
                "admitted": False,
                "reason": "duplicate_series",
                "series_id": None,
                "max_abs_gap_pp": None,
                "months_compared": 0,
            }
            continue

        series_id = str(catalog_rows[0]["series_id"])
        identity_map = identity_moms_by_line.get(line) or {}
        identity_months = sorted(period for period in identity_map if period < target_period)
        if len(identity_months) < 2:
            results[line] = {
                "admitted": False,
                "reason": "identity_window_short",
                "series_id": series_id,
                "max_abs_gap_pp": None,
                "months_compared": len(identity_months),
            }
            continue

        max_gap = Decimal(0)
        for period in identity_months:
            prior_period = shift_month(period, -1)
            bea_mom = _bea_line_mom(history, line, period, prior_period)
            if bea_mom is None:
                results[line] = {
                    "admitted": False,
                    "reason": "identity_gap",
                    "series_id": series_id,
                    "max_abs_gap_pp": None,
                    "months_compared": len(identity_months),
                }
                break
            bls_mom = Decimal(str(identity_map[period]))
            gap = abs(bea_mom - bls_mom)
            if gap > max_gap:
                max_gap = gap
            if gap > NSA_IDENTITY_TOLERANCE_PP:
                results[line] = {
                    "admitted": False,
                    "reason": "identity_gap",
                    "series_id": series_id,
                    "max_abs_gap_pp": _fmt(max_gap),
                    "months_compared": len(identity_months),
                }
                break
        else:
            results[line] = {
                "admitted": True,
                "reason": "admitted",
                "series_id": series_id,
                "max_abs_gap_pp": _fmt(max_gap),
                "months_compared": len(identity_months),
            }

    return results


def _load_november_fixture_packet(repo_root: Path) -> tuple[list[dict], dict, dict, dict, dict]:
    research = json.loads((repo_root / _FIXTURE_RESEARCH.relative_to(REPO_ROOT)).read_text(encoding="utf-8"))
    zip_path = repo_root / _FIXTURE_ZIP.relative_to(REPO_ROOT)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(tmp)
            root = Path(tmp)
            components_payload = json.loads(
                (root / "cpi_packet" / "snapshot" / "components.json").read_text(encoding="utf-8")
            )
            history = json.loads(
                (root / "cpi_packet" / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8")
            )
            cache = json.loads((root / "cpi_packet" / "cpi_cache.json").read_text(encoding="utf-8"))
    components = components_payload["components"]
    cpi_points = cache["points"]
    registry = json.loads(
        (repo_root / "data" / "core_pce_release" / "series_registry.json").read_text(encoding="utf-8")
    )
    return components, history, cpi_points, registry, research


def _cpi_label_from_source_text(source_text: str) -> str | None:
    text = str(source_text or "").strip()
    if not text.casefold().startswith("cpi "):
        return None
    return _normalize_label(text[4:])


def _nsa_label_to_lines(components: list[dict]) -> dict[str, list[int]]:
    by_label: dict[str, list[int]] = {}
    for row in components:
        if not _cpi_source_candidate(row):
            continue
        label = _cpi_label_from_source_text(row.get("source_text") or "")
        if label is None:
            continue
        by_label.setdefault(label, []).append(int(row["line"]))
    return by_label


def _nsa_table_by_label(nsa_table: dict | None) -> dict[str, dict[str, str]]:
    if not nsa_table or nsa_table.get("status") != "ok":
        return {}
    mapping: dict[str, dict[str, str]] = {}
    for row in nsa_table.get("rows") or []:
        label = _normalize_label(row.get("label") or "")
        moms = row.get("moms_by_period") or {}
        if label and moms:
            mapping[label] = {str(period): str(value) for period, value in moms.items()}
    return mapping


def release_observation_maps(
    components: list[dict],
    registry: dict,
    cpi_points: dict,
    release: str,
    *,
    sa_table: dict | None = None,
    nsa_table: dict | None = None,
    rounded_sa_overrides: dict[str, str] | None = None,
) -> dict:
    """Build catalog-backed rounded SA and NSA admission maps for one release."""
    anchor = shift_month(release, -1)
    m2 = shift_month(anchor, -1)
    identity_periods = (m2, anchor)
    catalog = _nsa_catalog_by_line(registry)
    table_by_label = _nsa_table_by_label(nsa_table)
    label_to_lines = _nsa_label_to_lines(components)

    nsa_identity_moms_by_line: dict[int, dict[str, str]] = {}
    nsa_target_moms_by_line: dict[int, str] = {}
    for label, lines in label_to_lines.items():
        table_moms = table_by_label.get(label) or {}
        for line in lines:
            catalog_rows = catalog.get(line) or []
            identity_map: dict[str, str] = {}
            series_id = str(catalog_rows[0]["series_id"]) if len(catalog_rows) == 1 else None
            for period in identity_periods:
                exact = None
                if series_id is not None:
                    exact = _cpi_mom(cpi_points, series_id, period, shift_month(period, -1))
                if exact is not None:
                    identity_map[period] = format(exact, "f")
                elif period in table_moms:
                    identity_map[period] = table_moms[period]
            if identity_map:
                nsa_identity_moms_by_line[line] = identity_map
            target_exact = None
            if series_id is not None:
                target_exact = _cpi_mom(cpi_points, series_id, release, anchor)
            if target_exact is not None:
                continue
            if release in table_moms:
                nsa_target_moms_by_line[line] = table_moms[release]

    sa_labels = {
        str(row["series_id"]): str(row.get("item_name") or row.get("bea_source_text") or row["series_id"])
        for row in registry.get("verified") or []
        if row.get("source_family") == "CPI"
        and row.get("usable_as_pce_rate")
        and row.get("role") == "pce_component"
    }
    rounded_sa_moms: dict[str, str] = dict(rounded_sa_overrides or {})
    if sa_table and sa_table.get("status") == "ok":
        validator_doc = attach_sa_series_ids(sa_table, sa_labels)
        from scripts.core_pce_release.cpi_fallback import validate_official_rounded_table

        report = validate_official_rounded_table(
            validator_doc,
            release=release,
            expected_seasonal="SA",
            expected_labels_by_series=sa_labels,
        )
        for series_id, mom in (report.get("accepted") or {}).items():
            rounded_sa_moms.setdefault(series_id, mom)

    has_nsa_identity_depth = any(
        len([period for period in identity if period < release]) >= 2
        for identity in nsa_identity_moms_by_line.values()
    )
    has_nsa_depth = any(
        _count_pre_target_nsa_months(cpi_points, sid, anchor=anchor) >= 2 for sid in cpi_points
    )
    admission = "legacy"
    if release not in LOCKED_OLD_METHOD_RELEASES and (
        rounded_sa_moms or has_nsa_depth or has_nsa_identity_depth or nsa_target_moms_by_line
    ):
        admission = "corrected"

    return {
        "admission": admission,
        "rounded_sa_moms": rounded_sa_moms or None,
        "nsa_identity_moms_by_line": nsa_identity_moms_by_line,
        "nsa_target_moms_by_line": nsa_target_moms_by_line,
    }


def _count_pre_target_nsa_months(cpi_points: dict, series_id: str, *, anchor: str) -> int:
    series = cpi_points.get(series_id) or {}
    prior = shift_month(anchor, -1)
    count = 0
    for period in (prior, shift_month(anchor, -2)):
        if period in series:
            count += 1
    return count


def _identity_and_target_maps(research: dict) -> tuple[dict[int, dict[str, str]], dict[int, str]]:
    identity: dict[int, dict[str, str]] = {}
    target: dict[int, str] = {}
    for group in research["matched_nsa_source_groups"]:
        for line in group["bea_lines"]:
            identity[int(line)] = {
                "2026-09": str(group["bls_sep_mom_percent"]),
                "2026-10": str(group["bls_oct_mom_percent"]),
            }
            target[int(line)] = str(group["bls_nov_mom_percent"])
    return identity, target


def _sensitivity_51_central(
    baseline_rows: list[dict],
    groups: list[dict],
    *,
    line_overrides: dict[int, Decimal] | None = None,
) -> Decimal:
    by_line = {int(row["line"]): row for row in baseline_rows}
    moms = {line: Decimal(row["mom_percent"]) for line, row in by_line.items()}
    for group in groups:
        nov = Decimal(str(group["bls_nov_mom_percent"]))
        for line in group["bea_lines"]:
            moms[int(line)] = nov
    if line_overrides:
        for line, mom in line_overrides.items():
            moms[line] = mom
    return sum(Decimal(by_line[line]["weight_share"]) * moms[line] for line in moms)


def _sensitivity_51_delta_bp(groups: list[dict]) -> Decimal:
    return sum(
        Decimal(str(group["signed_weight_share"]))
        * (Decimal(str(group["bls_nov_mom_percent"])) - Decimal(str(group["bea_oct_mom_percent"])))
        * Decimal(100)
        for group in groups
    )


def replay_november_2026(repo_root: Path | None = None) -> dict:
    root = repo_root or REPO_ROOT
    components, history, cpi_points, registry, research = _load_november_fixture_packet(root)
    target_period = "2026-11"
    anchor_period = "2026-10"
    rounded_sa = {
        str(k): str(v) for k, v in research["missing_sa_series_rounded_nov_mom_percent"].items()
    }
    from scripts.core_pce_release.cpi_fallback import parse_bls_table2_fixture_rows

    nsa_table = parse_bls_table2_fixture_rows(research["raw_bls_table2_rows"], release=target_period)
    maps = release_observation_maps(
        components,
        registry,
        cpi_points,
        target_period,
        nsa_table=nsa_table,
        rounded_sa_overrides=rounded_sa,
    )
    identity_map = maps["nsa_identity_moms_by_line"]
    target_map = maps["nsa_target_moms_by_line"]

    legacy_partial = build_baseline(
        components,
        history,
        cpi_points,
        registry,
        target_period=target_period,
        anchor_period=anchor_period,
        admission="legacy",
    )
    legacy_plus_rounded = build_baseline(
        components,
        history,
        cpi_points,
        registry,
        target_period=target_period,
        anchor_period=anchor_period,
        admission="corrected",
        rounded_sa_moms=rounded_sa,
        nsa_identity_moms_by_line={},
        nsa_target_moms_by_line={},
    )
    corrected = build_baseline(
        components,
        history,
        cpi_points,
        registry,
        target_period=target_period,
        anchor_period=anchor_period,
        admission="corrected",
        rounded_sa_moms=rounded_sa,
        nsa_identity_moms_by_line=identity_map,
        nsa_target_moms_by_line=target_map,
    )

    groups = research["matched_nsa_source_groups"]
    sensitivity_central = _sensitivity_51_central(legacy_plus_rounded["rows"], groups)
    sensitivity_delta_bp = _sensitivity_51_delta_bp(groups)
    flat_central = _sensitivity_51_central(
        legacy_plus_rounded["rows"],
        groups,
        line_overrides={int(research["summary"]["domestic_air_transport_pce_line"]): Decimal(0)},
    )

    admissions = admit_nsa_lines(
        components,
        history,
        registry,
        identity_map,
        target_period=target_period,
    )
    admitted_lines = sorted(line for line, info in admissions.items() if info.get("admitted"))
    rejected_catalog_lines = sorted(
        line
        for line, info in admissions.items()
        if not info.get("admitted") and info.get("reason") == "catalog_series_unresolved"
    )

    october_holdout = admit_nsa_lines(
        components,
        history,
        registry,
        {line: {"2026-09": v["2026-09"]} for line, v in identity_map.items()},
        target_period="2026-10",
    )
    october_holdout_admitted_count = sum(1 for info in october_holdout.values() if info.get("admitted"))

    legacy_plus_central = Decimal(legacy_plus_rounded["central_mom_percent"])
    corrected_central = Decimal(corrected["central_mom_percent"])

    from scripts.core_pce_release.forecast_policy import november_policy_estimate

    policy_central = november_policy_estimate(
        components,
        history,
        cpi_points,
        registry,
        target_period=target_period,
        anchor_period=anchor_period,
        admission="corrected",
        rounded_sa_moms=rounded_sa,
        nsa_identity_moms_by_line=identity_map,
        nsa_target_moms_by_line=target_map,
    )

    return {
        "legacy_partial_central": legacy_partial["central_mom_percent"],
        "legacy_plus_rounded_sa_central": legacy_plus_rounded["central_mom_percent"],
        "sensitivity_51_central": _fmt(sensitivity_central),
        "sensitivity_51_delta_bp": _fmt(sensitivity_delta_bp),
        "corrected_central": corrected["central_mom_percent"],
        "corrected_minus_legacy_plus_12_bp": _fmt((corrected_central - legacy_plus_central) * Decimal(100)),
        "admitted_lines": admitted_lines,
        "rejected_catalog_lines": rejected_catalog_lines,
        "flat_airfare_on_51_sensitivity": _fmt(flat_central),
        "source_coverage": corrected.get("source_coverage"),
        "rounding_sensitivity_abs_pp": corrected.get("rounding_sensitivity_abs_pp"),
        "october_holdout_admitted_count": october_holdout_admitted_count,
        "policy_estimate_central": _fmt(policy_central),
        "policy_minus_carry_pp": _fmt(policy_central - corrected_central),
    }