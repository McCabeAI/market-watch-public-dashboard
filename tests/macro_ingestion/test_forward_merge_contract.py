"""Forward-only label merge contract, projection audit, and Dec 2026 CA consumer replay."""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.macro_ingestion.canonical_bridge import merge_scored_points
from scripts.macro_ingestion.contract import load_catalog
from scripts.macro_ingestion.score_bridge import points_from_observation_stores
from scripts.run_state.identity import normalize_score_point, projection_for
from scripts.temperature_level import (
    CALIBRATION_PATH,
    HISTORY_DIR,
    load_calibration,
    load_history,
    parse_period,
    period_sort_key,
)
from tests.dec1_lineage_fixture import (
    CHECKED_AT as CHECKED_AT_DEC01,
    OBSERVATIONS_DIR as DEC1_OBSERVATIONS,
    load_dec1_calibration,
    load_dec1_catalog,
    load_dec1_history,
)

HISTORY_PATH_CA = HISTORY_DIR / "ca.json"
SCORES_PATH = ROOT / "data" / "temperature_scores.json"
CHECKED_AT_FORWARD = "2027-06-15T12:00:00Z"

FORWARD_LABEL_EXPECTED: dict[str, tuple[bool, bool]] = {
    "CA.Labor.unemployment": (True, False),
    "CA.Labor.employment": (True, False),
    "CA.Labor.wages": (True, False),
    "CA.Inflation.headline": (False, True),
    "CA.Consumer.retail": (False, True),
    "CA.Consumer.income": (False, True),
    "CA.Consumer.spending": (False, True),
}

FREQUENCY_SPLIT_EXCEPTION = frozenset({"CA.Activity.gdp_domestic_demand"})
EQUAL_MEAN_EXCEPTION = frozenset({"CA.Inflation.underlying"})
COMBINED_FEED_EXCEPTION = frozenset({"AU.Activity.gdp_domestic_demand"})
COMPOUND_TOKEN_EXCEPTION = frozenset({"AU.Consumer.confidence"})
RETIRED_UNOBSERVED = frozenset({"AU.Consumer.retail", "CA.Consumer.confidence"})
NULL_SCORE_IDENTITY = frozenset(
    {"US.Activity.services_surveys", "US.Activity.manufacturing_surveys"}
)

