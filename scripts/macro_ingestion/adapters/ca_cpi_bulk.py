"""Read CPI vectors from Statistics Canada's full-table CSV downloads."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from io import BytesIO
from math import isfinite
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

# Map only the exact vectors scored in the CPI contract.
_TABLES = {
    (41690973,): "18100004",
    (108785715, 108785714): "18100256",
}


def _read_vectors(
    archive: bytes, table_id: str, vector_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    vectors = {f"v{vector_id}": vector_id for vector_id in vector_ids}
    quoted_ids = tuple(f',"{vector}",'.encode() for vector in vectors)
    result: dict[int, list[dict[str, Any]]] = {vector_id: [] for vector_id in vector_ids}
    seen: set[tuple[int, str]] = set()
    with ZipFile(BytesIO(archive)) as bundle, bundle.open(f"{table_id}.csv") as table:
        header = table.readline().decode("utf-8-sig")
        # The headline table contains all products and regions. Skip unrelated
        # lines before decoding the columns of the selected CPI vector.
        rows = csv.DictReader(
            (line.decode("utf-8") for line in table if any(vector in line for vector in quoted_ids)),
            fieldnames=next(csv.reader([header])),
        )
        for row in rows:
            vector = row.get("VECTOR")
            if vector not in vectors or row.get("GEO") != "Canada":
                continue
            period = row.get("REF_DATE") or ""
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period) or not row.get("VALUE"):
                continue
            value = float(row["VALUE"])
            if not isfinite(value) or (table_id == "18100004" and value <= 0):
                raise ValueError("invalid CPI observation")
            vector_id = vectors[vector]
            key = (vector_id, period)
            if key in seen:
                raise ValueError("duplicate CPI vector and reference period")
            seen.add(key)
            result[vector_id].append({"refPer": period + "-01", "value": value})
    return {key: sorted(points, key=lambda point: point["refPer"])[-15:] for key, points in result.items()}


def fetch_cpi_csv(
    vector_ids: list[int],
    *,
    now: datetime,
    opener: Callable[..., dict[str, Any]] | None,
    timeout: float,
) -> tuple[dict[int, list[dict[str, Any]]], bytes, str, datetime]:
    """Return exact vectors and a compact evidence extract of the source ZIP."""
    table = _TABLES[tuple(vector_ids)]
    url = f"https://www150.statcan.gc.ca/n1/tbl/csv/{table}-eng.zip"

    try:
        if opener is None:
            request = Request(url, headers={"User-Agent": "market-watch-macro-ingestion/1.0"})
            with urlopen(request, timeout=timeout) as response:
                modified = response.headers.get("Last-Modified")
                body = response.read()
        else:
            reply = opener(url, timeout=timeout)
            if not reply.get("ok"):
                raise ValueError(str(reply.get("error") or "download unsuccessful"))
            modified = reply.get("last_modified")
            body = reply["body"]
        # The archive reflects a single current vintage. If it was published
        # after the requested run time, filtering by observation month is unsafe.
        published_at = parsedate_to_datetime(modified) if modified else None
        if published_at is None or published_at.tzinfo is None or published_at > now:
            raise ValueError("archive vintage is unavailable as of cutoff")
        vectors = _read_vectors(body, table, vector_ids)
        if not all(vectors.values()):
            raise ValueError("required CPI vectors missing from archive")
    except (URLError, OSError, ValueError, KeyError, csv.Error, BadZipFile) as error:
        raise ValueError(f"statcan CPI CSV {table}: {error}") from error

    evidence = json.dumps(
        {
            "source_url": url,
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "archive_last_modified": published_at.isoformat(),
            # The score bridge verifies aggregate trim/median using the
            # observations of each vector in the archived evidence.
            "vectors": [
                {"object": {"vectorId": vector_id, "vectorDataPoint": points}}
                for vector_id, points in vectors.items()
            ],
        },
        sort_keys=True,
    ).encode("utf-8")
    return vectors, evidence, url, published_at
