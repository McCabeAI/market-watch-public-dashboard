"""Append-only macro observation store."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.macro_freshness import values_close

ROOT = Path(__file__).resolve().parents[2]
OBSERVATIONS_DIR = ROOT / "data/macro_ingestion/observations"

_ALIAS_CAP = 8


@dataclass(frozen=True)
class ObservationKey:
    series_id: str
    period: str
    transformation: str
    raw_sha256: str


def observation_path(country: str, base_dir: Path = OBSERVATIONS_DIR) -> Path:
    return base_dir / f"{country.lower()}.json"


def _empty_store(country: str) -> dict[str, Any]:
    return {"country": country.upper(), "observations": []}


def load_store(country: str, base_dir: Path = OBSERVATIONS_DIR) -> dict[str, Any]:
    path = observation_path(country, base_dir)
    if not path.exists():
        return _empty_store(country)
    return json.loads(path.read_text(encoding="utf-8"))


def save_store(store: dict[str, Any], base_dir: Path = OBSERVATIONS_DIR) -> Path:
    country = store["country"]
    path = observation_path(country, base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
    return path


def seed_stores(dest_dir: Path, source_dir: Path) -> list[str]:
    """Copy missing country observation JSON files from ``source_dir`` into ``dest_dir``.

    Never overwrites a file that already exists under ``dest_dir``. Never writes into
    ``source_dir``.
    """
    dest_dir = dest_dir.resolve()
    source_dir = source_dir.resolve()
    if dest_dir == source_dir:
        return []
    copied: list[str] = []
    if not source_dir.is_dir():
        return copied
    for path in sorted(source_dir.glob("*.json")):
        dest_path = dest_dir / path.name
        if dest_path.exists():
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(path.read_bytes())
        country = path.stem.upper()
        if len(country) == 2:
            copied.append(country)
    return copied


def promote_stores(source_dir: Path, dest_dir: Path) -> list[str]:
    """Copy launch observation JSON files back into persistent storage.

    Only files present under ``source_dir`` are considered. Skips launch stores
    with no observations so a non-empty persistent file is never replaced by an
    empty store. Never deletes persistent files the launch did not write.
    """
    source_dir = source_dir.resolve()
    dest_dir = dest_dir.resolve()
    if source_dir == dest_dir:
        return []
    promoted: list[str] = []
    if not source_dir.is_dir():
        return promoted
    dest_dir.mkdir(parents=True, exist_ok=True)
    for path in sorted(source_dir.glob("*.json")):
        country = path.stem.upper()
        if len(country) != 2:
            continue
        launch_store = json.loads(path.read_text(encoding="utf-8"))
        if not launch_store.get("observations"):
            continue
        dest_path = dest_dir / path.name
        if dest_path.is_file():
            existing = json.loads(dest_path.read_text(encoding="utf-8"))
            if existing.get("observations") and not launch_store.get("observations"):
                continue
        dest_path.write_bytes(path.read_bytes())
        promoted.append(country)
    return promoted


def _key_tuple(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(row["series_id"]),
        str(row["period"]),
        str(row.get("transformation", "")),
        str(row["raw_sha256"]),
    )


def find_observation(store: dict[str, Any], key: ObservationKey) -> dict[str, Any] | None:
    target = (key.series_id, key.period, key.transformation, key.raw_sha256)
    for row in store.get("observations", []):
        # Legacy observations can contribute a prior value without a raw identity.
        if not row.get("raw_sha256"):
            continue
        if _key_tuple(row) == target:
            return row
    return None


def latest_for_period(
    store: dict[str, Any], series_id: str, period: str, transformation: str
) -> dict[str, Any] | None:
    matches = [
        row
        for row in store.get("observations", [])
        if row.get("series_id") == series_id
        and row.get("period") == period
        and row.get("transformation", "") == transformation
    ]
    if not matches:
        return None
    return sorted(matches, key=lambda r: r.get("retrieved_at", ""))[-1]


def latest_period_in_store(
    store: dict[str, Any], series_id: str, transformation: str
) -> str | None:
    periods = [
        str(row["period"])
        for row in store.get("observations", [])
        if row.get("series_id") == series_id and row.get("transformation", "") == transformation
    ]
    if not periods:
        return None
    return max(periods)


def _record_sha_alias(row: dict[str, Any], raw_sha256: str) -> None:
    primary = str(row.get("raw_sha256", ""))
    if raw_sha256 == primary:
        return
    aliases = list(row.get("raw_sha256_aliases") or [])
    seen = {primary, *aliases}
    if raw_sha256 in seen:
        return
    aliases.append(raw_sha256)
    row["raw_sha256_aliases"] = aliases[-_ALIAS_CAP:]


@dataclass
class AppendResult:
    appended: bool
    duplicate: bool
    observation: dict[str, Any] | None = None
    provenance_updated: bool = False


def _upgrade_period_binding(row: dict[str, Any], period_binding: str | None) -> bool:
    if period_binding != "verified":
        return False
    if str(row.get("period_binding") or "") == "verified":
        return False
    row["period_binding"] = "verified"
    return True


def append_observation(
    store: dict[str, Any],
    *,
    series_id: str,
    period: str,
    transformation: str,
    value: float,
    raw_sha256: str,
    retrieved_at: str,
    release_date: str | None = None,
    vintage: str | None = None,
    revision_status: str | None = None,
    source_url: str | None = None,
    prior: float | None = None,
    units: str | None = None,
    derivation: dict[str, Any] | None = None,
    latest_release_vintage: str | None = None,
    period_binding: str | None = None,
) -> AppendResult:
    key = ObservationKey(series_id, period, transformation, raw_sha256)
    if find_observation(store, key):
        prior_row = latest_for_period(store, series_id, period, transformation)
        provenance_updated = False
        if prior_row is not None:
            _record_sha_alias(prior_row, raw_sha256)
            provenance_updated = _upgrade_period_binding(prior_row, period_binding)
        return AppendResult(
            appended=False,
            duplicate=True,
            observation=prior_row,
            provenance_updated=provenance_updated,
        )

    prior_row = latest_for_period(store, series_id, period, transformation)
    if prior_row is not None and values_close(float(prior_row["value"]), value):
        _record_sha_alias(prior_row, raw_sha256)
        provenance_updated = _upgrade_period_binding(prior_row, period_binding)
        return AppendResult(
            appended=False,
            duplicate=True,
            observation=prior_row,
            provenance_updated=provenance_updated,
        )

    explicit_latest = latest_release_vintage.strip()[:10] if isinstance(latest_release_vintage, str) and latest_release_vintage.strip() else None
    earliest_release = release_date
    latest_release = explicit_latest or release_date
    if prior_row is not None:
        earliest_release = (
            prior_row.get("earliest_release_vintage")
            or prior_row.get("release_date")
            or release_date
        )
        latest_release = explicit_latest or release_date

    row = {
        "series_id": series_id,
        "period": period,
        "transformation": transformation,
        "value": value,
        "raw_sha256": raw_sha256,
        "retrieved_at": retrieved_at,
        "release_date": release_date,
        "vintage": vintage,
        "earliest_release_vintage": earliest_release,
        "latest_release_vintage": latest_release,
        "revision_status": revision_status,
        "source_url": source_url,
        "prior": prior,
    }
    # Optional per-observation contract fields (units, derivation lineage).
    # Only written when supplied so legacy rows keep their exact shape.
    if units is not None:
        row["units"] = units
    if derivation is not None:
        row["derivation"] = dict(derivation)
    if isinstance(period_binding, str) and period_binding:
        row["period_binding"] = period_binding
    store.setdefault("observations", []).append(row)
    return AppendResult(appended=True, duplicate=False, observation=row)
