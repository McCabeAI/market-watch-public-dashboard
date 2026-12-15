"""Source contracts and transformations for the November 2026 release path.

All monthly rates are percent. BLS history is used only through the target
month. The BEA inputs are frozen at CPI time, strictly before the target.
"""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from statistics import median

from scripts.core_pce_release.history import shift_month
from scripts.core_pce_release.observations import MOM_ABS_LIMIT
from scripts.core_pce_release.snapshot import load_snapshot
from scripts.core_pce_release.supplemental import (
    AIR, AIR_METHOD, WIRELESS, SOFTWARE_CPI, positive, relative,
)

PHYSICIANS = ("PCU6211--6211--", "PCU62111-62111-")
HOSPITALS = "PCU622---622---"
NURSING = "PCU623110623110"
HOMEOWNER = "PCU5241265241262"
LABS = ("PCU621511621511", "PCU621512621512")
SOFTWARE = (SOFTWARE_CPI, "PCU5132105132107", "PCU5182105182105")
DEALERS = {"PCU5231505231502011": 265, "PCU5231505231502012": 266}

# Table 2.4.4 U-D. For 276–279 the source appears on unnumbered rows
# for both premiums and benefits. Apply it once per signed net component.
SEASONAL = {
    174: PHYSICIANS, 177: ("PCU621610621610",),
    184: (HOSPITALS,), 185: (HOSPITALS,), 186: (HOSPITALS,),
    188: (NURSING,), 189: (NURSING,), 207: (AIR,),
    273: (HOMEOWNER,), 274: (HOMEOWNER,), 276: ("PCU524114524114",),
}
DIRECT = {
    262: ("PCU5231505231501011",), 263: ("PCU5231505231501012",),
    265: ("PCU5231505231502011",), 266: ("PCU5231505231502012",),
    267: ("PCU523150523150102",), 269: ("PCU5221105221103",),
    278: ("PCU5241265241266",), 279: ("PCU5241265241261",),
    302: ("PCU5613805613802",),
}
PPI_LEGS = {**SEASONAL, **DIRECT, 50: SOFTWARE[1:], 178: LABS}
# One raw observation per series, even when it informs multiple components.
SERIES_LINE = {}
for _line, _legs in PPI_LEGS.items():
    for _sid in _legs:
        SERIES_LINE.setdefault(_sid, _line)


def ppi_registry() -> dict:
    return {"verified": [
        {"series_id": sid, "role": "pce_component", "source_family": "PPI",
         "pce_lines": [line], "bls_seasonal": "U", "usable_as_pce_rate": False}
        for sid, line in SERIES_LINE.items()
    ]}


@lru_cache(maxsize=1)
def _contracts() -> dict:
    # Pin to the BEA crosswalk reviewed for this version. A changed series,
    # family, source text or seasonal treatment needs a new mapping review.
    return {c["line"]: _signature(c) for c in load_snapshot()["components"]}


def _signature(component: dict) -> tuple:
    return tuple(component.get(k) for k in (
        "nipa_code", "bea_series_code", "source_family", "source_text", "seasonal_status",
    ))


def matches(component: dict) -> bool:
    return _contracts().get(component.get("line")) == _signature(component)


def freeze_inputs(history: dict, cpi: dict, period: str) -> dict:
    def subset(values, lags):
        return {m: str(values[m]) for k in lags if (m := shift_month(period, -k)) in values}

    bea = {}
    for line in PPI_LEGS:
        if line in SEASONAL:
            lags = (12, 13, 24, 25, 36, 37)
        elif line in (50, 178):
            lags = range(1, 14 if line == 50 else 26)
        elif line in DEALERS.values():
            lags = (1, 2, 3)
        else:
            continue
        bea[str(line)] = subset(history["lines"].get(str(line), {}).get("indexes", {}), lags)
    return {"period": period, "bea": bea, SOFTWARE_CPI: subset(cpi.get(SOFTWARE_CPI, {}), range(14))}


def change(series, period):
    ratio = relative(series, period)
    return None if ratio is None else (ratio - 1) * 100


def level_pair(series, period):
    return [str(series[shift_month(period, -1)]), str(series[period])]


def two_leg(line, indexes, points, period):
    """Infer the first share only from sufficiently separated historical legs."""
    first, second = WIRELESS if line == 285 else LABS
    a, b = points.get(first, {}), points.get(second, {})
    x, y = change(a, period), change(b, period)
    if x is None or y is None or max(abs(x), abs(y)) > MOM_ABS_LIMIT:
        return None
    shares = []
    for lag in range(1, 25):
        m = shift_month(period, -lag)
        u, v, actual = change(a, m), change(b, m), change(indexes, m)
        if None not in (u, v, actual) and abs(u - v) > Decimal("0.10"):
            shares.append((actual - v) / (u - v))
    if len(shares) < 6:
        return None
    alpha = median(shares)
    if not 0 <= alpha <= 1:
        return None
    return alpha*x + (1-alpha)*y, {
        "weights": {first: str(alpha), second: str(1-alpha)}, "usable_months": len(shares),
        "levels": {first: level_pair(a, period), second: level_pair(b, period)},
    }


