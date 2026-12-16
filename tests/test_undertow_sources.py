"""Undertow source collector: catalog, guarded writes, StatCan vintage filter, central bank listings. No network."""

from __future__ import annotations

import csv
import io
from email.message import Message
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile
from datetime import date
from unittest.mock import patch

from scripts.undertow_sources import central_banks as CB
from scripts.undertow_sources import collect as C
from scripts.undertow_sources import fetch as F


class CatalogTests(unittest.TestCase):
    def test_every_entry_has_a_known_kind_and_source(self) -> None:
        entries = C.load_catalog()
        self.assertGreater(len(entries), 500)
        paths = [e["path"] for e in entries]
        self.assertEqual(len(paths), len(set(paths)))
        for e in entries:
            if e["kind"] == "derived":
                continue
            self.assertIn(e["kind"], C.KINDS, e)
            self.assertTrue(e["url"].startswith("https://"), e)
            self.assertIn(e["cadence"], C.CADENCE_ORDER, e)

    def test_core_rate_files_are_daily(self) -> None:
        by_path = {e["path"]: e for e in C.load_catalog()}
        for p in ("fred_DGS10.csv", "fred_DGS2.csv", "boc_yields.csv", "boc_tbills.csv", "rba_f2.csv", "fx/fred_DEXCAUS.csv", "fx/cme_fx_futures.csv", "credit/fred_BAA10Y.csv"):
            self.assertEqual(by_path[p]["cadence"], "daily", p)

    def test_due(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            self.assertTrue(C.due({"path": "a", "cadence": "daily"}, "daily", out))
            self.assertFalse(C.due({"path": "a", "cadence": "weekly"}, "daily", out))
            self.assertTrue(C.due({"path": "a", "cadence": "weekly"}, "weekly", out))
            self.assertTrue(C.due({"path": "a", "cadence": "once"}, "daily", out))
            open(os.path.join(out, "a"), "w").write("x")
            self.assertFalse(C.due({"path": "a", "cadence": "once"}, "daily", out))


class WriteIfGoodTests(unittest.TestCase):
    def test_refuses_html_short_and_keeps_old(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f.csv")
            good = b"observation_date,DGS10\n" + b"2026-12-11,4.88\n" * 100
            self.assertEqual(F.write_if_good(p, good), "written")
            self.assertEqual(F.write_if_good(p, good), "unchanged")
            self.assertTrue(F.write_if_good(p, b"<!DOCTYPE html><html>" + b"x" * 5000).startswith("refused"))
            self.assertTrue(F.write_if_good(p, good[:300]).startswith("refused"))
            self.assertEqual(open(p, "rb").read(), good)


class CollectFilesTests(unittest.TestCase):
    def test_failed_source_keeps_going(self) -> None:
        def get(url, **kw):
            if "DGS10" in url:
                raise F.FetchError("HTTP 500")
            if "fred" in url:
                return b"observation_date,DGS2\n2026-12-11,3.98\n"
            raise F.FetchError("not in this test")

        with tempfile.TemporaryDirectory() as out:
            rep = C.collect_files(out, "daily", only="fred_DGS", get=get, pause=0)
            self.assertTrue(rep["fred_DGS10.csv"].startswith("failed"))
            self.assertEqual(rep["fred_DGS2.csv"], "written")


    def test_truncated_fred_keeps_coverage(self) -> None:
        entry = {"path": "test.csv", "url": "https://fred.stlouisfed.org", "id": "EXAMPLE"}
        old = b"observation_date,EXAMPLE\n2026-01-01,200\n2026-02-01,300\n2026-03-01,400\n"
        new = b"observation_date,EXAMPLE\n2026-01-01,200.0\n2026-02-01,300.00000000000000000\n"
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, "test.csv")
            F.atomic_write(path, old)
            outcome = C._fred(entry, out, lambda url: new)
            self.assertTrue(outcome.startswith("refused"))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), old)

    def test_daily_selection_can_exclude_initial_imports(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            due = C.collect_files(out, "daily", dry_run=True, skip_once=True)
            weekly = C.collect_files(out, "weekly", dry_run=True, after_cadence="daily", skip_once=True)
            self.assertIn("fred_DGS10.csv", due)
            self.assertNotIn("fred_DGS10.csv", weekly)
            self.assertIn("macro/statcan_gdp_monthly.csv", weekly)
            self.assertNotIn("rba_f11_hist_2018_2022.xls", due | weekly)

    def test_initial_vector_extract_uses_public_history_and_records_unserved_vectors(self) -> None:
        entry = {"path": "seed.csv", "url": "https://www.statcan.gc.ca", "seed": {
            "table": 12345678, "columns": ["REF_DATE", "industry", "VECTOR", "VALUE"],
            "vectors": [{"industry": "All industries", "VECTOR": "v42"}],
        }}
        def get(url, **kwargs):
            self.assertEqual(json.loads(kwargs["data"]), [{"vectorId": 42, "latestN": 1000}])
            return json.dumps([{"status": "SUCCESS", "object": {
                "productId": 12345678, "vectorId": 42,
                "vectorDataPoint": [{"refPer": "2026-01-01", "value": 1.2}],
            }}]).encode()
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(C._statcan_vectors(entry, out, get), "written")
            with open(os.path.join(out, entry["path"]), newline="", encoding="utf-8") as f:
                self.assertEqual(list(csv.DictReader(f)), [
                    {"REF_DATE": "2026-01", "industry": "All industries", "VECTOR": "v42", "VALUE": "1.2"},
                ])

    def test_retry_keeps_completed_file_results(self) -> None:
        first = {"fred_DGS10.csv": "written", "fred_DGS2.csv": "failed: timeout"}
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, "manifest.json")
            F.write_json(path, {"cadence": "weekly", "groups": ["files"], "results": first})
            with patch.object(C, "collect_files", return_value={"fred_DGS2.csv": "written"}) as collect:
                self.assertEqual(C.main(["--out", out, "--cadence", "weekly", "--groups", "files",
                                         "--manifest", path, "--retry-from", path]), 0)
            self.assertEqual(collect.call_args.kwargs["retry_paths"], {"fred_DGS2.csv"})
            with open(path, encoding="utf-8") as f:
                manifest = json.load(f)
            self.assertEqual(manifest["attempt"], 2)
            self.assertEqual(manifest["status"], "complete")
            self.assertEqual(manifest["results"], {"fred_DGS10.csv": "written", "fred_DGS2.csv": "written"})

    def test_partial_regime_is_visible_in_run_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            report = {"regime/ca/lfs": "ok", "regime/ca/valet": "failed: source unavailable", "regime/ca": "partial"}
            path = os.path.join(out, "regime-run.json")
            with patch.object(C, "collect_regime", return_value=report):
                self.assertEqual(C.main(["--out", out, "--groups", "regime", "--manifest", path]), 0)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["status"], "partial")


