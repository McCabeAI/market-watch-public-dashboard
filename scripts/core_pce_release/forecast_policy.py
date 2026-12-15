"""Frozen unavailable-input forecast policy (not real-time BEA validation)."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path

from scripts.core_pce_release.component_forecast import (
    group_for_component,
    mom_series_from_indexes,
    predict_carried_mom,
)
from scripts.core_pce_release.snapshot import REPO_ROOT

BASE_POLICY_VERSION = "unavailable_input_forecast_v1"
POLICY_VERSION = "unavailable_input_forecast_v3"
FROZEN_RULES = {
    "ppi_pending": "robust_median_36",
    "implicit_and_other": "trailing_median_12",
    "mixed_composite": "last_published_mom",
    "cpi_acquisition_gap": "last_published_mom",
}
FULL_WINDOW = {"robust_median_36": 36, "trailing_median_12": 12, "trailing_mean_12": 12}
MIXED_RULES = {"eci_cost": "trailing_mean_12", "wireless": "trailing_median_12"}
CARRY_REFERENCE_RELEASES = frozenset({"2026-11"})
NOVEMBER_2026_CARRY_ONLY_COMPARATOR_MOM = Decimal("0.1624811522629703612679170135")

WORKBOOK_SHA256 = "a72e24ff67513b77fec38fcb1ce947e8b65c9f79d7d9c8fb81c95621ae84b4e3"
WORKBOOK_URL = "https://apps.bea.gov/national/Release/XLS/Underlying/Section2All_xls.xlsx"
WORKBOOK_PUBLISHED = "November 25, 2026"
RESEARCH_FIXTURE = (
    REPO_ROOT / "tests" / "core_pce_release" / "fixtures" / "unavailable_input_forecast_research.json"
)
HISTORY_FIXTURE = (
    REPO_ROOT / "tests" / "core_pce_release" / "fixtures" / "unavailable_input_forecast_history.json"
)

_REJECTED_REASONS = {
    "cpi_acquisition_gap": (
        "Fixed November unmatched CPI cohort mechanically beat carry, but eligibility cannot be "
        "November line numbers. All-structural CPI trailing_median_12 fails the 10% bar with ~3bp negative bias."
    ),
    "mixed_composite": (
        "Across all mixed lines, trailing_mean_12 improved holdout aggregate MAE by only 5.2% and was "
        "worse than carry on the first 12 holdout months."
    ),
}


def population_for_source_family(family: str | None) -> str:
    token = (family or "MISSING").upper()
    if token in {"PPI", "PPI_COMPOSITE"}:
        return "ppi_pending"
    if token == "MIXED":
        return "mixed_composite"
    if token == "CPI":
        return "cpi_acquisition_gap"
    if token in {"IMPLICIT", "BEA_OTHER", "OTHER", "MISSING", "POINTER"}:
        return "implicit_and_other"
    return "implicit_and_other"


def rule_for_component(component: dict) -> str:
    family = component.get("source_family")
    source = component.get("source_text") or ""
    if family == "MIXED":
        if source.startswith("BEA input cost index.") and "BLS ECI data" in source:
            return MIXED_RULES["eci_cost"]
        if (component.get("nipa_code") == "DCELRC"
                and source == "Fixed weighted average of CPI Wireless telephone services and CPI Smartphones"):
            return MIXED_RULES["wireless"]
    return FROZEN_RULES[population_for_source_family(family)]


def _decimal_map(indexes: dict[str, str]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for period, value in indexes.items():
        try:
            out[period] = Decimal(str(value))
        except Exception:
            continue
    return out


def prior_mom_count(indexes: dict[str, str], *, target_period: str) -> int:
    dec = _decimal_map(indexes)
    moms = mom_series_from_indexes(dec)
    return sum(1 for period in moms if period < target_period)


def predict_full_window(
    indexes: dict[str, str],
    *,
    target_period: str,
    rule: str,
) -> Decimal | None:
    """Predict using predict_carried_mom only when the full frozen window of prior MoMs exists."""
    window = FULL_WINDOW.get(rule)
    if window is None:
        return None
    if prior_mom_count(indexes, target_period=target_period) < window:
        return None
    dec = _decimal_map(indexes)
    return predict_carried_mom(dec, target_period=target_period, rule=rule)


def policy_metadata() -> dict:
    return {
        "version": POLICY_VERSION,
        "rules": dict(FROZEN_RULES),
        "mixed_overrides": dict(MIXED_RULES),
        "observed_leg_priority": "wireless and labs 24m blend, software 12m residual",
        "seasonal_rule": "median same-calendar-month BEA/BLS relative over 3 prior years",
        "evaluation_reused_for_selection": True,
        "rejected": dict(_REJECTED_REASONS),
        "vintage_label": "latest_vintage_proxy_not_realtime",
        "workbook_sha256": WORKBOOK_SHA256,
        "workbook_url": WORKBOOK_URL,
        "workbook_published": WORKBOOK_PUBLISHED,
        "selection": ["2016-01", "2024-10"],
        "holdout": ["2024-11", "2026-10"],
        "not_official_pce": True,
        "not_realtime_validation": True,
        "weight_rule": (
            "Latest calendar quarter whose end month is on or before the anchor (target minus one); "
            "revised expenditure weights, not target-quarter or real-time vintages."
        ),
    }


def overlay_forecast_history(history: dict, fixture: dict) -> dict:
    merged = copy.deepcopy(history)
    for line_key, row in (fixture.get("lines") or {}).items():
        bucket = merged.setdefault("lines", {}).setdefault(str(line_key), {})
        bucket_indexes = bucket.setdefault("indexes", {})
        bucket_indexes.update(row.get("indexes") or {})
    return merged


def load_forecast_history_fixture(path: Path | None = None) -> dict:
    target = path or HISTORY_FIXTURE
    return json.loads(target.read_text(encoding="utf-8"))


def november_policy_estimate(
    components: list[dict],
    history: dict,
    cpi_points: dict,
    registry: dict,
    *,
    target_period: str,
    anchor_period: str,
    history_fixture: dict | None = None,
    **build_kwargs,
) -> Decimal:
    from scripts.core_pce_release.prepare_model import build_baseline

    fixture = history_fixture or load_forecast_history_fixture()
    merged_history = overlay_forecast_history(history, fixture)
    baseline = build_baseline(
        components,
        merged_history,
        cpi_points,
        registry,
        target_period=target_period,
        anchor_period=anchor_period,
        forecast_policy=POLICY_VERSION,
        **build_kwargs,
    )
    return Decimal(baseline["central_mom_percent"])


def build_group_contributions(
    draft: dict[int, dict],
    components_by_line: dict[int, dict],
) -> dict[str, dict[str, str]]:
    from scripts.core_pce_release.component_forecast import GROUP_NAMES

    empty = lambda: {"signed_contribution": Decimal(0), "abs_weight": Decimal(0)}
    groups: dict[str, dict[str, dict]] = {
        name: {
            "observed": empty(),
            "forecast": empty(),
            "carried": empty(),
            "proxy": empty(),
            "transformed": empty(),
        }
        for name in GROUP_NAMES
    }

    for line, entry in draft.items():
        component = components_by_line.get(line)
        if component is None:
            continue
        group_name = group_for_component(str(component["name"]), component.get("source_text"))
        if group_name not in groups:
            continue
        weight = entry["_weight"]
        mom = entry["_central_dec"]
        contrib = weight * mom
        method = str(entry.get("method", ""))
        if method.startswith("observed_bls"):
            bucket = groups[group_name]["observed"]
        elif entry.get("input_status") == "forecast":
            bucket = groups[group_name]["forecast"]
        elif method == "source_news_bridge" or entry.get("reliability") == "transformed":
            bucket = groups[group_name]["transformed"]
        elif method == "current_raw_proxy_not_bea_sa" or entry.get("reliability") == "proxy":
            bucket = groups[group_name]["proxy"]
        elif entry.get("input_status") == "proxy":
            bucket = groups[group_name]["proxy"]
        elif entry.get("input_status") == "transformed":
            bucket = groups[group_name]["transformed"]
        elif entry.get("reliability") == "carried":
            bucket = groups[group_name]["carried"]
        else:
            continue
        bucket["signed_contribution"] += contrib
        bucket["abs_weight"] += abs(weight)

    def _fmt_block(block: dict) -> dict[str, str]:
        return {
            "signed_contribution": format(block["signed_contribution"], "f"),
            "abs_weight": format(block["abs_weight"], "f"),
        }

    return {name: {key: _fmt_block(block[key]) for key in block} for name, block in groups.items()}


def forecast_policy_summary(draft: dict[int, dict], components_by_line: dict[int, dict]) -> dict:
    meta = policy_metadata()
    populations: dict[str, dict] = {}
    for pop in FROZEN_RULES:
        populations[pop] = {
            "lines": 0,
            "forecast_lines": 0,
            "carried_lines": 0,
            "forecast_signed_weight": Decimal(0),
            "carried_signed_weight": Decimal(0),
        }

    forecast_signed = Decimal(0)
    carried_signed = Decimal(0)
    for line, entry in draft.items():
        component = components_by_line.get(line)
        if component is None:
            continue
        pop = population_for_source_family(component.get("source_family"))
        if pop not in populations:
            continue
        populations[pop]["lines"] += 1
        weight = entry["_weight"]
        if entry.get("input_status") == "forecast":
            populations[pop]["forecast_lines"] += 1
            populations[pop]["forecast_signed_weight"] += weight
            forecast_signed += weight
        elif entry.get("reliability") == "carried" and not str(entry.get("method", "")).startswith("observed_bls"):
            populations[pop]["carried_lines"] += 1
            populations[pop]["carried_signed_weight"] += weight
            carried_signed += weight

    def _pop_out(data: dict) -> dict:
        return {
            "lines": data["lines"],
            "forecast_lines": data["forecast_lines"],
            "carried_lines": data["carried_lines"],
            "forecast_signed_weight": format(data["forecast_signed_weight"], "f"),
            "carried_signed_weight": format(data["carried_signed_weight"], "f"),
        }

    meta["populations"] = {key: _pop_out(val) for key, val in populations.items()}
    meta["forecast_signed_weight"] = format(forecast_signed, "f")
    meta["carried_signed_weight"] = format(carried_signed, "f")
    return meta
