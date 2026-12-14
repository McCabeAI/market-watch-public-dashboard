"""Tests for the New Zealand macro ingestion adapter."""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.macro_ingestion.adapters import nz as nz_adapter
from scripts.macro_ingestion.contract import index_series_rows, load_catalog
from scripts.macro_ingestion.runner import live_opener, run_ingestion

FIXTURES = Path(__file__).resolve().parent / "fixtures/nz"
OCT1_HLFS_RAW = (
    ROOT
    / "data/market_watch_launches/mwl-20261001T085057Z-ec2e990b/ingestion/raw/nz/HLFQ.S1A3S/20261001T085057Z-315f48f981cb"
)


def _fixture_opener_factory() -> dict[str, bytes]:
    mapping = {
        "https://www.stats.govt.nz/information-releases/consumers-price-index-june-2026-quarter/": (
            FIXTURES / "cpi_release_page.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/information-releases/consumers-price-index-september-2026-quarter/": (
            FIXTURES / "cpi_release_page.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/assets/Uploads/test/consumers-price-index-june-2026-quarter-infoshare-data.csv": (
            FIXTURES / "cpi_infoshare_tiny.csv"
        ).read_bytes(),
        "https://www.stats.govt.nz/assets/Uploads/Labour-market-statistics/Labour-market-statistics-June-2026-quarter/Download-data/household-labour-force-survey-june-2026-quarter.xlsx": (
            FIXTURES / "hlfs_table1_tiny.xlsx"
        ).read_bytes(),
        "https://www.stats.govt.nz/information-releases/labour-market-statistics-june-2026-quarter/": (
            FIXTURES / "cpi_release_page.html"
        ).read_bytes(),
        "https://businessnz.org.nz/psi/": (FIXTURES / "businessnz_psi_challenge.html").read_bytes(),
        "https://www.bnz.co.nz/institutional-banking/research/publications": (
            FIXTURES / "bnz_publications_snippet.html"
        ).read_bytes(),
        "https://www.bnz.co.nz/assets/markets/research/BNZ-BusinessNZ-PSI-Release_August-2026_web.pdf": (
            FIXTURES / "bnz_psi_august_2026.pdf"
        ).read_bytes(),
        "https://www.anz.co.nz/about-us/economic-markets-research/consumer-confidence/": (
            FIXTURES / "anz_consumer_confidence_no_index.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/topics/consumers-price-index": (
            FIXTURES / "stats_nz_releases_listing.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/topics/gross-domestic-product": (
            FIXTURES / "stats_nz_releases_listing.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/topics/retail-trade": (
            FIXTURES / "stats_nz_releases_listing.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/topics/labour-market": (
            FIXTURES / "stats_nz_releases_listing.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/topics/households": (
            FIXTURES / "stats_nz_experimental_income_listing.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/topics/business-price-indexes": (
            FIXTURES / "stats_nz_releases_listing.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/information-releases/gross-domestic-product-june-2026-quarter/": (
            FIXTURES / "gdp_release_page.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/information-releases/retail-trade-survey-june-2026-quarter/": (
            FIXTURES / "retail_release_page.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/information-releases/labour-market-statistics-june-2026-quarter/": (
            FIXTURES / "labour_release_page.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/experimental/national-accounts-income-saving-assets-and-liabilities-march-2026-quarter/": (
            FIXTURES / "experimental_income_march_2026.html"
        ).read_bytes(),
        "https://www.stats.govt.nz/assets/test/gdp-infoshare.csv": (
            FIXTURES / "gdp_infoshare_tiny.csv"
        ).read_bytes(),
        "https://www.stats.govt.nz/assets/test/gdp-supplementary.xlsx": (
            FIXTURES / "gdp_supplementary_table4_tiny.xlsx"
        ).read_bytes(),
        "https://www.stats.govt.nz/assets/test/retail.xlsx": (
            FIXTURES / "retail_table11_tiny.xlsx"
        ).read_bytes(),
        "https://www.stats.govt.nz/assets/test/labour.zip": (
            FIXTURES / "lci_june_2026_tiny.zip"
        ).read_bytes(),
    }
    return mapping


class TestAdapterNz(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)
        self.mapping = _fixture_opener_factory()

    def _opener(self, url: str, *, timeout: float = 20) -> dict:
        body = self.mapping.get(url)
        if body is None:
            return {"ok": False, "url": url, "http_status": None, "body": b"", "error": "fixture_miss"}
        return {"ok": True, "url": url, "http_status": 200, "body": body, "error": None}

    def test_catalog_keeps_scored_consumer_confidence(self) -> None:
        catalog = load_catalog()
        row = index_series_rows(catalog["series"])["NZ.Consumer.confidence"]
        self.assertEqual(row["role"], "scored")
        self.assertEqual(row["weight"], 0.2)  # Consumer confidence weight since 2026-12-14 (was 0.25)

    def test_cpi_headline_parses_fixture(self) -> None:
        spec = {
            "id": "NZ.Inflation.headline",
            "series_id": "CPIQ.SE9A",
            "transform": "yoy_pct",
            "endpoint": "https://www.stats.govt.nz/topics/consumers-price-index",
            "registry_urls": ["https://www.stats.govt.nz/topics/consumers-price-index"],
            "retrieval_method": "information_release_xlsx_tables_3.02_3.03",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["points"]), 1)
        self.assertEqual(payload["points"][0]["period"], "2026-Q2")
        self.assertEqual(payload["points"][0]["value"], 4.1)

    def test_discover_stats_nz_release_hrefs(self) -> None:
        html = (FIXTURES / "stats_nz_topic_cpi_listing.html").read_text(encoding="utf-8")
        rows = nz_adapter.discover_stats_nz_release_hrefs(
            html, family="consumers-price-index"
        )
        self.assertEqual(rows[0][1], "2026-Q3")
        self.assertIn("september-2026-quarter", rows[0][0])

    def test_gdp_production_parses_infoshare_fixture(self) -> None:
        spec = {
            "id": "NZ.Activity.gdp_domestic_demand",
            "series_id": "SNEQ.SG01RSC01B01PC",
            "transform": "qoq_pct",
            "endpoint": "https://www.stats.govt.nz/topics/gross-domestic-product",
            "registry_urls": ["https://www.stats.govt.nz/topics/gross-domestic-product"],
            "retrieval_method": "information_release_infoshare_csv",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["period"], "2026-Q2")
        self.assertEqual(payload["points"][0]["value"], 0.2)

    def test_retail_volume_qoq_fixture(self) -> None:
        spec = {
            "id": "NZ.Consumer.retail",
            "series_id": "SF91KS",
            "transform": "qoq_pct",
            "endpoint": "https://www.stats.govt.nz/topics/retail-trade",
            "registry_urls": ["https://www.stats.govt.nz/topics/retail-trade"],
            "retrieval_method": "information_release_xlsx_table_11",
        }
        self.mapping["https://www.stats.govt.nz/information-releases/retail-trade-survey-june-2026-quarter/"] = (
            FIXTURES / "retail_release_page.html"
        ).read_bytes()
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["period"], "2026-Q2")
        self.assertAlmostEqual(payload["points"][0]["value"], -0.5, places=1)

    def test_household_spending_table4_fixture(self) -> None:
        spec = {
            "id": "NZ.Consumer.spending",
            "series_id": "SG02RSC30P30E",
            "transform": "qoq_pct",
            "endpoint": "https://www.stats.govt.nz/topics/gross-domestic-product",
            "registry_urls": ["https://www.stats.govt.nz/topics/gross-domestic-product"],
            "retrieval_method": "gdp_supplementary_xlsx_table_4",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["period"], "2026-Q2")
        self.assertEqual(payload["points"][0]["value"], 0.1)

    def test_lci_wages_yoy_from_zip_fixture(self) -> None:
        spec = {
            "id": "NZ.Labor.wages",
            "series_id": "LCIQ.SD53Z9",
            "transform": "yoy_pct",
            "endpoint": "https://www.stats.govt.nz/topics/labour-market",
            "registry_urls": ["https://www.stats.govt.nz/topics/labour-market"],
            "retrieval_method": "information_release_zip_lci_csv",
        }
        self.mapping["https://www.stats.govt.nz/information-releases/labour-market-statistics-june-2026-quarter/"] = (
            FIXTURES / "labour_release_page.html"
        ).read_bytes()
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["period"], "2026-Q2")
        self.assertAlmostEqual(payload["points"][0]["value"], 2.0, places=1)

    def test_experimental_income_key_facts_fixture(self) -> None:
        spec = {
            "id": "NZ.Consumer.income",
            "series_id": "household_net_disposable_income_sa",
            "transform": "qoq_pct",
            "endpoint": "https://www.stats.govt.nz/topics/households",
            "registry_urls": ["https://www.stats.govt.nz/topics/households"],
            "retrieval_method": "experimental_release_key_facts",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["period"], "2026-Q1")
        self.assertEqual(payload["points"][0]["value"], 2.1)

    def test_context_ppi_listing_resolves_without_404(self) -> None:
        spec = {
            "id": "NZ.Inflation.ppi",
            "role": "context",
            "series_id": None,
            "endpoint": "https://www.stats.govt.nz/topics/business-price-indexes",
            "registry_urls": ["https://www.stats.govt.nz/topics/business-price-indexes"],
        }
        self.mapping["https://www.stats.govt.nz/information-releases/gross-domestic-product-june-2026-quarter/"] = (
            FIXTURES / "ppi_release_page.html"
        ).read_bytes()
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertEqual(payload.get("status"), "not_applicable")
        self.assertNotEqual(payload.get("http_status"), 404)

    def test_run_ingestion_new_observation_cpi(self) -> None:
        catalog = load_catalog()
        spec = copy.deepcopy(index_series_rows(catalog["series"])["NZ.Inflation.headline"])
        spec["release_rule"] = {
            "kind": "explicit_timestamp",
            "timezone": "Pacific/Auckland",
            "dates": ["2026-12-01T10:45:00"],
        }
        cat = copy.deepcopy(catalog)
        cat["series"] = [spec]
        with tempfile.TemporaryDirectory() as tmp:
            obs = Path(tmp) / "observations"
            health = Path(tmp) / "health"
            result = run_ingestion(
                mode="offline",
                countries=["NZ"],
                catalog=cat,
                now=self.now,
                opener=self._opener,
                observations_dir=obs,
                health_dir=health,
            )
            self.assertEqual(result["rows"][0]["status"], "new_observation")

    def test_unemployment_hlfs_fixture(self) -> None:
        page = {
            "PageDate": "2026-08-05 10:45:00",
            "PageBlocks": [
                {
                    "Title": "download",
                    "BlockDocuments": [
                        {
                            "DocumentLink": "/assets/Uploads/Labour-market-statistics/household-labour-force-survey-june-2026-quarter.xlsx",
                            "Name": "household-labour-force-survey-june-2026-quarter.xlsx",
                        }
                    ],
                }
            ],
        }
        import html as html_lib

        payload_json = html_lib.escape(json.dumps(page), quote=True)
        html_doc = (
            f'<!DOCTYPE html><html><body><div id="pageViewData" data-value="{payload_json}"></div></body></html>'
        )
        self.mapping[
            "https://www.stats.govt.nz/information-releases/labour-market-statistics-june-2026-quarter/"
        ] = html_doc.encode()
        self.mapping[
            "https://www.stats.govt.nz/assets/Uploads/Labour-market-statistics/household-labour-force-survey-june-2026-quarter.xlsx"
        ] = (FIXTURES / "hlfs_table1_tiny.xlsx").read_bytes()
        spec = {
            "id": "NZ.Labor.unemployment",
            "series_id": "HLFQ.S1F3S",
            "transform": "percent",
            "endpoint": "https://www.stats.govt.nz/information-releases/labour-market-statistics-june-2026-quarter/",
            "retrieval_method": "information_release_zip_hlfs_csv",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["value"], 5.6)

    def test_pci_from_bnz_pdf_fixture(self) -> None:
        spec = {
            "id": "NZ.Activity.business_surveys",
            "series_id": "BUSINESSNZ_PCI_GDP_WEIGHTED",
            "transform": "diffusion_index",
            "retrieval_method": "harvest_nz_pci_publications_psi_pdf",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["points"][0]["period"], "2026-08")
        self.assertGreater(payload["points"][0]["value"], 50.0)

    def test_businessnz_challenge_is_license_gap(self) -> None:
        spec = {
            "id": "NZ.Activity.business_surveys",
            "series_id": "BUSINESSNZ_PCI_GDP_WEIGHTED",
            "transform": "diffusion_index",
            "retrieval_method": "harvest_nz_pci_publications_psi_pdf",
        }
        self.mapping.pop("https://www.bnz.co.nz/assets/markets/research/BNZ-BusinessNZ-PSI-Release_August-2026_web.pdf", None)
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload.get("challenge_page"))
        self.assertEqual(payload.get("status"), "license_gap")

    def test_anz_confidence_unparseable_source_failed(self) -> None:
        spec = {
            "id": "NZ.Consumer.confidence",
            "role": "scored",
            "endpoint": "https://www.anz.co.nz/about-us/economic-markets-research/consumer-confidence/",
            "retrieval_method": "official_web_page_text",
            "transform": "index_level",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertEqual(payload.get("status"), "source_failed")

    def test_anz_confidence_sentence_binding_verified(self) -> None:
        html = (
            "<p>The ANZ-Roy Morgan Consumer Confidence Index rose to 100.1 in October 2026.</p>"
        )
        points = nz_adapter._parse_anz_confidence(html)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["period"], "2026-10")
        self.assertAlmostEqual(points[0]["value"], 100.1)
        self.assertEqual(points[0]["period_binding"], "verified")

    def test_anz_confidence_nav_month_without_sentence_is_ambiguous(self) -> None:
        spec = {
            "id": "NZ.Consumer.confidence",
            "role": "scored",
            "endpoint": "https://www.anz.co.nz/about-us/economic-markets-research/consumer-confidence/",
            "retrieval_method": "official_web_page_text",
            "transform": "index_level",
        }
        self.mapping[spec["endpoint"]] = (
            FIXTURES / "anz_consumer_confidence_nav_ambiguous.html"
        ).read_bytes()
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("status"), "source_failed")
        self.assertEqual(payload.get("error"), "anz_confidence_ambiguous")
        self.assertEqual(payload.get("points"), [])

    def test_discover_stats_nz_labour_release_hrefs_q3_newest(self) -> None:
        html = (FIXTURES / "stats_nz_topic_labour_listing.html").read_text(encoding="utf-8")
        spec = {
            "id": "NZ.Labor.unemployment",
            "endpoint": "https://www.stats.govt.nz/topics/labour-market",
            "registry_urls": ["https://www.stats.govt.nz/topics/labour-market"],
        }
        family = nz_adapter._infer_stats_release_family(spec)
        rows = nz_adapter.discover_stats_nz_release_hrefs(html, family=family)
        self.assertEqual(rows[0][1], "2026-Q3")
        self.assertIn("september-2026-quarter", rows[0][0])
        self.assertIn("june-2026-quarter", rows[1][0])

    def test_hlfs_employment_qoq_oct1_workbook(self) -> None:
        body = OCT1_HLFS_RAW.read_bytes()
        points = nz_adapter._parse_hlfs_xlsx(
            body,
            series_id="HLFQ.S1A3S",
            transform="qoq_change_thousands_sa",
            source_url="https://example.test/hlfs.xlsx",
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["period"], "2026-Q2")
        self.assertEqual(points[0]["value"], 13.0)
        self.assertNotEqual(points[0]["value"], 1511.0)

    def test_hlfs_employment_qoq_tiny_fixture(self) -> None:
        body = (FIXTURES / "hlfs_table1_tiny.xlsx").read_bytes()
        points = nz_adapter._parse_hlfs_xlsx(
            body,
            series_id="HLFQ.S1A3S",
            transform="qoq_change_thousands_sa",
            source_url="https://example.test/hlfs.xlsx",
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["value"], 13.0)

    def test_hlfs_employment_qoq_fails_closed_without_prior_quarter(self) -> None:
        import io

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Table 1"
        ws.append(["Series ref: HLFQ", None, "S1A3S"])
        ws.append(["Quarter", None, None])
        ws.append(["2026", "Jun", 2905])
        buf = io.BytesIO()
        wb.save(buf)
        points = nz_adapter._parse_hlfs_xlsx(
            buf.getvalue(),
            series_id="HLFQ.S1A3S",
            transform="qoq_change_thousands_sa",
            source_url="https://example.test/hlfs.xlsx",
        )
        self.assertEqual(points, [])

    def test_infoshare_employment_qoq_from_levels(self) -> None:
        csv_body = (
            "Series_Reference,Period,Data_Value\n"
            "HLFQ.S1A3S,2026.03,2892\n"
            "HLFQ.S1A3S,2026.06,2905\n"
        ).encode()
        points = nz_adapter._parse_infoshare_csv(
            csv_body,
            series_id="HLFQ.S1A3S",
            transform="qoq_change_thousands_sa",
            source_url="https://example.test/hlfs.csv",
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["period"], "2026-Q2")
        self.assertEqual(points[0]["value"], 13.0)

    def test_infoshare_employment_qoq_rejects_level_passthrough(self) -> None:
        csv_body = "Series_Reference,Period,Data_Value\nHLFQ.S1A3S,2026.06,1511\n".encode()
        points = nz_adapter._parse_infoshare_csv(
            csv_body,
            series_id="HLFQ.S1A3S",
            transform="qoq_change_thousands_sa",
            source_url="https://example.test/hlfs.csv",
        )
        self.assertEqual(points, [])

    def test_explanatory_alias_skipped(self) -> None:
        spec = {
            "id": "NZ.Consumer.confidence",
            "role": "explanatory_alias",
            "endpoint": "https://www.anz.co.nz/about-us/economic-markets-research/consumer-confidence/",
            "retrieval_method": "official_web_page_text",
        }
        payload = nz_adapter.fetch_series(spec, opener=self._opener, now=self.now)
        self.assertEqual(payload.get("status"), "not_applicable")


class TestNzLiveSmoke(unittest.TestCase):
    def test_write_live_smoke_report(self) -> None:
        out = FIXTURES / "live_smoke_report.json"
        if os.environ.get("MACRO_INGESTION_LIVE_SMOKE") != "1":
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertIn("probes", report)
            self.assertTrue(report["probes"])
            return
        probes = [
            {
                "label": "stats_nz_cpi_release",
                "url": "https://www.stats.govt.nz/information-releases/consumers-price-index-june-2026-quarter/",
            },
            {
                "label": "stats_nz_overseas_trade_index",
                "url": "https://www.stats.govt.nz/information-releases/overseas-trade-indexes-prices/",
            },
            {
                "label": "bnz_psi_pdf",
                "url": "https://www.bnz.co.nz/assets/markets/research/BNZ-BusinessNZ-PSI-Release_August-2026_web.pdf",
            },
            {
                "label": "bnz_publications_index",
                "url": "https://www.bnz.co.nz/institutional-banking/research/publications",
            },
        ]
        report: dict[str, object] = {"country": "NZ", "checked_at": datetime.now(timezone.utc).isoformat(), "probes": []}
        for probe in probes:
            resp = live_opener(probe["url"], timeout=20)
            entry = {
                "label": probe["label"],
                "url": probe["url"],
                "ok": resp.get("ok"),
                "http_status": resp.get("http_status"),
                "error": resp.get("error"),
                "body_prefix": (resp.get("body") or b"")[:16].hex(),
                "is_pdf": (resp.get("body") or b"")[:4] == b"%PDF",
                "challenge_page": nz_adapter.is_challenge_page(resp.get("body") or b""),
            }
            if probe["label"] == "stats_nz_cpi_release" and resp.get("ok"):
                page = nz_adapter._parse_page_view_data(nz_adapter._decode_html(resp.get("body") or b""))
                entry["has_page_view_data"] = page is not None
            report["probes"].append(entry)
        out = FIXTURES / "live_smoke_report.json"
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(out.is_file())


if __name__ == "__main__":
    unittest.main()