class StreamDownloadTests(unittest.TestCase):
    def test_rejects_excess_bytes_and_unexpected_content_type(self) -> None:
        class Response(io.BytesIO):
            status = 200

            def __init__(self, body, mime, length):
                super().__init__(body)
                self.headers = Message()
                self.headers["Content-Type"] = mime
                if length is not None:
                    self.headers["Content-Length"] = str(length)

        cases = (
            (Response(b"fake", "text/html", 4), "expected audio/mpeg"),
            (Response(b"abcd", "audio/mpeg", 4), "download size exceeds"),
            (Response(b"abcd", "audio/mpeg", None), "download size exceeds"),
        )
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, "audio.mp3")
            for response, error in cases:
                with self.subTest(error=error), patch.object(F.urllib.request, "urlopen", return_value=response):
                    with self.assertRaisesRegex(F.FetchError, error):
                        F.download_to("https://example.test/audio", path, max_bytes=3, media_type="audio/mpeg")


class PhillyWorkbookTests(unittest.TestCase):
    def test_recreates_csv_and_keeps_files_when_workbook_is_invalid(self) -> None:
        import openpyxl

        wb = openpyxl.Workbook()
        wb.active.append(["DATE", "EXAMPLE26M1", "EXAMPLE26M2"])
        wb.active.append(["2025:12", 123.4, None])
        buf = io.BytesIO()
        wb.save(buf)
        entry = {"path": "macro3/example.xlsx", "url": "https://www.philadelphiafed.org", "csv_aliases": ["macro/example.csv"]}
        with tempfile.TemporaryDirectory() as out:
            details = {}
            self.assertEqual(C._philly_workbook(entry, out, lambda url: buf.getvalue(), details=details), "written")
            csv_path = os.path.join(out, "macro3", "example.csv")
            os.unlink(csv_path)
            self.assertEqual(C._philly_workbook(entry, out, lambda url: buf.getvalue(), details=details), "unchanged")
            self.assertEqual(details["macro3/example.csv"], "written")
            with self.assertRaises(zipfile.BadZipFile):
                C._philly_workbook(entry, out, lambda url: b"invalid" * 2000)
            with open(os.path.join(out, entry["path"]), "rb") as f:
                self.assertEqual(f.read(), buf.getvalue())
            with open(csv_path, encoding="utf-8", newline="") as f:
                self.assertEqual(list(csv.reader(f))[1], ["2025:12", "123.4", "#N/A"])


