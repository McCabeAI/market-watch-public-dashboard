"""HTTP and file helpers for the Undertow source collector.

Every download goes through get(): plain client user agent (FRED resets
HTTP/2 streams for browser-like agents; StatCan and the Bank of Canada refuse
some browser strings), bounded retries, and a body check before anything is
written. write_if_good() never replaces a stored file with an error page or a
much shorter body.
"""
from __future__ import annotations

import hashlib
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
    timeout: int = 120,
    retries: int = 3,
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
            if exc.code in (400, 404):
                break
            time.sleep((10 + 10 * attempt) if exc.code == 429 else 2 + 3 * attempt)
        except (urllib.error.URLError, TimeoutError, FetchError) as exc:
            last = exc
            time.sleep(2 + 3 * attempt)
    raise FetchError(f"failed to fetch {url}: {last}")


def looks_like_html(body: bytes) -> bool:
    head = body[:400].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


def write_if_good(path: str, body: bytes, *, min_bytes: int = 50, keep_ratio: float = 0.9, allow_html: bool = False) -> str:
    """Write body to path unless it is an error page or much shorter than the stored file. Returns 'written', 'unchanged' or a refusal reason."""
    if len(body) < min_bytes:
        return f"refused: body {len(body)} bytes"
    if not allow_html and looks_like_html(body):
        return "refused: HTML page instead of data"
    old = os.path.getsize(path) if os.path.exists(path) else 0
    if old and len(body) < keep_ratio * old:
        return f"refused: body {len(body)} bytes vs stored {old}"
    if old and sha256_file(path) == hashlib.sha256(body).hexdigest():
        return "unchanged"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".part-")
    with os.fdopen(fd, "wb") as f:
        f.write(body)
    os.replace(tmp, path)
    return "written"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_to(url: str, path: str, *, user_agent: str = PLAIN_UA, timeout: int = 900, chunk: int = 1 << 20) -> str:
    """Stream a large file (StatCan full-table zips run to hundreds of MB) to path."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(path, "wb") as f:
        while True:
            b = resp.read(chunk)
            if not b:
                break
            f.write(b)
    return path


Fetcher = Callable[..., bytes]
