"""Official BLS CPI HTML table parsing and live acquisition path."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import shutil
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from scripts.core_pce_release.acquire import load_registry
from scripts.core_pce_release.cpi_fallback import (
    merge_official_bls_table_documents,
    parse_official_bls_html_page,
    parse_official_bls_percent_table,
)
from scripts.core_pce_release.self_prepare import run_ppi_trigger
from scripts.core_pce_release.cpi_fallback import parse_bls_table2_fixture_rows
from scripts.core_pce_release.prepare_model import build_baseline
from scripts.core_pce_release.self_prepare import _calculate_cpi_time, fetch_official_sources
from scripts.core_pce_release.snapshot import load_snapshot
from scripts.core_pce_release.source_treatment import release_observation_maps

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_HTML = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_official_bls_html.json"
FIXTURE_RESEARCH = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_release_research.json"
FIXTURE_ZIP = ROOT / "tests" / "core_pce_release" / "fixtures" / "november_2026_api_retry_audit.zip"
TARGET_CENTRAL = Decimal("0.1624811522629703612679170135")


def _load_november_html() -> tuple[bytes, bytes]:
    payload = json.loads(FIXTURE_HTML.read_text(encoding="utf-8"))
    bodies: list[bytes] = []
    expected = {
        "1": "521afaa99bb956d1ef5859d5ff9a49073b9647e7a69af24c3e18fc00a4e9e569",
        "2": "71c9e446ea0479afa94969537a0bd4c8144ea724403870c1acea7c1f5c863f0c",
    }
    for key in ("1", "2"):
        raw = gzip.decompress(base64.b64decode(payload["tables"][key]["html_gzip_base64"]))
        digest = hashlib.sha256(raw).hexdigest()
        assert digest == expected[key]
        assert digest == payload["tables"][key]["sha256"]
        bodies.append(raw)
    return bodies[0], bodies[1]


def _html_table_transport(html1: bytes, html2: bytes):
    def transport(url, timeout=8):  # noqa: ANN001
        if url.endswith("cpi.t01.htm"):
            return html1, None
        if url.endswith("cpi.t02.htm"):
            return html2, None
        return None, "transport_error"

    return transport


class OfficialBlsHtmlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html1, cls.html2 = _load_november_html()
        cls.research = json.loads(FIXTURE_RESEARCH.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_november_html_parses_examples_and_month_mismatch(self) -> None:
        sa = parse_official_bls_percent_table(self.html1, release="2026-11", seasonal_basis="SA")
        nsa_t1 = parse_official_bls_percent_table(self.html1, release="2026-11", seasonal_basis="NSA")
        nsa = merge_official_bls_table_documents(
            [
                parse_official_bls_html_page(self.html1, release="2026-11")["nsa"],
                parse_official_bls_html_page(self.html2, release="2026-11")["nsa"],
            ]
        )
        self.assertEqual(sa["status"], "ok")
        self.assertEqual(nsa["status"], "ok")
        used = next(row for row in sa["rows"] if row["label"].casefold() == "used cars and trucks")
        self.assertEqual(used["mom_percent"], "-1.6")
        self.assertEqual(
            used["moms_by_period"],
            {"2026-09": "0.7", "2026-10": "-1.2", "2026-11": "-1.6"},
        )
        used_nsa = next(row for row in nsa_t1["rows"] if row["label"].casefold() == "used cars and trucks")
        self.assertEqual(used_nsa["moms_by_period"], {"2026-11": "-2.0"})
        tires = next(row for row in nsa["rows"] if row["label"].casefold() == "tires")
        self.assertEqual(
            tires["moms_by_period"],
            {"2026-09": "0.4", "2026-10": "0.3", "2026-11": "-1.5"},
        )
        airline = next(row for row in nsa["rows"] if row["label"].casefold() == "airline fares")
        self.assertEqual(airline["moms_by_period"], {"2026-11": "0.9"})
        mismatch = parse_official_bls_html_page(self.html1, release="2026-10")
        self.assertEqual(mismatch["sa"]["reason"], "month_mismatch")
        self.assertEqual(mismatch["sa"]["rows"], [])

    def test_missing_sa_series_and_nsa_groups(self) -> None:
        registry = load_registry()
        labels = {
            str(row["series_id"]): str(row.get("item_name") or row["series_id"])
            for row in registry.get("verified") or []
            if row.get("source_family") == "CPI"
            and row.get("usable_as_pce_rate")
            and row.get("role") == "pce_component"
        }
        sa = merge_official_bls_table_documents(
            [
                parse_official_bls_html_page(self.html1, release="2026-11")["sa"],
                parse_official_bls_html_page(self.html2, release="2026-11")["sa"],
            ]
        )
        by_label = {row["label"]: row for row in sa["rows"]}
        for series_id, expected in self.research["missing_sa_series_rounded_nov_mom_percent"].items():
            row = by_label.get(labels[series_id])
            self.assertIsNotNone(row, series_id)
            self.assertEqual(row["mom_percent"], expected)
        nsa = merge_official_bls_table_documents(
            [
                parse_official_bls_html_page(self.html1, release="2026-11")["nsa"],
                parse_official_bls_html_page(self.html2, release="2026-11")["nsa"],
            ]
        )
        by_nsa = {row["label"]: row["moms_by_period"] for row in nsa["rows"]}
        for group in self.research["matched_nsa_source_groups"]:
            moms = by_nsa[group["bls_release_label"]]
            self.assertEqual(moms["2026-09"], str(group["bls_sep_mom_percent"]))
            self.assertEqual(moms["2026-10"], str(group["bls_oct_mom_percent"]))
            self.assertEqual(moms["2026-11"], str(group["bls_nov_mom_percent"]))

    def test_synthetic_year_boundary_and_conflicts(self) -> None:
        synthetic = """
        <html><body>
        <table id="cpipress9">
          <caption>Table 9. Synthetic, January 2027</caption>
          <thead>
            <tr>
              <th id="cpipress9-0-0" rowspan="2">Expenditure category</th>
              <th id="cpipress9-0-1" rowspan="2">Relative importance Dec. 2026</th>
              <th id="cpipress9-0-2" colspan="2">Unadjusted percent change</th>
              <th id="cpipress9-0-3" colspan="3">Seasonally adjusted percent change</th>
            </tr>
            <tr>
              <th id="cpipress9-1-0">Nov. 2026- Dec. 2026</th>
              <th id="cpipress9-1-1">Dec. 2026- Jan. 2027</th>
              <th id="cpipress9-1-2">Nov. 2026- Dec. 2026</th>
              <th id="cpipress9-1-3">Dec. 2026- Jan. 2027</th>
              <th id="cpipress9-1-4">Jan. 2027- Feb. 2027</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <th id="cpipress9-10-0" headers="cpipress9-0-0">Widget A</th>
              <td headers="cpipress9-10-0 cpipress9-0-1"><span class="datavalue">1.0</span></td>
              <td headers="cpipress9-10-0 cpipress9-0-2 cpipress9-1-0"><span class="datavalue">0.1</span></td>
              <td headers="cpipress9-10-0 cpipress9-0-2 cpipress9-1-1"><span class="datavalue">0.2</span></td>
              <td headers="cpipress9-10-0 cpipress9-0-3 cpipress9-1-2"><span class="datavalue">0.3</span></td>
              <td headers="cpipress9-10-0 cpipress9-0-3 cpipress9-1-3"><span class="datavalue">0.4</span></td>
              <td headers="cpipress9-10-0 cpipress9-0-3 cpipress9-1-4"><span class="datavalue">-</span></td>
            </tr>
            <tr>
              <th id="cpipress9-11-0" headers="cpipress9-0-0">Widget B</th>
              <td headers="cpipress9-11-0 cpipress9-0-1"><span class="datavalue">1.0</span></td>
              <td headers="cpipress9-11-0 cpipress9-0-2 cpipress9-1-0"><span class="datavalue">0.5</span></td>
              <td headers="cpipress9-11-0 cpipress9-0-2 cpipress9-1-1"><span class="datavalue">0.6</span></td>
              <td headers="cpipress9-11-0 cpipress9-0-3 cpipress9-1-2"><span class="datavalue">0.7</span></td>
              <td headers="cpipress9-11-0 cpipress9-0-3 cpipress9-1-3"><span class="datavalue">0.8</span></td>
              <td headers="cpipress9-11-0 cpipress9-0-3 cpipress9-1-4"><span class="datavalue">0.9</span></td>
            </tr>
            <tr>
              <th id="cpipress9-12-0" headers="cpipress9-0-0">Widget B</th>
              <td headers="cpipress9-12-0 cpipress9-0-1"><span class="datavalue">1.0</span></td>
              <td headers="cpipress9-12-0 cpipress9-0-2 cpipress9-1-0"><span class="datavalue">0.5</span></td>
              <td headers="cpipress9-12-0 cpipress9-0-2 cpipress9-1-1"><span class="datavalue">0.6</span></td>
              <td headers="cpipress9-12-0 cpipress9-0-3 cpipress9-1-2"><span class="datavalue">0.7</span></td>
              <td headers="cpipress9-12-0 cpipress9-0-3 cpipress9-1-3"><span class="datavalue">1.8</span></td>
              <td headers="cpipress9-12-0 cpipress9-0-3 cpipress9-1-4"><span class="datavalue">0.9</span></td>
            </tr>
            <tr>
              <th id="cpipress9-13-0" headers="cpipress9-0-0">Widget B</th>
              <td headers="cpipress9-13-0 cpipress9-0-1"><span class="datavalue">1.0</span></td>
              <td headers="cpipress9-13-0 cpipress9-0-2 cpipress9-1-0"><span class="datavalue">0.5</span></td>
              <td headers="cpipress9-13-0 cpipress9-0-2 cpipress9-1-1"><span class="datavalue">0.6</span></td>
              <td headers="cpipress9-13-0 cpipress9-0-3 cpipress9-1-2"><span class="datavalue">0.7</span></td>
              <td headers="cpipress9-13-0 cpipress9-0-3 cpipress9-1-3"><span class="datavalue">0.8</span></td>
              <td headers="cpipress9-13-0 cpipress9-0-3 cpipress9-1-4"><span class="datavalue">0.9</span></td>
            </tr>
          </tbody>
        </table>
        </body></html>
        """
        parsed = parse_official_bls_html_page(synthetic, release="2027-01")
        self.assertEqual(parsed["caption_release"], "2027-01")
        widget_a = next(row for row in parsed["sa"]["rows"] if row["label"] == "Widget A")
        self.assertEqual(widget_a["mom_percent"], "0.4")
        self.assertNotIn("2027-02", widget_a["moms_by_period"])
        widget_b = [row for row in parsed["sa"]["rows"] if row["label"] == "Widget B"]
        self.assertEqual(len(widget_b), 0)
        nsa_a = next(row for row in parsed["nsa"]["rows"] if row["label"] == "Widget A")
        self.assertEqual(nsa_a["mom_percent"], "0.2")
        self.assertEqual(nsa_a["moms_by_period"], {"2026-12": "0.1", "2027-01": "0.2"})
        self.assertNotIn("0.3", nsa_a["moms_by_period"].values())

    def test_html_path_integration_with_november_zip(self) -> None:
        dest = self.tempdir / "zip"
        with zipfile.ZipFile(FIXTURE_ZIP) as archive:
            archive.extractall(dest)
        packet = dest / "cpi_packet"
        components = json.loads((packet / "snapshot" / "components.json").read_text(encoding="utf-8"))["components"]
        history = json.loads((packet / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8"))
        cache = json.loads((packet / "cpi_cache.json").read_text(encoding="utf-8"))
        registry = load_registry()
        transport = _html_table_transport(self.html1, self.html2)

        def offline_transport(url, timeout=8):  # noqa: ANN001
            return None, "offline"

        with mock.patch(
            "scripts.core_pce_release.self_prepare.fetch_series",
            return_value={
                "points": cache["points"],
                "errors": [],
                "requests_made": 4,
                "raw_documents": [],
            },
        ):
            sources = fetch_official_sources(
                "2026-11",
                transport=offline_transport,
                table_transport=transport,
            )
            wrong_month = fetch_official_sources(
                "2026-10",
                transport=offline_transport,
                table_transport=transport,
            )
        self.assertEqual(wrong_month.official_cpi_tables["sa"]["reason"], "month_mismatch")
        self.assertEqual(wrong_month.official_cpi_tables["sa"]["rows"], [])
        self.assertEqual(wrong_month.official_cpi_tables["nsa"]["rows"], [])
        self.assertEqual(sources.official_cpi_tables["sa"]["status"], "ok")
        self.assertEqual(sources.official_cpi_tables["nsa"]["status"], "ok")
        maps = release_observation_maps(
            components,
            registry,
            cache["points"],
            "2026-11",
            sa_table=sources.official_cpi_tables["sa"],
            nsa_table=sources.official_cpi_tables["nsa"],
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
        self.assertAlmostEqual(central, TARGET_CENTRAL, delta=Decimal("1e-24"))
        rounded_ids = set(maps["rounded_sa_moms"] or {})
        for series_id in self.research["missing_sa_series_rounded_nov_mom_percent"]:
            self.assertIn(series_id, rounded_ids)
        nsa_lines = {
            int(row["line"]) for row in baseline["rows"] if row.get("method") == "observed_bls_nsa_direct_rounded"
        }
        unresolved = {68, 110, 135, 139, 167, 310, 312, 313, 314}
        catalog_nsa_lines = {
            int(line)
            for group in self.research["matched_nsa_source_groups"]
            for line in group["bea_lines"]
            if int(line) not in unresolved
        }
        self.assertEqual(len(nsa_lines), 60)
        self.assertTrue(catalog_nsa_lines <= nsa_lines)

    def test_ppi_missing_cpi_time_baseline_does_not_fallback(self) -> None:
        dest = self.tempdir / "zip"
        with zipfile.ZipFile(FIXTURE_ZIP) as archive:
            archive.extractall(dest)
        packet_dir = dest / "cpi_packet"
        registry = load_registry()
        components = json.loads((packet_dir / "snapshot" / "components.json").read_text(encoding="utf-8"))["components"]
        history = json.loads((packet_dir / "snapshot" / "bea_component_history.json").read_text(encoding="utf-8"))
        cache = json.loads((packet_dir / "cpi_cache.json").read_text(encoding="utf-8"))
        nsa_table = parse_bls_table2_fixture_rows(self.research["raw_bls_table2_rows"], release="2026-11")
        sa_table = merge_official_bls_table_documents(
            [
                parse_official_bls_html_page(self.html1, release="2026-11")["sa"],
                parse_official_bls_html_page(self.html2, release="2026-11")["sa"],
            ]
        )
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
                    "central_mom_percent": str(TARGET_CENTRAL),
                    "status": "PROVISIONAL",
                    "source_audit_sha256": "test",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        out = self.tempdir / "ppi-out"
        (out / "cpi_packet").mkdir(parents=True)
        shutil.copytree(packet_dir, out / "cpi_packet", dirs_exist_ok=True)
        baseline_path = out / "cpi_packet" / "cpi_time_baseline.json"
        baseline_path.write_text("{not-json", encoding="utf-8")
        ppi_doc = {
            "release": "2026-11",
            "anchor": "2026-10",
            "priority_series": ["PCU622---622---"],
            "points": {"PCU622---622---": {"2026-10": "100.0", "2026-11": "102.0"}},
        }
        from scripts.core_pce_release.acquire import priority_ppi_series

        ppi_id = priority_ppi_series(registry)[0]
        ppi_path = self.tempdir / "ppi-points.json"
        ppi_path.write_text(
            json.dumps(
                {
                    "release": "2026-11",
                    "anchor": "2026-10",
                    "priority_series": [ppi_id],
                    "points": {ppi_id: {"2026-10": "100.0", "2026-11": "102.0"}},
                }
            ),
            encoding="utf-8",
        )
        run_ppi_trigger("2026-11", out, ppi_points_path=ppi_path)
        audit = json.loads((out / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(audit.get("estimate"), "not_published")
        self.assertEqual(audit.get("reason"), "corrected_baseline_missing")


if __name__ == "__main__":
    unittest.main()