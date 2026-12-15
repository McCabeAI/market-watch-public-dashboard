"""Offline revised-vintage sensitivity test, conditional on the November coverage pattern.

Run as a module with paths to Section2All_xls.xlsx, cu.data.0.Current and
pc.data.0.Current, respectively. No downloads, writes or production defaults.
"""
from __future__ import annotations

import argparse
import hashlib
from decimal import Decimal
from pathlib import Path
from statistics import mean, median

from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.bea_workbook import parse_bea_workbook
from scripts.core_pce_release.forecast_policy import WORKBOOK_SHA256, rule_for_component
from scripts.core_pce_release.history import shift_month
from scripts.core_pce_release.self_prepare import _select_weight_quarter
from scripts.core_pce_release.snapshot import load_snapshot
from scripts.core_pce_release.supplemental import AIR, AIR_LINE, CPI_ALIASES, air_projection, relative, verified_alias

# Evaluation cohort only. Hold direct observations fixed at the BEA outcome.
CARRIED = {
    36, 50, 54, 68, 110, 130, 135, 139, 144, 167, 180, 181, 216, 220, 221, 251,
    257, 271, 283, 284, 285, 295, 297, 301, 304, 310, 312, 313, 314, 318, 319,
    320, 321, 322, 323, 324, 325, 326, 329, 330, 331, 332, 339, 345, 346, 347,
    348, 349, 350, 351, 352, 353, 354, 355, 364, 365,
}
MEDIAN_12 = {147, 148, 156, 163, 178, 255, 256, 268, 276, 277, 278, 279, 328,
             335, 336, 337, 358, 361, 362, 363, 366, 367, 368}
PENDING = {111, 174, 177, 188, 189, 207, 265, 269, 274, 299, 305, 360}
BRIDGED = {184, 185, 186, 262, 263, 266, 267, 273, 302, 359}
SOFTWARE = ("CUUR0000SEEE02", "PCU5132105132107", "PCU5182105182105")


def series_from_files(paths, ids):
    data = {sid: {} for sid in ids}
    for path in paths:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for raw in stream:
                digest.update(raw)
                fields = raw.split()
                if len(fields) < 4:
                    continue
                sid, year, month, level = [x.decode("ascii") for x in fields[:4]]
                if sid in data and "M01" <= month <= "M12" and level != "-":
                    data[sid][year + "-" + month[1:]] = level
        print(path.name, digest.hexdigest())
    missing = [k for k, v in data.items() if not v]
    if missing:
        raise ValueError(f"Missing series {missing}")
    return data


def change(series, month):
    ratio = relative(series, month)
    return (ratio - 1) * 100 if ratio else None


def projections(i, row, history, raw, month, bridges, actual):
    if i not in CARRIED | PENDING | MEDIAN_12 | BRIDGED:
        return [actual] * 4
    prior = [change(history, shift_month(month, -k)) for k in range(1, 37)]
    old = prior[0]
    if i in PENDING | BRIDGED:
        old = median(prior)
    if i in MEDIAN_12:
        old = median(prior[:12])
    if i in BRIDGED:
        series = raw[bridges[i]]
        current = change(series, month)
        previous = change(series, shift_month(month, -1))
        if current is not None and previous is not None:
            old = prior[0] + current - previous
    new = old
    if i in CARRIED:
        alias = verified_alias(row, history, raw, month)
        if alias:
            new = alias[1]
        rule = rule_for_component(row)
        if rule == "trailing_mean_12":
            new = mean(prior[:12])
        elif rule == "trailing_median_12":
            new = median(prior[:12])
    if i == AIR_LINE:
        projection = air_projection(row, history, raw[AIR], month)
        if projection:
            new = Decimal(projection["mom_percent"])
    ces = new
    if i in CARRIED and "BLS CES data" in (row.get("source_text") or ""):
        ces = mean(prior[:12])
    software = new
    if i == 50:
        legs = [change(raw[sid], month) for sid in SOFTWARE]
        if None not in legs:
            software = (3 * legs[0] + legs[1] + legs[2]) / 5
    return old, new, ces, software


def replay(workbook, cu, pc):
    book = parse_bea_workbook(workbook.read_bytes())
    if book["sha256"] != WORKBOOK_SHA256:
        raise ValueError("Expected the November 25, 2026 BEA vintage")
    bridges = {line: item["series_id"] for item in load_registry()["verified"]
               if item["source_family"] == "PPI" for line in item["pce_lines"] if line in BRIDGED}
    ids = {AIR, *bridges.values(), *SOFTWARE, *(sid for sid, _ in CPI_ALIASES.values())}
    raw = series_from_files([cu, pc], ids)
    rows = load_snapshot()["components"]
    totals = book["quarterly"][374]["quarters"]
    errors = {key: [] for key in ("incumbent", "v2", "v2 + CES", "v2 + software")}
    for j in range(130):
        month = shift_month("2016-01", j)
        quarter = _select_weight_quarter(shift_month(month, -1), list(totals))
        target = change(book["monthly"][374]["indexes"], month)
        est = [Decimal(0)] * len(errors)
        for row in rows:
            i = row["line"]
            history = book["monthly"][i]["indexes"]
            weight = row["sign"] * Decimal(book["quarterly"][i]["quarters"][quarter]) / Decimal(totals[quarter])
            rates = projections(i, row, history, raw, month, bridges, change(history, month))
            est = [v + weight * rate for v, rate in zip(est, rates)]
        for key, v in zip(errors, est):
            errors[key].append(100 * (v - target))
    print("MAE in bp | Jan16-Oct24 | Nov24-Oct26 | first 12 | last 12 | 24m RMSE")
    for key, values in errors.items():
        windows = (values[:106], values[106:], values[106:118], values[118:])
        rmse = mean(v * v for v in values[106:]).sqrt()
        print(key, *[round(mean(map(abs, w)), 3) for w in windows], round(rmse, 3))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("workbook", "cu", "pc"):
        parser.add_argument(name, type=Path)
    replay(**vars(parser.parse_args()))
