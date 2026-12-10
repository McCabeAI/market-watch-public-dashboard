"""Component MoM carry-rule research (not wired into prepare_model).

Latest-vintage BEA history backtests only — not real-time forecast skill.
"""

from __future__ import annotations

import json
import os
import statistics
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]

RULE_LAST_PUBLISHED = "last_published_mom"
RULE_SIBLING_LAST = "sibling_last_mom"

TRAILING_MEAN_RULES = tuple(f"trailing_mean_{w}" for w in (3, 6, 12))
TRAILING_MEDIAN_RULES = tuple(f"trailing_median_{w}" for w in (3, 6, 12))
RULE_ROBUST_MEDIAN_36 = "robust_median_36"
RULE_SEASONAL_YOY = "seasonal_same_month_prior_year"

ALL_RULES: tuple[str, ...] = (
    RULE_LAST_PUBLISHED,
    *TRAILING_MEAN_RULES,
    *TRAILING_MEDIAN_RULES,
    RULE_ROBUST_MEDIAN_36,
    RULE_SEASONAL_YOY,
    RULE_SIBLING_LAST,
)

# Pre-specified candidate set for official-history rule selection (no per-line tuning).
CANDIDATE_RULES: tuple[str, ...] = (
    RULE_LAST_PUBLISHED,
    *TRAILING_MEAN_RULES,
    *TRAILING_MEDIAN_RULES,
    RULE_ROBUST_MEDIAN_36,
)

MIN_MONTHLY_HISTORY_MONTHS = 60
OFFICIAL_HOLDOUT_MONTHS = 3
AGGREGATE_HOLDOUT_IMPROVEMENT_FRAC = Decimal("0.10")
MAX_HOLDOUT_GROUPS_WORSE_THAN_CARRY = 2
MIN_ROBUST_MEDIAN_PRIOR_MONTHS = 12
DEFAULT_OFFICIAL_WORKBOOK = Path("/tmp/Section2All_xls.xlsx")
OFFICIAL_WORKBOOK_SUMMARY_FIXTURE = (
    REPO_ROOT
    / "tests"
    / "core_pce_release"
    / "fixtures"
    / "bea_workbook_research_summary.json"
)

GROUP_NAMES: tuple[str, ...] = (
    "goods",
    "housing",
    "health",
    "transport",
    "recreation",
    "food_services",
    "finance_insurance",
    "nonprofit",
    "other_services",
)

EXPANDING_LAST_TARGET = "2026-09"
HOLDOUT_TARGET = "2026-10"
MIN_PRIOR_MONTHS_TO_START = 12
# A non-carry rule is eligible only after a long out-of-sample window.
# The November fixture has 16 index months (2025-07 through 2026-10), which
# yields three expanding targets and one holdout month. That is not enough.
MIN_EXPANDING_TARGETS = 12
MIN_HOLDOUT_TARGETS = 3
LIFT_THRESHOLD_PP = Decimal("0.02")
GROUP_HOLDOUT_TOLERANCE_PP = Decimal("0.05")
MIN_GROUP_WEIGHT_SHARE = Decimal("0.05")

NOVEMBER_FIXTURE_ZIP = (
    REPO_ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
)

# Explicit sibling buckets (override first-token grouping when BEA lines share a driver).
EXPLICIT_SIBLING_GROUP: dict[int, str] = {
    7: "new_domestic_autos",
    8: "new_foreign_autos",
    10: "new_domestic_light_trucks",
    11: "new_foreign_light_trucks",
}

_selection_cache: str | None = None
_eval_cache: dict[str, Any] | None = None
_official_eval_cache: dict[str, Any] | None = None


