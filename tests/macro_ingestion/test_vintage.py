"""Regression tests for legacy rows in the macro observation store."""

import hashlib
import unittest

from scripts.macro_ingestion.vintage import append_observation


class VintageTests(unittest.TestCase):
    def test_append_with_legacy_observation_missing_raw_hash(self):
        legacy = {
            "series_id": "SP_GLOBAL_AU_COMPOSITE_PMI",
            "period": "2026-11",
            "transformation": "diffusion_index",
            "value": 46.3,
        }
        store = {"country": "AU", "observations": [legacy.copy()]}
        incoming = {
            "series_id": legacy["series_id"],
            "period": "2026-12",
            "transformation": legacy["transformation"],
            "value": 47.0,
            "raw_sha256": hashlib.sha256(b"December release fixture").hexdigest(),
            "retrieved_at": "2027-01-06T00:00:00Z",
        }

        result = append_observation(store, **incoming)
        self.assertTrue(result.appended)
        self.assertTrue(append_observation(store, **incoming).duplicate)
        self.assertEqual(len(store["observations"]), 2)
        self.assertEqual(store["observations"][0], legacy)
        self.assertEqual(store["observations"][1]["raw_sha256"], incoming["raw_sha256"])
