"""Additional release inputs. Raw domestic air PPI is never a direct PCE rate."""

from decimal import Decimal
from statistics import median

from scripts.core_pce_release.history import shift_month
from scripts.core_pce_release.observations import MOM_ABS_LIMIT

# FAQ 521 source labels and underlying NIPA codes. An identity check is also
# required, so a renamed or reclassified component fails closed.
_APPAREL = ("CUUR0000SEGD04", "Apparel services other than laundry and drycleaning")
_SEWING = ("CUUR0000SERE02", "Sewing machines, fabrics, and supplies")
CPI_ALIASES = {
    "DHDWRC": ("CUSR0000SEHM01", "Tools, hardware, and supplies"),
    "DEYERC": ("CUUR0000SEMC03", "Eyeglasses and eyecare"),
    "DCSMRC": _SEWING,
    "DSEWRC": _SEWING,
    "DCOSRC": ("CUUR0000SEGB02", "Cosmetics/perfumes/bath/nail preparations and implements"),
    "DSTYRC": ("CUSR0000SS33032", "Stationery, stationery supplies, and gift wrap"),
    "DWSMRC": ("CUUR0000SEHG01", "Water and sewage maintenance"),
    "DMPCRC": _APPAREL,
    "DLGRRC": _APPAREL,
    "DSCLRC": _APPAREL,
    "DMSERC": ("CUSR0000SEHP03", "Moving, storage, and freight expenses"),
}
# Six inactive catalog references cannot provide a current monthly pair.
# Keep the archived registry intact for locked vintages.
INACTIVE = {"CUUR0000SS45031", "CUUR0000SS61021", "CUUR0000SS62051",
            "CUUR0000SS62052", "CUUR0000SEHP04", "CUUR0000SEHP"}
WIRELESS = ("CUUR0000SEED03", "CUUR0000SSEE041")
SOFTWARE_CPI = "CUUR0000SEEE02"
# Line 156 uses the published equivalent at 159. Both legs under 277 use all items.
EXTRA_CPI = {
    156: "CUSR0000SEHA", 251: "CUSR0000SEHB01", 277: "CUSR0000SA0",
    295: "CUSR0000SEEB02", 297: "CUSR0000SEEB04", 312: "CUUR0000SEGD03",
}
AIR = "PCU4811114811111"
AIR_LINE = 207
AIR_METHOD = "domestic_air_same_month_median_3y"


def cpi_plan(ordered: list[str], release: str) -> list[str]:
    if release < "2026-11":
        return ordered
    active = [sid for sid in ordered if sid not in INACTIVE]
    return list(dict.fromkeys([*active, *(sid for sid, _ in CPI_ALIASES.values()),
                               *EXTRA_CPI.values(), *WIRELESS, SOFTWARE_CPI]))


def ppi_plan(ordered: list[str], release: str) -> list[str]:
    if release < "2026-11" or not ordered:
        return ordered
    from scripts.core_pce_release.reviewed_inputs import SERIES_LINE

    return list(dict.fromkeys([*ordered, *SERIES_LINE]))


def positive(value) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except ArithmeticError:
        return None
    return d if d.is_finite() and d > 0 else None


def relative(points: dict, period: str) -> Decimal | None:
    level = positive(points.get(period))
    prior = positive(points.get(shift_month(period, -1)))
    return level / prior if level and prior else None


def verified_alias(row: dict, indexes: dict, points: dict, period: str) -> tuple[str, Decimal] | None:
    match = CPI_ALIASES.get(row.get("nipa_code"))
    if row.get("line") in EXTRA_CPI:
        from scripts.core_pce_release.reviewed_inputs import matches

        if not matches(row):
            return None
        sid = EXTRA_CPI[row["line"]]
    else:
        if not match or row.get("source_family") != "CPI":
            return None
        sid, label = match
        seasonal = "SA" if sid.startswith("CUSR") else "NSA"
        if row.get("seasonal_status") != seasonal or row.get("source_text") != "CPI " + label:
            return None
    series = points.get(sid) or {}
    for lag in (1, 2):
        month = shift_month(period, -lag)
        bls = relative(series, month)
        bea = relative(indexes, month)
        if not bls or not bea or abs(bls - bea) * 100 > Decimal("0.055"):
            return None
    observed = relative(series, period)
    if not observed or abs(observed - 1) * 100 > MOM_ABS_LIMIT:
        return None
    return sid, (observed - 1) * 100


def air_projection(component: dict, indexes: dict, ppi: dict, period: str) -> dict | None:
    """Estimate the calendar effect from the past three matched price relatives."""
    if (component.get("nipa_code") != "DAITRC" or component.get("source_family") != "PPI"
            or component.get("source_text") != "PPI Domestic scheduled passenger air transportation"
            or component.get("seasonal_status") != "SA by BEA"):
        return None
    factors = {}
    for years in (1, 2, 3):
        month = shift_month(period, -12 * years)
        bea = relative(indexes, month)
        bls = relative(ppi, month)
        if not bea or not bls:
            return None
        factors[month] = bea / bls
    current = relative(ppi, period)
    if not current or abs(current - 1) * 100 > MOM_ABS_LIMIT:
        return None
    estimate = (current * median(factors.values()) - 1) * 100
    if abs(estimate) > MOM_ABS_LIMIT:
        return None
    return {
        "period": period,
        "raw_mom_percent": str((current - 1) * 100),
        "factors": {key: str(value) for key, value in factors.items()},
        "mom_percent": str(estimate),
    }