class StatcanVintageTests(unittest.TestCase):
    def test_filter_basis_and_dedupe(self) -> None:
        head = ["REF_DATE", "GEO", "Seasonal adjustment", "Prices", "North American Industry Classification System (NAICS)", "Release", "VALUE", "STATUS"]
        rows = [
            ["2018-01", "Canada", "Seasonally adjusted at annual rates", "Chained (2017) dollars", "All industries [T001]", "March 01, 2018", "100", ""],
            ["2018-01", "Canada", "Seasonally adjusted at annual rates", "Chained (2017) dollars", "All industries [T001]", "December 01, 2023", "110", ""],
            ["2018-01", "Canada", "Trading-day adjusted", "Chained (2017) dollars", "All industries [T001]", "March 01, 2018", "99", ""],
            ["2018-01", "Ontario", "Seasonally adjusted at annual rates", "Chained (2017) dollars", "All industries [T001]", "March 01, 2018", "50", ""],
        ]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(head)
        w.writerows(rows)
        with tempfile.TemporaryDirectory() as d:
            z = os.path.join(d, "src.zip")
            with zipfile.ZipFile(z, "w") as zf:
                zf.writestr("36100491.csv", buf.getvalue())
            entry = next(e for e in C.load_catalog() if e["kind"] == "statcan_vintage_table" and e["table"] == "36100491")
            orig = F.download_to
            F.download_to = lambda url, path, **kw: (__import__("shutil").copy(z, path), path)[1]
            try:
                self.assertEqual(C._statcan_vintage_table(entry, d, None), "written")
            finally:
                F.download_to = orig
            got = list(csv.DictReader(open(os.path.join(d, entry["path"]))))
            self.assertEqual([(r["release_iso"], r["value"], r["basis_reference_year_per_note"]) for r in got],
                             [("2018-03-01", "100", "2007"), ("2023-12-01", "110", "2017")])


RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Speech by Governor Example</title><link>https://www.federalreserve.gov/newsevents/speech/x20261210a.htm</link>
<pubDate>Thu, 10 Dec 2026 15:00:00 GMT</pubDate></item></channel></rss>"""
RBA_INDEX = b'<ul><li><a href="/speeches/2026/sp-gov-2026-12-11.html">Remarks on the outlook</a></li></ul>'
CAL = b'<a href="/mediacenter/files/FOMCpresconf20261209.pdf">PDF</a>'


class CentralBankTests(unittest.TestCase):
    def test_parsers(self) -> None:
        self.assertEqual(CB.parse_rss(RSS)[0]["published"], "2026-12-10")
        self.assertEqual(CB.parse_rba_index(RBA_INDEX, "https://www.rba.gov.au/speeches/2026/")[0]["url"],
                         "https://www.rba.gov.au/speeches/2026/sp-gov-2026-12-11.html")
        self.assertEqual(CB.fed_presconf_pdfs(CAL)[0]["published"], "2026-12-09")

    def test_rss_one_and_fed_conference_page(self) -> None:
        rdf = b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">' \
              b'<channel/><item><title>Rates</title><link>https://example.org/rates</link><dc:date>2026-12-09T09:30:00+00:00</dc:date></item></rdf:RDF>'
        self.assertEqual(CB.parse_rss(rdf)[0]["published"], "2026-12-09")
        calendar = b'<a href="/monetarypolicy/fomcpresconf20261209.htm">Press Conference</a>'
        with tempfile.TemporaryDirectory() as out, patch.object(CB, "FEEDS", {}):
            def get(url, **kwargs):
                if url == CB.FOMC_CALENDAR:
                    return calendar
                if url.endswith(".htm"):
                    return CAL
                return b"%PDF-1.4 transcript\n%%EOF\n"
            report = CB.collect(out, get=get)
            self.assertEqual(report["cb/new_items"], "1")
            self.assertTrue(any(path.endswith(".pdf") and status == "written" for path, status in report.items()))

    def test_collect_stores_text_once(self) -> None:
        def get(url, **kw):
            if url.endswith(".xml") or url.endswith("/feed/"):
                return RSS if "federalreserve" in url else b"<rss><channel></channel></rss>"
            if "rba.gov.au/speeches/2026/" == url.split("//", 1)[1][:len("rba.gov.au/speeches/2026/")] or url.endswith("/2026/"):
                return RBA_INDEX if "speeches" in url else b"<html></html>"
            if url == CB.FOMC_CALENDAR:
                return CAL
            if url.endswith(".pdf"):
                return b"%PDF-1.4 transcript\n%%EOF\n"
            return b"<html><body><nav>menu</nav><p>The outlook &amp; policy.</p></body></html>"

        with tempfile.TemporaryDirectory() as out:
            rep = CB.collect(out, get=get, today=date(2026, 12, 15), boc_decision_dates=["2026-12-09"])
            self.assertEqual(rep["cb/new_items"], "4")
            idx = json.load(open(os.path.join(out, "index.json")))
            speech = idx["seen"]["https://www.federalreserve.gov/newsevents/speech/x20261210a.htm"]
            rec = json.load(open(os.path.join(out, "fed", speech["id"] + ".json")))
            self.assertEqual(rec["text"], "The outlook & policy.")
            audio = [v for k, v in idx["seen"].items() if k.endswith("audio.mp3")]
            self.assertEqual(len(audio), 1)
            again = CB.collect(out, get=get, today=date(2026, 12, 15))
            self.assertEqual(again["cb/new_items"], "0")


    def test_only_latest_boc_decision_audio_is_fetched_and_last_good_survives_failure(self) -> None:
        calls = []
        audio = b"\xff\xfb\x90\x00" + bytes(65536)

        def decision(day):
            url = CB.BOC_AUDIO.format(y=day.year, m=day.month, d=day.day)
            return url, ("boc", "policy release", {
                "kind": "press_conference_audio", "published": day.isoformat(), "url": url,
            })

        def download(url, path, **limits):
            calls.append(url)
            self.assertEqual(limits["max_bytes"], CB.BOC_AUDIO_LIMIT)
            self.assertEqual(limits["media_type"], "audio/mpeg")
            Path(path).write_bytes(audio if "12-09" in url else b"<html>not audio</html>")
            return path

        with tempfile.TemporaryDirectory() as out:
            root = Path(out)
            allowed = dict(decision(day) for day in [date(2026, 10, 28), date(2026, 12, 9), date(2027, 1, 27)])
            self.assertEqual(CB._latest_boc_audio(root, allowed, date(2026, 12, 15), download), "written")
            self.assertEqual(calls, [decision(date(2026, 12, 9))[0]])
            self.assertEqual(CB._latest_boc_audio(root, allowed, date(2026, 12, 16), download), "unchanged")
            self.assertEqual(len(calls), 1)

            newer = CB._latest_boc_audio(root, allowed, date(2027, 1, 27), download)
            self.assertTrue(newer.startswith("failed: invalid Bank of Canada MP3"))
            manifest = json.loads((root / "boc" / CB.BOC_AUDIO_MANIFEST).read_text())
            self.assertEqual(manifest["latest_decision_date"], "2027-01-27")
            self.assertEqual(manifest["status"], "unavailable")
            self.assertEqual(manifest["audio"]["published"], "2026-12-09")
            self.assertEqual((root / "boc" / CB.BOC_AUDIO_FILE).read_bytes(), audio)
            self.assertEqual(len(list((root / "boc").glob("*.mp3"))), 1)

    def test_truncated_pdf_does_not_count_as_collected(self) -> None:
        with tempfile.TemporaryDirectory() as out:
            with patch.object(CB, "FEEDS", {}):
                def get(url, **kwargs):
                    return CAL if url == CB.FOMC_CALENDAR else b"%PDF-1.4 without trailer"
                report = CB.collect(out, get=get)
            self.assertEqual(report["cb/new_items"], "0")
            self.assertTrue(any(v.startswith("failed: invalid or incomplete PDF") for v in report.values()))
            with open(os.path.join(out, "index.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["seen"], {})


if __name__ == "__main__":
    unittest.main()