def shift_month(period: str, delta: int) -> str:
    year_text, month_text = period.split("-")
    index = int(year_text) * 12 + (int(month_text) - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def mom_percent(level_t: Decimal, level_prior: Decimal) -> Decimal:
    return (level_t / level_prior - 1) * Decimal(100)


def _decimal_map(indexes: dict[str, str]) -> dict[str, Decimal]:
    return {period: Decimal(str(value)) for period, value in indexes.items()}


def mom_series_from_indexes(indexes: dict[str, Decimal]) -> dict[str, Decimal]:
    moms: dict[str, Decimal] = {}
    for period in sorted(indexes):
        prior = shift_month(period, -1)
        if prior in indexes:
            moms[period] = mom_percent(indexes[period], indexes[prior])
    return moms


def group_for_component(name: str, source_text: str | None) -> str:
    """Assign each core-PCE line to exactly one reporting group."""
    text = f"{name} {(source_text or '')}".lower()
    n = name.lower()

    if "nonprofit" in n:
        return "nonprofit"
    if any(
        k in n
        for k in (
            "hospital",
            "nursing home",
            "physician",
            "dental",
            "medical",
            "health care",
            "home health",
            "outpatient",
            "prescription drug",
            "nonprescription drug",
            "therapeutic medical",
            "corrective eyeglasses",
            "medical laboratories",
            "medical products",
            "medical care",
        )
    ):
        return "health"
    if any(
        k in n
        for k in (
            "air transportation",
            "railway",
            "intercity bus",
            "taxicab",
            "ride sharing",
            "mass transit",
            "road transportation",
            "water transportation",
            "motor vehicle maintenance",
            "motor vehicle rental",
            "auto leasing",
            "truck leasing",
            "parking",
            "toll",
            "passenger fare",
            "motor vehicle and other transportation insurance",
            "employee reimbursement",
        )
    ):
        return "transport"
    if any(
        k in n
        for k in (
            "rent",
            "owner-occupied",
            "tenant-occupied",
            "group housing",
            "farm dwellings",
            "mobile home",
            "landlord",
            "hotels and motels",
            "housing at school",
            "lodging",
            "water supply",
            "sewage",
            "garbage",
            "trash collection",
        )
    ):
        return "housing"
    if any(
        k in n
        for k in (
            "meal",
            "lunch",
            "eating place",
            "drinking place",
            "food supplied",
            "alcohol in purchased",
            "limited service",
        )
    ):
        return "food_services"
    if any(
        k in n
        for k in (
            "insurance",
            "bank",
            "pension",
            "financial",
            "brokerage",
            "equit",
            "mutual fund",
            "trust,",
            "portfolio management",
            "investment advice",
            "workers' compensation",
            "income loss",
            "commission",
            "dealer transaction",
        )
    ):
        return "finance_insurance"
    if any(
        k in n
        for k in (
            "amusement",
            "motion picture",
            "live entertainment",
            "spectator sport",
            "museum",
            "library",
            "casino",
            "lotter",
            "pari-mutuel",
            "recreation service",
            "recreational book",
            "package tour",
            "membership club",
            "participant sport",
            "cable,",
            "satellite",
            "television service",
            "video stream",
            "audio stream",
            "radio service",
            "photo process",
            "photo studio",
            "veterinary",
            "pet service",
            "gambling",
            "campground",
        )
    ):
        return "recreation"
    if any(
        k in n
        for k in (
            "auto",
            "truck",
            "vehicle",
            "tire",
            "furniture",
            "appliance",
            "carpet",
            "floor cover",
            "window cover",
            "clock",
            "lamp",
            "lighting",
            "dish",
            "cookware",
            "tool",
            "hardware",
            "outdoor equipment",
            "television",
            "video equipment",
            "audio equipment",
            "disc",
            "tape",
            "download",
            "photographic equipment",
            "computer",
            "software",
            "calculator",
            "typewriter",
            "sporting equipment",
            "motorcycle",
            "bicycle",
            "boat",
            "aircraft",
            "recreational vehicle",
            "musical instrument",
            "jewelry",
            "watch",
            "clothing",
            "apparel",
            "footwear",
            "shoe",
            "drug",
            "toy",
            "game",
            "pet and",
            "flower",
            "seed",
            "potted",
            "film and photographic suppl",
            "household clean",
            "household paper",
            "linen",
            "sewing",
            "miscellaneous household product",
            "tobacco",
            "newspaper",
            "periodical",
            "stationery",
            "cosmetic",
            "perfume",
            "hair, dental",
            "personal care product",
            "electric appliances for personal",
            "luggage",
            "telephone and related communication equipment",
            "accessories and parts",
            "used ",
            "margin",
            "commodities",
        )
    ):
        return "goods"
    if "implicit" in (source_text or "").lower():
        return "other_services"
    return "other_services"


def sibling_group_key(line: int, name: str) -> str:
    if line in EXPLICIT_SIBLING_GROUP:
        return EXPLICIT_SIBLING_GROUP[line]
    token = name.split()[0].lower().rstrip(",")
    return token


def load_research_payload(repo_root: Path | None = None) -> tuple[dict, dict]:
    """Read the frozen packet from the zip. Does not write a cache into the repo."""
    root = repo_root or REPO_ROOT
    zpath = root / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
    with zipfile.ZipFile(zpath) as zf:
        history = json.loads(zf.read("cpi_packet/snapshot/bea_component_history.json"))
        components = json.loads(zf.read("cpi_packet/snapshot/components.json"))
    return history, components


def official_workbook_path() -> Path | None:
    """Optional on-disk BEA workbook used for long-history research only."""
    override = os.environ.get("BEA_OFFICIAL_WORKBOOK_PATH")
    candidates = [Path(override)] if override else []
    candidates.append(DEFAULT_OFFICIAL_WORKBOOK)
    for path in candidates:
        if path.is_file():
            return path
    return None


def _quarter_key(quarter: str) -> int:
    year_text, quarter_text = quarter.split("Q")
    return int(year_text) * 4 + int(quarter_text)


def calendar_quarter_for_month(period: str) -> str:
    year_text, month_text = period.split("-")
    quarter_index = (int(month_text) - 1) // 3 + 1
    return f"{year_text}Q{quarter_index}"


def is_cpi_source_row(component_row: dict) -> bool:
    if str(component_row.get("source_family", "")).upper() == "CPI":
        return True
    text = str(component_row.get("source_text", "")).lower()
    return "consumer price index" in text


def forecast_population_lines(repo_root: Path | None = None) -> dict[str, set[int]]:
    """November corrected admission: CPI-carried vs other forecast lines (fixed membership)."""
    from scripts.core_pce_release.acquire import load_registry
    from scripts.core_pce_release.cpi_fallback import (
        attach_sa_series_ids,
        parse_bls_table2_fixture_rows,
        parse_official_bls_percent_table,
    )
    from scripts.core_pce_release.prepare_model import build_baseline
    from scripts.core_pce_release.source_treatment import release_observation_maps

    root = repo_root or REPO_ROOT
    research_path = root / "tests" / "core_pce_release" / "fixtures" / "november_2026_release_research.json"
    research = json.loads(research_path.read_text(encoding="utf-8"))
    fixture_zip = root / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
    with zipfile.ZipFile(fixture_zip) as zf:
        components = json.loads(zf.read("cpi_packet/snapshot/components.json"))["components"]
        history = json.loads(zf.read("cpi_packet/snapshot/bea_component_history.json"))
        cache = json.loads(zf.read("cpi_packet/cpi_cache.json"))

    registry = load_registry()
    nsa_table = parse_bls_table2_fixture_rows(research["raw_bls_table2_rows"], release="2026-11")
    labels = {
        str(row["series_id"]): str(row.get("item_name") or row["series_id"])
        for row in registry.get("verified") or []
        if row.get("source_family") == "CPI"
    }
    sa_lines = [
        f"placeholder | 1 | 1 | 1 | 1 | 1 | {mom}"
        for mom in research["missing_sa_series_rounded_nov_mom_percent"].values()
    ]
    sa_table = parse_official_bls_percent_table("\n".join(sa_lines), release="2026-11", seasonal_basis="SA")
    attach_sa_series_ids(sa_table, labels)
    maps = release_observation_maps(
        components,
        registry,
        cache["points"],
        "2026-11",
        sa_table=sa_table,
        nsa_table=nsa_table,
        rounded_sa_overrides={
            str(key): str(value) for key, value in research["missing_sa_series_rounded_nov_mom_percent"].items()
        },
    )
    baseline = build_baseline(
        components,
        history,
        cache["points"],
        registry,
        target_period="2026-11",
        anchor_period="2026-10",
        admission=maps["admission"],
        rounded_sa_moms=maps["rounded_sa_moms"],
        nsa_identity_moms_by_line=maps["nsa_identity_moms_by_line"],
        nsa_target_moms_by_line=maps["nsa_target_moms_by_line"],
    )
    by_line_component = {int(row["line"]): row for row in components}
    cpi_carried: set[int] = set()
    non_cpi_forecast: set[int] = set()
    for row in baseline["rows"]:
        line = int(row["line"])
        if str(row.get("method", "")).startswith("observed_bls"):
            continue
        component = by_line_component[line]
        if is_cpi_source_row(component):
            cpi_carried.add(line)
        else:
            non_cpi_forecast.add(line)
    return {
        "cpi_carried": cpi_carried,
        "non_cpi_forecast": non_cpi_forecast,
    }


def build_history_from_workbook(
    parsed_workbook: dict,
    *,
    component_lines: set[int],
    max_period: str | None = None,
) -> dict:
    """History dict for workbook scoring; does not apply packet truncation."""
    line_payload: dict[str, dict] = {}
    periods: set[str] = set()
    for line in sorted(component_lines):
        monthly_row = parsed_workbook.get("monthly", {}).get(line)
        if monthly_row is None:
            continue
        indexes = monthly_row["indexes"]
        if max_period is not None:
            indexes = {period: value for period, value in indexes.items() if period <= max_period}
        if not indexes:
            continue
        periods.update(indexes)
        line_payload[str(line)] = {
            "indexes": indexes,
            "price_series_code": monthly_row.get("series_code"),
        }
    included = sorted(periods)
    return {
        "schema": "bea_component_history_workbook",
        "included_periods": included,
        "lines": line_payload,
    }


def _expenditure_weight_map(
    *,
    population: set[int],
    target_period: str,
    quarterly: dict,
    frozen_weights: dict[int, Decimal],
    signs: dict[int, Decimal],
) -> tuple[dict[int, Decimal], str]:
    available_quarters = sorted(
        {
            quarter
            for line in population
            for quarter in (quarterly.get(line) or {}).get("quarters", {})
        },
        key=_quarter_key,
    )
    calendar_quarter = calendar_quarter_for_month(target_period)
    weight_label = f"calendar_quarter:{calendar_quarter}"
    chosen_quarter = calendar_quarter
    if chosen_quarter not in available_quarters:
        prior = [quarter for quarter in available_quarters if _quarter_key(quarter) <= _quarter_key(calendar_quarter)]
        if prior:
            chosen_quarter = prior[-1]
            weight_label = f"lagged_quarter:{chosen_quarter}"
        else:
            return {line: frozen_weights[line] for line in population}, "frozen_packet"

    raw: dict[int, Decimal] = {}
    for line in population:
        quarter_values = (quarterly.get(line) or {}).get("quarters", {})
        text = quarter_values.get(chosen_quarter)
        if text is None:
            raw[line] = frozen_weights[line]
            weight_label = f"mixed:{weight_label},frozen_packet_for_missing_lines"
        else:
            raw[line] = Decimal(str(text)) * signs.get(line, Decimal(1))

    total_abs_raw = sum(abs(value) for value in raw.values())
    if total_abs_raw == 0:
        return {line: frozen_weights[line] for line in population}, "frozen_packet"
    target_abs = sum(abs(frozen_weights[line]) for line in population)
    scale = target_abs / total_abs_raw
    return {line: raw[line] * scale for line in population}, weight_label


def _official_target_months(included_periods: list[str]) -> tuple[list[str], list[str]]:
    if len(included_periods) < MIN_MONTHLY_HISTORY_MONTHS:
        return [], []
    holdout = included_periods[-OFFICIAL_HOLDOUT_MONTHS:]
    selection_end = shift_month(holdout[0], -1)
    selection: list[str] = []
    for period in included_periods:
        if period > selection_end:
            continue
        prior_count = sum(1 for item in included_periods if item < period)
        if prior_count >= MIN_PRIOR_MONTHS_TO_START:
            selection.append(period)
    return selection, holdout


def _score_population_aggregate(
    *,
    rule: str,
    population: set[int],
    target_months: list[str],
    line_moms: dict[int, dict[str, Decimal]],
    line_indexes: dict[int, dict[str, Decimal]],
    weights_for_target: Callable[[str], tuple[dict[int, Decimal], str]],
    meta_by_line: dict[int, tuple[str, str]],
) -> dict[str, Any]:
    groups = {
        line: group_for_component(meta_by_line[line][0], meta_by_line[line][1]) for line in population
    }
    abs_aggregate_errors: list[Decimal] = []
    component_mae_num = Decimal(0)
    component_w_abs = Decimal(0)
    group_abs_aggregate: dict[str, list[Decimal]] = {name: [] for name in GROUP_NAMES}

    for target in target_months:
        weight_map, _ = weights_for_target(target)
        signed_total = Decimal(0)
        group_signed = {name: Decimal(0) for name in GROUP_NAMES}
        for line in population:
            moms = line_moms.get(line, {})
            if target not in moms:
                continue
            pred = predict_carried_mom(
                line_indexes[line],
                target_period=target,
                rule=rule,
                moms=moms,
            )
            if pred is None:
                continue
            realized = moms[target]
            weight = weight_map[line]
            err = pred - realized
            signed_total += weight * err
            component_mae_num += abs(weight) * abs(err)
            component_w_abs += abs(weight)
            group = groups[line]
            group_signed[group] += weight * err
        abs_aggregate_errors.append(abs(signed_total))
        for name in GROUP_NAMES:
            group_abs_aggregate[name].append(abs(group_signed[name]))

    def _mean(values: list[Decimal]) -> Decimal:
        if not values:
            return Decimal("NaN")
        return sum(values) / Decimal(len(values))

    return {
        "mean_abs_aggregate": _mean(abs_aggregate_errors),
        "component_mae": (component_mae_num / component_w_abs if component_w_abs else Decimal("NaN")),
        "group_mean_abs_aggregate": {name: _mean(group_abs_aggregate[name]) for name in GROUP_NAMES},
        "n_targets": len(target_months),
    }


def _score_population_with_group_fallback(
    *,
    global_rule: str,
    groups_using_carry: list[str],
    population: set[int],
    target_months: list[str],
    line_moms: dict[int, dict[str, Decimal]],
    line_indexes: dict[int, dict[str, Decimal]],
    weights_for_target: Callable[[str], tuple[dict[int, Decimal], str]],
    meta_by_line: dict[int, tuple[str, str]],
) -> dict[str, Any]:
    per_line_rule = {
        line: resolve_effective_rule_for_line(
            line,
            global_rule=global_rule,
            groups_using_carry=groups_using_carry,
            meta_by_line=meta_by_line,
        )
        for line in population
    }
    groups = {
        line: group_for_component(meta_by_line[line][0], meta_by_line[line][1]) for line in population
    }
    abs_aggregate_errors: list[Decimal] = []
    group_abs_aggregate: dict[str, list[Decimal]] = {name: [] for name in GROUP_NAMES}
    for target in target_months:
        weight_map, _ = weights_for_target(target)
        signed_total = Decimal(0)
        group_signed = {name: Decimal(0) for name in GROUP_NAMES}
        for line in population:
            line_mom_series = line_moms.get(line, {})
            if target not in line_mom_series:
                continue
            rule = per_line_rule[line]
            pred = predict_carried_mom(
                line_indexes[line],
                target_period=target,
                rule=rule,
                moms=line_mom_series,
            )
            if pred is None:
                continue
            err = pred - line_mom_series[target]
            weight = weight_map[line]
            signed_total += weight * err
            group = groups[line]
            group_signed[group] += weight * err
        abs_aggregate_errors.append(abs(signed_total))
        for name in GROUP_NAMES:
            group_abs_aggregate[name].append(abs(group_signed[name]))

    def _mean(values: list[Decimal]) -> Decimal:
        if not values:
            return Decimal("NaN")
        return sum(values) / Decimal(len(values))

    return {
        "mean_abs_aggregate": _mean(abs_aggregate_errors),
        "group_mean_abs_aggregate": {name: _mean(group_abs_aggregate[name]) for name in GROUP_NAMES},
    }


def _pick_official_rule(
    per_rule_scores: dict[str, dict[str, Any]],
    *,
    n_selection: int,
    n_holdout: int,
    n_index_months: int,
    mixed_holdout: dict[str, Any] | None = None,
) -> dict[str, Any]:
    leader = min(
        (
            (rule, per_rule_scores[rule]["selection"]["mean_abs_aggregate"])
            for rule in CANDIDATE_RULES
            if per_rule_scores[rule]["selection"]["mean_abs_aggregate"] == per_rule_scores[rule]["selection"]["mean_abs_aggregate"]
        ),
        key=lambda item: item[1],
        default=None,
    )
    research_leader = leader[0] if leader is not None else None
    if n_index_months < MIN_MONTHLY_HISTORY_MONTHS:
        return {
            "selected_rule": RULE_LAST_PUBLISHED,
            "non_carry_adopted": False,
            "research_leader": research_leader,
            "adoption_blocked_reason": (
                f"workbook_history_too_short: n_index_months={n_index_months} need {MIN_MONTHLY_HISTORY_MONTHS}"
            ),
        }
    if n_selection < MIN_EXPANDING_TARGETS or n_holdout < MIN_HOLDOUT_TARGETS:
        return {
            "selected_rule": RULE_LAST_PUBLISHED,
            "non_carry_adopted": False,
            "research_leader": research_leader,
            "adoption_blocked_reason": (
                "oos_sample_too_short: "
                f"selection_targets={n_selection} (need {MIN_EXPANDING_TARGETS}), "
                f"holdout_targets={n_holdout} (need {MIN_HOLDOUT_TARGETS}); "
                "latest-vintage proxy only, not a real-time vintage"
            ),
        }

    carry_holdout = per_rule_scores[RULE_LAST_PUBLISHED]["holdout"]["mean_abs_aggregate"]
    best_rule = min(
        CANDIDATE_RULES,
        key=lambda rule: per_rule_scores[rule]["selection"]["mean_abs_aggregate"],
    )
    global_rule = best_rule

    groups_using_carry: list[str] = []
    for group_name in GROUP_NAMES:
        rule_group = per_rule_scores[global_rule]["selection"]["group_mean_abs_aggregate"][group_name]
        carry_group = per_rule_scores[RULE_LAST_PUBLISHED]["selection"]["group_mean_abs_aggregate"][group_name]
        if rule_group > carry_group:
            groups_using_carry.append(group_name)

    chosen_holdout = per_rule_scores[global_rule]["holdout"]["mean_abs_aggregate"]
    holdout_group_scores = per_rule_scores[global_rule]["holdout"]["group_mean_abs_aggregate"]
    if mixed_holdout is not None:
        chosen_holdout = mixed_holdout["mean_abs_aggregate"]
        holdout_group_scores = mixed_holdout["group_mean_abs_aggregate"]
    if global_rule == RULE_LAST_PUBLISHED:
        return {
            "selected_rule": RULE_LAST_PUBLISHED,
            "non_carry_adopted": False,
            "research_leader": research_leader,
            "adoption_blocked_reason": "carry_wins_selection_aggregate",
            "global_rule": RULE_LAST_PUBLISHED,
            "groups_using_carry": groups_using_carry,
        }

    if carry_holdout == 0:
        improvement_frac = Decimal(0)
    else:
        improvement_frac = (carry_holdout - chosen_holdout) / carry_holdout

    holdout_groups_worse = 0
    for group_name in GROUP_NAMES:
        rule_group = holdout_group_scores[group_name]
        carry_group = per_rule_scores[RULE_LAST_PUBLISHED]["holdout"]["group_mean_abs_aggregate"][group_name]
        if rule_group > carry_group:
            holdout_groups_worse += 1

    if improvement_frac < AGGREGATE_HOLDOUT_IMPROVEMENT_FRAC or holdout_groups_worse > MAX_HOLDOUT_GROUPS_WORSE_THAN_CARRY:
        reason_parts = []
        if improvement_frac < AGGREGATE_HOLDOUT_IMPROVEMENT_FRAC:
            reason_parts.append(
                "holdout_aggregate_improvement_below_10pct: "
                f"carry={carry_holdout} rule={chosen_holdout} frac={improvement_frac}"
            )
        if holdout_groups_worse > MAX_HOLDOUT_GROUPS_WORSE_THAN_CARRY:
            reason_parts.append(f"holdout_groups_worse_than_carry={holdout_groups_worse}")
        return {
            "selected_rule": RULE_LAST_PUBLISHED,
            "non_carry_adopted": False,
            "research_leader": research_leader,
            "adoption_blocked_reason": "; ".join(reason_parts),
            "global_rule": global_rule,
            "groups_using_carry": groups_using_carry,
            "holdout_improvement_frac": improvement_frac,
            "holdout_groups_worse_than_carry": holdout_groups_worse,
        }

    return {
        "selected_rule": global_rule,
        "non_carry_adopted": True,
        "research_leader": research_leader,
        "adoption_blocked_reason": None,
        "global_rule": global_rule,
        "groups_using_carry": groups_using_carry,
        "holdout_improvement_frac": improvement_frac,
        "holdout_groups_worse_than_carry": holdout_groups_worse,
    }


def evaluate_official_workbook(workbook_path: Path) -> dict[str, Any]:
    """Long-history backtest from one latest-vintage BEA workbook (not real-time vintages)."""
    from scripts.core_pce_release.bea_workbook import parse_bea_workbook

    body = workbook_path.read_bytes()
    parsed = parse_bea_workbook(body)
    populations = forecast_population_lines()
    history_short, components_payload = load_research_payload()
    component_rows = components_payload["components"]
    component_lines = {int(row["line"]) for row in component_rows}
    history = build_history_from_workbook(parsed, component_lines=component_lines)
    included = history["included_periods"]
    selection_targets, holdout_targets = _official_target_months(included)

    frozen_weights = {int(row["line"]): Decimal(str(row["weight_share"])) for row in component_rows}
    signs = {int(row["line"]): Decimal(str(row.get("sign", "1"))) for row in component_rows}
    meta_by_line = {
        int(row["line"]): (str(row["name"]), str(row.get("source_text") or "")) for row in component_rows
    }

    line_indexes = {
        line: _decimal_map(payload["indexes"]) for line, payload in ((int(k), v) for k, v in history["lines"].items())
    }
    line_moms = {line: mom_series_from_indexes(indexes) for line, indexes in line_indexes.items()}

    per_rule_scores: dict[str, Any] = {}
    population_reports: dict[str, Any] = {}
    for pop_name, pop in (
        ("cpi_carried", populations["cpi_carried"]),
        ("non_cpi_forecast", populations["non_cpi_forecast"]),
    ):

        def weights_for_target(target: str, population: set[int] = pop) -> tuple[dict[int, Decimal], str]:
            return _expenditure_weight_map(
                population=population,
                target_period=target,
                quarterly=parsed.get("quarterly", {}),
                frozen_weights=frozen_weights,
                signs=signs,
            )

        pop_scores: dict[str, Any] = {}
        for rule in CANDIDATE_RULES:
            pop_scores[rule] = {
                "selection": _score_population_aggregate(
                    rule=rule,
                    population=pop,
                    target_months=selection_targets,
                    line_moms=line_moms,
                    line_indexes=line_indexes,
                    weights_for_target=weights_for_target,
                    meta_by_line=meta_by_line,
                ),
                "holdout": _score_population_aggregate(
                    rule=rule,
                    population=pop,
                    target_months=holdout_targets,
                    line_moms=line_moms,
                    line_indexes=line_indexes,
                    weights_for_target=weights_for_target,
                    meta_by_line=meta_by_line,
                ),
            }
        population_reports[pop_name] = pop_scores
        if pop_name == "cpi_carried":
            per_rule_scores = pop_scores

    global_rule = min(
        CANDIDATE_RULES,
        key=lambda rule: per_rule_scores[rule]["selection"]["mean_abs_aggregate"],
    )
    groups_using_carry: list[str] = []
    if global_rule != RULE_LAST_PUBLISHED:
        for group_name in GROUP_NAMES:
            rule_group = per_rule_scores[global_rule]["selection"]["group_mean_abs_aggregate"][group_name]
            carry_group = per_rule_scores[RULE_LAST_PUBLISHED]["selection"]["group_mean_abs_aggregate"][group_name]
            if rule_group > carry_group:
                groups_using_carry.append(group_name)

    cpi_pop = populations["cpi_carried"]

    def cpi_weights_for_target(target: str) -> tuple[dict[int, Decimal], str]:
        return _expenditure_weight_map(
            population=cpi_pop,
            target_period=target,
            quarterly=parsed.get("quarterly", {}),
            frozen_weights=frozen_weights,
            signs=signs,
        )

    mixed_holdout = None
    if global_rule != RULE_LAST_PUBLISHED:
        mixed_holdout = _score_population_with_group_fallback(
            global_rule=global_rule,
            groups_using_carry=groups_using_carry,
            population=cpi_pop,
            target_months=holdout_targets,
            line_moms=line_moms,
            line_indexes=line_indexes,
            weights_for_target=cpi_weights_for_target,
            meta_by_line=meta_by_line,
        )

    decision = _pick_official_rule(
        per_rule_scores,
        n_selection=len(selection_targets),
        n_holdout=len(holdout_targets),
        n_index_months=len(included),
        mixed_holdout=mixed_holdout,
    )
    decision["selection_targets"] = selection_targets
    decision["holdout_targets"] = holdout_targets
    decision["first_period"] = included[0] if included else None
    decision["last_period"] = included[-1] if included else None
    decision["cpi_carried_line_count"] = len(populations["cpi_carried"])
    decision["non_cpi_forecast_line_count"] = len(populations["non_cpi_forecast"])
    return {
        "workbook_path": str(workbook_path),
        "workbook_sha256": parsed["sha256"],
        "workbook_published": parsed.get("published"),
        "vintage_label": "latest_vintage_proxy_not_realtime",
        "decision": decision,
        "populations": population_reports,
        "packet_index_months": len(history_short["included_periods"]),
    }


def official_workbook_evaluation_tables(workbook_path: Path | None = None) -> dict[str, Any] | None:
    path = workbook_path or official_workbook_path()
    if path is None:
        return None
    return evaluate_official_workbook(path)


def resolve_effective_rule_for_line(
    line: int,
    *,
    global_rule: str,
    groups_using_carry: list[str],
    meta_by_line: dict[int, tuple[str, str]],
) -> str:
    if global_rule == RULE_LAST_PUBLISHED:
        return RULE_LAST_PUBLISHED
    group_name = group_for_component(meta_by_line[line][0], meta_by_line[line][1])
    if group_name in groups_using_carry:
        return RULE_LAST_PUBLISHED
    return global_rule


def november_research_central(
    *,
    rows: list[dict],
    history: dict,
    rule: str,
    eligible_lines: set[int],
    groups_using_carry: list[str] | None = None,
    meta_by_line: dict[int, tuple[str, str]] | None = None,
    target_period: str = "2026-11",
) -> Decimal:
    """Research-only November central if eligible carried lines use the selected rule.

    Observed BLS rows stay on their published mom. Lines outside ``eligible_lines``
    stay on their row mom, so a CPI-carried experiment does not rewrite PPI,
    implicit, or other non-CPI lines.
    """
    groups_using_carry = groups_using_carry or []
    meta = meta_by_line or {
        int(row["line"]): (str(row["name"]), str(row.get("source_text") or "")) for row in rows
    }
    line_indexes = {
        int(line_text): _decimal_map(payload["indexes"])
        for line_text, payload in history["lines"].items()
    }
    moms = {
        int(row["line"]): Decimal(str(row["mom_percent"]))
        for row in rows
    }
    total = Decimal(0)
    for row in rows:
        line = int(row["line"])
        weight = Decimal(str(row["weight_share"]))
        method = str(row.get("method", ""))
        if method.startswith("observed_bls") or line not in eligible_lines:
            total += weight * moms[line]
            continue
        effective_rule = resolve_effective_rule_for_line(
            line,
            global_rule=rule,
            groups_using_carry=groups_using_carry,
            meta_by_line=meta,
        )
        if line in line_indexes and effective_rule != RULE_LAST_PUBLISHED:
            pred = predict_carried_mom(
                line_indexes[line],
                target_period=target_period,
                rule=effective_rule,
            )
            if pred is not None:
                moms[line] = pred
        total += weight * moms[line]
    return total


def _sorted_moms_before(moms: dict[str, Decimal], target_period: str) -> list[tuple[str, Decimal]]:
    return [(p, moms[p]) for p in sorted(moms) if p < target_period]


def _window_stat(values: list[Decimal], *, median: bool) -> Decimal:
    floats = [float(v) for v in values]
    if median:
        return Decimal(str(statistics.median(floats)))
    return Decimal(str(statistics.mean(floats)))


def predict_carried_mom(
    history_indexes: dict[str, Decimal],
    *,
    target_period: str,
    rule: str,
    line: int | None = None,
    name: str | None = None,
    sibling_last_moms: dict[int, Decimal] | None = None,
    sibling_weights: dict[int, Decimal] | None = None,
    sibling_keys: dict[int, str] | None = None,
    moms: dict[str, Decimal] | None = None,
) -> Decimal | None:
    """Predict target-month MoM using only indexes strictly before target_period."""
    if moms is None:
        moms = mom_series_from_indexes(history_indexes)
    before = _sorted_moms_before(moms, target_period)
    if not before:
        return None

    if rule == RULE_LAST_PUBLISHED:
        return before[-1][1]

    if rule in TRAILING_MEAN_RULES:
        window = int(rule.rsplit("_", 1)[-1])
        vals = [m for _, m in before[-window:]]
        if len(vals) < window:
            return None
        return _window_stat(vals, median=False)

    if rule in TRAILING_MEDIAN_RULES:
        window = int(rule.rsplit("_", 1)[-1])
        vals = [m for _, m in before[-window:]]
        if len(vals) < window:
            return None
        return _window_stat(vals, median=True)

    if rule == RULE_ROBUST_MEDIAN_36:
        if len(before) < MIN_ROBUST_MEDIAN_PRIOR_MONTHS:
            return None
        vals = [m for _, m in before[-36:]]
        return _window_stat(vals, median=True)

    if rule == RULE_SEASONAL_YOY:
        lag_period = shift_month(target_period, -12)
        if lag_period in moms:
            return moms[lag_period]
        return None

    if rule == RULE_SIBLING_LAST:
        if len(before) >= 3:
            return before[-1][1]
        if (
            line is None
            or name is None
            or sibling_last_moms is None
            or sibling_weights is None
            or sibling_keys is None
        ):
            return None
        key = sibling_group_key(line, name)
        num = Decimal(0)
        den = Decimal(0)
        for sib_line, sib_key in sibling_keys.items():
            if sib_line == line or sib_key != key:
                continue
            last_mom = sibling_last_moms.get(sib_line)
            weight = sibling_weights.get(sib_line)
            if last_mom is None or weight is None:
                continue
            num += weight * last_mom
            den += abs(weight)
        if den == 0:
            return None
        return num / den

    raise ValueError(f"unknown rule: {rule}")


def _line_moms(history: dict) -> dict[int, dict[str, Decimal]]:
    out: dict[int, dict[str, Decimal]] = {}
    for line_text, row in history["lines"].items():
        line = int(line_text)
        idx = _decimal_map(row["indexes"])
        out[line] = mom_series_from_indexes(idx)
    return out


def _component_weights(components_payload: dict) -> dict[int, tuple[Decimal, str, str]]:
    weights: dict[int, tuple[Decimal, str, str]] = {}
    for row in components_payload["components"]:
        line = int(row["line"])
        w = Decimal(str(row["weight_share"]))
        name = str(row["name"])
        source = row.get("source_text")
        weights[line] = (w, name, source or "")
    return weights


def _target_months(history: dict, *, last_target: str) -> list[str]:
    periods = [p for p in history["included_periods"] if p <= last_target]
    scored: list[str] = []
    for period in periods:
        prior_count = sum(1 for p in history["included_periods"] if p < period)
        if prior_count >= MIN_PRIOR_MONTHS_TO_START:
            scored.append(period)
    return scored


def _score_rule(
    rule: str,
    *,
    history: dict,
    weights: dict[int, tuple[Decimal, str, str]],
    target_months: list[str],
) -> dict[str, Any]:
    line_moms = _line_moms(history)
    line_indexes = {
        int(k): _decimal_map(v["indexes"]) for k, v in history["lines"].items()
    }
    groups = {line: group_for_component(name, src) for line, (_, name, src) in weights.items()}
    group_weight_abs = {g: Decimal(0) for g in GROUP_NAMES}
    for line, (w, _, _) in weights.items():
        group_weight_abs[groups[line]] += abs(w)
    total_abs = sum(group_weight_abs.values())

    overall = {
        "w_abs": Decimal(0),
        "mae_num": Decimal(0),
        "signed_num": Decimal(0),
        "coverage_w": Decimal(0),
        "eligible_w": Decimal(0),
    }
    by_group = {
        g: {
            "w_abs": Decimal(0),
            "mae_num": Decimal(0),
            "signed_num": Decimal(0),
            "coverage_w": Decimal(0),
            "eligible_w": Decimal(0),
        }
        for g in GROUP_NAMES
    }

    for target in target_months:
        sibling_last: dict[int, Decimal] = {}
        sib_weights = {line: weights[line][0] for line in weights}
        sib_keys = {line: sibling_group_key(line, weights[line][1]) for line in weights}
        for line, moms in line_moms.items():
            before = [p for p in sorted(moms) if p < target]
            if before:
                sibling_last[line] = moms[before[-1]]

        for line, (w, name, src) in weights.items():
            moms = line_moms.get(line, {})
            if target not in moms:
                continue
            realized = moms[target]
            aw = abs(w)
            g = groups[line]
            overall["eligible_w"] += aw
            by_group[g]["eligible_w"] += aw
            pred = predict_carried_mom(
                line_indexes[line],
                target_period=target,
                rule=rule,
                line=line,
                name=name,
                sibling_last_moms=sibling_last,
                sibling_weights=sib_weights,
                sibling_keys=sib_keys,
            )
            if pred is None:
                continue
            err = pred - realized
            overall["w_abs"] += aw
            overall["mae_num"] += aw * abs(err)
            overall["signed_num"] += w * err
            overall["coverage_w"] += aw
            by_group[g]["w_abs"] += aw
            by_group[g]["mae_num"] += aw * abs(err)
            by_group[g]["signed_num"] += w * err
            by_group[g]["coverage_w"] += aw

    def finalize(bucket: dict[str, Decimal]) -> dict[str, Decimal]:
        w_abs = bucket["w_abs"]
        eligible = bucket["eligible_w"]
        if w_abs == 0:
            return {
                "mae": Decimal("NaN"),
                "signed": Decimal("NaN"),
                "coverage": Decimal(0),
            }
        return {
            "mae": bucket["mae_num"] / w_abs,
            "signed": bucket["signed_num"] / w_abs,
            "coverage": bucket["coverage_w"] / eligible if eligible else Decimal(0),
        }

    return {
        "overall": finalize(overall),
        "by_group": {g: finalize(by_group[g]) for g in GROUP_NAMES},
        "group_weight_share": {g: (group_weight_abs[g] / total_abs if total_abs else Decimal(0)) for g in GROUP_NAMES},
    }


def _evaluate_all(history: dict, components: dict) -> dict[str, Any]:
    weights = _component_weights(components)
    expanding_targets = _target_months(history, last_target=EXPANDING_LAST_TARGET)
    holdout_targets = [HOLDOUT_TARGET]
    per_rule: dict[str, Any] = {}
    for rule in ALL_RULES:
        per_rule[rule] = {
            "expanding": _score_rule(rule, history=history, weights=weights, target_months=expanding_targets),
            "holdout": _score_rule(rule, history=history, weights=weights, target_months=holdout_targets),
        }
    return per_rule


def _is_finite_mae(value: Decimal) -> bool:
    try:
        return value.is_finite()
    except AttributeError:
        return value == value  # NaN


def _research_leader(per_rule: dict[str, Any]) -> str | None:
    """Lowest expanding-window MAE among rules with a finite MAE. Not a selection."""
    best: tuple[str, Decimal] | None = None
    for rule in ALL_RULES:
        mae = per_rule[rule]["expanding"]["overall"]["mae"]
        if not _is_finite_mae(mae):
            continue
        if best is None or mae < best[1]:
            best = (rule, mae)
    return None if best is None else best[0]


def _pick_rule(per_rule: dict[str, Any], *, n_expanding: int, n_holdout: int) -> dict[str, Any]:
    """Keep last month unless the out-of-sample window is long enough to adopt another rule.

    The numeric gates below are necessary and not sufficient. A latest-vintage
    proxy with fewer than MIN_EXPANDING_TARGETS expanding months, or a holdout
    shorter than MIN_HOLDOUT_TARGETS, does not replace carry.
    """
    leader = _research_leader(per_rule)
    if n_expanding < MIN_EXPANDING_TARGETS or n_holdout < MIN_HOLDOUT_TARGETS:
        return {
            "selected_rule": RULE_LAST_PUBLISHED,
            "non_carry_adopted": False,
            "research_leader": leader,
            "adoption_blocked_reason": (
                "oos_sample_too_short: "
                f"expanding_targets={n_expanding} (need {MIN_EXPANDING_TARGETS}), "
                f"holdout_targets={n_holdout} (need {MIN_HOLDOUT_TARGETS}); "
                "latest-vintage proxy only, not a real-time vintage"
            ),
        }

    carry_exp_mae = per_rule[RULE_LAST_PUBLISHED]["expanding"]["overall"]["mae"]
    carry_hold_mae = per_rule[RULE_LAST_PUBLISHED]["holdout"]["overall"]["mae"]

    candidates: list[tuple[str, Decimal]] = []
    for rule in ALL_RULES:
        if rule == RULE_LAST_PUBLISHED:
            continue
        exp = per_rule[rule]["expanding"]["overall"]
        hold = per_rule[rule]["holdout"]["overall"]
        if not (_is_finite_mae(exp["mae"]) and _is_finite_mae(hold["mae"])):
            continue
        lift_exp = carry_exp_mae - exp["mae"]
        lift_hold = carry_hold_mae - hold["mae"]
        if lift_exp < LIFT_THRESHOLD_PP or lift_hold <= 0:
            continue
        group_ok = True
        for g in GROUP_NAMES:
            share = per_rule[rule]["expanding"]["group_weight_share"][g]
            if share < MIN_GROUP_WEIGHT_SHARE:
                continue
            carry_g = per_rule[RULE_LAST_PUBLISHED]["holdout"]["by_group"][g]["mae"]
            rule_g = per_rule[rule]["holdout"]["by_group"][g]["mae"]
            if not (_is_finite_mae(carry_g) and _is_finite_mae(rule_g)):
                continue
            if rule_g - carry_g > GROUP_HOLDOUT_TOLERANCE_PP:
                group_ok = False
                break
        if group_ok:
            candidates.append((rule, lift_exp))

    if not candidates:
        return {
            "selected_rule": RULE_LAST_PUBLISHED,
            "non_carry_adopted": False,
            "research_leader": leader,
            "adoption_blocked_reason": "no_rule_cleared_mae_and_group_gates",
        }
    candidates.sort(key=lambda x: x[1], reverse=True)
    return {
        "selected_rule": candidates[0][0],
        "non_carry_adopted": True,
        "research_leader": leader,
        "adoption_blocked_reason": None,
    }


def _decision(history: dict, per_rule: dict[str, Any]) -> dict[str, Any]:
    expanding_targets = _target_months(history, last_target=EXPANDING_LAST_TARGET)
    decision = _pick_rule(
        per_rule,
        n_expanding=len(expanding_targets),
        n_holdout=1,
    )
    decision["n_expanding_targets"] = len(expanding_targets)
    decision["expanding_targets"] = expanding_targets
    decision["n_holdout_targets"] = 1
    decision["holdout_targets"] = [HOLDOUT_TARGET]
    decision["n_index_months"] = len(history["included_periods"])
    return decision


def _ensure_official_eval() -> dict[str, Any] | None:
    global _official_eval_cache, _selection_cache
    if _official_eval_cache is not None:
        return _official_eval_cache
    path = official_workbook_path()
    if path is None:
        return None
    _official_eval_cache = evaluate_official_workbook(path)
    _selection_cache = _official_eval_cache["decision"]["selected_rule"]
    return _official_eval_cache


def _ensure_eval() -> dict[str, Any]:
    global _eval_cache, _selection_cache
    if _eval_cache is None:
        history, components = load_research_payload()
        per_rule = _evaluate_all(history, components)
        decision = _decision(history, per_rule)
        _eval_cache = {"per_rule": per_rule, "decision": decision}
        if _official_eval_cache is None:
            _selection_cache = decision["selected_rule"]
    return _eval_cache


def selected_rule() -> str:
    """Carry rule eligible for a later calculator hook. Not wired.

    Uses the official BEA workbook backtest when a workbook file is present;
    otherwise falls back to the short November packet gate (carry).
    """
    if _ensure_official_eval() is not None:
        assert _selection_cache is not None
        return _selection_cache
    _ensure_eval()
    assert _selection_cache is not None
    return _selection_cache


def research_leader() -> str | None:
    """Lowest expanding MAE on the short proxy sample. Not an adopted rule."""
    payload = _ensure_eval()
    return payload["decision"]["research_leader"]


def evaluation_tables(repo_root: Path | None = None) -> dict[str, Any]:
    """Full MAE tables for documentation and tests."""
    global _eval_cache, _selection_cache
    history, components = load_research_payload(repo_root)
    per_rule = _evaluate_all(history, components)
    decision = _decision(history, per_rule)
    _eval_cache = {"per_rule": per_rule, "decision": decision}
    if _official_eval_cache is None:
        _selection_cache = decision["selected_rule"]
    return {
        "per_rule": per_rule,
        "selected_rule": decision["selected_rule"],
        "non_carry_adopted": decision["non_carry_adopted"],
        "research_leader": decision["research_leader"],
        "adoption_blocked_reason": decision["adoption_blocked_reason"],
        "n_expanding_targets": decision["n_expanding_targets"],
        "n_holdout_targets": decision["n_holdout_targets"],
        "n_index_months": decision["n_index_months"],
        "group_weight_share": per_rule[RULE_LAST_PUBLISHED]["expanding"]["group_weight_share"],
    }


def carried_mean_sensitivity(
    rows: list[dict],
    history: dict,
    release: dict,
    windows: tuple[int, ...] = (3, 6, 12),
) -> dict[int, dict[str, Any]]:
    """Replace carried rows with trailing means; leave observed BLS rows unchanged."""
    target_period = str(release["target_period"])
    line_indexes = {
        int(k): _decimal_map(v["indexes"]) for k, v in history["lines"].items()
    }
    original_by_line = {int(r["line"]): r for r in rows}
    groups = {
        int(r["line"]): group_for_component(str(r["name"]), r.get("source_text"))
        for r in rows
    }

    def central_from(moms_by_line: dict[int, Decimal]) -> Decimal:
        total = Decimal(0)
        for line, row in original_by_line.items():
            total += Decimal(str(row["weight_share"])) * moms_by_line[line]
        return total

    base_moms = {line: Decimal(str(row["mom_percent"])) for line, row in original_by_line.items()}
    base_central = central_from(base_moms)
    base_group = {g: Decimal(0) for g in GROUP_NAMES}
    for line, mom in base_moms.items():
        base_group[groups[line]] += Decimal(str(original_by_line[line]["weight_share"])) * mom

    out: dict[int, dict[str, Any]] = {}
    for window in windows:
        moms = dict(base_moms)
        for line, row in original_by_line.items():
            method = str(row.get("method", ""))
            reliability = str(row.get("reliability", ""))
            if method.startswith("observed_bls_"):
                continue
            if not (
                method.startswith("baseline_")
                or method.startswith("parent_category")
                or reliability == "carried"
            ):
                continue
            if line not in line_indexes:
                continue
            pred = predict_carried_mom(
                line_indexes[line],
                target_period=target_period,
                rule=f"trailing_mean_{window}",
            )
            if pred is not None:
                moms[line] = pred

        new_central = central_from(moms)
        group_delta = {}
        for g in GROUP_NAMES:
            new_g = Decimal(0)
            for line, mom in moms.items():
                if groups[line] != g:
                    continue
                new_g += Decimal(str(original_by_line[line]["weight_share"])) * mom
            group_delta[g] = new_g - base_group[g]

        out[window] = {
            "central_mom_percent": new_central,
            "central_delta": new_central - base_central,
            "group_contribution_delta": group_delta,
        }
    return out


def format_mae_table(per_rule: dict[str, Any]) -> str:
    lines: list[str] = []
    carry_exp = per_rule[RULE_LAST_PUBLISHED]["expanding"]["overall"]["mae"]
    carry_hold = per_rule[RULE_LAST_PUBLISHED]["holdout"]["overall"]["mae"]
    header = (
        "rule | expanding_MAE | holdout_MAE | lift_exp | lift_hold | expanding_cov | holdout_cov"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for rule in ALL_RULES:
        exp = per_rule[rule]["expanding"]["overall"]
        hold = per_rule[rule]["holdout"]["overall"]
        lift_exp = carry_exp - exp["mae"]
        lift_hold = carry_hold - hold["mae"]
        lines.append(
            f"{rule} | {exp['mae']:.4f} | {hold['mae']:.4f} | {lift_exp:.4f} | {lift_hold:.4f} | "
            f"{exp['coverage']:.4f} | {hold['coverage']:.4f}"
        )
    lines.append("")
    lines.append("By group (expanding window MAE):")
    for g in GROUP_NAMES:
        lines.append(f"  [{g}] weight_share={per_rule[RULE_LAST_PUBLISHED]['expanding']['group_weight_share'][g]:.4f}")
        for rule in ALL_RULES:
            mae = per_rule[rule]["expanding"]["by_group"][g]["mae"]
            lines.append(f"    {rule}: {mae:.4f}")
    lines.append("")
    lines.append("By group (holdout MAE):")
    for g in GROUP_NAMES:
        for rule in ALL_RULES:
            mae = per_rule[rule]["holdout"]["by_group"][g]["mae"]
            lines.append(f"    {g} / {rule}: {mae:.4f}")
    return "\n".join(lines)


if __name__ == "__main__":
    tables = evaluation_tables()
    print("selected_rule:", tables["selected_rule"])
    print("research_leader:", tables["research_leader"])
    print("non_carry_adopted:", tables["non_carry_adopted"])
    print("adoption_blocked_reason:", tables["adoption_blocked_reason"])
    print(format_mae_table(tables["per_rule"]))