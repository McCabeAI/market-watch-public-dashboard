"""Production CPI packet path: official tables, NSA maps, and PPI baseline."""

from __future__ import annotations

import base64
import gzip
import json
import shutil
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from scripts.core_pce_release.acquire import load_registry, priority_ppi_series
from scripts.core_pce_release.cpi_fallback import (
    attach_sa_series_ids,
    parse_bls_table2_fixture_rows,
    parse_official_bls_html_page,
    parse_official_bls_percent_table,
)
from scripts.core_pce_release.prepare_model import OFFSET_PRIMARY, build_baseline, load_cpi_time_baseline
from scripts.core_pce_release.self_prepare import (
    OfficialSources,
    _calculate_cpi_time,
    build_cpi_packet,
    fetch_official_sources,
    run_ppi_trigger,
    upgrade_provisional_cpi_packet,
)
from scripts.core_pce_release.snapshot import load_snapshot
from scripts.core_pce_release.source_treatment import release_observation_maps

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_RESEARCH = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_release_research.json"
FIXTURE_ZIP = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
FIXTURE_HTML = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_official_bls_html.json"
CATALOG_UNRESOLVED = {68, 110, 135, 139, 167, 310, 312, 313, 314}


class LiveCpiPacketPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp())
        self.research = json.loads(FIXTURE_RESEARCH.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _unzip_packet(self) -> Path:
        dest = self.tempdir / "zip-packet"
        with zipfile.ZipFile(FIXTURE_ZIP) as archive:
            archive.extractall(dest)
        return dest / "cpi_packet"

    def _november_official_html_bodies(self) -> tuple[bytes, bytes]:
        payload = json.loads(FIXTURE_HTML.read_text(encoding="utf-8"))
        bodies: list[bytes] = []
        for key in ("1", "2"):
            bodies.append(gzip.decompress(base64.b64decode(payload["tables"][key]["html_gzip_base64"])))
        return bodies[0], bodies[1]

    def _sa_table_from_research(self, registry: dict) -> dict:
        labels = {
            str(row["series_id"]): str(row.get("item_name") or row["series_id"])
            for row in registry.get("verified") or []
            if row.get("source_family") == "CPI"
            and row.get("usable_as_pce_rate")
            and row.get("role") == "pce_component"
        }
        lines = []
        m2, m1, m0 = "2026-09", "2026-10", "2026-11"
        for series_id, mom in self.research["missing_sa_series_rounded_nov_mom_percent"].items():
            name = labels[series_id]
            lines.append(f"{name} | 1.0 | 0.1 | 0.1 | 0.1 | 0.1 | {mom}")
        body = "\n".join(lines)
        from scripts.core_pce_release.cpi_fallback import parse_official_bls_percent_table

        parsed = parse_official_bls_percent_table(body, release="2026-11", seasonal_basis="SA")
        attach_sa_series_ids(parsed, labels)
        return parsed

    def test_production_november_central_and_nsa_coverage(self) -> None:
        packet_dir = self._unzip_packet()
        components = json.loads((packet_dir / "snapshot" / "components.json").read_text(encoding="utf-8"))["components"]
        history = json.loads((packet_dir / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8"))
        cache = json.loads((packet_dir / "cpi_cache.json").read_text(encoding="utf-8"))
        registry = load_registry()
        snapshot = load_snapshot(packet_dir / "snapshot")
        nsa_table = parse_bls_table2_fixture_rows(self.research["raw_bls_table2_rows"], release="2026-11")
        sa_table = self._sa_table_from_research(registry)
        maps = release_observation_maps(
            components,
            registry,
            cache["points"],
            "2026-11",
            sa_table=sa_table,
            nsa_table=nsa_table,
            rounded_sa_overrides={
                str(k): str(v) for k, v in self.research["missing_sa_series_rounded_nov_mom_percent"].items()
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
        central = Decimal(baseline["central_mom_percent"])
        self.assertAlmostEqual(central, Decimal("0.1624811522629703612679170135"), places=24)
        nsa_signed = Decimal(baseline["source_coverage"]["signed_weight"]["approximate_rounded_nsa_direct"])
        self.assertAlmostEqual(nsa_signed, Decimal("0.2491472507254702593548315031"), places=24)
        for line in CATALOG_UNRESOLVED:
            row = next(item for item in baseline["rows"] if int(item["line"]) == line)
            self.assertNotEqual(row["method"], "observed_bls_nsa_direct_rounded")

        sa_only = _calculate_cpi_time(
            snapshot,
            history,
            cache["points"],
            registry,
            "2026-11",
            rounded_sa_moms=maps["rounded_sa_moms"],
            official_tables={"sa": sa_table, "nsa": None},
        )
        self.assertAlmostEqual(
            Decimal(sa_only["central_mom_percent"]),
            Decimal("0.2710293113179345535386945609"),
            places=24,
        )

        baseline_path = packet_dir / "cpi_time_baseline.json"
        result = _calculate_cpi_time(
            snapshot,
            history,
            cache["points"],
            registry,
            "2026-11",
            rounded_sa_moms=maps["rounded_sa_moms"],
            official_tables={"sa": sa_table, "nsa": nsa_table},
            baseline_out=baseline_path,
        )
        self.assertAlmostEqual(
            Decimal(result["central_mom_percent"]),
            Decimal("0.1624811522629703612679170135"),
            places=24,
        )
        self.assertTrue(baseline_path.is_file())
        self.assertEqual(
            json.loads(baseline_path.read_text(encoding="utf-8"))["central_mom_percent"],
            baseline["central_mom_percent"],
        )

    def test_fetch_build_zero_and_partial_api(self) -> None:
        from tests.core_pce_release.test_self_prepare import make_stub_workbook, _pcepilfe_csv

        html1, html2 = self._november_official_html_bodies()

        def table_transport(url, timeout=8):  # noqa: ANN001
            if url.endswith("cpi.t02.htm"):
                return html2, None
            if url.endswith("cpi.t01.htm"):
                return html1, None
            return None, "transport_error"

        def bea_transport(url, timeout=8):  # noqa: ANN001
            workbook = make_stub_workbook(monthly_through="2026-10", quarterly_through="2026Q4", index_value="100")
            if "Section2All" in url or "Underlying" in url:
                return workbook, None
            if "pcepilfe" in url or "fred" in url:
                return _pcepilfe_csv("2026-10").encode(), None
            return None, "transport_error"

        with mock.patch("scripts.core_pce_release.self_prepare.fetch_series", return_value={"points": {}, "errors": [], "requests_made": 0, "raw_documents": []}):
            sources = fetch_official_sources("2026-11", transport=bea_transport, table_transport=table_transport)
        self.assertIsNotNone(sources.official_cpi_tables)
        self.assertEqual(sources.official_cpi_tables["nsa"]["status"], "ok")
        self.assertEqual(sources.official_cpi_tables["sa"]["status"], "ok")
        self.assertIsNotNone(sources.official_cpi_fallback)
        tires = next(
            row
            for row in sources.official_cpi_tables["nsa"]["rows"]
            if row["label"].casefold().startswith("tires")
        )
        self.assertEqual(tires["moms_by_period"]["2026-09"], "0.4")
        self.assertEqual(tires["moms_by_period"]["2026-11"], "-1.5")
        bundle = build_cpi_packet("2026-11", sources, self.tempdir / "zero-api")
        self.assertEqual(bundle["status"], "PROVISIONAL")
        zero_audit = json.loads((self.tempdir / "zero-api" / "source_audit.json").read_text(encoding="utf-8"))
        zero_missing = set(zero_audit["cpi_source_coverage"]["missing_series_ids"])
        for series_id in self.research["missing_sa_series_rounded_nov_mom_percent"]:
            self.assertNotIn(series_id, zero_missing)
        zero_baseline = load_cpi_time_baseline(self.tempdir / "zero-api")
        self.assertIsNotNone(zero_baseline)
        self.assertTrue(
            any(row.get("method") == "observed_bls_sa_rounded" for row in zero_baseline["rows"])
        )
        self.assertFalse(
            any(str(row.get("method", "")).startswith("observed_bls_nsa") for row in zero_baseline["rows"]),
            "flat stub BEA history must not admit NSA rows",
        )

        wrong = fetch_official_sources(
            "2026-10",
            transport=bea_transport,
            table_transport=table_transport,
        )
        self.assertEqual(wrong.official_cpi_tables["sa"]["reason"], "month_mismatch")
        wrong_bundle = build_cpi_packet("2026-10", wrong, self.tempdir / "wrong-month")
        self.assertNotEqual(wrong_bundle["status"], "READY")

        served: dict[str, dict[str, str]] = {}

        def fetch_partial(series_ids, **kwargs):  # noqa: ANN001
            if not served:
                for sid in list(series_ids)[:25]:
                    served[sid] = {"2026-10": "100.0", "2026-11": "100.2"}
            points = {sid: served[sid] for sid in series_ids if sid in served}
            return {
                "points": points,
                "errors": [],
                "requests_made": 1,
                "raw_documents": [],
                "budget_exhausted": False,
                "quota_exhausted": False,
            }

        with mock.patch(
            "scripts.core_pce_release.self_prepare.fetch_series",
            side_effect=fetch_partial,
        ):
            partial_sources = fetch_official_sources(
                "2026-11",
                transport=bea_transport,
                table_transport=table_transport,
            )
        self.assertEqual(len(partial_sources.cpi_points or {}), 25)
        bundle = build_cpi_packet("2026-11", partial_sources, self.tempdir / "partial")
        self.assertEqual(bundle["status"], "PROVISIONAL")
        partial_audit = json.loads((self.tempdir / "partial" / "source_audit.json").read_text(encoding="utf-8"))
        coverage = partial_audit["cpi_source_coverage"]
        self.assertEqual(coverage["exact_target_count"], 25)
        partial_missing = set(coverage["missing_series_ids"])
        accepted = partial_audit.get("cpi_fallback_accepted") or {}
        html_filled = []
        for series_id, expected in self.research["missing_sa_series_rounded_nov_mom_percent"].items():
            self.assertNotIn(series_id, partial_missing)
            if series_id not in served:
                html_filled.append(series_id)
                self.assertEqual(accepted[series_id]["mom_percent"], expected)
        self.assertTrue(html_filled or accepted)
        partial_baseline = load_cpi_time_baseline(self.tempdir / "partial")
        self.assertIsNotNone(partial_baseline)
        rounded_lines = {
            int(row["line"])
            for row in partial_baseline["rows"]
            if row.get("method") == "observed_bls_sa_rounded"
        }
        self.assertTrue(rounded_lines)

    def test_ppi_oneshot_preserves_cpi_time_baseline(self) -> None:
        packet_dir = self._unzip_packet()
        registry = load_registry()
        nsa_table = parse_bls_table2_fixture_rows(self.research["raw_bls_table2_rows"], release="2026-11")
        sa_table = self._sa_table_from_research(registry)
        components = json.loads((packet_dir / "snapshot" / "components.json").read_text(encoding="utf-8"))["components"]
        history = json.loads((packet_dir / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8"))
        cache = json.loads((packet_dir / "cpi_cache.json").read_text(encoding="utf-8"))
        maps = release_observation_maps(
            components,
            registry,
            cache["points"],
            "2026-11",
            nsa_table=nsa_table,
            sa_table=sa_table,
            rounded_sa_overrides={
                str(k): str(v) for k, v in self.research["missing_sa_series_rounded_nov_mom_percent"].items()
            },
        )
        snapshot = load_snapshot(packet_dir / "snapshot")
        _calculate_cpi_time(
            snapshot,
            history,
            cache["points"],
            registry,
            "2026-11",
            official_tables={"sa": sa_table, "nsa": nsa_table},
            rounded_sa_moms=maps["rounded_sa_moms"],
            baseline_out=packet_dir / "cpi_time_baseline.json",
        )
        frozen_central = "0.1624811522629703612679170135"
        (packet_dir / "frozen_cpi_packet.json").write_text(
            json.dumps(
                {
                    "release": "2026-11",
                    "anchor_period": "2026-10",
                    "central_mom_percent": frozen_central,
                    "status": "PROVISIONAL",
                    "source_audit_sha256": "test",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        ppi_id = priority_ppi_series(registry)[0]
        ppi_row = next(row for row in registry["verified"] if row["series_id"] == ppi_id)
        target_lines = [int(line) for line in ppi_row.get("pce_lines") or []]
        baseline_rows = load_cpi_time_baseline(packet_dir)["rows"]
        touched = [
            row
            for row in baseline_rows
            if int(row["line"]) in target_lines and row.get("method") not in {"observed_bls_sa", "observed_bls_sa_rounded"}
        ]
        self.assertTrue(touched, "expected a carried PPI line in CPI-time baseline")
        line = int(touched[0]["line"])
        old_mom = Decimal(touched[0]["mom_percent"])

        ppi_doc = {
            "release": "2026-11",
            "anchor": "2026-10",
            "priority_series": [ppi_id],
            "points": {ppi_id: {"2026-10": "100.0", "2026-11": "103.0"}},
        }
        ppi_path = self.tempdir / "ppi-points.json"
        ppi_path.write_text(json.dumps(ppi_doc), encoding="utf-8")
        out = self.tempdir / "ppi-out"
        (out / "cpi_packet").mkdir(parents=True)
        shutil.copytree(packet_dir, out / "cpi_packet", dirs_exist_ok=True)
        run_ppi_trigger("2026-11", out, ppi_points_path=ppi_path)
        audit = json.loads((out / "audit.json").read_text(encoding="utf-8"))
        state = json.loads((out / "pre_release_state.json").read_text(encoding="utf-8"))
        revised_doc = json.loads((out / "detailed.json").read_text(encoding="utf-8"))
        offline = Decimal(audit["offline_baseline"]["central_mom_percent"])
        revised = Decimal(audit["revised"]["central_mom_percent"])
        self.assertAlmostEqual(offline, Decimal(frozen_central), places=24)
        self.assertEqual(state["status"], "PROVISIONAL")
        self.assertEqual(state["cpi_packet_status"], "PROVISIONAL")
        self.assertIn("cpi_packet_status: PROVISIONAL", (out / "comment.md").read_text(encoding="utf-8"))

        before = {int(row["line"]): row for row in baseline_rows}
        after = {int(row["line"]): row for row in revised_doc["components"]}
        changed_lines = set()
        delta = Decimal(0)
        for line_id, prior in before.items():
            current = after[line_id]
            mom_changed = prior["mom_percent"] != current["mom_percent"]
            method_changed = prior["method"] != current["method"]
            identity_changed = prior.get("source_identity") != current.get("source_identity")
            if mom_changed or method_changed or identity_changed:
                changed_lines.add(line_id)
                delta += Decimal(prior["weight_share"]) * (
                    Decimal(current["mom_percent"]) - Decimal(prior["mom_percent"])
                )
        allowed = set(target_lines)
        for offset, primary in OFFSET_PRIMARY.items():
            if primary in changed_lines:
                allowed.add(offset)
        self.assertTrue(changed_lines)
        self.assertTrue(changed_lines <= allowed)
        self.assertLess(abs((revised - offline) - delta), Decimal("1e-24"))
        for line_id, prior in before.items():
            if line_id in changed_lines:
                continue
            current = after[line_id]
            self.assertEqual(current["mom_percent"], prior["mom_percent"])
            self.assertEqual(current["method"], prior["method"])
            self.assertEqual(current.get("source_identity"), prior.get("source_identity"))
        self.assertTrue(any(row.get("method") == "observed_bls_nsa_direct_rounded" for row in after.values()))
        self.assertNotEqual(old_mom, Decimal(after[line]["mom_percent"]))

        archived_central = frozen_central
        upgraded = dict(json.loads((packet_dir / "frozen_cpi_packet.json").read_text(encoding="utf-8")))
        upgraded["status"] = "READY"
        upgraded["central_mom_percent"] = "0.222"
        upgrade_provisional_cpi_packet(packet_dir, upgraded)
        archived = json.loads((packet_dir / "frozen_cpi_packet_provisional.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["central_mom_percent"], archived_central)
        self.assertEqual(
            json.loads((packet_dir / "frozen_cpi_packet.json").read_text(encoding="utf-8"))[
                "supersedes_provisional_central"
            ],
            archived_central,
        )

    def test_no_ppi_keeps_frozen_cpi_rows(self) -> None:
        packet_dir = self._ready_november_packet()
        out = self.tempdir / "ppi-none"
        (out / "cpi_packet").mkdir(parents=True)
        shutil.copytree(packet_dir, out / "cpi_packet", dirs_exist_ok=True)
        stale = {
            "release": "2026-11",
            "anchor": "2026-10",
            "priority_series": [priority_ppi_series(load_registry())[0]],
            "points": {priority_ppi_series(load_registry())[0]: {"2026-09": "100", "2026-10": "101"}},
        }
        path = self.tempdir / "stale-ppi.json"
        path.write_text(json.dumps(stale), encoding="utf-8")
        run_ppi_trigger("2026-11", out, ppi_points_path=path)
        revised = json.loads((out / "detailed.json").read_text(encoding="utf-8"))
        self.assertEqual(revised["central_mom_percent"], "0.1624811522629703612679170135")
        self.assertTrue(
            any(row.get("method") == "observed_bls_nsa_direct_rounded" for row in revised["components"])
        )

    def test_research_pipe_rows_stay_off_the_live_html_parser(self) -> None:
        pipe = "Widgets | 0.2 | 1.0 | 0.2 | 0.3 | 0.4 | 0.5\n"
        parsed = parse_official_bls_percent_table(pipe, release="2027-03", seasonal_basis="NSA")
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(
            parsed["rows"][0]["moms_by_period"],
            {"2027-01": "0.3", "2027-02": "0.4", "2027-03": "0.5"},
        )
        page = parse_official_bls_html_page(pipe, release="2027-03")
        self.assertEqual(page["sa"]["rows"], [])
        self.assertEqual(page["nsa"]["rows"], [])

    def _ready_november_packet(self) -> Path:
        packet_dir = self._unzip_packet()
        registry = load_registry()
        nsa_table = parse_bls_table2_fixture_rows(self.research["raw_bls_table2_rows"], release="2026-11")
        sa_table = self._sa_table_from_research(registry)
        components = json.loads((packet_dir / "snapshot" / "components.json").read_text(encoding="utf-8"))["components"]
        history = json.loads((packet_dir / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8"))
        cache = json.loads((packet_dir / "cpi_cache.json").read_text(encoding="utf-8"))
        maps = release_observation_maps(
            components,
            registry,
            cache["points"],
            "2026-11",
            nsa_table=nsa_table,
            sa_table=sa_table,
            rounded_sa_overrides={
                str(k): str(v) for k, v in self.research["missing_sa_series_rounded_nov_mom_percent"].items()
            },
        )
        snapshot = load_snapshot(packet_dir / "snapshot")
        _calculate_cpi_time(
            snapshot,
            history,
            cache["points"],
            registry,
            "2026-11",
            official_tables={"sa": sa_table, "nsa": nsa_table},
            rounded_sa_moms=maps["rounded_sa_moms"],
            baseline_out=packet_dir / "cpi_time_baseline.json",
        )
        (packet_dir / "frozen_cpi_packet.json").write_text(
            json.dumps(
                {
                    "release": "2026-11",
                    "anchor_period": "2026-10",
                    "central_mom_percent": "0.1624811522629703612679170135",
                    "status": "PROVISIONAL",
                    "source_audit_sha256": "test",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return packet_dir


if __name__ == "__main__":
    unittest.main()