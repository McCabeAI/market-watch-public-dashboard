import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from scripts.undertow_sources.catalog_collect import refresh


class IncrementalCatalogTest(unittest.TestCase):
    def test_fred_retains_history_and_applies_revision_once(self):
        entry = {"kind": "fred", "path": "fed.csv", "id": "FED", "url": "https://example.org/?id=FED&cosd=2000-01-01"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / entry["path"]
            self.assertIsNone(refresh(entry, directory, None, cftc_where=""))
            path.write_text("observation_date,FED\n2000-01-01,4\n2026-12-01,5\n")

            def get(url):
                self.assertEqual(parse_qs(urlsplit(url).query), {"id": ["FED"], "cosd": ["2024-12-01"]})
                return b"observation_date,FED\n2026-12-01,6\n2026-12-15,7\n"

            self.assertEqual(refresh(entry, directory, get, cftc_where=""), "written")
            self.assertEqual(path.read_text(), "observation_date,FED\n2000-01-01,4\n2026-12-01,6\n2026-12-15,7\n")
            self.assertEqual(refresh(entry, directory, lambda _: get(entry["url"].replace("2000-01-01", "2024-12-01")), cftc_where=""), "unchanged")

    def test_valet_preserves_preamble_and_refuses_stale_update(self):
        entry = {"kind": "boc_valet", "path": "boc.csv", "id": "A,B", "url": "https://example.org/"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / entry["path"]
            initial = 'SERIES\nid,name\nA,First\nB,Second\n\nOBSERVATIONS\ndate,A,B\n2000-01-01,1,\n2026-12-01,2,3\n'
            path.write_text(initial)
            body = b"OBSERVATIONS\ndate,B,A\n2026-12-01,4,\n2026-12-15,6,5\n"
            self.assertEqual(refresh(entry, directory, lambda _: body, cftc_where=""), "written")
            current = path.read_text()
            self.assertTrue(current.startswith(initial.split("2026-12-01")[0]))
            self.assertIn("2026-12-01,2,4", current)
            self.assertIn("2026-12-15,5,6", current)
            stale = b"OBSERVATIONS\ndate,A,B\n2026-12-01,8,9\n"
            self.assertTrue(refresh(entry, directory, lambda _: stale, cftc_where="").startswith("refused:"))
            self.assertEqual(path.read_text(), current)

    def test_cftc_merges_market_and_date(self):
        entry = {"kind": "cftc_tff", "path": "cot.json", "url": "https://example.org/"}
        field = "report_date_as_yyyy_mm_dd"
        with TemporaryDirectory() as directory:
            path = Path(directory) / entry["path"]

            def row(day, name, value):
                return {field: day + "T00:00:00.000", "contract_market_name": name, "value": value}

            seed = [row("2010-01-01", "A", 1), row("2026-12-01", "A", 2), row("2026-12-01", "B", 4)]
            path.write_text(json.dumps(seed))

            def get(_, *, params, timeout):
                self.assertIn("report_date_as_yyyy_mm_dd >= '2026-09-01'", params["$where"])
                return json.dumps([row("2026-12-01", "A", 3), row("2026-12-15", "A", 5)]).encode()

            self.assertEqual(refresh(entry, directory, get, cftc_where="condition"), "written")
            self.assertEqual([r["value"] for r in json.loads(path.read_text())], [1, 3, 4, 5])


if __name__ == "__main__":
    unittest.main()
