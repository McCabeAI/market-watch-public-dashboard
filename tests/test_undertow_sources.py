"""Undertow source collector: catalog, guarded writes, StatCan vintage filter, central bank listings. No network."""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import unittest
import zipfile
from datetime import date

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
        for p in ("fred_DGS10.csv", "fred_DGS2.csv", "boc_yields.csv", "boc_tbills.csv", "rba_f2.csv", "fx/fred_DEXCAUS.csv", "credit/fred_BAA10Y.csv"):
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
                return b"observation_date,X\n2026-12-11,1\n" * 5
            raise F.FetchError("not in this test")

        with tempfile.TemporaryDirectory() as out:
            rep = C.collect_files(out, "daily", only="fred_DGS", get=get, pause=0)
            self.assertTrue(rep["fred_DGS10.csv"].startswith("failed"))
            self.assertEqual(rep["fred_DGS2.csv"], "written")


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

    def test_collect_stores_text_once(self) -> None:
        def get(url, **kw):
            if url.endswith(".xml") or url.endswith("/feed/"):
                return RSS if "federalreserve" in url else b"<rss><channel></channel></rss>"
            if "rba.gov.au/speeches/2026/" == url.split("//", 1)[1][:len("rba.gov.au/speeches/2026/")] or url.endswith("/2026/"):
                return RBA_INDEX if "speeches" in url else b"<html></html>"
            if url == CB.FOMC_CALENDAR:
                return CAL
            if url.endswith(".pdf"):
                return b"%PDF-1.4 transcript"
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


if __name__ == "__main__":
    unittest.main()
