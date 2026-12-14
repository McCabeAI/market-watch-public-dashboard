"""Pinned 1 Dec 2026 inputs for the failed-launch lineage replay.

The files under ``tests/fixtures/dec1_mwl_20261201`` are exact blobs from
``a874c4cf5f0ad0191f36a84fc600c333c700d2f7`` (the freeze commit that stored
launch ``mwl-20261201T104631Z-2af4dd48``). Household income and spending
history ends at 2026-Q2. Tests load these paths and do not read
``data/temperature_history`` or the live launch observation store.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.macro_ingestion.contract import load_catalog
from scripts.temperature_level import load_calibration, load_history

SOURCE_COMMIT = "a874c4cf5f0ad0191f36a84fc600c333c700d2f7"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "dec1_mwl_20261201"
HISTORY_DIR = FIXTURE_ROOT / "history"
OBSERVATIONS_DIR = FIXTURE_ROOT / "observations"
CALIBRATION_PATH = FIXTURE_ROOT / "temperature_calibration.json"
CATALOG_BASELINE = FIXTURE_ROOT / "catalog" / "baseline_catalog.json"
CATALOG_FRAGMENTS = FIXTURE_ROOT / "catalog" / "fragments"
MANIFEST_PATH = FIXTURE_ROOT / "MANIFEST.json"
CHECKED_AT = "2026-12-01T10:46:31Z"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_fixture() -> None:
    """Fail if a checked-in fixture byte differs from the manifest."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if manifest.get("source_commit") != SOURCE_COMMIT:
        raise AssertionError("Dec 1 fixture manifest source commit changed")
    recorded = manifest.get("files") or {}
    for rel, digest in recorded.items():
        path = FIXTURE_ROOT / rel
        if not path.is_file():
            raise AssertionError(f"Dec 1 fixture missing {rel}")
        actual = _sha256(path)
        if actual != digest:
            raise AssertionError(f"Dec 1 fixture hash mismatch for {rel}")
    present = {
        path.relative_to(FIXTURE_ROOT).as_posix()
        for path in FIXTURE_ROOT.rglob("*")
        if path.is_file() and path.name != "MANIFEST.json"
    }
    if present != set(recorded):
        raise AssertionError("Dec 1 fixture has files that are not in the manifest")


def load_dec1_catalog() -> dict:
    verify_fixture()
    # The frozen Dec 1 catalog is checked against the calibration frozen with it.
    return load_catalog(
        baseline_path=CATALOG_BASELINE,
        fragments_dir=CATALOG_FRAGMENTS,
        calibration=load_calibration(CALIBRATION_PATH),
    )


def load_dec1_calibration() -> dict:
    verify_fixture()
    return load_calibration(CALIBRATION_PATH)


def load_dec1_history() -> dict:
    verify_fixture()
    return load_history(HISTORY_DIR)