def software(indexes, points, period):
    def blend(m):
        values = [change(points.get(sid, {}), m) for sid in SOFTWARE]
        if None in values or max(map(abs, values)) > MOM_ABS_LIMIT:
            return None
        return (3*values[0] + values[1] + values[2]) / 5

    current = blend(period)
    if current is None:
        return None
    residuals = []
    for lag in range(1, 13):
        m = shift_month(period, -lag)
        observed, proxy = change(indexes, m), blend(m)
        if observed is not None and proxy is not None:
            residuals.append(observed - proxy)
    if len(residuals) < 8:
        return None
    adjustment = median(residuals)
    return current + adjustment, {
        "weights": dict(zip(SOFTWARE, ("0.6", "0.2", "0.2"))),
        "usable_months": len(residuals), "median_residual_pp": str(adjustment),
        "levels": {sid: level_pair(points[sid], period) for sid in SOFTWARE},
    }


def dealer_levels_ok(sid, period, points, indexes):
    """Exception only for validated volatile dealer series, never a global cap change."""
    if sid not in DEALERS:
        return False
    current = change(points, period)
    if current is None:
        return False
    for lag in (1, 2):
        m = shift_month(period, -lag)
        bea, raw = change(indexes, m), change(points, m)
        if bea is None or raw is None or abs(bea - raw) > Decimal("0.055"):
            return False
    past = [change(points, shift_month(period, -j)) for j in range(1, 37)]
    return None not in past and abs(current) <= max(map(abs, past))


def consistent_pair(obs, period):
    """Verify a current two-level observation before any outlier exception."""
    if obs.get("period") != period or obs.get("series_id") not in DEALERS:
        return False
    prior, level = positive(obs.get("prior_index_level")), positive(obs.get("index_level"))
    if not prior or not level:
        return False
    try:
        supplied = Decimal(str(obs.get("mom_percent")))
        return supplied.is_finite() and abs(supplied - (level / prior - 1)*100) <= Decimal("1e-7")
    except ArithmeticError:
        return False


def verified_series(observations, period):
    """Quarantine conflicting, malformed, simulated and wrong-line raw input."""
    accepted, rejected = {}, set()
    for obs in observations:
        sid = obs.get("series_id")
        if sid not in SERIES_LINE or obs.get("period") != period:
            continue
        levels = obs.get("source_indexes") or {}
        val = change(levels, period)
        try:
            supplied = Decimal(str(obs.get("mom_percent")))
        except ArithmeticError:
            supplied = Decimal("NaN")
        if (obs.get("source_family") != "PPI" or obs.get("simulated")
                or obs.get("role") != "raw_bls_reference" or obs.get("seasonal_status") != "BLS_NSA"
                or obs.get("line") != SERIES_LINE[sid] or val is None or not supplied.is_finite()
                or abs(val - supplied) > Decimal("1e-7")
                or positive(obs.get("index_level")) != positive(levels.get(period))
                or positive(obs.get("prior_index_level")) != positive(levels.get(shift_month(period, -1)))
                or (abs(val) > MOM_ABS_LIMIT and sid not in DEALERS)
                or (sid in accepted and accepted[sid] != levels)):
            rejected.add(sid)
        else:
            accepted[sid] = levels
    return {sid: values for sid, values in accepted.items() if sid not in rejected}, rejected


def project(line, component, frozen, points, period):
    """Return a complete replacement with provenance or a reason to preserve CPI time."""
    if frozen.get("period") != period or component.get("line") != line or not matches(component):
        return None, "source_contract_mismatch"
    ids = PPI_LEGS[line]
    if any(sid not in points for sid in ids):
        return None, "required_leg_missing"
    indexes = frozen.get("bea", {}).get(str(line), {})
    note = {"period": period, "levels": {sid: level_pair(points[sid], period) for sid in ids}}
    if line in (50, 178):
        if line == 50:
            if not frozen.get(SOFTWARE_CPI):
                return None, "software_cpi_missing"
            modeled = software(indexes, {**points, SOFTWARE_CPI: frozen[SOFTWARE_CPI]}, period)
            method = "software_blend_residual_12m"
        else:
            modeled = two_leg(line, indexes, points, period)
            method = "lab_blend_24m"
        if modeled is None:
            return None, "insufficient_composite_inputs"
        estimate, meta = modeled
        note.update(meta)
        assumption = "Estimated composite using current source prices and prior BEA history."
    else:
        sid = ids[0]
        raw = change(points[sid], period)
        if raw is None:
            return None, "missing_level_pair"
        note["raw_mom_percent"] = str(raw)
        if abs(raw) > MOM_ABS_LIMIT:
            if not dealer_levels_ok(sid, period, points[sid], indexes):
                return None, "dealer_move_unverified"
            note["outlier_validation"] = "two_prior_bea_matches_and_36m_range"
        if line in DIRECT:
            return (raw, "observed_bls_ppi_nsa", note, "Current unadjusted PPI index ratio per BEA source table."), None
        factors = {}
        for lag in (12, 24, 36):
            m = shift_month(period, -lag)
            bea, bls = relative(indexes, m), relative(points[sid], m)
            if not bea or not bls:
                return None, "missing_seasonal_history"
            factors[m] = bea / bls
        if line == 174:
            other = points[ids[1]]
            for m in (period, *factors):
                alt = change(other, m)
                if alt is None or abs(alt - change(points[sid], m)) > Decimal("1e-7"):
                    return None, "ambiguous_physician_conflict"
        estimate = (100 + raw)*median(factors.values()) - 100
        note["factors"] = {m: str(v) for m, v in factors.items()}
        method = AIR_METHOD if line == 207 else "ppi_same_month_median_3y"
        assumption = "PPI relative times the median same-month BEA/PPI ratio over three prior years."
    if abs(estimate) > MOM_ABS_LIMIT:
        return None, "modeled_rate_out_of_range"
    return (estimate, method, note, assumption), None
