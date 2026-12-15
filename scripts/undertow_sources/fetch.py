"""HTTP and file helpers for the Undertow source collector.

Every download goes through get(): plain client user agent (FRED resets
HTTP/2 streams for browser-like agents; StatCan and the Bank of Canada refuse
some browser strings), bounded retries, and a body check before anything is
written. write_if_good() never replaces a stored file with an error page or a
much shorter body.
"""
from __future__ import annotations

import csv
import hashlib
import http.client
import io
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Mapping

PLAIN_UA = "curl/8.5.0"
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class FetchError(RuntimeError):
    pass


def get(
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    user_agent: str = PLAIN_UA,
    timeout: int = 15,
    retries: int = 2,
) -> bytes:
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    hdr = {"User-Agent": user_agent, "Accept": "*/*"}
    hdr.update(headers or {})
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if getattr(resp, "status", 200) != 200 or not body:
                    raise FetchError(f"HTTP {getattr(resp, 'status', '?')} or empty body from {url}")
                return body
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code < 500 and exc.code not in (408, 429):
                break
            if attempt + 1 < retries:
                time.sleep(4 if exc.code == 429 else 1)
        except (OSError, http.client.HTTPException, FetchError) as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(1)
    raise FetchError(f"failed to fetch {url}: {last}")


def looks_like_html(body: bytes) -> bool:
    head = body[:400].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


def refusal_reason(path: str, body: bytes, *, min_bytes: int = 50, keep_ratio: float = 0.9, allow_html: bool = False) -> str | None:
    if len(body) < min_bytes:
        return f"refused: body {len(body)} bytes"
    if not allow_html and looks_like_html(body):
        return "refused: HTML page instead of data"
    old = os.path.getsize(path) if os.path.exists(path) else 0
    if old and len(body) < keep_ratio * old:
        return f"refused: body {len(body)} bytes vs stored {old}"
    return None


def atomic_write(path: str, body: bytes) -> None:
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".part-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_if_good(path: str, body: bytes, **checks) -> str:
    """Write data atomically after checking it can replace the stored version."""
    refusal = refusal_reason(path, body, **checks)
    if refusal:
        return refusal
    if os.path.isfile(path) and sha256_file(path) == hashlib.sha256(body).hexdigest():
        return "unchanged"
    atomic_write(path, body)
    return "written"


def write_json(path, value):
    atomic_write(path, (json.dumps(value, indent=1, sort_keys=True) + "\n").encode())


def csv_body(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue().encode()


def write_csv(path, header, rows):
    if not rows:
        raise FetchError(f"no data rows for {os.path.basename(path)}")
    status = write_if_good(path, csv_body(header, rows), min_bytes=1)
    if status.startswith("refused"):
        raise FetchError(f"{os.path.basename(path)}: {status}")
    return status


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_to(
    url: str, path: str, *, user_agent: str = PLAIN_UA, timeout: int = 45, chunk: int = 1 << 20,
    max_bytes: int | None = None, total_timeout: int = 180, media_type: str | None = None,
) -> str:
    """Stream a large file (StatCan full-table zips run to hundreds of MB) to path."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(path, "wb") as f:
        if resp.status != 200:
            raise FetchError(f"HTTP {resp.status} for {url}")
        length = resp.headers.get("Content-Length")
        if media_type and resp.headers.get_content_type() != media_type:
            raise FetchError(f"expected {media_type} from {url}")
        if max_bytes is not None and length is not None and int(length) > max_bytes:
            raise FetchError(f"download size exceeds {max_bytes} bytes for {url}")
        end = time.monotonic() + total_timeout
        size = 0
        while True:
            if time.monotonic() >= end:
                raise FetchError(f"download exceeded {total_timeout} seconds for {url}")
            limit = chunk if max_bytes is None else min(chunk, max_bytes - size + 1)
            b = resp.read(limit)
            if not b:
                break
            if max_bytes is not None and size + len(b) > max_bytes:
                raise FetchError(f"download size exceeds {max_bytes} bytes for {url}")
            size += f.write(b)
        if not size or (length is not None and size != int(length)):
            raise FetchError(f"incomplete download from {url}")
    return path


Fetcher = Callable[..., bytes]
