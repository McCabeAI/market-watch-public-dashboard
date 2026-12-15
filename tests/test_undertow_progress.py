import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts.undertow_sources import collect, handoff
from scripts.undertow_sources.progress import Refresh


class ProgressTests(unittest.TestCase):
    def test_resume_from_published_checkpoint(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            history = root / "history"
            day = date(2026, 12, 15)
            manifest = history / "undertow_sources_manifest.json"
            refresh = Refresh(manifest, "daily", {"files"}, today=day)
            data = history / "fred_ONE.csv"
            data.write_bytes(b"date,ONE\n2026-12-15,1\n")
            refresh.record("catalog/fred_ONE.csv", {"fred_ONE.csv": "written"})
            def fail():
                raise RuntimeError("interrupted request")
            with self.assertRaisesRegex(RuntimeError, "interrupted request"):
                refresh.run("regime/us/next", fail)

            archive = root / "saved.zip"
            with ZipFile(archive, "w") as z:
                for file in (data, manifest):
                    z.write(file, file.name)
            with ZipFile(archive) as z:
                handoff._extract_history(z, root / "restored")
            restored = root / "restored" / manifest.name
            state = json.loads(restored.read_text())
            self.assertTrue(state["interrupted"])
            self.assertEqual(state["results"]["fred_ONE.csv"], "written")
            next_run = Refresh(restored, "daily", {"files"}, today=day)
            self.assertEqual(next_run.run("catalog/fred_ONE.csv", fail), {"fred_ONE.csv": "written"})
            self.assertEqual(next_run.run("regime/us/next", lambda: [1, "2026-12-15"]), [1, "2026-12-15"])
            self.assertFalse(next_run.should_run("regime/us/next"))
            tomorrow = Refresh(restored, "daily", {"files"}, today=date(2026, 12, 16))
            self.assertTrue(tomorrow.should_run("regime/us/next"))
            self.assertFalse(tomorrow.should_run("catalog/fred_ONE.csv", interval_days=7))
            tomorrow.finish({"status": "complete", "results": {"fred_ONE.csv": "unchanged"}})
            self.assertFalse(json.loads(restored.read_text())["interrupted"])

    def test_static_catalog_entry_bootstraps_once_and_failed_source_retries(self):
        entries = [
            {"kind": "static", "cadence": "once", "path": "fred_STATIC.csv"},
            {"kind": "fixture", "cadence": "weekly", "path": "fred_WEEKLY.csv"},
        ]
        calls = []

        def pull(entry, out, get):
            name = entry["path"]
            calls.append(name)
            if calls.count(name) == 1 and entry["kind"] == "fixture":
                return "failed: transient"
            Path(out, name).write_text("data")
            return "written"

        with TemporaryDirectory() as folder, patch.object(collect, "load_catalog", return_value=entries), \
                patch.dict(collect.KINDS, {"static": pull, "fixture": pull}):
            manifest = Path(folder) / "weekly-manifest.json"
            day = date(2026, 12, 15)
            for current in [day, day, date(2026, 12, 16)]:
                refresh = Refresh(manifest, "weekly", {"files"}, today=current)
                collect.collect_files(folder, "weekly", refresh=refresh, pause=0, workers=1)
        self.assertEqual(calls.count("fred_STATIC.csv"), 1)
        self.assertEqual(calls.count("fred_WEEKLY.csv"), 2)
