"""Canadian CPI collection retries the official table and respects the release cutoff."""

import csv
import hashlib
from io import BytesIO, StringIO
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from scripts.macro_ingestion.adapters.ca import STATCAN_WDS_URL, fetch_series
from scripts.macro_ingestion.ca_score_identity import expand_equal_mean_points
from scripts.macro_ingestion.contract import load_catalog

_AFTER = datetime.fromisoformat("2026-12-14T14:00:00+00:00")
_BEFORE = datetime.fromisoformat("2026-12-14T13:29:55+00:00")
_HEADLINE = "CA.Inflation.headline"
_CORE = "CA.Inflation.underlying"


class CanadaCpiFallbackTests(unittest.TestCase):
    def _fetch(self, component, data, *, now=_AFTER, wds=None):
        table = "18100004" if component == _HEADLINE else "18100256"
        csv_body = StringIO()
        writer = csv.writer(csv_body, quoting=csv.QUOTE_ALL)
        writer.writerow(("REF_DATE", "GEO", "VECTOR", "VALUE"))
        writer.writerows((period, "Canada", vector, value) for period, vector, value in data)
        archive = BytesIO()
        with ZipFile(archive, "w") as zip_file:
            zip_file.writestr(f"{table}.csv", csv_body.getvalue())
        body = archive.getvalue()

        def open_fixture(url, *, timeout):
            if url == STATCAN_WDS_URL:
                return wds or {"ok": False, "http_status": 409, "error": "HTTP Error 409: Conflict"}
            self.assertEqual(url, f"https://www150.statcan.gc.ca/n1/tbl/csv/{table}-eng.zip")
            return {
                "ok": True,
                "body": body,
                "last_modified": "Mon, 14 Dec 2026 13:31:20 GMT",
            }

        spec = next(row for row in load_catalog()["series"] if row["id"] == component)
        payload = fetch_series(spec, opener=open_fixture, now=now)
        if payload["ok"]:
            evidence = json.loads(payload["body"])
            self.assertEqual(evidence["archive_sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(payload["raw_sha256"], hashlib.sha256(payload["body"]).hexdigest())
        return payload

    def test_headline_409_falls_back_to_exact_index(self):
        reply = self._fetch(_HEADLINE, [
            ("2025-11", "v41690973", 165.4),
            ("2026-11", "v41690973", 169.3),
            ("2026-11", "v41713403", 1234.0),
        ])
        self.assertTrue(reply["ok"], reply)
        point = reply["points"][0]
        self.assertEqual(point["period"], "2026-11")
        self.assertAlmostEqual(point["value"], 2.3579201934703864)
        self.assertEqual(point["release_date"], "2026-12-14")

    def test_core_same_month_pair_reaches_score_identities(self):
        reply = self._fetch(_CORE, [
            ("2026-10", "v108785715", 1.8),
            ("2026-11", "v108785715", 1.7),
            ("2026-10", "v108785714", 2.0),
            ("2026-11", "v108785714", 2.0),
        ])
        self.assertTrue(reply["ok"], reply)
        october, november = reply["points"]
        self.assertNotIn("release_date", october)
        self.assertEqual(october["latest_release_vintage"], "2026-12-14")
        self.assertAlmostEqual(november["value"], 1.85)
        with TemporaryDirectory() as tmp:
            sid = "CPI_trim_and_median_yoy"
            raw_root = Path(tmp) / "raw" / "ca" / sid
            raw_root.mkdir(parents=True)
            (raw_root / "artifact").write_bytes(reply["body"])
            expanded = expand_equal_mean_points([
                dict(november, catalog_id=_CORE, country="CA", series_id=sid, raw_sha256=reply["raw_sha256"]),
            ], observations_dir=Path(tmp) / "observations", checked_at=_AFTER.isoformat())
        self.assertEqual({p["series_id"]: p["value"] for p in expanded}, {
            "CPI_trim_yoy_v108785715": 1.7,
            "CPI_median_yoy_v108785714": 2.0,
        })

    def test_cutoff_rejects_later_archive_even_if_period_is_old(self):
        reply = self._fetch(_CORE, [
            ("2026-10", "v108785715", 1.8), ("2026-10", "v108785714", 2.0)
        ], now=_BEFORE)
        self.assertFalse(reply["ok"])
        self.assertIn("archive vintage is unavailable as of cutoff", reply["error"])

    def test_unpaired_latest_month_refuses_to_advance(self):
        reply = self._fetch(_CORE, [
            ("2026-11", "v108785715", 1.7), ("2026-10", "v108785714", 2.0)
        ])
        self.assertFalse(reply["ok"])
        self.assertIn("different latest reference periods", reply["error"])

    def test_successful_but_stale_api_payload_rechecks_official_csv(self):
        wds = {"ok": True, "body": json.dumps([
            {"object": {"vectorId": vector, "vectorDataPoint": [{"refPer": "2026-10-01", "value": 2.5}]}}
            for vector in (108785715, 108785714)
        ]).encode()}
        reply = self._fetch(_CORE, [
            ("2026-11", "v108785715", 2.4), ("2026-11", "v108785714", 2.8)
        ], wds=wds)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["points"][0]["period"], "2026-11")
