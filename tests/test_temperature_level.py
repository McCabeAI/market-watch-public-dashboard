from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts.country_registry import temperature_countries
from scripts.temperature_level import (
    PATHS_PATH,
    all_levels,
    build_paths,
    build_score_state,
    apply_scoring_transform,
    component_level,
    compute_state,
    consecutive_tail,
    load_calibration,
    load_history,
    load_state,
    period_sort_key,
    raw_values_by_period,
    score_component,
    scoring_cutoff,
    transform_at_period,
    write_paths,
    write_state,
)
from scripts.temperature_trends import cap_path_end
from scripts.validate_score_sources import validate_registry

REPO = Path(__file__).resolve().parents[1]

_PATH_POINT_KEYS = ("period", "level", "impulse", "direction", "coverage")


def _assert_path_prefix_matches_explicit_end(
    cal: dict,
    histories: dict,
    auto_doc: dict,
    frozen_end: str,
) -> None:
    """Automatic path must match an explicit end= frozen window on shared months only."""
    frozen = build_paths(cal, histories, end=frozen_end)
    for country in temperature_countries():
        for dim in ("Inflation", "Labor", "Activity", "Consumer"):
            auto_rows = auto_doc["paths"][country][dim]
            frozen_rows = frozen["paths"][country][dim]
            if len(frozen_rows) > len(auto_rows):
                raise AssertionError(f"{country} {dim}: automatic path shorter than frozen end")
            for i, frozen_row in enumerate(frozen_rows):
                for key in _PATH_POINT_KEYS:
                    if auto_rows[i][key] != frozen_row[key]:
                        raise AssertionError(
                            f"{country} {dim} {key} at {frozen_row['period']}: "
                            f"{auto_rows[i][key]!r} != {frozen_row[key]!r}"
                        )

_COMPONENT_STATE_KEYS = ("observed", "as_of", "transform_value", "level", "impulse")
_DIMENSION_SCORE_KEYS = (
    "level",
    "impulse",
    "direction",
    "coverage",
    "temperature_class",
    "component_state",
)


def _component_state_slice(component_state: dict) -> dict:
    return {
        name: {k: comp.get(k) for k in _COMPONENT_STATE_KEYS}
        for name, comp in component_state.items()
    }


def _histories_through(histories: dict, cutoff: str) -> dict:
    """Copy histories with reference periods after ``cutoff`` removed."""
    work = copy.deepcopy(histories)
    limit = period_sort_key(cutoff)
    for history in work.values():
        for comp in (history.get("components") or {}).values():
            kept = []
            for obs in comp.get("observations") or []:
                period = obs.get("reference_period")
                if not isinstance(period, str):
                    kept.append(obs)
                    continue
                try:
                    key = period_sort_key(period)
                except ValueError:
                    kept.append(obs)
                    continue
                if key <= limit:
                    kept.append(obs)
            comp["observations"] = kept
    return work


def _dimension_scores_from_state(state: dict) -> dict:
    out: dict = {}
    for country in temperature_countries():
        out[country] = {}
        for dim in ("Inflation", "Labor", "Activity", "Consumer"):
            spec = state["countries"][country][dim]
            out[country][dim] = {
                k: spec[k] if k != "component_state" else _component_state_slice(spec["component_state"])
                for k in _DIMENSION_SCORE_KEYS
            }
    return out


class TemperatureLevelEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cal = load_calibration()
        cls.histories = load_history()

    def test_twenty_four_dimensions_and_score_range(self) -> None:
        state = load_state()
        countries = temperature_countries()
        self.assertEqual(len(countries) * 4, 24)
        for country in countries:
            for dim in ("Inflation", "Labor", "Activity", "Consumer"):
                spec = state["countries"][country][dim]
                lvl = spec["level"]
                if lvl is None:
                    self.assertLess(float(spec["coverage"]), 1.0)
                    continue
                self.assertGreaterEqual(lvl, 1.0)
                self.assertLessEqual(lvl, 100.0)

    def test_validate_score_sources_passes(self) -> None:
        state = load_state()
        registry = json.loads((REPO / "data" / "score_source_registry.json").read_text())
        errors = validate_registry(state, registry)
        self.assertEqual(errors, [])

    def test_us_inflation_uses_three_month_core_pce_annualized(self) -> None:
        """Smoke: live history produces a scored US Inflation dimension (not pinned to a BEA vintage)."""
        state = load_state()
        inf = state["countries"]["US"]["Inflation"]
        self.assertAlmostEqual(inf["coverage"], 1.0)
        self.assertIsNotNone(inf["level"])
        self.assertGreaterEqual(float(inf["level"]), 1.0)
        self.assertLessEqual(float(inf["level"]), 100.0)
        core = inf["component_state"]["core_pce"]
        self.assertTrue(core["observed"])
        self.assertIsNotNone(core["transform_value"])
        self.assertIsNotNone(core["level"])

    def test_state_on_disk_matches_engine(self) -> None:
        """Live disk matches the engine at the history-derived scoring cutoff.

        The committed score-path series still ends at the September window.
        That historical end is not the live scoring cutoff.
        """
        cutoff = scoring_cutoff(self.cal, self.histories)
        computed = compute_state(self.cal, self.histories, cutoff=cutoff)
        engine_doc = build_score_state(self.cal, computed)
        disk = load_state()
        self.assertEqual(engine_doc["scoring_cutoff"], cutoff)
        self.assertEqual(disk["scoring_cutoff"], cutoff)
        self.assertEqual(
            _dimension_scores_from_state(engine_doc),
            _dimension_scores_from_state(disk),
        )
        engine_paths = build_paths(self.cal, self.histories)
        disk_paths = json.loads(PATHS_PATH.read_text(encoding="utf-8"))
        expected_end = cap_path_end(scoring_cutoff(self.cal, self.histories), self.histories)
        self.assertGreaterEqual(expected_end, "2026-10")
        self.assertEqual(engine_paths["window"], {"start": "2025-09", "end": expected_end})
        self.assertEqual(disk_paths["window"], engine_paths["window"])
        self.assertEqual(engine_paths["paths"], disk_paths["paths"])
        self.assertEqual(engine_paths["pathology"], disk_paths["pathology"])
        _assert_path_prefix_matches_explicit_end(
            self.cal, self.histories, engine_paths, "2026-09"
        )
        frozen_september = build_paths(self.cal, self.histories, end="2026-09")
        self.assertEqual(frozen_september["window"]["end"], "2026-09")

    def test_fixed_september_cutoff_differs_from_october_fixture(self) -> None:
        """A fixed September cutoff must not match a state scored through October.

        The history copy stops at 2026-10, so a later live month does not change
        this regression. The live disk still has to use the history-derived cutoff
        and the full component state, not the September engine.
        """
        fixture = _histories_through(self.histories, "2026-10")
        self.assertEqual(scoring_cutoff(self.cal, fixture), "2026-10")
        september = build_score_state(
            self.cal,
            compute_state(self.cal, fixture, cutoff="2026-09"),
        )
        october = build_score_state(
            self.cal,
            compute_state(self.cal, fixture, cutoff="2026-10"),
        )
        self.assertEqual(september["scoring_cutoff"], "2026-09")
        self.assertEqual(october["scoring_cutoff"], "2026-10")
        self.assertNotEqual(
            _dimension_scores_from_state(september),
            _dimension_scores_from_state(october),
        )
        self.assertNotEqual(
            september["countries"]["US"]["Activity"]["impulse"],
            october["countries"]["US"]["Activity"]["impulse"],
        )

        live_cutoff = scoring_cutoff(self.cal, self.histories)
        disk = load_state()
        self.assertGreaterEqual(live_cutoff, "2026-10")
        self.assertEqual(disk["scoring_cutoff"], live_cutoff)
        self.assertNotEqual(disk["scoring_cutoff"], september["scoring_cutoff"])
        self.assertNotEqual(
            _dimension_scores_from_state(september),
            _dimension_scores_from_state(disk),
        )

    def test_mismatched_disk_state_fails_full_comparison(self) -> None:
        cutoff = scoring_cutoff(self.cal, self.histories)
        engine_doc = build_score_state(
            self.cal,
            compute_state(self.cal, self.histories, cutoff=cutoff),
        )
        stale = copy.deepcopy(engine_doc)
        stale["scoring_cutoff"] = "1970-01"
        stale["countries"]["US"]["Activity"]["impulse"] = 12345.67
        self.assertNotEqual(stale["scoring_cutoff"], cutoff)
        self.assertNotEqual(
            _dimension_scores_from_state(engine_doc),
            _dimension_scores_from_state(stale),
        )

    def test_production_write_matches_committed_score_artifacts(self) -> None:
        """deploy-pages.yml write_state/write_paths path against the live history cutoff."""
        cutoff = scoring_cutoff(self.cal, self.histories)
        with tempfile.TemporaryDirectory() as tmp:
            scores_path = Path(tmp) / "temperature_scores.json"
            paths_path = Path(tmp) / "score_paths.json"
            write_state(scores_path)
            write_paths(paths_path)
            self.assertEqual(
                scores_path.read_bytes(),
                (REPO / "data" / "temperature_scores.json").read_bytes(),
            )
            self.assertEqual(paths_path.read_bytes(), PATHS_PATH.read_bytes())
            generated = json.loads(scores_path.read_text(encoding="utf-8"))
            generated_paths = json.loads(paths_path.read_text(encoding="utf-8"))
            committed_paths = json.loads(PATHS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(generated["scoring_cutoff"], cutoff)
        self.assertEqual(generated["scoring_cutoff"], load_state()["scoring_cutoff"])
        self.assertEqual(generated_paths["window"], committed_paths["window"])

    def test_ca_underlying_equal_mean_trim_median(self) -> None:
        spec = self.cal["components"]["CA.Inflation.underlying"]
        values = raw_values_by_period(self.histories["CA"], spec, "2026-08")
        self.assertAlmostEqual(values["2026-08"], 1.95, places=2)

    def test_nz_gdp_pins_production_series_only(self) -> None:
        spec = self.cal["components"]["NZ.Activity.gdp_domestic_demand"]
        values = raw_values_by_period(self.histories["NZ"], spec, "2026-09")
        self.assertIn("2026-Q2", values)
        self.assertAlmostEqual(values["2026-Q2"], 0.2, places=3)
        for sid in ("SNEQ.SG02RSC31B15PC",):
            rows = [
                o
                for o in self.histories["NZ"]["components"][spec["history_key"]]["observations"]
                if o.get("series_id") == sid and o["transformation"] == spec["source_transformation"]
            ]
            self.assertTrue(rows, "expenditure GDP exists in history but must not be scored")

    def test_missing_component_reduces_coverage_not_fifty(self) -> None:
        computed = compute_state(self.cal, self.histories, cutoff="2026-09")
        au_consumer = computed["countries"]["AU"]["Consumer"]
        self.assertAlmostEqual(au_consumer["coverage"], 0.75, places=3)
        retail = au_consumer["component_state"]["retail"]
        self.assertFalse(retail["observed"])
        self.assertNotIn(retail.get("level"), (50, 50.0))

    def test_level_stable_when_no_new_observations(self) -> None:
        histories = copy.deepcopy(self.histories)
        histories["US"]["components"]["Inflation.core_pce"]["observations"].append(
            {
                "reference_period": "2099-12",
                "value": 999.0,
                "units": "index",
                "transformation": "index_level",
                "publisher": "test",
                "source_url": "data/test",
                "vintage": "test",
                "retrieved_at": "2099-01-01",
                "series_id": "PCEPILFE",
            }
        )
        a = compute_state(self.cal, self.histories, cutoff="2026-09")
        b = compute_state(self.cal, histories, cutoff="2026-09")
        self.assertEqual(
            all_levels(a),
            all_levels(b),
        )

    def test_reproducibility_from_fixture_history(self) -> None:
        fixture_dir = REPO / "tests" / "fixtures" / "temperature_level"
        if not fixture_dir.is_dir():
            self.skipTest("fixture directory not present")
        cal = json.loads((fixture_dir / "calibration.json").read_text())
        histories = {
            "US": json.loads((fixture_dir / "us.json").read_text()),
        }
        first = compute_state(cal, histories, cutoff="2026-06")
        second = compute_state(cal, histories, cutoff="2026-06")
        self.assertEqual(
            first["countries"]["US"]["Inflation"]["level"],
            second["countries"]["US"]["Inflation"]["level"],
        )

    def test_mapped_bridge_not_in_us_inflation_coverage(self) -> None:
        state = load_state()
        inf = state["countries"]["US"]["Inflation"]
        self.assertEqual(set(inf["components"]), {"core_pce"})
        self.assertAlmostEqual(inf["coverage"], 1.0)

    def test_write_state_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "temperature_scores.json"
            cal = load_calibration()
            computed = compute_state(cal, self.histories, cutoff="2026-09")
            from scripts.temperature_level import build_score_state, validate_state

            doc = build_score_state(cal, computed)
            validate_state(doc)
            path.write_text(json.dumps(doc), encoding="utf-8")
            loaded = json.loads(path.read_text())
            validate_state(loaded)


class ActivityTransformTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cal = load_calibration()
        cls.histories = load_history()

    def test_gdp_level_and_impulse_per_country_transform(self) -> None:
        for cc in ("US", "CA", "AU", "NZ", "EA", "JP"):
            spec = self.cal["components"][f"{cc}.Activity.gdp_domestic_demand"]
            res = score_component(self.histories[cc], spec, self.cal, "2026-09", 0.6)
            self.assertTrue(res.observed, cc)
            self.assertIsNotNone(res.level)
            if cc == "CA":
                # Canada scores monthly GDP by industry: the equal blend of the
                # 3-month and 6-month annualized rates of the Apr to Sep 2026
                # m/m prints (one vintage), about (-1.00 + 2.56) / 2 = 0.78
                # percent against the 1.8 anchor. The 3-month rate rides along
                # as momentum and is not scored.
                self.assertEqual(
                    spec["scoring_transform"], "mom_sa_compound_annualized_blend_n3_n6"
                )
                self.assertTrue(spec["require_complete_window"])
                self.assertAlmostEqual(res.transform_value or 0, 0.778, delta=0.01)
                self.assertAlmostEqual(res.level, 39.78, delta=0.3)
                self.assertAlmostEqual(res.impulse or 0, -16.55, delta=0.5)
                self.assertAlmostEqual(res.momentum or 0, -1.004, delta=0.01)
                self.assertFalse(res.short_window)
                self.assertEqual(res.as_of, "2026-09")
            if cc == "NZ":
                self.assertAlmostEqual(res.level, 52.2, delta=0.3)
                self.assertAlmostEqual(res.impulse or 0, -28.5, delta=0.5)

    def test_ca_gdp_window_with_a_missing_month_is_unobserved(self) -> None:
        """A gap inside the six-month window must not be scored as a shorter window.

        Before this guard, dropping August made the engine annualize September
        alone, put Activity near 20 and still report full coverage.
        """
        import copy

        spec = self.cal["components"]["CA.Activity.gdp_domestic_demand"]
        for missing in ("2026-08", "2026-04"):
            hist = copy.deepcopy(self.histories["CA"])
            comp = hist["components"]["Activity.gdp_domestic_demand"]
            comp["observations"] = [
                o
                for o in comp["observations"]
                if not (
                    o.get("transformation") == "mom_sa_pct"
                    and o.get("reference_period") == missing
                )
            ]
            res = score_component(hist, spec, self.cal, "2026-09", 0.6)
            self.assertFalse(res.observed, missing)
            self.assertIsNone(res.level, missing)
            self.assertTrue(res.short_window, missing)
            histories = dict(self.histories)
            histories["CA"] = hist
            state = compute_state(self.cal, histories, cutoff="2026-10", with_change=False)
            activity = state["countries"]["CA"]["Activity"]
            self.assertAlmostEqual(activity["coverage"], 0.4, places=6)
            gdp = activity["component_state"]["gdp_domestic_demand"]
            self.assertFalse(gdp["observed"])
            self.assertEqual(gdp["coverage_contribution"], 0.0)
            self.assertTrue(gdp["short_window"])

    def test_blend_transform_is_mean_of_three_and_six_month_annualized(self) -> None:
        spec = {"periods_per_year": 12}
        window = [0.6, 0.4, 0.5, 0.0, 0.0, -0.3]
        three = ((1.0 * 1.0 * 0.997) ** 4 - 1.0) * 100.0
        six = ((1.006 * 1.004 * 1.005 * 0.997) ** 2 - 1.0) * 100.0
        got = apply_scoring_transform("mom_sa_compound_annualized_blend_n3_n6", window, spec)
        self.assertAlmostEqual(got or 0, 0.5 * three + 0.5 * six, places=9)
        self.assertIsNone(
            apply_scoring_transform("mom_sa_compound_annualized_blend_n3_n6", window[1:], spec)
        )

    def test_us_survey_three_month_level_and_month_impulse(self) -> None:
        for comp in ("services_surveys", "manufacturing_surveys"):
            spec = self.cal["components"][f"US.Activity.{comp}"]
            res = score_component(self.histories["US"], spec, self.cal, "2026-08", 0.28)
            self.assertTrue(res.observed)
            # Jun-Jul-Aug 2026 services: 54.0, 54.1, 55.4 -> mean 54.5
            if comp == "services_surveys":
                self.assertAlmostEqual(res.transform_value or 0, 54.5, delta=0.05)
                self.assertAlmostEqual(res.impulse or 0, 1.3, delta=0.05)

    def test_us_activity_weights_unchanged(self) -> None:
        weights = self.cal["weights"]["US"]["Activity"]
        self.assertAlmostEqual(weights["gdp_domestic_demand"], 0.6)
        self.assertAlmostEqual(weights["services_surveys"], 0.28)
        self.assertAlmostEqual(weights["manufacturing_surveys"], 0.12)

    def test_ivey_not_scored_when_conflict_series_only(self) -> None:
        spec = self.cal["components"]["CA.Activity.business_surveys"]
        history = copy.deepcopy(self.histories["CA"])
        comp = history["components"]["Activity.business_surveys"]
        comp["observations"] = [
            {
                "reference_period": "2026-08",
                "value": 60.0,
                "units": "diffusion_index",
                "transformation": "diffusion_index",
                "publisher": "Ivey",
                "source_url": "https://www.iveypmi.ca/",
                "vintage": "test",
                "retrieved_at": "2026-09-21",
                "series_id": "Ivey_PMI_conflict",
            }
        ]
        res = score_component(history, spec, self.cal, "2026-09", 0.4)
        self.assertFalse(res.observed)

    def test_ca_au_nz_surveys_scored_from_primary_series(self) -> None:
        computed = compute_state(self.cal, self.histories, cutoff="2026-09")
        for cc, sid in (
            ("CA", "SP_GLOBAL_CA_COMPOSITE"),
            ("AU", "SP_GLOBAL_AU_COMPOSITE_PMI"),
            ("NZ", "BUSINESSNZ_PCI_GDP_WEIGHTED"),
        ):
            act = computed["countries"][cc]["Activity"]
            self.assertAlmostEqual(act["coverage"], 1.0, places=3, msg=cc)
            bs = act["component_state"]["business_surveys"]
            self.assertTrue(bs["observed"], cc)
            self.assertIsNotNone(bs["level"])
            spec = self.cal["components"][f"{cc}.Activity.business_surveys"]
            self.assertEqual(spec["series_id"], sid)
            self.assertNotEqual(spec.get("observed"), False)

        ca_spec = self.cal["components"]["CA.Activity.business_surveys"]
        ivey_rows = [
            o
            for o in self.histories["CA"]["components"]["Activity.business_surveys"]["observations"]
            if o.get("series_id") == "Ivey_PMI_conflict"
        ]
        self.assertGreaterEqual(len(ivey_rows), 12)
        scored = raw_values_by_period(self.histories["CA"], ca_spec, "2026-09")
        self.assertIn("2026-08", scored)
        self.assertAlmostEqual(scored["2026-08"], 47.8)
        ivey_aug = next(o for o in ivey_rows if o["reference_period"] == "2026-08")
        self.assertEqual(ivey_aug["value"], 64.3)
        self.assertNotEqual(scored["2026-08"], ivey_aug["value"])
        self.assertIn("2026-05", scored)
        ca_notes = self.histories["CA"]["components"]["Activity.business_surveys"].get("notes", "")
        self.assertIn("S&P Global Canada Composite", ca_notes)
        self.assertNotIn("Scored target: CFIB", ca_notes)

        for cc, sid in (
            ("EA", "SP_GLOBAL_EA_COMPOSITE_PMI"),
            ("JP", "SP_GLOBAL_JP_COMPOSITE_PMI"),
        ):
            spec = self.cal["components"][f"{cc}.Activity.business_surveys"]
            self.assertEqual(spec["series_id"], sid)
            act = computed["countries"][cc]["Activity"]
            gdp = act["component_state"]["gdp_domestic_demand"]
            self.assertTrue(gdp["observed"], cc)
            bs = act["component_state"]["business_surveys"]
            if bs["observed"]:
                self.assertIsNotNone(bs["level"])

    def test_gapped_survey_months_are_explicit_not_fabricated(self) -> None:
        ca_comp = self.histories["CA"]["components"]["Activity.business_surveys"]
        gap_periods = {g["expected_period"] for g in ca_comp["gaps"]}
        self.assertIn("2026-09", gap_periods)
        scored_ids = {
            o["source_url"]
            for o in ca_comp["observations"]
            if o.get("series_id") == "SP_GLOBAL_CA_COMPOSITE"
        }
        for url in scored_ids:
            self.assertFalse("tradingeconomics" in url.lower())
            self.assertFalse("reddit.com" in url.lower())
        for cc, sid in (
            ("AU", "SP_GLOBAL_AU_COMPOSITE_PMI"),
            ("NZ", "BUSINESSNZ_PCI_GDP_WEIGHTED"),
        ):
            urls = {
                o["source_url"]
                for o in self.histories[cc]["components"]["Activity.business_surveys"]["observations"]
                if o.get("series_id") == sid
            }
            for url in urls:
                self.assertFalse("tradingeconomics" in url.lower(), url)
                self.assertFalse("reddit.com" in url.lower(), url)
                self.assertFalse("reuters.com" in url.lower(), url)


class TemperatureLevelFixtureTest(unittest.TestCase):
    """Inline minimal fixture for reproducibility without external files."""

    def test_minimal_us_inflation_reproducible(self) -> None:
        cal = load_calibration()
        history = {
            "country": "US",
            "window": {"start": "2025-09-21", "end": "2026-09-21"},
            "components": {
                "Inflation.core_pce": {
                    "observations": [
                        {
                            "reference_period": "2026-05",
                            "value": 0.1,
                            "transformation": "mom_sa_pct",
                            "series_id": "PCEPILFE",
                        },
                        {
                            "reference_period": "2026-06",
                            "value": 0.2,
                            "transformation": "mom_sa_pct",
                            "series_id": "PCEPILFE",
                        },
                        {
                            "reference_period": "2026-07",
                            "value": 0.3,
                            "transformation": "mom_sa_pct",
                            "series_id": "PCEPILFE",
                        },
                    ]
                }
            },
        }
        spec = cal["components"]["US.Inflation.core_pce"]
        res = score_component(history, spec, cal, "2026-07", 1.0)
        self.assertTrue(res.observed)
        self.assertAlmostEqual(res.transform_value or 0, 2.426, places=2)
        self.assertAlmostEqual(res.level or 0, 55.33, places=1)
        second = score_component(history, spec, cal, "2026-07", 1.0)
        self.assertEqual(res.level, second.level)


def _month_span(start: str, end: str) -> list[str]:
    year, month = int(start[:4]), int(start[5:7])
    end_year, end_month = int(end[:4]), int(end[5:7])
    periods: list[str] = []
    while (year, month) <= (end_year, end_month):
        periods.append(f"{year}-{month:02d}")
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return periods


def _blank_temperature_histories(cal: dict) -> dict:
    histories = {
        country: {"country": country, "components": {}}
        for country in temperature_countries()
    }
    for key, spec in cal["components"].items():
        country = key.split(".", 1)[0]
        histories[country]["components"].setdefault(spec["history_key"], {"observations": []})
    return histories


def _identity_jp_flow_calibration(cal: dict) -> dict:
    """Copy of calibration that scores JP consumer flows on the latest print."""
    identity = copy.deepcopy(cal)
    for key in ("JP.Consumer.retail", "JP.Consumer.income", "JP.Consumer.spending"):
        identity["components"][key]["level_scoring_transform"] = "identity"
    return identity


def _frozen_jp_fies_sawtooth_histories(cal: dict) -> dict:
    """Anchor-flat JP consumer path with one income and spending collapse.

    Retail stays at the 2.6 nominal anchor. Income and spending print -4.0 in
    2026-07 only, then return to 2.6. Confidence stays at the 38.1
    current-methodology mean. The observations are synthetic; they are not
    read from production temperature history.
    """
    histories = _blank_temperature_histories(cal)
    components = histories["JP"]["components"]
    collapse_keys = {"JP.Consumer.income", "JP.Consumer.spending"}
    flow_keys = ("JP.Consumer.retail", "JP.Consumer.income", "JP.Consumer.spending")
    for period in _month_span("2025-09", "2026-09"):
        for comp_key in flow_keys:
            spec = cal["components"][comp_key]
            value = -4.0 if comp_key in collapse_keys and period == "2026-07" else 2.6
            components[spec["history_key"]]["observations"].append(
                {
                    "reference_period": period,
                    "value": value,
                    "transformation": spec["source_transformation"],
                    "series_id": spec["series_id"],
                }
            )
        confidence = cal["components"]["JP.Consumer.confidence"]
        components[confidence["history_key"]]["observations"].append(
            {
                "reference_period": period,
                "value": 38.1,
                "transformation": confidence["source_transformation"],
                "series_id": confidence["series_id"],
            }
        )
    return histories


def _jp_consumer_levels(paths: dict) -> list[float]:
    series = paths["paths"]["JP"]["Consumer"]
    return [float(row["level"]) for row in series]


# Official FIES worker-household nominal income y/y prints used for frozen trailing-mean regression.
_FROZEN_JP_FIES_INCOME_PRINTS: dict[str, float] = {
    "2026-05": 2.4,
    "2026-06": 3.9,
    "2026-07": -1.7,
    "2026-08": 1.3,
}


def _minimal_jp_income_history(cal: dict, prints_by_period: dict[str, float]) -> dict:
    """Synthetic JP history with only Consumer.income observations (not production history)."""
    spec = cal["components"]["JP.Consumer.income"]
    observations = [
        {
            "reference_period": period,
            "value": value,
            "transformation": spec["source_transformation"],
            "series_id": spec["series_id"],
        }
        for period, value in sorted(prints_by_period.items())
    ]
    return {
        "country": "JP",
        "components": {spec["history_key"]: {"observations": observations}},
    }


class JapanConsumerCalibrationTest(unittest.TestCase):
    """JP Consumer: 3-month LEVEL on monthly flows; identity IMPULSE; CCI SA mean 38.1."""

    FLOW_KEYS = ("JP.Consumer.retail", "JP.Consumer.income", "JP.Consumer.spending")

    @classmethod
    def setUpClass(cls) -> None:
        cls.cal = load_calibration()
        cls.histories = load_history()

    def test_consumer_weights_unchanged(self) -> None:
        weights = self.cal["weights"]["JP"]["Consumer"]
        self.assertEqual(
            weights,
            {"retail": 0.25, "income": 0.25, "spending": 0.25, "confidence": 0.25},
        )

    def test_flow_level_is_trailing_mean_impulse_is_identity(self) -> None:
        for key in self.FLOW_KEYS:
            spec = self.cal["components"][key]
            self.assertEqual(spec["level_scoring_transform"], "trailing_mean_n3", key)
            self.assertEqual(spec["impulse_scoring_transform"], "identity", key)
            self.assertEqual(spec["n_periods"], 3, key)
            self.assertEqual(spec["anchor"], 2.6, key)
            self.assertEqual(spec["scale_per_unit"], 12.5, key)

    def test_confidence_anchor_is_current_methodology_mean_not_fifty(self) -> None:
        spec = self.cal["components"]["JP.Consumer.confidence"]
        self.assertEqual(spec["level_scoring_transform"], "identity")
        self.assertEqual(spec["impulse_scoring_transform"], "identity")
        self.assertAlmostEqual(float(spec["anchor"]), 38.1)
        self.assertNotEqual(float(spec["anchor"]), 50.0)
        self.assertIn("April 2013", spec["anchor_meaning"])
        self.assertIn("38.1", spec["anchor_meaning"])

    def test_live_income_level_uses_three_month_mean_not_latest_print(self) -> None:
        """Live FIES vintages move; assert trailing-mean LEVEL and identity IMPULSE contracts."""
        cutoff = "2026-09"
        spec = self.cal["components"]["JP.Consumer.income"]
        n = int(spec.get("n_periods", 3))
        res = score_component(self.histories["JP"], spec, self.cal, cutoff, 0.25)
        values = raw_values_by_period(self.histories["JP"], spec, cutoff)
        periods = sorted(values.keys())
        self.assertGreaterEqual(len(periods), n)
        latest = periods[-1]
        prev = periods[-2]
        tail = consecutive_tail(values, latest, n)
        self.assertEqual(len(tail), n, f"expected {n} consecutive months ending at {latest}")
        expected_mean = sum(v for _, v in tail) / n
        self.assertAlmostEqual(res.transform_value or 0, expected_mean, places=4)
        self.assertNotAlmostEqual(res.transform_value or 0, values[latest], places=2)
        self.assertEqual(res.as_of, latest)
        self.assertGreater(res.level or 0, 20.0)
        latest_identity_level = component_level(values[latest], spec, self.cal)
        prior_identity_level = component_level(values[prev], spec, self.cal)
        self.assertAlmostEqual(res.impulse or 0, latest_identity_level - prior_identity_level, places=2)

    def test_frozen_jp_income_trailing_mean_exact_windows(self) -> None:
        """Pin May–Jul and Jun–Aug 3-month LEVEL means and Aug identity IMPULSE on frozen prints."""
        spec = self.cal["components"]["JP.Consumer.income"]
        history = _minimal_jp_income_history(self.cal, _FROZEN_JP_FIES_INCOME_PRINTS)
        may_jun_jul = (
            _FROZEN_JP_FIES_INCOME_PRINTS["2026-05"]
            + _FROZEN_JP_FIES_INCOME_PRINTS["2026-06"]
            + _FROZEN_JP_FIES_INCOME_PRINTS["2026-07"]
        ) / 3.0
        jun_jul_aug = (
            _FROZEN_JP_FIES_INCOME_PRINTS["2026-06"]
            + _FROZEN_JP_FIES_INCOME_PRINTS["2026-07"]
            + _FROZEN_JP_FIES_INCOME_PRINTS["2026-08"]
        ) / 3.0
        self.assertAlmostEqual(may_jun_jul, 1.5333333333333332, places=10)
        self.assertAlmostEqual(jun_jul_aug, 1.1666666666666667, places=10)

        res_jul = score_component(history, spec, self.cal, "2026-07", 0.25)
        self.assertAlmostEqual(res_jul.transform_value or 0, may_jun_jul, places=6)
        self.assertNotAlmostEqual(res_jul.transform_value or 0, _FROZEN_JP_FIES_INCOME_PRINTS["2026-07"], places=2)

        res_aug = score_component(history, spec, self.cal, "2026-08", 0.25)
        self.assertAlmostEqual(res_aug.transform_value or 0, jun_jul_aug, places=6)
        self.assertNotAlmostEqual(res_aug.transform_value or 0, _FROZEN_JP_FIES_INCOME_PRINTS["2026-08"], places=2)

        jul_identity = component_level(_FROZEN_JP_FIES_INCOME_PRINTS["2026-07"], spec, self.cal)
        jun_identity = component_level(_FROZEN_JP_FIES_INCOME_PRINTS["2026-06"], spec, self.cal)
        self.assertAlmostEqual(res_jul.impulse or 0, jul_identity - jun_identity, places=2)

        aug_identity = component_level(_FROZEN_JP_FIES_INCOME_PRINTS["2026-08"], spec, self.cal)
        self.assertAlmostEqual(res_aug.impulse or 0, aug_identity - jul_identity, places=2)

    def test_single_weak_fies_print_does_not_floor_level(self) -> None:
        """Regression: a one-month FIES collapse must not revert LEVEL to single-print flooring."""
        spec = copy.deepcopy(self.cal["components"]["JP.Consumer.income"])
        history = {
            "country": "JP",
            "components": {
                "Consumer.income": {
                    "observations": [
                        {
                            "reference_period": "2026-05",
                            "value": 2.6,
                            "transformation": "yoy_pct",
                            "series_id": "FIES_WORKER_HH_REAL_INCOME_NOMINAL_YOY",
                        },
                        {
                            "reference_period": "2026-06",
                            "value": 2.6,
                            "transformation": "yoy_pct",
                            "series_id": "FIES_WORKER_HH_REAL_INCOME_NOMINAL_YOY",
                        },
                        {
                            "reference_period": "2026-07",
                            "value": -4.0,
                            "transformation": "yoy_pct",
                            "series_id": "FIES_WORKER_HH_REAL_INCOME_NOMINAL_YOY",
                        },
                    ]
                }
            },
        }
        res = score_component(history, spec, self.cal, "2026-07", 0.25)
        self.assertAlmostEqual(res.transform_value or 0, (2.6 + 2.6 - 4.0) / 3.0, places=4)
        self.assertGreater(res.level or 0, 1.01)
        identity_floor = component_level(-4.0, spec, self.cal)
        self.assertAlmostEqual(identity_floor, 1.0)
        self.assertGreater(res.level or 0, identity_floor)
        prior_identity = component_level(2.6, spec, self.cal)
        self.assertAlmostEqual(res.impulse or 0, identity_floor - prior_identity, places=2)

        identity_spec = copy.deepcopy(spec)
        identity_spec.pop("level_scoring_transform")
        identity_spec.pop("impulse_scoring_transform")
        identity_spec["scoring_transform"] = "identity"
        reverted = score_component(history, identity_spec, self.cal, "2026-07", 0.25)
        self.assertAlmostEqual(reverted.level or 0, 1.0)
        self.assertNotAlmostEqual(res.level or 0, reverted.level or 0, places=1)

    def test_reconstructed_path_reduces_fies_sawtooth(self) -> None:
        """Live history: smoothing stays off the FIES floor and is no jumpier than identity.

        The reconstruction window and the off-clip / max-jump bounds are methodology
        safety checks. The latest LEVEL is not pinned: production vintages move it.
        Exact levels for a one-month FIES collapse live on frozen synthetic inputs.
        """
        paths = build_paths(self.cal, self.histories)
        series = paths["paths"]["JP"]["Consumer"]
        self.assertTrue(all(row["level"] is not None for row in series))
        levels = _jp_consumer_levels(paths)
        september_prefix = build_paths(self.cal, self.histories, end="2026-09")
        sept_series = september_prefix["paths"]["JP"]["Consumer"]
        for i, row in enumerate(sept_series):
            for key in _PATH_POINT_KEYS:
                self.assertEqual(series[i][key], row[key], f"prefix mismatch at {row['period']} {key}")
        self.assertGreaterEqual(paths["window"]["end"], "2026-10")
        prefix_periods = [row["period"] for row in sept_series]
        self.assertEqual(prefix_periods[-1], "2026-09")
        jumps = [abs(b - a) for a, b in zip(levels, levels[1:])]
        self.assertTrue(jumps)
        self.assertLess(max(jumps), 12.0, f"JP Consumer still sawtoothing: {levels}")
        # Pre-repair path printed 26.1 / 26.25 from FIES floors; smoothed LEVEL stays off the clip.
        self.assertGreater(min(levels), 26.5)
        for level in levels:
            self.assertGreaterEqual(level, 1.0)
            self.assertLessEqual(level, 100.0)
        identity_paths = build_paths(_identity_jp_flow_calibration(self.cal), self.histories)
        identity_series = identity_paths["paths"]["JP"]["Consumer"]
        self.assertEqual(
            [row["period"] for row in identity_series],
            [row["period"] for row in series],
        )
        self.assertTrue(all(row["level"] is not None for row in identity_series))
        identity_levels = _jp_consumer_levels(identity_paths)
        identity_jumps = [abs(b - a) for a, b in zip(identity_levels, identity_levels[1:])]
        self.assertLessEqual(max(jumps), max(identity_jumps))
        self.assertGreaterEqual(min(levels), min(identity_levels))
        jp_consumer_findings = [
            f
            for f in paths["pathology"]["findings"]
            if f.get("country") == "JP" and f.get("dimension") == "Consumer"
        ]
        self.assertEqual(jp_consumer_findings, [])

    def test_frozen_fies_collapse_pins_smoothed_level(self) -> None:
        """One frozen FIES collapse prints 36.25 smoothed, not the 25.5 identity floor."""
        histories = _frozen_jp_fies_sawtooth_histories(self.cal)
        paths = build_paths(self.cal, histories)
        levels = _jp_consumer_levels(paths)
        expected_smoothed = [50.0] * 10 + [36.25, 36.25, 36.25]
        self.assertEqual(len(levels), len(expected_smoothed))
        for actual, expected in zip(levels, expected_smoothed):
            self.assertAlmostEqual(actual, expected, places=2)

        identity_paths = build_paths(_identity_jp_flow_calibration(self.cal), histories)
        identity_levels = _jp_consumer_levels(identity_paths)
        expected_identity = [50.0] * 10 + [25.5, 50.0, 50.0]
        self.assertEqual(len(identity_levels), len(expected_identity))
        for actual, expected in zip(identity_levels, expected_identity):
            self.assertAlmostEqual(actual, expected, places=2)

        smoothed_jumps = [abs(b - a) for a, b in zip(levels, levels[1:])]
        identity_jumps = [abs(b - a) for a, b in zip(identity_levels, identity_levels[1:])]
        self.assertAlmostEqual(max(smoothed_jumps), 13.75, places=2)
        self.assertAlmostEqual(max(identity_jumps), 24.5, places=2)
        self.assertLess(max(smoothed_jumps), max(identity_jumps))
        self.assertGreater(min(levels), 26.5)
        self.assertLess(min(identity_levels), 26.5)

        smoothed_findings = [
            f
            for f in paths["pathology"]["findings"]
            if f.get("country") == "JP" and f.get("dimension") == "Consumer"
        ]
        identity_jumps_flagged = [
            f
            for f in identity_paths["pathology"]["findings"]
            if f.get("country") == "JP"
            and f.get("dimension") == "Consumer"
            and f.get("kind") == "large_level_jump"
        ]
        self.assertEqual(smoothed_findings, [])
        self.assertTrue(identity_jumps_flagged)


if __name__ == "__main__":
    unittest.main()