EXPLICIT_EXCEPTIONS = (
    FREQUENCY_SPLIT_EXCEPTION
    | EQUAL_MEAN_EXCEPTION
    | COMBINED_FEED_EXCEPTION
    | COMPOUND_TOKEN_EXCEPTION
    | RETIRED_UNOBSERVED
    | NULL_SCORE_IDENTITY
    | frozenset(FORWARD_LABEL_EXPECTED)
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _weighted_catalog_rows(catalog: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in catalog.get("series") or []:
        if str(row.get("role") or "") != "scored":
            continue
        try:
            weight = float(row.get("weight") or 0.0)
        except (TypeError, ValueError):
            weight = 0.0
        if weight <= 0.0:
            continue
        rows.append(row)
    return rows


def _classification(concept_id: str) -> str:
    if concept_id in FORWARD_LABEL_EXPECTED:
        return "forward_label"
    if concept_id in FREQUENCY_SPLIT_EXCEPTION:
        return "frequency_split_exception"
    if concept_id in EQUAL_MEAN_EXCEPTION:
        return "equal_mean_exception"
    if concept_id in COMBINED_FEED_EXCEPTION:
        return "combined_feed_exception"
    if concept_id in COMPOUND_TOKEN_EXCEPTION:
        return "compound_token_exception"
    if concept_id in RETIRED_UNOBSERVED:
        return "retired_unobserved"
    if concept_id in NULL_SCORE_IDENTITY:
        return "null_score_identity"
    return "identity"


def _dormant_label(projection: Any) -> bool:
    if projection is None:
        return False
    if projection.kind != "label":
        return False
    if projection.rewrite or projection.rewrite_forward_only:
        return False
    return projection.source_series_id != projection.score_series_id


def _next_period(period: str) -> str | None:
    try:
        kind, year, num = parse_period(period)
    except ValueError:
        return None
    if kind == "M":
        if num >= 12:
            return f"{year + 1}-01"
        return f"{year}-{num + 1:02d}"
    quarter = num // 3
    if quarter >= 4:
        return f"{year + 1}-Q1"
    return f"{year}-Q{quarter + 1}"


def _catalog_by_id(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(row["id"]): row for row in catalog.get("series") or [] if row.get("id")}


def _latest_matching_observation(
    component: dict[str, Any],
    *,
    score_series_id: str | None,
    source_transformation: str,
) -> tuple[str, float] | None:
    latest_period: str | None = None
    latest_value: float | None = None
    for obs in component.get("observations") or []:
        if str(obs.get("transformation") or "") != source_transformation:
            continue
        obs_sid = obs.get("series_id")
        if score_series_id and obs_sid and str(obs_sid) != score_series_id:
            continue
        period = obs.get("reference_period") or obs.get("period")
        if not isinstance(period, str):
            continue
        try:
            parse_period(period)
        except ValueError:
            continue
        if latest_period is None or period_sort_key(period) > period_sort_key(latest_period):
            latest_period = period
            try:
                latest_value = float(obs.get("value"))
            except (TypeError, ValueError):
                latest_value = None
    if latest_period is None or latest_value is None:
        return None
    return latest_period, latest_value


def _obs_row(
    component: dict[str, Any],
    *,
    period: str,
    series_id: str,
    transformation: str,
) -> dict[str, Any] | None:
    for obs in component.get("observations") or []:
        if obs.get("reference_period") != period:
            continue
        if str(obs.get("series_id") or "") != series_id:
            continue
        if str(obs.get("transformation") or "") != transformation:
            continue
        return obs
    return None


class ForwardMergeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()
        cls.calibration = load_calibration(CALIBRATION_PATH)
        cls.histories = load_history(HISTORY_DIR)
        cls.by_id = _catalog_by_id(cls.catalog)

    def test_weighted_series_projection_audit(self) -> None:
        rows = _weighted_catalog_rows(self.catalog)
        table_ids = set(self.by_id)
        for row in rows:
            concept_id = str(row["id"])
            self.assertIn(concept_id, table_ids, msg=f"missing catalog row for {concept_id}")
            kind = _classification(concept_id)
            projection = projection_for(concept_id)
            comp = self.calibration["components"].get(concept_id)
            self.assertIsInstance(comp, dict, msg=f"missing calibration for {concept_id}")

            if kind == "forward_label":
                self.assertIsNotNone(projection)
                expected_rw, expected_fwd = FORWARD_LABEL_EXPECTED[concept_id]
                self.assertEqual(projection.kind, "label", concept_id)
                self.assertNotEqual(projection.source_series_id, projection.score_series_id)
                self.assertEqual(
                    projection.source_transformation,
                    projection.score_transformation,
                    concept_id,
                )
                self.assertEqual(projection.rewrite, expected_rw, concept_id)
                self.assertEqual(projection.rewrite_forward_only, expected_fwd, concept_id)

            elif kind == "frequency_split_exception":
                self.assertIsNotNone(projection)
                self.assertEqual(projection.kind, "frequency_split")
                self.assertTrue(
                    projection.rewrite,
                    "quarterly score path already rewrites when rewrite is True; "
                    "monthly industry GDP stays context; not a same-series label alias.",
                )

            elif kind == "equal_mean_exception":
                self.assertIsNotNone(projection)
                self.assertEqual(projection.kind, "equal_mean_components")
                self.assertFalse(projection.rewrite)

            elif kind == "combined_feed_exception":
                self.assertIsNotNone(projection)
                self.assertEqual(projection.kind, "combined_feed")
                self.assertFalse(projection.rewrite)

            elif kind == "compound_token_exception":
                self.assertIsNotNone(projection)
                self.assertEqual(projection.kind, "compound_token")
                self.assertFalse(projection.rewrite)

            elif kind == "retired_unobserved":
                self.assertFalse(comp.get("observed"))

            elif kind == "null_score_identity":
                self.assertIsNone(comp.get("series_id"))
                self.assertIsNone(projection_for(concept_id))

            elif kind == "identity":
                self.assertEqual(row.get("series_id"), comp.get("series_id"), concept_id)
                self.assertFalse(_dormant_label(projection), concept_id)
            else:
                self.fail(f"unknown classification {kind} for {concept_id}")

        classified = {_classification(str(row["id"])) for row in rows}
        self.assertIn("identity", classified)
        self.assertEqual(len(rows), len({str(row["id"]) for row in rows}))
        for row in rows:
            cid = str(row["id"])
            if cid in EXPLICIT_EXCEPTIONS:
                self.assertNotEqual(
                    _classification(cid),
                    "identity",
                    msg=f"{cid} listed as exception but classified identity",
                )

    def test_next_period_merge_forward_labels_and_identity(self) -> None:
        skipped: list[str] = []
        targets = list(FORWARD_LABEL_EXPECTED) + [
            str(row["id"])
            for row in _weighted_catalog_rows(self.catalog)
            if _classification(str(row["id"])) == "identity"
        ]
        for concept_id in targets:
            with self.subTest(concept_id=concept_id):
                row = self.by_id[concept_id]
                comp_spec = self.calibration["components"][concept_id]
                score_sid = comp_spec.get("series_id")
                if not score_sid:
                    if concept_id in FORWARD_LABEL_EXPECTED:
                        self.fail(f"forward_label {concept_id} missing score series_id")
                    skipped.append(f"{concept_id}: null calibration series_id")
                    continue
                src_tf = str(comp_spec.get("source_transformation") or "")
                country = str(row.get("country") or concept_id.split(".", 1)[0])
                history_key = comp_spec.get("history_key")
                component = (self.histories.get(country) or {}).get("components", {}).get(history_key)
                if not isinstance(component, dict):
                    if concept_id in FORWARD_LABEL_EXPECTED:
                        self.fail(f"forward_label {concept_id} missing history component")
                    skipped.append(f"{concept_id}: missing history component")
                    continue

                latest = _latest_matching_observation(
                    component, score_series_id=score_sid, source_transformation=src_tf
                )
                if latest is None:
                    if concept_id in FORWARD_LABEL_EXPECTED:
                        self.fail(f"forward_label {concept_id} has no parseable latest observation")
                    skipped.append(f"{concept_id}: no matching history observation")
                    continue
                latest_period, latest_value = latest
                next_period = _next_period(latest_period)
                if next_period is None:
                    if concept_id in FORWARD_LABEL_EXPECTED:
                        self.fail(f"forward_label {concept_id}: cannot parse latest period {latest_period}")
                    skipped.append(f"{concept_id}: cannot compute next period from {latest_period}")
                    continue

                catalog_sid = str(row.get("series_id") or "")
                new_value = latest_value + 0.5
                point = {
                    "country": country,
                    "catalog_id": concept_id,
                    "role": "scored",
                    "series_id": catalog_sid,
                    "period": next_period,
                    "value": new_value,
                    "transformation": src_tf,
                    "revision_status": "final",
                }
                work = copy.deepcopy(self.histories)
                before_prev = _obs_row(
                    work[country]["components"][history_key],
                    period=latest_period,
                    series_id=score_sid,
                    transformation=src_tf,
                )
                self.assertIsNotNone(before_prev, concept_id)
                before_val = float(before_prev["value"])

                _kind, checked_year, checked_month = parse_period(next_period)
                result = merge_scored_points(
                    work,
                    self.calibration,
                    [point],
                    checked_at=f"{checked_year}-{checked_month:02d}-28T00:00:00Z",
                )
                appended = [e for e in result.get("appended") or [] if e.get("id") == concept_id]
                self.assertEqual(
                    len(appended),
                    1,
                    msg=f"{concept_id} merge={result}",
                )
                self.assertEqual(appended[0]["reference_period"], next_period)
                self.assertEqual(appended[0]["series_id"], score_sid)
                self.assertEqual(appended[0]["transformation"], src_tf)

                after_comp = work[country]["components"][history_key]
                after_prev = _obs_row(
                    after_comp,
                    period=latest_period,
                    series_id=score_sid,
                    transformation=src_tf,
                )
                self.assertIsNotNone(after_prev)
                self.assertAlmostEqual(float(after_prev["value"]), before_val)
                new_row = _obs_row(
                    after_comp,
                    period=next_period,
                    series_id=score_sid,
                    transformation=src_tf,
                )
                self.assertIsNotNone(new_row)
                self.assertAlmostEqual(float(new_row["value"]), new_value)
                if concept_id in FORWARD_LABEL_EXPECTED:
                    proj = projection_for(concept_id)
                    self.assertIsNotNone(proj)
                    self.assertEqual(new_row.get("source_series_id"), proj.source_series_id)

        allowed_skips = {"NZ.Consumer.confidence: null calibration series_id"}
        extra = [s for s in skipped if s not in allowed_skips]
        self.assertEqual(extra, [], msg=f"unexpected next-period skips: {extra}; recorded={skipped}")

    def test_exception_projections_do_not_rewrite(self) -> None:
        equal_mean = {
            "country": "CA",
            "catalog_id": "CA.Inflation.underlying",
            "series_id": "CPI_trim_and_median_yoy",
            "transformation": "yoy_pct",
            "period": "2026-09",
            "value": 1.85,
        }
        em_snap = copy.deepcopy(equal_mean)
        self.assertIsNone(normalize_score_point(equal_mean, checked_at=CHECKED_AT_FORWARD))
        self.assertEqual(equal_mean["series_id"], em_snap["series_id"])

        combined = {
            "country": "AU",
            "catalog_id": "AU.Activity.gdp_domestic_demand",
            "series_id": "A2304370T;A2304183K",
            "transformation": "qoq_pct",
            "period": "2026-Q2",
            "value": 0.4,
        }
        cb_snap = copy.deepcopy(combined)
        self.assertIsNone(normalize_score_point(combined, checked_at=CHECKED_AT_FORWARD))
        self.assertEqual(combined, cb_snap)

        compound = {
            "country": "AU",
            "catalog_id": "AU.Consumer.confidence",
            "series_id": "A85198689C",
            "transformation": "index_level_or_mom_pct",
            "period": "2026-09",
            "value": 90.0,
        }
        cp_snap = copy.deepcopy(compound)
        self.assertIsNone(normalize_score_point(compound, checked_at=CHECKED_AT_FORWARD))
        self.assertEqual(compound["series_id"], cp_snap["series_id"])

        work = copy.deepcopy(self.histories)
        for concept_id in RETIRED_UNOBSERVED:
            row = self.by_id[concept_id]
            point = {
                "country": row["country"],
                "catalog_id": concept_id,
                "role": "scored",
                "series_id": row.get("series_id") or "placeholder",
                "period": "2026-09",
                "value": 1.0,
                "transformation": row.get("transform") or "index_level",
            }
            result = merge_scored_points(
                work, self.calibration, [point], checked_at=CHECKED_AT_FORWARD
            )
            reasons = [s for s in result.get("skipped") or [] if s.get("id") == concept_id]
            self.assertTrue(
                any(s.get("reason") == "retired_unobserved" for s in reasons),
                msg=f"{concept_id} skipped={reasons}",
            )

    def test_dec01_ca_consumer_forward_only_merge(self) -> None:
        ca_sha_before = _sha256_file(HISTORY_PATH_CA)
        scores_sha_before = _sha256_file(SCORES_PATH)
        pinned_history = load_dec1_history()
        pinned_calibration = load_dec1_calibration()

        with tempfile.TemporaryDirectory() as tmp:
            obs_dir = Path(tmp) / "observations"
            obs_dir.mkdir()
            shutil.copy2(DEC1_OBSERVATIONS / "ca.json", obs_dir / "ca.json")
            points = points_from_observation_stores(
                observations_dir=obs_dir,
                catalog=load_dec1_catalog(),
                checked_at=CHECKED_AT_DEC01,
            )

        work = copy.deepcopy(pinned_history)
        other_countries = {c: copy.deepcopy(v) for c, v in work.items() if c != "CA"}

        merge_scored_points(
            work,
            pinned_calibration,
            points,
            checked_at=CHECKED_AT_DEC01,
        )

        income = work["CA"]["components"]["Consumer.income"]
        spending = work["CA"]["components"]["Consumer.spending"]
        tf = "qoq_sa_pct"
        income_score = "household_disposable_income_v62305981"
        spending_score = "household_final_consumption_qq_v1594571755"

        q3_income = _obs_row(income, period="2026-Q3", series_id=income_score, transformation=tf)
        self.assertIsNotNone(q3_income)
        self.assertAlmostEqual(float(q3_income["value"]), 0.3280831485729774)
        self.assertEqual(q3_income.get("source_series_id"), "v62305981_derived_qq")
        self.assertEqual(q3_income.get("transformation"), tf)
        self.assertEqual(q3_income.get("revision_status"), "final")
        self.assertEqual(q3_income.get("vintage"), "latest_available:7723896f401c")
        self.assertTrue(q3_income.get("release_date") in (None, ""))

        q3_spend = _obs_row(spending, period="2026-Q3", series_id=spending_score, transformation=tf)
        self.assertIsNotNone(q3_spend)
        self.assertAlmostEqual(float(q3_spend["value"]), 0.5)
        self.assertEqual(q3_spend.get("source_series_id"), "v1594571755")
        self.assertEqual(q3_spend.get("transformation"), tf)
        self.assertEqual(q3_spend.get("revision_status"), "final")
        self.assertEqual(q3_spend.get("vintage"), "latest_available:04ed0a0323a0")
        self.assertTrue(q3_spend.get("release_date") in (None, ""))

        q2_income = _obs_row(income, period="2026-Q2", series_id=income_score, transformation=tf)
        self.assertIsNotNone(q2_income)
        self.assertAlmostEqual(float(q2_income["value"]), 2.12)

        q2_spend = _obs_row(spending, period="2026-Q2", series_id=spending_score, transformation=tf)
        self.assertIsNotNone(q2_spend)
        self.assertAlmostEqual(float(q2_spend["value"]), 0.8)

        for country, snapshot in other_countries.items():
            self.assertEqual(work[country], snapshot, msg=f"{country} history mutated")

        self.assertEqual(_sha256_file(HISTORY_PATH_CA), ca_sha_before)
        self.assertEqual(_sha256_file(SCORES_PATH), scores_sha_before)


if __name__ == "__main__":
    unittest.main()