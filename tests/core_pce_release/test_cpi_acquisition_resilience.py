"""CPI acquisition resilience, provisional packets, and fallbacks."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.cpi_acquire import acquire_cpi_release, prioritized_cpi_series
from scripts.core_pce_release.cpi_fallback import validate_official_rounded_table
from scripts.core_pce_release.preflight import assess_pre_release
from scripts.core_pce_release.self_prepare import (
    OfficialSources,
    build_cpi_packet,
    load_frozen_cpi_packet,
    run_cpi_trigger,
    run_ppi_trigger,
    upgrade_provisional_cpi_packet,
)
from tests.core_pce_release.test_self_prepare import _cpi_points, _november_sources, make_stub_workbook, _pcepilfe_csv


def _sa_ids(registry: dict) -> list[str]:
    return [
        str(row["series_id"])
        for row in registry.get("verified") or []
        if row.get("source_family") == "CPI"
        and row.get("usable_as_pce_rate")
        and row.get("role") == "pce_component"
    ]


class CpiAcquireUnitTests(unittest.TestCase):
    def test_prioritized_ids_are_unique(self):
        registry = load_registry()
        ordered = prioritized_cpi_series(registry)
        self.assertEqual(len(ordered), len(set(ordered)))

    def test_quota_exhausted_skips_second_fetch(self):
        calls: list[list[str]] = []

        def fetch(series_ids, **kwargs):
            calls.append(list(series_ids))
            return {
                "points": {},
                "errors": [{"reason": "bls_quota", "series_ids": series_ids}],
                "requests_made": 1,
                "budget_exhausted": True,
                "quota_exhausted": True,
                "quota_reason": "bls_throttled",
                "raw_documents": [],
            }

        ids = ["S1", "S2"]
        result = acquire_cpi_release(
            ids,
            release="2026-11",
            anchor="2026-10",
            fetch=fetch,
        )
        self.assertEqual(len(calls), 1)
        self.assertTrue(result["quota_exhausted"])

    def test_unpublished_target_vs_transport(self):
        def fetch_transport(series_ids, **kwargs):
            raise TimeoutError("offline")

        result_t = acquire_cpi_release(
            ["S1"],
            release="2026-11",
            anchor="2026-10",
            fetch=fetch_transport,
            max_attempts_per_request=1,
        )
        self.assertIn("S1", result_t["transport_or_timeout"])
        self.assertNotIn("S1", result_t["unpublished_target"])

        def fetch_unpub(series_ids, **kwargs):
            return {
                "points": {"S1": {"2026-09": "100.0", "2026-10": "100.1"}},
                "errors": [],
                "requests_made": 1,
                "budget_exhausted": False,
                "quota_exhausted": False,
                "raw_documents": [],
            }

        result_u = acquire_cpi_release(
            ["S1"],
            release="2026-11",
            anchor="2026-10",
            fetch=fetch_unpub,
        )
        self.assertIn("S1", result_u["unpublished_target"])


class CpiAcquisitionResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _november_workbook_sources(self, cpi_points: dict | None, **extra) -> OfficialSources:
        base = _november_sources()
        fields = {**base.__dict__, "cpi_points": cpi_points, **extra}
        return OfficialSources(**fields)

    def test_transport_failure_not_ready_without_central(self):
        registry = load_registry()
        all_ids = prioritized_cpi_series(registry)
        calls = {"n": 0}

        def fetch(series_ids, **kwargs):
            calls["n"] += 1
            return {
                "points": {},
                "errors": [{"reason": "transport_error", "series_id": sid} for sid in series_ids],
                "requests_made": calls["n"],
                "budget_exhausted": calls["n"] >= 2,
                "quota_exhausted": False,
                "raw_documents": [],
            }

        sources = self._november_workbook_sources({}, cpi_error="transport_error")
        sources.cpi_acquire_result = acquire_cpi_release(
            all_ids, release="2026-11", anchor="2026-10", fetch=fetch
        )
        out = self.tempdir / "cpi"
        code, comment = run_cpi_trigger("2026-11", out, sources)
        self.assertEqual(code, 0)
        self.assertIn("NOT READY", comment)
        self.assertNotIn("central_mom_percent:", comment)

    def test_partial_fetch_provisional_retains_points_and_retry(self):
        registry = load_registry()
        sa = _sa_ids(registry)
        self.assertGreater(len(sa), 5)
        partial = sa[:25]
        missing = sa[25:]

        calls: list[list[str]] = []

        def fetch(series_ids, **kwargs):
            calls.append(list(series_ids))
            points = {}
            errors = []
            for sid in series_ids:
                if sid in partial:
                    points[sid] = {"2026-10": "100.0", "2026-11": "100.2"}
                else:
                    errors.append({"reason": "transport_error", "series_id": sid})
            return {
                "points": points,
                "errors": errors,
                "requests_made": len(calls),
                "budget_exhausted": False,
                "quota_exhausted": False,
                "raw_documents": [{"n": len(calls)}],
            }

        acquired = acquire_cpi_release(
            sa,
            release="2026-11",
            anchor="2026-10",
            fetch=fetch,
        )
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(any(call and set(call) <= set(missing) for call in calls[1:]))
        self.assertEqual(set(acquired["points"]), set(partial))
        full_points = dict(acquired["points"])
        sources = self._november_workbook_sources(full_points)
        sources.cpi_acquire_result = acquired
        bundle = build_cpi_packet("2026-11", sources, self.tempdir / "packet")
        self.assertEqual(bundle["status"], "PROVISIONAL")
        out = self.tempdir / "cpi-out"
        code, comment = run_cpi_trigger("2026-11", out, sources)
        self.assertEqual(code, 0)
        self.assertIn("status: PROVISIONAL", comment)
        self.assertIn("central_mom_percent:", comment)
        self.assertNotIn("status: READY", comment.splitlines()[2] if len(comment.splitlines()) > 2 else comment)

    def test_official_fallback_validation(self):
        registry = load_registry()
        labels = {
            str(row["series_id"]): str(row.get("item_name") or row.get("series_id"))
            for row in registry.get("verified") or []
            if row.get("source_family") == "CPI"
        }
        sample_id = next(iter(labels))
        bad_month = validate_official_rounded_table(
            {"release": "2026-10", "seasonal_basis": "SA", "rows": []},
            release="2026-11",
            expected_seasonal="SA",
            expected_labels_by_series=labels,
        )
        self.assertEqual(bad_month["table_reason"], "month_mismatch")
        bad_season = validate_official_rounded_table(
            {"release": "2026-11", "seasonal_basis": "NSA", "rows": []},
            release="2026-11",
            expected_seasonal="SA",
            expected_labels_by_series=labels,
        )
        self.assertEqual(bad_season["table_reason"], "seasonal_mismatch")
        bad_label = validate_official_rounded_table(
            {
                "release": "2026-11",
                "seasonal_basis": "SA",
                "rows": [{"series_id": sample_id, "label": "wrong label", "mom_percent": "0.3"}],
            },
            release="2026-11",
            expected_seasonal="SA",
            expected_labels_by_series=labels,
        )
        self.assertFalse(bad_label["accepted"])
        good = validate_official_rounded_table(
            {
                "release": "2026-11",
                "seasonal_basis": "SA",
                "rows": [{"series_id": sample_id, "label": labels[sample_id], "mom_percent": "0.3"}],
            },
            release="2026-11",
            expected_seasonal="SA",
            expected_labels_by_series=labels,
        )
        self.assertEqual(good["accepted"].get(sample_id), "0.3")

    def test_provisional_frozen_load_and_upgrade(self):
        sources = _november_sources()
        sources = OfficialSources(
            **{
                **sources.__dict__,
                "cpi_points": _cpi_points("2026-11", "2026-10"),
            }
        )
        packet_dir = self.tempdir / "packet"
        build_cpi_packet("2026-11", sources, packet_dir)
        frozen_path = packet_dir / "frozen_cpi_packet.json"
        frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
        frozen["status"] = "PROVISIONAL"
        frozen["central_mom_percent"] = "0.111"
        frozen_path.write_text(json.dumps(frozen, indent=2) + "\n", encoding="utf-8")
        loaded = load_frozen_cpi_packet("2026-11", packet_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "PROVISIONAL")
        ready = load_registry  # silence lint
        del ready
        new_ready = dict(frozen)
        new_ready["status"] = "READY"
        new_ready["central_mom_percent"] = "0.222"
        upgrade_provisional_cpi_packet(packet_dir, new_ready)
        archived = json.loads((packet_dir / "frozen_cpi_packet_provisional.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["central_mom_percent"], "0.111")
        current = json.loads(frozen_path.read_text(encoding="utf-8"))
        self.assertEqual(current["supersedes_provisional_central"], "0.111")
        with self.assertRaises(ValueError):
            upgrade_provisional_cpi_packet(packet_dir, new_ready)

    def test_ppi_on_provisional_keeps_cpi_central(self):
        sources = _november_sources()
        packet_dir = self.tempdir / "cpi-packet"
        build_cpi_packet("2026-11", sources, packet_dir)
        frozen = json.loads((packet_dir / "frozen_cpi_packet.json").read_text(encoding="utf-8"))
        frozen["status"] = "PROVISIONAL"
        frozen["central_mom_percent"] = "0.2500000001"
        (packet_dir / "frozen_cpi_packet.json").write_text(json.dumps(frozen, indent=2) + "\n", encoding="utf-8")
        ppi_out = self.tempdir / "ppi"
        (ppi_out / "cpi_packet").mkdir(parents=True)
        shutil.copytree(packet_dir, ppi_out / "cpi_packet", dirs_exist_ok=True)
        with mock.patch("scripts.core_pce_release.self_prepare.fetch_series") as fs_mock:
            fs_mock.return_value = {
                "points": {},
                "errors": [],
                "requests_made": 0,
                "raw_documents": [],
            }
            run_ppi_trigger("2026-11", ppi_out, ppi_points_path=None, poster=lambda *a, **k: fs_mock.return_value)
        comment = (ppi_out / "comment.md").read_text(encoding="utf-8")
        self.assertIn("cpi_packet_status: PROVISIONAL", comment)

    def test_assess_pre_release_local_ready(self):
        report = assess_pre_release("2026-11")
        self.assertEqual(report["status"], "READY")
        self.assertEqual(report["live_bls_endpoint"], "unverified")

    def test_ppi_observation_does_not_double_count_cpi_line(self):
        """PPI mom on another line must not overwrite an already-set CPI-driven line mom."""
        from scripts.core_pce_release.prepare_model import build_baseline
        from scripts.core_pce_release.estimates import apply_observations
        from scripts.core_pce_release.snapshot import load_snapshot, residual_weight

        bundle_dir = self.tempdir / "b"
        sources = _november_sources()
        build_cpi_packet("2026-11", sources, bundle_dir)
        snapshot = load_snapshot(bundle_dir / "snapshot")
        history = json.loads((bundle_dir / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8"))
        cache = json.loads((bundle_dir / "cpi_cache.json").read_text(encoding="utf-8"))
        registry = load_registry()
        baseline = build_baseline(
            snapshot["components"],
            history,
            cache["points"],
            registry,
            target_period="2026-11",
            anchor_period="2026-10",
        )
        row207 = next((r for r in baseline["rows"] if int(r["line"]) == 207), None)
        if row207 is None:
            self.skipTest("line 207 not in model")
        before_mom = row207.get("mom_percent")
        ppi_line = 622
        from scripts.core_pce_release.acquire import priority_ppi_series

        ppi_obs = [
            {
                "series_id": priority_ppi_series(registry)[0],
                "line": ppi_line,
                "period": "2026-11",
                "index_level": "110.0",
                "prior_index_level": "100.0",
            }
        ]
        updated = apply_observations(baseline, snapshot["components"], ppi_obs, target_period="2026-11")
        after207 = next(r for r in updated["rows"] if int(r["line"]) == 207)
        self.assertEqual(after207.get("mom_percent"), before_mom)


if __name__ == "__main__":
    unittest.main()