from __future__ import annotations

import argparse
import calendar
import copy
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from scripts.country_registry import history_files, temperature_countries
from scripts.temperature_trends import cap_path_end

ROOT = Path(__file__).resolve().parents[1]
CALIBRATION_PATH = ROOT / "data" / "temperature_calibration.json"
HISTORY_DIR = ROOT / "data" / "temperature_history"
STATE_PATH = ROOT / "data" / "temperature_scores.json"
PATHS_PATH = HISTORY_DIR / "score_paths.json"

COUNTRY_CODES = temperature_countries()
HISTORY_FILES = history_files()
DIMENSIONS = ("Inflation", "Labor", "Activity", "Consumer")

QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")
MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def load_calibration(path: Path = CALIBRATION_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_history(history_dir: Path = HISTORY_DIR) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for code in COUNTRY_CODES:
        path = history_dir / HISTORY_FILES[code]
        out[code] = json.loads(path.read_text(encoding="utf-8"))
    return out


def clip_score(value: float, lo: float = 1.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def display_score(score: float | None) -> str:
    if score is None:
        return "n/a"
    rounded = round(score, 1)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"


def temperature_class(score: float | None) -> str | None:
    if score is None:
        return None
    if score <= 20:
        return "cold"
    if score <= 40:
        return "cool"
    if score <= 60:
        return "neutral"
    if score <= 80:
        return "warm"
    return "hot"


def parse_period(period: str) -> tuple[str, int, int]:
    m = QUARTER_RE.match(period)
    if m:
        year, q = int(m.group(1)), int(m.group(2))
        end_month = q * 3
        return ("Q", year, end_month)
    m = MONTH_RE.match(period)
    if m:
        return ("M", int(m.group(1)), int(m.group(2)))
    raise ValueError(f"invalid reference_period: {period}")


def period_sort_key(period: str) -> tuple[int, int]:
    kind, year, num = parse_period(period)
    if kind == "Q":
        return (year, num)
    return (year, num)


def period_leq(period: str, cutoff: str) -> bool:
    return period_sort_key(period) <= period_sort_key(cutoff)


def reference_period_end(period: str) -> date:
    kind, year, num = parse_period(period)
    last_day = calendar.monthrange(year, num)[1]
    return date(year, num, last_day)


def _parse_release_date(value: object) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _release_date_fields(obs: dict[str, Any] | None, reference_period: str | None) -> dict[str, Any]:
    if obs is None or not reference_period:
        return {
            "release_date": None,
            "release_date_status": "not_recorded",
        }
    raw = obs.get("release_date")
    if raw in (None, ""):
        return {"release_date": None, "release_date_status": "not_recorded"}
    parsed = _parse_release_date(raw)
    if parsed is None:
        return {"release_date": None, "release_date_status": "inherited_or_inconsistent"}
    try:
        period_end = reference_period_end(reference_period)
    except ValueError:
        return {"release_date": None, "release_date_status": "inherited_or_inconsistent"}
    if parsed <= period_end:
        return {"release_date": None, "release_date_status": "inherited_or_inconsistent"}
    return {"release_date": str(raw)[:10] if isinstance(raw, str) else parsed.isoformat(), "release_date_status": "recorded"}


def _rows_at_reference_period(
    history: dict[str, Any], spec: dict[str, Any], cutoff: str, reference_period: str
) -> list[dict[str, Any]]:
    rows = _observations_for_spec(history, spec, cutoff)
    matched = [obs for obs in rows if obs.get("reference_period") == reference_period]
    if spec.get("collapse") == "equal_mean_same_period":
        series_ids = set(spec.get("series_ids") or [])
        matched = [obs for obs in matched if obs.get("series_id") in series_ids]
    elif spec.get("series_id"):
        matched = [obs for obs in matched if obs.get("series_id") == spec["series_id"]]
    return matched


def _lineage_for_scored_period(
    history: dict[str, Any],
    spec: dict[str, Any],
    cutoff: str,
    reference_period: str | None,
) -> dict[str, Any]:
    if not reference_period:
        return {
            "retrieved_at": None,
            "release_date": None,
            "release_date_status": "not_recorded",
        }
    rows = _rows_at_reference_period(history, spec, cutoff, reference_period)
    if not rows:
        return {
            "retrieved_at": None,
            "release_date": None,
            "release_date_status": "not_recorded",
        }
    best = max(rows, key=lambda obs: str(obs.get("retrieved_at") or ""))
    retrieved = best.get("retrieved_at")
    release_bits = _release_date_fields(best, reference_period)
    return {
        "retrieved_at": str(retrieved) if retrieved else None,
        **release_bits,
    }


def _max_iso_timestamp(values: list[str]) -> str | None:
    cleaned = [str(v) for v in values if v]
    return max(cleaned) if cleaned else None


def _utc_date_from_iso(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return text[:10] if len(text) >= 10 else None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc)
    return stamp.date().isoformat()


def month_before(period: str) -> str | None:
    kind, year, num = parse_period(period)
    if kind == "Q":
        q = num // 3
        if q == 1:
            return f"{year - 1}-Q4"
        return f"{year}-Q{q - 1}"
    if num == 1:
        return f"{year - 1}-12"
    return f"{year}-{num - 1:02d}"


def consecutive_tail(values_by_period: dict[str, float], end_period: str, want: int) -> list[tuple[str, float]]:
    """Longest available trailing window ending at end_period (same cadence, stepping back)."""
    if end_period not in values_by_period:
        return []
    chain: list[tuple[str, float]] = [(end_period, values_by_period[end_period])]
    cursor = end_period
    while len(chain) < want:
        prev = month_before(cursor)
        if prev is None or prev not in values_by_period:
            break
        chain.append((prev, values_by_period[prev]))
        cursor = prev
    chain.reverse()
    return chain


def qoq_pct_to_saar(q: float) -> float:
    return ((1.0 + q / 100.0) ** 4 - 1.0) * 100.0


def apply_scoring_transform(name: str, window: list[float], spec: dict[str, Any]) -> float | None:
    if not window:
        return None
    if name == "identity":
        return window[-1]
    if name == "trailing_mean_n2":
        return sum(window) / len(window)
    if name == "trailing_mean_n3":
        return sum(window) / len(window)
    if name == "mean_qoq_to_saar_n2":
        saars = [qoq_pct_to_saar(v) for v in window]
        return sum(saars) / len(saars)
    if name == "mom_mean_n3":
        return sum(window) / len(window)
    if name == "qoq_to_saar":
        q = window[-1]
        return qoq_pct_to_saar(q)
    if name == "mom_sa_compound_annualized_n3":
        n = len(window)
        prod = 1.0
        for m in window:
            prod *= 1.0 + m / 100.0
        periods_per_year = int(spec.get("periods_per_year", 12))
        return (prod ** (periods_per_year / n) - 1.0) * 100.0
    if name == "mom_sa_compound_annualized_blend_n3_n6":
        # Equal blend of the three-month and six-month annualised rates. The three
        # months carry the timeliness, the six months damp one-off monthly swings
        # (a maintenance shutdown, a strike). Needs all six months: a shorter
        # window cannot produce the six-month leg, so it returns None.
        periods_per_year = int(spec.get("periods_per_year", 12))
        if len(window) < 6:
            return None

        def _annualised(vals: list[float]) -> float:
            prod = 1.0
            for m in vals:
                prod *= 1.0 + m / 100.0
            return (prod ** (periods_per_year / len(vals)) - 1.0) * 100.0

        return 0.5 * _annualised(window[-3:]) + 0.5 * _annualised(window[-6:])
    raise ValueError(f"unknown scoring_transform: {name}")


def component_level(x: float, spec: dict[str, Any], cal: dict[str, Any]) -> float:
    hot = int(spec["hot_direction"])
    anchor = float(spec["anchor"])
    scale = float(spec["scale_per_unit"])
    lo = float(cal.get("score_min", 1.0))
    hi = float(cal.get("score_max", 100.0))
    return clip_score(50.0 + hot * (x - anchor) * scale, lo, hi)


def _component_spec(cal: dict[str, Any], country: str, dimension: str, component: str) -> dict[str, Any]:
    key = f"{country}.{dimension}.{component}"
    spec = cal["components"][key]
    return spec


def _history_component(history: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    return history["components"][spec["history_key"]]


def _observations_for_spec(
    history: dict[str, Any], spec: dict[str, Any], cutoff: str
) -> list[dict[str, Any]]:
    comp = _history_component(history, spec)
    src_tf = spec["source_transformation"]
    rows: list[dict[str, Any]] = []
    for obs in comp.get("observations", []):
        if obs.get("transformation") != src_tf:
            continue
        if not period_leq(obs["reference_period"], cutoff):
            continue
        if "series_ids" in spec:
            if obs.get("series_id") not in spec["series_ids"]:
                continue
        elif spec.get("series_id"):
            if obs.get("series_id") != spec["series_id"]:
                continue
        rows.append(obs)
    return rows


def _collapse_equal_mean(rows: list[dict[str, Any]], series_ids: list[str]) -> dict[str, float]:
    by_period: dict[str, dict[str, float]] = {}
    for obs in rows:
        sid = obs.get("series_id")
        if sid not in series_ids:
            continue
        by_period.setdefault(obs["reference_period"], {})[sid] = float(obs["value"])
    out: dict[str, float] = {}
    for period, parts in by_period.items():
        if all(sid in parts for sid in series_ids):
            out[period] = sum(parts[sid] for sid in series_ids) / len(series_ids)
    return out


def raw_values_by_period(
    history: dict[str, Any], spec: dict[str, Any], cutoff: str
) -> dict[str, float]:
    rows = _observations_for_spec(history, spec, cutoff)
    if spec.get("collapse") == "equal_mean_same_period":
        series_ids = list(spec["series_ids"])
        return _collapse_equal_mean(rows, series_ids)
    out: dict[str, float] = {}
    for obs in rows:
        out[obs["reference_period"]] = float(obs["value"])
    return out


def _transform_name(spec: dict[str, Any], role: str) -> str:
    key = f"{role}_scoring_transform"
    if key in spec:
        return str(spec[key])
    return str(spec["scoring_transform"])


def _n_periods_for_transform(tf: str, spec: dict[str, Any]) -> int:
    if tf in ("trailing_mean_n2", "mean_qoq_to_saar_n2"):
        return 2
    if tf == "mom_sa_compound_annualized_n3" and spec.get("scoring_transform") != tf:
        return 3  # used as a momentum read beside another level transform
    if tf in ("trailing_mean_n3", "mom_mean_n3", "mom_sa_compound_annualized_n3"):
        return int(spec.get("n_periods", 3))
    if tf == "mom_sa_compound_annualized_blend_n3_n6":
        return 6
    if tf == "identity":
        return 1
    if tf == "qoq_to_saar":
        return 1
    return int(spec.get("n_periods", 3))


def transform_at_period(
    values_by_period: dict[str, float],
    period: str,
    spec: dict[str, Any],
    role: str = "level",
) -> float | None:
    if period not in values_by_period:
        return None
    tf = _transform_name(spec, role)
    if tf == "identity":
        return values_by_period[period]
    n = _n_periods_for_transform(tf, spec)
    window_vals = [v for _, v in consecutive_tail(values_by_period, period, n)]
    if not window_vals:
        return None
    if spec.get("require_complete_window") and len(window_vals) < n:
        # Fail closed: a gap inside the window (a missing month) must not be
        # scored as if the shorter run were the whole window.
        return None
    return apply_scoring_transform(tf, window_vals, spec)


@dataclass
class ComponentResult:
    observed: bool
    as_of: str | None
    transform_value: float | None
    level: float | None
    impulse: float | None
    short_window: bool = False
    weight: float = 0.0
    # Descriptive only (never scored): a faster read of the same series, e.g.
    # the three-month annualised rate beside a blended three/six-month level.
    momentum: float | None = None


def score_component(
    history: dict[str, Any],
    spec: dict[str, Any],
    cal: dict[str, Any],
    cutoff: str,
    weight: float,
) -> ComponentResult:
    if spec.get("observed") is False:
        return ComponentResult(False, None, None, None, None, weight=weight)

    values = raw_values_by_period(history, spec, cutoff)
    if not values:
        return ComponentResult(False, None, None, None, None, weight=weight)

    periods = sorted(values.keys(), key=period_sort_key)
    latest = periods[-1]
    level_tf = _transform_name(spec, "level")
    x_latest = transform_at_period(values, latest, spec, role="level")
    if x_latest is None:
        # With require_complete_window the newest print exists but the window
        # behind it has a gap: unobserved, and flagged so coverage says why.
        return ComponentResult(
            False, None, None, None, None,
            short_window=bool(spec.get("require_complete_window")),
            weight=weight,
        )

    level_latest = component_level(x_latest, spec, cal)
    n_level = _n_periods_for_transform(level_tf, spec)
    tail = consecutive_tail(values, latest, n_level)
    short_window = len(tail) < n_level and level_tf != "identity"

    impulse: float | None = None
    if len(periods) >= 2:
        prev = periods[-2]
        x_imp_latest = transform_at_period(values, latest, spec, role="impulse")
        x_imp_prev = transform_at_period(values, prev, spec, role="impulse")
        if x_imp_latest is not None and x_imp_prev is not None:
            impulse = component_level(x_imp_latest, spec, cal) - component_level(
                x_imp_prev, spec, cal
            )

    momentum: float | None = None
    momentum_tf = spec.get("momentum_transform")
    if momentum_tf:
        n_mom = _n_periods_for_transform(str(momentum_tf), spec)
        mom_tail = [v for _, v in consecutive_tail(values, latest, n_mom)]
        if len(mom_tail) == n_mom:
            momentum = apply_scoring_transform(str(momentum_tf), mom_tail, spec)

    return ComponentResult(
        True,
        latest,
        x_latest,
        level_latest,
        impulse,
        short_window=short_window,
        weight=weight,
        momentum=momentum,
    )


def aggregate_dimension(
    components: dict[str, float],
    results: dict[str, ComponentResult],
    cal: dict[str, Any],
) -> dict[str, Any]:
    num = 0.0
    cov = 0.0
    impulse_num = 0.0
    impulse_cov = 0.0
    for name, weight in components.items():
        res = results[name]
        if not res.observed or res.level is None:
            continue
        num += weight * res.level
        cov += weight
        if res.impulse is not None:
            impulse_num += weight * res.impulse
            impulse_cov += weight

    level = num / cov if cov > 0 else None
    impulse = impulse_num / impulse_cov if impulse_cov > 0 else None

    warming = float(cal["impulse_warming_threshold"])
    cooling = float(cal["impulse_cooling_threshold"])
    if impulse is None:
        direction = "static"
    elif impulse >= warming:
        direction = "warming"
    elif impulse <= cooling:
        direction = "cooling"
    else:
        direction = "static"

    return {
        "level": level,
        "impulse": impulse,
        "direction": direction,
        "coverage": cov,
        "temperature_class": temperature_class(level),
    }


def scoring_cutoff(cal: dict[str, Any], histories: dict[str, dict[str, Any]]) -> str:
    """Latest month the LEVEL engine may see.

    The calibration ``as_of`` stays the structural anchor. A later verified
    observation extends the scoring window; it does not move that anchor.
    """
    structural = str(cal.get("as_of") or "2026-09")[:7]
    best_key = period_sort_key(structural)
    best = structural
    for history in histories.values():
        for comp in (history.get("components") or {}).values():
            for obs in comp.get("observations") or []:
                period = obs.get("reference_period")
                if not isinstance(period, str):
                    continue
                try:
                    key = period_sort_key(period)
                except ValueError:
                    continue
                if key > best_key:
                    best_key = key
                    _kind, year, month = parse_period(period)
                    best = f"{year}-{month:02d}"
    return best


def compute_state(
    cal: dict[str, Any] | None = None,
    histories: dict[str, dict[str, Any]] | None = None,
    cutoff: str | None = None,
    with_change: bool = True,
) -> dict[str, Any]:
    cal = cal or load_calibration()
    histories = histories or load_history()
    cutoff = cutoff or scoring_cutoff(cal, histories)

    countries: dict[str, Any] = {}
    for country in COUNTRY_CODES:
        history = histories[country]
        countries[country] = {}
        for dimension in DIMENSIONS:
            weights = cal["weights"][country][dimension]
            comp_results: dict[str, ComponentResult] = {}
            component_state: dict[str, Any] = {}
            for comp_name, weight in weights.items():
                spec = _component_spec(cal, country, dimension, comp_name)
                res = score_component(history, spec, cal, cutoff, float(weight))
                comp_results[comp_name] = res
                lineage = _lineage_for_scored_period(history, spec, cutoff, res.as_of)
                component_state[comp_name] = {
                    "observed": res.observed,
                    "as_of": res.as_of,
                    "transform_value": _r(res.transform_value, 4),
                    "level": _r(res.level),
                    "impulse": _r(res.impulse),
                    "weight": float(weight),
                    "coverage_contribution": float(weight) if res.observed and res.level is not None else 0.0,
                    "short_window": res.short_window,
                    **(
                        {
                            "momentum": {
                                "transform": str(spec["momentum_transform"]),
                                "value": _r(res.momentum, 4),
                                "scored": False,
                            }
                        }
                        if spec.get("momentum_transform")
                        else {}
                    ),
                    "retrieved_at": lineage["retrieved_at"],
                    "release_date": lineage["release_date"],
                    "release_date_status": lineage["release_date_status"],
                }
            agg = aggregate_dimension(weights, comp_results, cal)
            comp_periods = [
                str(state["as_of"])
                for state in component_state.values()
                if isinstance(state, dict) and state.get("as_of")
            ]
            dimension_as_of = (
                max(comp_periods, key=period_sort_key) if comp_periods else None
            )
            countries[country][dimension] = {
                **agg,
                "level": _r(agg["level"]),
                "impulse": _r(agg["impulse"]),
                "coverage": _r(agg["coverage"], 4),
                "as_of": dimension_as_of,
                "components": weights,
                "component_state": component_state,
            }

    if with_change:
        _attach_six_month_change(cal, histories, cutoff, countries)

    return {"cutoff": cutoff, "countries": countries}


CHANGE_MONTHS = 6


def months_before(period: str, months: int) -> str | None:
    """Step a monthly ``YYYY-MM`` period back by ``months`` calendar months."""
    cursor: str | None = period
    for _ in range(months):
        if cursor is None:
            return None
        cursor = month_before(cursor)
    return cursor


def change_direction(change: float | None, cal: dict[str, Any]) -> str | None:
    """Classify a six-month LEVEL change. ``None`` when the change is not observable."""
    if change is None:
        return None
    warming = float(cal.get("change_6m_warming_threshold", 5.0))
    cooling = float(cal.get("change_6m_cooling_threshold", -5.0))
    if change >= warming:
        return "warming"
    if change <= cooling:
        return "cooling"
    return "static"


CHANGE_MAX_STALE_MONTHS = 3


def months_between(earlier: str, later: str) -> int | None:
    """Whole calendar months from ``earlier`` to ``later``; a quarter counts as its last month."""
    try:
        _k1, y1, m1 = parse_period(earlier)
        _k2, y2, m2 = parse_period(later)
    except ValueError:
        return None
    return (y2 - y1) * 12 + (m2 - m1)


def _change_status(dim: dict[str, Any], before: dict[str, Any], cutoff: str) -> str:
    """Why a six-month change is, or is not, reported.

    A change is only a change if the inputs moved on. Without this guard a
    dimension whose latest print is the same one that was on file six months
    ago compares that print with itself and reads as a confident "static".
    """
    if dim.get("level") is None or before.get("level") is None:
        return "level_unavailable"
    if dim.get("coverage") != before.get("coverage"):
        return "coverage_changed"
    now_states = dim.get("component_state") or {}
    then_states = before.get("component_state") or {}
    scored = [name for name, st in now_states.items() if isinstance(st, dict) and st.get("level") is not None]
    if scored and all(
        now_states[name].get("as_of") == (then_states.get(name) or {}).get("as_of") for name in scored
    ):
        return "no_new_observation"
    as_of = dim.get("as_of")
    age = months_between(str(as_of), cutoff) if as_of else None
    if age is None or age > CHANGE_MAX_STALE_MONTHS:
        return "stale_inputs"
    return "ok"


def _attach_six_month_change(
    cal: dict[str, Any],
    histories: dict[str, dict[str, Any]],
    cutoff: str,
    countries: dict[str, Any],
) -> None:
    """Add the rate of change beside each LEVEL.

    ``change_6m`` is the dimension LEVEL at the scoring cutoff minus the same
    LEVEL replayed with the cutoff six months earlier: same anchors, same
    scales, same weights, no new judgment. It is pure description and never
    feeds LEVEL, IMPULSE or ``direction``. It is ``None`` when either LEVEL is
    missing or when the two replays do not share the same component coverage.
    """
    prior_cutoff = months_before(cutoff, CHANGE_MONTHS)
    prior = (
        compute_state(cal, histories, prior_cutoff, with_change=False)["countries"]
        if prior_cutoff
        else {}
    )
    for country, dims in countries.items():
        for dimension, dim in dims.items():
            before = (prior.get(country) or {}).get(dimension) or {}
            change: float | None = None
            level, level_before = dim.get("level"), before.get("level")
            status = _change_status(dim, before, cutoff)
            if status == "ok":
                change = _r(float(level) - float(level_before))
            dim["change_6m"] = change
            dim["direction_6m"] = change_direction(change, cal)
            dim["change_6m_from"] = prior_cutoff if change is not None else None
            dim["change_6m_status"] = status
        if "Labor" in dims:
            dims["Labor"]["unemployment_turn"] = unemployment_turn(cal, histories[country], country, cutoff)


TURN_AVERAGE_MONTHS = 3
TURN_LOOKBACK_MONTHS = 12
TURN_THRESHOLD = 0.2
SAHM_TRIGGER = 0.5
TURN_MAX_STALE_MONTHS = 3


def unemployment_turn(
    cal: dict[str, Any], history: dict[str, Any], country: str, cutoff: str
) -> dict[str, Any] | None:
    """Two-sided Sahm-style reading of the unemployment rate. Descriptive only.

    ``gap`` is the latest three-month average of the unemployment rate minus the
    average of the twelve monthly prints before the latest one. ``state`` is
    ``worsening`` at +0.2 points or more, ``improving`` at -0.2 or less,
    otherwise ``steady``. ``sahm_gap`` is the classic Sahm reading (three-month
    average minus the lowest three-month average of the prior twelve months)
    when enough history is on file, else ``None``.

    Returns ``None`` when the country has no monthly unemployment component or
    more than one of the twelve months before the latest print is missing. One
    missing month is tolerated and listed in ``missing_months``; the three-month
    average then uses the three most recent prints within four months.
    It never feeds LEVEL, IMPULSE or ``direction``.
    """
    try:
        spec = _component_spec(cal, country, "Labor", "unemployment")
    except KeyError:
        return None
    if not spec.get("history_key") or spec.get("observed") is False:
        return None
    values = raw_values_by_period(history, spec, cutoff)
    monthly = {p: v for p, v in values.items() if MONTH_RE.match(p)}
    if not monthly:
        return None
    latest = max(monthly, key=period_sort_key)
    # The twelve calendar months before the latest print, oldest first. One
    # missing month is tolerated and reported; more than that returns None.
    window: list[str] = []
    cursor: str | None = latest
    for _ in range(TURN_LOOKBACK_MONTHS):
        cursor = month_before(cursor) if cursor else None
        if cursor is None:
            break
        window.append(cursor)
    window.reverse()
    missing = [p for p in window if p not in monthly]
    if len(window) < TURN_LOOKBACK_MONTHS or len(missing) > 1:
        return None
    prior12 = [monthly[p] for p in window if p in monthly]
    recent_periods = [p for p in ([latest] + window[::-1][: TURN_AVERAGE_MONTHS]) if p in monthly][:TURN_AVERAGE_MONTHS]
    if len(recent_periods) < TURN_AVERAGE_MONTHS:
        return None
    avg3 = sum(monthly[p] for p in recent_periods) / TURN_AVERAGE_MONTHS
    gap = avg3 - sum(prior12) / len(prior12)
    chain = consecutive_tail(monthly, latest, 2 * TURN_LOOKBACK_MONTHS + TURN_AVERAGE_MONTHS)
    series = [v for _p, v in chain]
    threshold = float(cal.get("unemployment_turn_threshold", TURN_THRESHOLD))
    state = "worsening" if gap >= threshold else "improving" if gap <= -threshold else "steady"
    # A reading on a print more than three months old is not a current reading.
    age = months_between(latest, cutoff)
    stale = age is None or age > TURN_MAX_STALE_MONTHS
    if stale:
        state = "stale"

    sahm_gap: float | None = None
    averages = [
        sum(series[i - TURN_AVERAGE_MONTHS + 1 : i + 1]) / TURN_AVERAGE_MONTHS
        for i in range(TURN_AVERAGE_MONTHS - 1, len(series))
    ]
    if len(averages) >= TURN_LOOKBACK_MONTHS + 1:
        sahm_gap = averages[-1] - min(averages[-(TURN_LOOKBACK_MONTHS + 1) : -1])
    return {
        "as_of": latest,
        "gap": _r(gap),
        "state": state,
        "threshold": threshold,
        "sahm_gap": _r(sahm_gap),
        "sahm_triggered": None if sahm_gap is None or stale else bool(sahm_gap >= SAHM_TRIGGER),
        "months_used": len(prior12) + 1,
        "missing_months": missing,
        "months_stale": age,
    }


def all_levels(state: dict[str, Any]) -> dict[str, dict[str, float | None]]:
    countries = state.get("countries") or state
    if "countries" in state and "cutoff" in state:
        countries = state["countries"]
    return {
        country: {
            dim: countries[country][dim].get("level")
            for dim in DIMENSIONS
        }
        for country in COUNTRY_CODES
    }


def all_impulses(state: dict[str, Any]) -> dict[str, dict[str, float | None]]:
    countries = state.get("countries") or state
    if "countries" in state and "cutoff" in state:
        countries = state["countries"]
    return {
        country: {
            dim: countries[country][dim].get("impulse")
            for dim in DIMENSIONS
        }
        for country in COUNTRY_CODES
    }


def build_lineage(cal: dict[str, Any]) -> str:
    return (
        "V1 structural LEVEL: score 50 = policy/trend anchor from "
        f"{cal.get('methodology', 'TEMPERATURE_LEVEL_CALIBRATION_V1')}; "
        "not the 2026-09-17 cumulative-impulse reindex. "
        "LEVEL = coverage-weighted anchored components; IMPULSE = latest print vs prior print."
    )


def _r(x: float | None, nd: int = 2) -> float | None:
    if x is None:
        return None
    return round(float(x), nd)


def build_score_state(
    cal: dict[str, Any],
    computed: dict[str, Any],
    events_by_dimension: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    events_by_dimension = events_by_dimension or {}
    countries_out: dict[str, Any] = {}
    all_reference_periods: list[str] = []
    all_retrieved: list[str] = []
    for country in COUNTRY_CODES:
        countries_out[country] = {}
        for dimension in DIMENSIONS:
            dim = computed["countries"][country][dimension]
            comp_periods = [
                str(state["as_of"])
                for state in dim["component_state"].values()
                if isinstance(state, dict) and state.get("as_of")
            ]
            for state in dim["component_state"].values():
                if isinstance(state, dict) and state.get("retrieved_at"):
                    all_retrieved.append(str(state["retrieved_at"]))
            all_reference_periods.extend(comp_periods)
            latest_reference_period = (
                max(comp_periods, key=period_sort_key) if comp_periods else None
            )
            entry = {
                "level": dim["level"],
                "impulse": dim["impulse"],
                "direction": dim["direction"],
                "coverage": dim["coverage"],
                "temperature_class": dim["temperature_class"],
                "as_of": dim["as_of"],
                "latest_reference_period": latest_reference_period,
                "components": dim["components"],
                "component_state": dim["component_state"],
                "lineage": build_lineage(cal),
            }
            if "change_6m" in dim:
                entry["change_6m"] = dim["change_6m"]
                entry["direction_6m"] = dim["direction_6m"]
                entry["change_6m_from"] = dim["change_6m_from"]
                entry["change_6m_status"] = dim.get("change_6m_status")
            if "unemployment_turn" in dim:
                entry["unemployment_turn"] = dim["unemployment_turn"]
            ev = events_by_dimension.get(country, {}).get(dimension)
            if ev:
                entry["events"] = ev
            countries_out[country][dimension] = entry

    scoring_cutoff_value = str(computed.get("cutoff") or cal.get("as_of", "")[:7])
    score_inputs_latest_reference_period = (
        max(all_reference_periods, key=period_sort_key) if all_reference_periods else None
    )
    score_inputs_last_ingested_at = _max_iso_timestamp(all_retrieved)
    last_refresh_date = _utc_date_from_iso(score_inputs_last_ingested_at) or str(cal["as_of"])

    return {
        "version": 3,
        "methodology": cal["methodology"],
        "calibration": "data/temperature_calibration.json",
        "as_of": cal["as_of"],
        "calibration_anchor_date": cal["as_of"],
        "scoring_cutoff": scoring_cutoff_value,
        "score_inputs_latest_reference_period": score_inputs_latest_reference_period,
        "score_inputs_last_ingested_at": score_inputs_last_ingested_at,
        "last_refresh_date": last_refresh_date,
        "date_semantics": {
            "as_of": "Immutable calibration anchor for the 1–100 LEVEL engine (not the latest scored input).",
            "calibration_anchor_date": "Same as as_of; when the structural anchors were fixed.",
            "scoring_cutoff": (
                "Latest calendar month present in history that a replay cutoff may include; "
                "not the reference period every dimension card is current through."
            ),
            "score_inputs_latest_reference_period": "Latest reference period among scored components.",
            "score_inputs_last_ingested_at": "Latest retrieved_at among observations used in the current score.",
            "last_refresh_date": "UTC date of score_inputs_last_ingested_at, or the calibration anchor if none.",
            "as_of_representation": (
                "component_period: each dimension as_of is the latest scored component reference period "
                "for that dimension; not the global scoring_cutoff month."
            ),
        },
        "as_of_representation": "component_period",
        "baseline_score": float(cal["neutral_score"]),
        "baseline_meaning": "structural_policy_neutral_not_reindex_date",
        "countries": countries_out,
    }


def _score_state_first_mismatch(left: Any, right: Any, path: str = "") -> str | None:
    if type(left) is not type(right):
        return f"{path or '$'}: type {type(left).__name__} != {type(right).__name__}"
    if isinstance(left, dict):
        left_keys = set(left)
        right_keys = set(right)
        for key in sorted(left_keys | right_keys):
            sub = f"{path}.{key}" if path else str(key)
            if key not in left:
                return f"{sub}: missing in staged"
            if key not in right:
                return f"{sub}: missing in recomputed"
            found = _score_state_first_mismatch(left[key], right[key], sub)
            if found:
                return found
        return None
    if isinstance(left, list):
        if len(left) != len(right):
            return f"{path or '$'}: list length {len(left)} != {len(right)}"
        for idx, (a, b) in enumerate(zip(left, right)):
            found = _score_state_first_mismatch(a, b, f"{path}[{idx}]")
            if found:
                return found
        return None
    if left != right:
        return f"{path or '$'}: {left!r} != {right!r}"
    return None


def _legacy_global_cutoff_dimension_as_ofs(staged: dict[str, Any]) -> bool:
    cutoff = staged.get("scoring_cutoff")
    countries = staged.get("countries") or {}
    for country, dims in countries.items():
        if not isinstance(dims, dict):
            return False
        for dim_name, dim in dims.items():
            if not isinstance(dim, dict):
                return False
            as_of = dim.get("as_of")
            if as_of is None:
                continue
            if str(as_of) != str(cutoff):
                return False
    return True


def _normalize_legacy_global_cutoff_staged(staged: dict[str, Any], recomputed: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(staged)
    countries = normalized.get("countries") or {}
    for _country, dims in countries.items():
        if not isinstance(dims, dict):
            continue
        for _dim_name, dim in dims.items():
            if not isinstance(dim, dict):
                continue
            dim["as_of"] = dim.get("latest_reference_period")
    semantics = normalized.setdefault("date_semantics", {})
    recomputed_semantics = recomputed.get("date_semantics") or {}
    if isinstance(recomputed_semantics.get("scoring_cutoff"), str):
        semantics["scoring_cutoff"] = recomputed_semantics["scoring_cutoff"]
    if isinstance(recomputed_semantics.get("as_of_representation"), str):
        semantics["as_of_representation"] = recomputed_semantics["as_of_representation"]
    normalized["as_of_representation"] = "component_period"
    return normalized


OPTIONAL_READING_KEYS = (
    "change_6m",
    "direction_6m",
    "change_6m_from",
    "change_6m_status",
    "unemployment_turn",
)


def _drop_readings_absent_from_staged(staged: dict[str, Any], recomputed: dict[str, Any]) -> dict[str, Any]:
    """Compare a state staged before the rate-of-change readings existed on its own terms.

    A reading that the staged dimension carries is still compared strictly. Only
    a reading the staged dimension does not have at all is left out of the
    recomputed side, so frozen launches from before 2026-12-14 keep matching.
    """
    staged_countries = staged.get("countries")
    if not isinstance(staged_countries, dict) or not isinstance(recomputed.get("countries"), dict):
        return recomputed
    out = copy.deepcopy(recomputed)
    for country, dims in out["countries"].items():
        if not isinstance(dims, dict):
            continue
        for dimension, entry in dims.items():
            staged_entry = (staged_countries.get(country) or {}).get(dimension)
            if not isinstance(entry, dict) or not isinstance(staged_entry, dict):
                continue
            for key in OPTIONAL_READING_KEYS:
                if key not in staged_entry:
                    entry.pop(key, None)
    return out


def scores_match_staged(staged: dict[str, Any], recomputed: dict[str, Any]) -> str | None:
    """Return None when staged and recomputed match under versioned as_of rules."""
    recomputed = _drop_readings_absent_from_staged(staged, recomputed)
    representation = staged.get("as_of_representation")
    if representation == "component_period":
        return _score_state_first_mismatch(staged, recomputed)

    if representation not in (None, ""):
        return f"as_of_representation: unsupported {representation!r}"

    if not _legacy_global_cutoff_dimension_as_ofs(staged):
        return "legacy staged scores: dimension as_of is not global scoring_cutoff"

    normalized = _normalize_legacy_global_cutoff_staged(staged, recomputed)
    return _score_state_first_mismatch(normalized, recomputed)


def validate_state(state: dict[str, Any]) -> None:
    if state.get("version") != 3:
        raise ValueError("temperature_scores.json must be version 3")
    if set(state.get("countries", {})) != set(COUNTRY_CODES):
        raise ValueError(f"countries must be {'/'.join(COUNTRY_CODES)}")
    for country in COUNTRY_CODES:
        dims = state["countries"][country]
        if set(dims) != set(DIMENSIONS):
            raise ValueError(f"{country} missing dimensions")
        for dimension in DIMENSIONS:
            spec = dims[dimension]
            for field in (
                "level",
                "impulse",
                "direction",
                "coverage",
                "temperature_class",
                "as_of",
                "components",
                "component_state",
                "lineage",
            ):
                if field not in spec:
                    raise ValueError(f"missing {country} {dimension} field {field}")
            weights = spec["components"]
            if abs(sum(float(w) for w in weights.values()) - 1.0) > 1e-9:
                raise ValueError(f"{country} {dimension} weights must sum to 1")
            level = spec["level"]
            if level is not None and not 1.0 <= float(level) <= 100.0:
                raise ValueError(f"{country} {dimension} level out of range")


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    state = json.loads(path.read_text(encoding="utf-8"))
    validate_state(state)
    return state


def iter_path_cutoffs(start: str = "2025-09", end: str = "2026-09") -> list[str]:
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    out: list[str] = []
    while (y, m) <= (ey, em):
        out.append(f"{y}-{m:02d}")
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return out


def build_paths(
    cal: dict[str, Any],
    histories: dict[str, dict[str, Any]],
    start: str = "2025-09",
    end: str | None = None,
) -> dict[str, Any]:
    if end is None:
        end = cap_path_end(scoring_cutoff(cal, histories), histories)
    cutoffs = iter_path_cutoffs(start, end)
    paths: dict[str, Any] = {c: {d: [] for d in DIMENSIONS} for c in COUNTRY_CODES}
    prev_levels: dict[str, dict[str, float | None]] = {
        c: {d: None for d in DIMENSIONS} for c in COUNTRY_CODES
    }

    for cutoff in cutoffs:
        computed = compute_state(cal, histories, cutoff=cutoff, with_change=False)
        for country in COUNTRY_CODES:
            for dimension in DIMENSIONS:
                dim = computed["countries"][country][dimension]
                paths[country][dimension].append(
                    {
                        "period": cutoff,
                        "level": dim["level"],
                        "impulse": dim["impulse"],
                        "direction": dim["direction"],
                        "coverage": dim["coverage"],
                        "source_period": dim.get("as_of"),
                        "provenance": "reconstructed",
                    }
                )
                prev_levels[country][dimension] = dim["level"]

    pathology = scan_pathologies(paths, cal, histories)
    return {
        "version": 1,
        "methodology": cal["methodology"],
        "calibration": "data/temperature_calibration.json",
        "provenance": {
            "series_kind": "reconstructed",
            "label": "RECONSTRUCTED",
            "statement": (
                "Monthly levels are a reconstructed replay of the current LEVEL engine at each cutoff, "
                "using only observations whose reference period is on or before that cutoff. "
                "They are not historical real-time published snapshots."
            ),
            "graph_month": "The path period is the scoring cutoff month, not necessarily the economic source period.",
            "source_period": (
                "source_period is the dimension as_of (latest scored component reference period) at that cutoff. "
                "It may be earlier than the graph month."
            ),
        },
        "derived_composite": {
            "label": "proposed",
            "weights": {"Inflation": 0.40, "Labor": 0.40, "Activity": 0.10, "Consumer": 0.10},
            "formula": "0.40*Inflation + 0.40*Labor + 0.10*Activity + 0.10*Consumer",
            "divergence": "Inflation - Labor",
            "neutral": 50,
            "not": "equal-weight mean",
            "scope": (
                "Dashboard visualization only. Does not replace calibrated levels or the production equal-weight mean."
            ),
        },
        "window": {"start": start, "end": end},
        "pathology": pathology,
        "paths": paths,
    }


def scan_pathologies(
    paths: dict[str, Any],
    cal: dict[str, Any],
    histories: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    max_jump = float(cal["pathology_checks"]["max_abs_month_jump_without_input_jump"])
    max_boundary = int(cal["pathology_checks"]["max_consecutive_boundary_months"])
    findings: list[dict[str, Any]] = []

    for country in COUNTRY_CODES:
        for dimension in DIMENSIONS:
            series = paths[country][dimension]
            for i in range(1, len(series)):
                prev = series[i - 1]["level"]
                cur = series[i]["level"]
                if prev is None or cur is None:
                    continue
                jump = abs(cur - prev)
                if jump > max_jump:
                    findings.append(
                        {
                            "kind": "large_level_jump",
                            "country": country,
                            "dimension": dimension,
                            "from_period": series[i - 1]["period"],
                            "to_period": series[i]["period"],
                            "delta": round(cur - prev, 3),
                            "note": "Inspect component releases; may be legitimate data.",
                        }
                    )

            boundary_run = 0
            boundary_val: float | None = None
            for point in series:
                lvl = point["level"]
                if lvl is not None and (lvl <= 1.01 or lvl >= 99.99):
                    if boundary_val is None or abs(lvl - boundary_val) < 0.05:
                        boundary_run += 1
                        boundary_val = lvl
                    else:
                        boundary_run = 1
                        boundary_val = lvl
                    if boundary_run > max_boundary:
                        findings.append(
                            {
                                "kind": "boundary_compression",
                                "country": country,
                                "dimension": dimension,
                                "period": point["period"],
                                "level": lvl,
                                "consecutive_months": boundary_run,
                            }
                        )
                else:
                    boundary_run = 0
                    boundary_val = None

    return {"max_abs_jump_threshold": max_jump, "findings": findings}


def write_state(path: Path = STATE_PATH) -> dict[str, Any]:
    cal = load_calibration()
    computed = compute_state(cal)
    state = build_score_state(cal, computed)
    validate_state(state)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state


def write_paths(path: Path = PATHS_PATH) -> dict[str, Any]:
    """Rewrite score paths. Published snapshots ride along inside the same file.

    The snapshot list is derived from the repo score file plus any snapshots
    already stored in the repo path document. Writing to a temp path for the
    Pages byte compare therefore matches the committed file and does not create
    a second artifact.
    """
    from scripts.temperature_trends import paths_with_published_snapshot

    cal = load_calibration()
    histories = load_history()
    doc = build_paths(cal, histories)
    prior = None
    if PATHS_PATH.is_file():
        prior = json.loads(PATHS_PATH.read_text(encoding="utf-8"))
    if STATE_PATH.is_file():
        doc = paths_with_published_snapshot(doc, load_state(STATE_PATH), prior if isinstance(prior, dict) else None)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


def print_levels_table(state: dict[str, Any]) -> None:
    levels = all_levels(state)
    print("Current LEVEL (1-100):")
    header = f"{'':6}" + "".join(f"{d:>12}" for d in DIMENSIONS)
    print(header)
    for country in COUNTRY_CODES:
        row = f"{country:6}"
        for dim in DIMENSIONS:
            val = levels[country][dim]
            row += f"{display_score(val):>12}"
        print(row)


def main() -> None:
    parser = argparse.ArgumentParser(description="Temperature LEVEL + IMPULSE engine (V1)")
    parser.add_argument("--write-state", action="store_true")
    parser.add_argument("--write-paths", action="store_true")
    parser.add_argument("--print-levels", action="store_true")
    args = parser.parse_args()

    state: dict[str, Any] | None = None
    if args.write_state:
        state = write_state()
    if args.write_paths:
        write_paths()
    if args.print_levels:
        state = state or load_state()
        print_levels_table(state)


if __name__ == "__main__":
    main()
