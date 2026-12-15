"""Build the post-CPI / pre-PPI numeric baseline (method nowcast_repair_v1)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from scripts.core_pce_release.history import mom_percent, shift_month
from scripts.core_pce_release.snapshot import REPO_ROOT
from scripts.core_pce_release.supplemental import positive, verified_alias

METHOD_VERSION = "nowcast_repair_v1"
DEFAULT_HISTORY = (
    REPO_ROOT / "data" / "core_pce_release" / "snapshot_2026-09-30" / "bea_component_history.json"
)
DEFAULT_CPI_CACHE = REPO_ROOT / "data" / "core_pce_release" / "cpi_cache_2026-10-14.json"

IMPLICIT_LINES = frozenset({163, 255, 268})
OFFSET_PRIMARY = {359: 184, 360: 188, 364: 325, 365: 326}
RELIABILITY_KEYS = ("observed", "transformed", "carried", "proxy", "baseline")


def load_component_history(path: Path | None = None) -> dict:
    target = path or DEFAULT_HISTORY
    return json.loads(target.read_text(encoding="utf-8"))


def load_cpi_cache(path: Path | None = None) -> dict:
    target = path or DEFAULT_CPI_CACHE
    return json.loads(target.read_text(encoding="utf-8"))


def write_cpi_time_baseline(dest: Path, baseline: dict) -> None:
    dest.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")


def load_cpi_time_baseline(locations: Path | list[Path]) -> dict | None:
    paths = [locations] if isinstance(locations, Path) else list(locations)
    for base in paths:
        candidate = base if str(base).endswith(".json") else Path(base) / "cpi_time_baseline.json"
        if not candidate.is_file():
            continue
        try:
            return json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
    return None


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def _index_mom(indexes: dict[str, str], period: str, prior_period: str) -> Decimal | None:
    idx = indexes.get(period)
    prior = indexes.get(prior_period)
    if idx is None or prior is None:
        return None
    index = Decimal(idx)
    prior_index = Decimal(prior)
    if index <= 0 or prior_index <= 0:
        return None
    return mom_percent(index, prior_index)


def _geo_three_month(r1: Decimal, r2: Decimal, r3: Decimal) -> Decimal:
    one = Decimal(1)
    hundred = Decimal(100)
    product = (one + r1 / hundred) * (one + r2 / hundred) * (one + r3 / hundred)
    return hundred * (product ** (one / Decimal(3)) - one)


def _history_source_identity(history: dict, *, period: str, prior_period: str, indexes: dict[str, str]) -> dict:
    source = history["source"]
    return {
        "table": source["table"],
        "sheet": source["sheet"],
        "published": source["published"],
        "period": period,
        "index": indexes.get(period),
        "prior_index": indexes.get(prior_period),
        "sha256": source["sha256"],
    }


def _line_series_map(registry: dict) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for row in registry.get("verified") or []:
        if row.get("source_family") != "CPI":
            continue
        if not row.get("usable_as_pce_rate"):
            continue
        series_id = str(row["series_id"])
        for line in row.get("pce_lines") or []:
            mapping[int(line)] = series_id
    return mapping


def _cpi_mom(cpi_points: dict, series_id: str, target_period: str, anchor_period: str) -> Decimal | None:
    series = cpi_points.get(series_id)
    if not series:
        return None
    target = series.get(target_period)
    anchor = series.get(anchor_period)
    if target is None or anchor is None:
        return None
    target_index = Decimal(target)
    anchor_index = Decimal(anchor)
    if target_index <= 0 or anchor_index <= 0:
        return None
    return mom_percent(target_index, anchor_index)


def _parent_baseline_mom(
    component: dict,
    history: dict,
    anchor_period: str,
    prior_period: str,
) -> tuple[Decimal | None, dict | None]:
    lines = history.get("lines") or {}
    parents = history.get("parents") or {}
    for ancestor in component.get("ancestor_lines") or []:
        key = str(ancestor)
        bucket = lines.get(key) or parents.get(key)
        if bucket is None:
            continue
        indexes = bucket.get("indexes") or {}
        mom = _index_mom(indexes, anchor_period, prior_period)
        if mom is not None:
            identity = _history_source_identity(
                history,
                period=anchor_period,
                prior_period=prior_period,
                indexes=indexes,
            )
            return mom, identity
    return None, None


def _bea_line_bucket(history: dict, line: int) -> dict | None:
    key = str(line)
    lines = history.get("lines") or {}
    if key in lines:
        return lines[key]
    parents = history.get("parents") or {}
    return parents.get(key)


def _mom_string(mom: Decimal) -> str:
    if mom == 0:
        return "0"
    return _fmt(mom)


def _not_september_assumption(target_period: str) -> str:
    return (
        f"{target_period} is not a published BEA Table 2.4.4U component observation; "
        "this monthly rate is a model input, not BEA's September print."
    )


def _observed_assumption(target_period: str, anchor_period: str) -> str:
    return (
        f"BLS seasonally adjusted CPI index ratio for {target_period} versus {anchor_period}; "
        f"it is not BEA's published {target_period} component observation."
    )


def _rounded_sa_assumption(target_period: str) -> str:
    return (
        f"Official BLS rounded seasonally adjusted month-over-month percent for {target_period}; "
        "not an exact CPI index level. One-decimal rounding may differ from an index ratio by "
        "up to 0.05 percentage points."
    )


def _rounded_nsa_assumption(target_period: str) -> str:
    return (
        f"Official BLS rounded not seasonally adjusted month-over-month percent for {target_period}; "
        "BEA uses this CPI series in NSA form. Not an exact index level; one-decimal rounding "
        "may differ from an index ratio by up to 0.05 percentage points."
    )


def _nsa_exact_assumption(target_period: str, anchor_period: str) -> str:
    return (
        f"BLS not seasonally adjusted CPI index ratio for {target_period} versus {anchor_period}; "
        "BEA applies this NSA print directly, not as BEA-seasonally-adjusted."
    )


_COVERAGE_KEYS = (
    "exact_cpi_sa",
    "approximate_rounded_cpi_sa",
    "exact_nsa_direct",
    "approximate_rounded_nsa_direct",
    "transformed",
    "carried",
)

_METHOD_COVERAGE = {
    "observed_bls_sa": "exact_cpi_sa",
    "wireless_blend_24m": "transformed",
    "observed_bls_sa_rounded": "approximate_rounded_cpi_sa",
    "observed_bls_nsa_direct": "exact_nsa_direct",
    "observed_bls_nsa_direct_rounded": "approximate_rounded_nsa_direct",
}

_ROUNDING_BOUND_PP = Decimal("0.05")


_FORECAST_ROW_KEYS = (
    "input_status",
    "forecast_rule",
    "carry_mom_percent",
    "forecast_prior_mom_count",
)


def _copy_forecast_metadata(primary: dict, offset: dict) -> None:
    for key in _FORECAST_ROW_KEYS:
        if key in primary:
            offset[key] = primary[key]
        elif key in offset:
            del offset[key]


def build_baseline(
    components: list[dict],
    history: dict,
    cpi_points: dict,
    registry: dict,
    *,
    target_period: str,
    anchor_period: str,
    admission: str = "legacy",
    rounded_sa_moms: dict[str, str] | None = None,
    nsa_identity_moms_by_line: dict[int, dict[str, str]] | None = None,
    nsa_target_moms_by_line: dict[int, str] | None = None,
    forecast_policy: str | None = None,
) -> dict:
    prior_period = shift_month(anchor_period, -1)
    prior2 = shift_month(anchor_period, -2)
    prior3 = shift_month(anchor_period, -3)
    line_to_series = _line_series_map(registry)
    corrected = admission == "corrected"
    nsa_admitted: dict[int, dict] = {}
    if corrected:
        from scripts.core_pce_release.source_treatment import admit_nsa_lines

        nsa_admitted = admit_nsa_lines(
            components,
            history,
            registry,
            nsa_identity_moms_by_line or {},
            target_period=target_period,
        )

    shared_codes: dict[int, str | None] = {}
    for row in components:
        line = int(row["line"])
        code = row.get("bea_series_code")
        shared_codes[line] = str(code) if code else None

    draft: dict[int, dict] = {}
    integrity_reasons: list[str] = []

    for row in components:
        line = int(row["line"])
        weight = Decimal(row["weight_share"])
        bucket = _bea_line_bucket(history, line)
        indexes: dict[str, str] = {}
        price_series_code = None
        if bucket is not None:
            indexes = bucket.get("indexes") or {}
            price_series_code = bucket.get("price_series_code")

        last = _index_mom(indexes, anchor_period, prior_period)
        r2 = _index_mom(indexes, prior_period, prior2)
        r1 = _index_mom(indexes, prior2, prior3)
        geo = None
        if last is not None and r2 is not None and r1 is not None:
            geo = _geo_three_month(r1, r2, last)

        method = "integrity_blocked"
        reliability = "baseline"
        seasonal_status_output = "published_bea_sa_component"
        central: Decimal | None = None
        source_identity: dict | None = None
        assumption = _not_september_assumption(target_period)

        series_id = None
        input_basis: str | None = None
        if line not in IMPLICIT_LINES and row.get("policy") == "bls_sa_direct":
            series_id = line_to_series.get(line)
            if series_id is not None:
                observed_mom = _cpi_mom(cpi_points, series_id, target_period, anchor_period)
                if observed_mom is not None:
                    method = "observed_bls_sa"
                    reliability = "observed"
                    seasonal_status_output = "bls_sa"
                    central = observed_mom
                    assumption = _observed_assumption(target_period, anchor_period)
                    if corrected:
                        input_basis = "exact_index"
                    source_identity = _history_source_identity(
                        history,
                        period=anchor_period,
                        prior_period=prior_period,
                        indexes=indexes,
                    )

        if central is None and corrected and row.get("policy") == "bls_sa_direct":
            series_id = line_to_series.get(line)
            if series_id is not None and rounded_sa_moms and series_id in rounded_sa_moms:
                method = "observed_bls_sa_rounded"
                reliability = "observed"
                seasonal_status_output = "bls_sa"
                central = Decimal(str(rounded_sa_moms[series_id]))
                input_basis = "approximate_rounded_mom"
                assumption = _rounded_sa_assumption(target_period)

        if central is None and corrected:
            admit_info = nsa_admitted.get(line)
            if (
                admit_info
                and admit_info.get("admitted")
                and row.get("policy") != "bls_sa_direct"
            ):
                series_id = str(admit_info["series_id"])
                observed_nsa = _cpi_mom(cpi_points, series_id, target_period, anchor_period)
                if observed_nsa is not None:
                    method = "observed_bls_nsa_direct"
                    reliability = "observed"
                    seasonal_status_output = "bls_nsa_direct"
                    central = observed_nsa
                    input_basis = "exact_index"
                    assumption = _nsa_exact_assumption(target_period, anchor_period)
                elif nsa_target_moms_by_line and line in nsa_target_moms_by_line:
                    method = "observed_bls_nsa_direct_rounded"
                    reliability = "observed"
                    seasonal_status_output = "bls_nsa_direct"
                    central = Decimal(str(nsa_target_moms_by_line[line]))
                    input_basis = "approximate_rounded_mom"
                    assumption = _rounded_nsa_assumption(target_period)

        if (central is None and corrected and forecast_policy and target_period >= "2026-11"
                and line not in IMPLICIT_LINES and line not in line_to_series
                and nsa_admitted.get(line, {}).get("reason") != "duplicate_series"):
            alias = verified_alias(row, indexes, cpi_points, target_period)
            if alias:
                series_id, central = alias
                seasonal_status_output = "bls_sa" if series_id.startswith("CUSR") else "bls_nsa_direct"
                method = "observed_" + seasonal_status_output
                reliability = "observed"
                input_basis = "exact_index"
                source_identity = {"series_id": series_id, "identity_months": [prior_period, anchor_period]}
                assumption = f"{series_id} exact CPI indexes, verified against two prior BEA changes."

        if central is None and corrected and forecast_policy and target_period >= "2026-11" and line == 285:
            from scripts.core_pce_release.reviewed_inputs import matches, two_leg

            blend = two_leg(line, indexes, cpi_points, target_period) if matches(row) else None
            if blend is not None:
                central, source_identity = blend
                method = "wireless_blend_24m"
                reliability = "transformed"
                seasonal_status_output = "modeled_nsa_composite"
                source_identity["period"] = target_period
                assumption = "Wireless service and smartphones, estimated shares from prior BEA changes."

        if central is None:
            if last is not None:
                method = "baseline_last_published_mom"
                reliability = "carried"
                central = last
                source_identity = _history_source_identity(
                    history,
                    period=anchor_period,
                    prior_period=prior_period,
                    indexes=indexes,
                )
            else:
                parent_mom, parent_identity = _parent_baseline_mom(row, history, anchor_period, prior_period)
                if parent_mom is not None:
                    method = "parent_category_baseline"
                    reliability = "carried"
                    central = parent_mom
                    source_identity = parent_identity
                else:
                    integrity_reasons.append(f"no_history:line_{line}")

        assert central is not None
        mom_percent_s = _mom_string(central)

        entry = {
            "line": line,
            "name": row["name"],
            "weight_share": _fmt(weight),
            "bea_series_code": row.get("bea_series_code"),
            "method": method,
            "method_version": METHOD_VERSION,
            "mom_percent": mom_percent_s,
            "seasonal_status_output": seasonal_status_output,
            "source_identity": source_identity,
            "assumption": assumption,
            "reliability": reliability,
            "shared_driver_group": shared_codes.get(line),
            "replaced_by_observation": False,
            "price_series_code": price_series_code,
            "_weight": weight,
            "_last": last,
            "_geo": geo,
            "_central_dec": central,
        }
        if corrected and forecast_policy and target_period >= "2026-11" and method.startswith("observed_bls"):
            entry["source_identity"] = {**(source_identity or {}), "series_id": series_id, "target": target_period}
            if input_basis == "exact_index":
                entry["source_identity"]["levels"] = [
                    cpi_points[series_id][anchor_period], cpi_points[series_id][target_period]
                ]
        if method == "wireless_blend_24m":
            entry["input_status"] = "transformed"
        if corrected and input_basis is not None:
            entry["input_basis"] = input_basis
        draft[line] = entry

    components_by_line = {int(row["line"]): row for row in components}
    apply_policy = corrected and forecast_policy is not None
    if apply_policy:
        from scripts.core_pce_release.forecast_policy import (
            rule_for_component,
            POLICY_VERSION,
            population_for_source_family,
            predict_full_window,
            prior_mom_count,
            build_group_contributions,
            forecast_policy_summary,
        )

        if forecast_policy != POLICY_VERSION:
            raise ValueError(f"unknown forecast_policy: {forecast_policy}")

        for line, entry in draft.items():
            if line in OFFSET_PRIMARY:
                continue
            method = str(entry.get("method", ""))
            if method.startswith("observed_bls"):
                continue
            if entry.get("reliability") != "carried":
                continue
            component = components_by_line[line]
            population = population_for_source_family(component.get("source_family"))
            rule = rule_for_component(component)
            carry_mom = entry["_central_dec"]
            if rule == "last_published_mom":
                if population == "cpi_acquisition_gap":
                    entry["input_status"] = "carried_acquisition_gap"
                elif population == "mixed_composite":
                    entry["input_status"] = "carried_insufficient_evidence"
                continue
            bucket = _bea_line_bucket(history, line)
            indexes = (bucket or {}).get("indexes") or {}
            if population == "mixed_composite" and not all(
                positive(indexes.get(shift_month(target_period, -k))) for k in range(1, 14)
            ):
                entry["input_status"] = "carried_insufficient_history"
                continue
            predicted = predict_full_window(indexes, target_period=target_period, rule=rule)
            if predicted is None:
                entry["input_status"] = "carried_insufficient_history"
                continue
            entry["carry_mom_percent"] = _mom_string(carry_mom)
            entry["forecast_rule"] = rule
            if population == "mixed_composite":
                entry["assumption"] = f"{rule} of prior BEA changes, pending complete source legs."
            entry["forecast_prior_mom_count"] = prior_mom_count(indexes, target_period=target_period)
            entry["input_status"] = "forecast"
            entry["method"] = f"forecast_{rule}"
            entry["_central_dec"] = predicted
            entry["mom_percent"] = _mom_string(predicted)

    for offset_line, primary_line in OFFSET_PRIMARY.items():
        if offset_line not in draft or primary_line not in draft:
            continue
        primary = draft[primary_line]
        off = draft[offset_line]
        off["method"] = primary["method"]
        off["reliability"] = primary["reliability"]
        off["seasonal_status_output"] = primary["seasonal_status_output"]
        off["mom_percent"] = primary["mom_percent"]
        off["assumption"] = primary["assumption"]
        off["source_identity"] = primary["source_identity"]
        off["_central_dec"] = primary["_central_dec"]
        off["_last"] = primary["_last"]
        off["_geo"] = primary["_geo"]
        if apply_policy:
            _copy_forecast_metadata(primary, off)

    carry_only_comparator_sum: Decimal | None = None
    if apply_policy:
        carry_only_comparator_sum = Decimal(0)
        for entry in draft.values():
            weight = entry["_weight"]
            if entry.get("input_status") == "forecast" and entry.get("carry_mom_percent"):
                carry_only_comparator_sum += weight * Decimal(entry["carry_mom_percent"])
            else:
                carry_only_comparator_sum += weight * entry["_central_dec"]

    for line, entry in draft.items():
        if line in OFFSET_PRIMARY:
            continue
        weight = entry["_weight"]
        if entry.get("input_status") in {"forecast", "transformed"}:
            reference = entry.get("carry_mom_percent") or entry["_last"] or Decimal(0)
            candidates = [entry["_central_dec"], Decimal(reference)]
            if entry["_geo"] is not None:
                candidates.append(entry["_geo"])
            low_mom, high_mom = min(candidates), max(candidates)
            if weight < 0:
                low_mom, high_mom = high_mom, low_mom
        elif entry["method"] in {
            "observed_bls_sa",
            "observed_bls_nsa_direct",
        }:
            mom = entry["_central_dec"]
            low_mom = high_mom = mom
        elif entry["method"] in {
            "observed_bls_sa_rounded",
            "observed_bls_nsa_direct_rounded",
        }:
            mom = entry["_central_dec"]
            low_mom = mom - _ROUNDING_BOUND_PP
            high_mom = mom + _ROUNDING_BOUND_PP
        elif entry["_last"] is not None and entry["_geo"] is not None:
            last = entry["_last"]
            geo = entry["_geo"]
            contrib_last = weight * last
            contrib_geo = weight * geo
            if contrib_last <= contrib_geo:
                low_mom, high_mom = last, geo
            else:
                low_mom, high_mom = geo, last
        else:
            mom = entry["_central_dec"]
            low_mom = high_mom = mom
        entry["low_mom_percent"] = _mom_string(low_mom)
        entry["high_mom_percent"] = _mom_string(high_mom)
        entry["contribution_percent"] = _fmt(weight * entry["_central_dec"])

    for offset_line, primary_line in OFFSET_PRIMARY.items():
        if offset_line not in draft or primary_line not in draft:
            continue
        primary = draft[primary_line]
        off = draft[offset_line]
        off["low_mom_percent"] = primary["low_mom_percent"]
        off["high_mom_percent"] = primary["high_mom_percent"]
        off["contribution_percent"] = _fmt(off["_weight"] * off["_central_dec"])

    rows: list[dict] = []
    reliability_abs_weight = {key: Decimal(0) for key in RELIABILITY_KEYS}
    central_sum = Decimal(0)
    low_sum = Decimal(0)
    high_sum = Decimal(0)

    for row in components:
        line = int(row["line"])
        entry = draft[line]
        reliability_abs_weight[entry["reliability"]] += abs(entry["_weight"])
        central_sum += entry["_weight"] * entry["_central_dec"]
        low_sum += entry["_weight"] * Decimal(entry["low_mom_percent"])
        high_sum += entry["_weight"] * Decimal(entry["high_mom_percent"])
        clean = {key: value for key, value in entry.items() if not key.startswith("_")}
        rows.append(clean)

    blocked = bool(integrity_reasons)
    result = {
        "method_version": METHOD_VERSION,
        "rows": rows,
        "central_mom_percent": _fmt(central_sum),
        "low_mom_percent": _fmt(low_sum),
        "high_mom_percent": _fmt(high_sum),
        "reliability_abs_weight": {key: _fmt(reliability_abs_weight[key]) for key in RELIABILITY_KEYS},
        "integrity": {"blocked": blocked, "reasons": integrity_reasons},
    }
    if corrected:
        coverage_keys = list(_COVERAGE_KEYS)
        if apply_policy:
            coverage_keys = list(_COVERAGE_KEYS) + ["forecast"]
        coverage_signed = {key: Decimal(0) for key in coverage_keys}
        coverage_counts = {key: 0 for key in coverage_keys}
        rounding_sensitivity = Decimal(0)
        for entry in draft.values():
            bucket = _METHOD_COVERAGE.get(entry["method"])
            if bucket is not None:
                coverage_signed[bucket] += entry["_weight"]
                coverage_counts[bucket] += 1
                if entry.get("input_basis") == "approximate_rounded_mom":
                    rounding_sensitivity += abs(entry["_weight"]) * _ROUNDING_BOUND_PP
            elif apply_policy and entry.get("input_status") == "forecast":
                coverage_signed["forecast"] += entry["_weight"]
                coverage_counts["forecast"] += 1
            elif entry["reliability"] == "carried":
                coverage_signed["carried"] += entry["_weight"]
                coverage_counts["carried"] += 1
        result["source_coverage"] = {
            "signed_weight": {key: _fmt(coverage_signed[key]) for key in coverage_keys},
            "line_counts": coverage_counts,
        }
        result["rounding_sensitivity_abs_pp"] = _fmt(rounding_sensitivity)
    if apply_policy:
        from scripts.core_pce_release.reviewed_inputs import freeze_inputs

        result["review_inputs"] = freeze_inputs(history, cpi_points, target_period)
        result["forecast_policy"] = forecast_policy_summary(draft, components_by_line)
        result["group_contributions"] = build_group_contributions(draft, components_by_line)
        if carry_only_comparator_sum is not None:
            result["carry_only_comparator_mom_percent"] = _fmt(carry_only_comparator_sum)
    return result
