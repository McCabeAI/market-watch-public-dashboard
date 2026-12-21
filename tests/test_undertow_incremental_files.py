import json
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts.undertow_sources import collect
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

    def test_valet_ignores_trailing_revisions_section(self):
        # Valet appends a REVISIONS block (and sometimes ERRORS) after the observations.
        entry = {"kind": "boc_valet", "path": "boc.csv", "id": "A,B", "url": "https://example.org/"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / entry["path"]
            path.write_text('OBSERVATIONS\n"date","A","B"\n"2026-12-11","2.75","2.75"\n"2026-12-14","2.75","2.50"\n')
            body = (b'"OBSERVATIONS"\n"date","A","B"\n"2026-12-14","2.7500","2.75"\n"2026-12-17","2.7500","2.75"\n\n'
                    b'"REVISIONS"\n"date","A","B"\n"2026-12-14","","R"\n\n"ERRORS"\n"none"\n')
            self.assertEqual(refresh(entry, directory, lambda _: body, cftc_where=""), "written")
            current = path.read_text()
            self.assertIn("2026-12-14,2.7500,2.75", current)
            self.assertIn("2026-12-17,2.7500,2.75", current)
            self.assertNotIn("REVISIONS", current)

    def test_valet_bootstrap_writes_only_normalized_observations(self):
        entry = {"kind": "boc_valet", "path": "boc.csv", "id": "A", "url": "https://example.org/"}
        body = b"OBSERVATIONS\ndate,A\n2026-12-14,2.75\n\nREVISIONS\ndate,A\n2026-12-14,R\n"
        with TemporaryDirectory() as directory:
            self.assertEqual(collect._valet(entry, directory, lambda _: body), "written")
            self.assertEqual((Path(directory) / entry["path"]).read_bytes(),
                             b"OBSERVATIONS\ndate,A\n2026-12-14,2.75\n")

    def test_valet_quarterly_update_preserves_source_labels(self):
        entry = {"kind": "boc_valet", "path": "boc.csv", "id": "A", "url": "https://example.org/"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / entry["path"]
            seed = b"OBSERVATIONS\ndate,A\n2017Q1,1\n2026Q2,2\n"
            self.assertEqual(collect._valet(entry, directory, lambda _: seed), "written")

            def get(url):
                self.assertEqual(parse_qs(urlsplit(url).query), {"start_date": ["2024-04-01"]})
                return b"OBSERVATIONS\ndate,A\n2026Q2,3\n2026Q3,4\n"

            self.assertEqual(refresh(entry, directory, get, cftc_where=""), "written")
            self.assertIn("2017Q1,1\n2026Q2,3\n2026Q3,4", path.read_text())

    def test_valet_keyed_snapshot_checks_series_and_retains_keys(self):
        entry = {"kind": "boc_valet", "path": "boc.csv", "id": "A", "url": "https://example.org/"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / entry["path"]
            seed = b"OBSERVATIONS\nk,A\nCanada,10\nWorld,20\n"
            self.assertEqual(collect._valet(entry, directory, lambda _: seed), "written")
            self.assertIsNone(refresh(entry, directory, None, cftc_where=""))
            self.assertTrue(collect._valet(
                entry, directory, lambda _: b"OBSERVATIONS\nk,A\nCanada,11\n"
            ).startswith("refused:"))
            with self.assertRaisesRegex(ValueError, "unexpected observation columns"):
                collect._valet(entry, directory, lambda _: seed.replace(b"k,A", b"k,B"))
            self.assertEqual(path.read_bytes(), seed)

    def test_alfred_checks_series_and_vintage(self):
        entry = {"kind": "alfred_vintage", "path": "alfred.csv", "id": "PAYEMS",
                 "vintage_date": "2010-01-15", "url": "https://example.org/"}
        body = b"observation_date,PAYEMS_20100115\n2010-01-01,100\n"
        with TemporaryDirectory() as directory:
            self.assertEqual(collect._fred(entry, directory, lambda _: body), "written")
            with self.assertRaisesRegex(ValueError, "PAYEMS_20100115"):
                collect._fred(entry, directory, lambda _: body.replace(b"20100115", b"20100114"))

    def test_same_day_retry_preserves_successful_downloads(self):
        entries = [{"kind": "fred", "path": f"{sid}.csv", "id": sid, "cadence": "weekly",
                    "url": f"https://example.org/?id={sid}"} for sid in ("A", "B")]
        with TemporaryDirectory() as directory:
            history = Path(directory)
            manifest = history / "weekly-manifest.json"
            manifest.write_text(json.dumps({
                "cadence": "weekly", "groups": ["files", "regime"], "attempt": 1,
                "results": {"A.csv": "written", "B.csv": "failed: timed out", "regime/ca": "partial"},
            }))
            calls = []

            def get(url):
                calls.append(url)
                return b"observation_date,B\n2026-12-01,3\n"

            with patch.object(collect, "load_catalog", return_value=entries), \
                 patch.object(collect, "collect_files", partial(collect.collect_files, get=get, pause=0)), \
                 patch.object(collect, "collect_regime") as regime:
                self.assertEqual(collect.main([
                    "--out", directory, "--cadence", "weekly", "--groups", "files,regime",
                    "--manifest", str(manifest), "--resume", "--retry-from", str(manifest),
                    "--retry-catalog-only",
                ]), 0)
            regime.assert_not_called()
            self.assertEqual(calls, [entries[1]["url"]])
            state = json.loads(manifest.read_text())
            self.assertEqual(state["attempt"], 2)
            self.assertEqual(state["results"], {"A.csv": "written", "B.csv": "written", "regime/ca": "partial"})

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
