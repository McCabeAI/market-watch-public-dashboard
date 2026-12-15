"""Fed, Bank of Canada and RBA publications with their text, for Undertow's Banks tab.

Undertow's reader (cb/READER.md in the private layer) used to fetch these pages
itself each morning. This module collects the same sources inside Market Watch:

* listings: the feeds and index pages below;
* every new item: title, link, publication date, the page text (HTML stripped)
  or the raw PDF, retrieved_at, and which listing it came from;
* press conference Q&A: Fed transcript PDFs linked from the FOMC calendar, RBA
  press conference transcripts (they are on the speeches index), and the Bank of
  Canada's press conference audio link (mp3; transcription stays a downstream
  step). Audio is not downloaded unless download_audio=True.

Output: <out>/<bank>/<item id>.json (+ .pdf when the item is a PDF) and
<out>/index.json with every URL seen. Undertow's digest (its own judgement of
lean, phase and tone) is built from these files and stays in Undertow.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import xml.etree.ElementTree as ET
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from scripts.undertow_sources import fetch as F

FEEDS: dict[str, list[tuple[str, str]]] = {
    "fed": [
        ("rss", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
        ("rss", "https://www.federalreserve.gov/feeds/speeches_and_testimony.xml"),
        ("rss", "https://www.federalreserve.gov/feeds/feds_notes.xml"),
        ("rss", "https://www.federalreserve.gov/feeds/feds.xml"),
        ("rss", "https://www.federalreserve.gov/feeds/ifdp.xml"),
    ],
    "boc": [
        ("rss", "https://www.bankofcanada.ca/content_type/press-releases/feed/"),
        ("rss", "https://www.bankofcanada.ca/content_type/speeches/feed/"),
        ("rss", "https://www.bankofcanada.ca/content_type/summary-of-deliberations/feed/"),
        ("rss", "https://www.bankofcanada.ca/content_type/research,boc-review-article,fsr-article/feed/"),
        ("rss", "https://www.bankofcanada.ca/content_type/publications/feed/"),
    ],
    "rba": [
        # the RBA's RSS files hold only the latest item, so the year index pages are read as well
        ("index", "https://www.rba.gov.au/media-releases/{year}/"),
        ("index", "https://www.rba.gov.au/speeches/{year}/"),
        ("index", "https://www.rba.gov.au/monetary-policy/rba-board-minutes/{year}/"),
        ("rss", "https://www.rba.gov.au/rss/rss-cb-bulletin.xml"),
        ("rss", "https://www.rba.gov.au/rss/rss-cb-rdp.xml"),
        ("rss", "https://www.rba.gov.au/rss/rss-cb-smp.xml"),
        ("rss", "https://www.rba.gov.au/rss/rss-cb-fsr.xml"),
    ],
}
FOMC_CALENDAR = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BOC_AUDIO = "https://video.isilive.ca/bocbdc/{y}/{m:02d}/{y}-{m:02d}-{d:02d}-audio.mp3"
RBA_INDEX_LINK = re.compile(r'href="(/(?:media-releases|speeches|monetary-policy/rba-board-minutes)/\d{4}/[^"#]+\.html)"[^>]*>(.*?)</a>', re.S)
FED_PRESSCONF = re.compile(r'href=["\']((?:https://www\.federalreserve\.gov)?/mediacenter/files/FOMCpress?conf(\d{8})\.pdf)["\']', re.I)
FED_PRESSCONF_PAGE = re.compile(r'href=["\']((?:https://www\.federalreserve\.gov)?/monetarypolicy/fomcpress?conf(\d{8})\.htm)["\']', re.I)
MAX_NEW_PER_RUN = 60


def _text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|nav|header|footer)[^>]*>.*?</\1>", " ", page)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _date(s: str | None) -> str | None:
    if not s:
        return None
    try:
        return email.utils.parsedate_to_datetime(s).date().isoformat()
    except (TypeError, ValueError):
        pass
    m = re.search(r"\d{4}-\d\d-\d\d", s)
    return m.group(0) if m else None


def parse_rss(body: bytes) -> list[dict[str, Any]]:
    root = ET.fromstring(body)
    ns = "{http://purl.org/rss/1.0/}" if root.tag == "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF" else ""
    if (not ns and root.tag != "rss") or root.find(ns + "channel") is None:
        raise ValueError("not an RSS channel")
    out = []
    for it in root.iter(ns + "item"):
        link = (it.findtext(ns + "link") or "").strip()
        if link:
            out.append({"title": (it.findtext(ns + "title") or "").strip(), "url": link,
                        "published": _date(it.findtext(ns + "pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date"))})

    return out


def parse_rba_index(body: bytes, base: str) -> list[dict[str, Any]]:
    out, seen = [], set()
    page = body.decode("utf-8", errors="replace")
    matches = list(RBA_INDEX_LINK.finditer(page))
    for i, match in enumerate(matches):
        href, label = match.groups()
        url = urljoin(base, href)
        if url not in seen:
            seen.add(url)
            end = matches[i + 1].start() if i + 1 < len(matches) else len(page)
            timestamp = re.search(r'<time[^>]*datetime="(\d{4}-\d{2}-\d{2})', page[match.end():end], re.I)
            out.append({"title": _text(label), "url": url, "published": timestamp[1] if timestamp else _date(href)})
    return out


def fed_presconf_pdfs(body: bytes) -> list[dict[str, Any]]:
    out = []
    page = body.decode("utf-8", errors="replace")
    direct = FED_PRESSCONF.findall(page)
    known = {ymd for _, ymd in direct}
    matches = direct + [(href, ymd) for href, ymd in FED_PRESSCONF_PAGE.findall(page) if ymd not in known]
    for href, ymd in matches:
        out.append({"title": f"FOMC press conference transcript {ymd[:4]}-{ymd[4:6]}-{ymd[6:]}",
                    "url": urljoin(FOMC_CALENDAR, href), "published": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}", "kind": "press_conference_qa"})
    return out


def _item_id(bank: str, url: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", url.lower().split("//", 1)[-1])[-80:].strip("-")
    return f"{bank}-{hashlib.sha1(url.encode()).hexdigest()[:10]}-{slug}"


def collect(out: str, *, get: Callable[..., bytes] = F.get, today: dt.date | None = None,
            boc_decision_dates: list[str] | None = None, download_audio: bool = False) -> dict[str, str]:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    os.makedirs(out, exist_ok=True)
    idx_path = os.path.join(out, "index.json")
    index = {"seen": {}}
    report: dict[str, str] = {}
    if os.path.exists(idx_path):
        try:
            with open(idx_path, encoding="utf-8") as f:
                index = json.load(f)
            if not isinstance(index.get("seen"), dict):
                raise ValueError("unexpected central-bank index schema")
        except (OSError, ValueError, AttributeError) as exc:
            return {"cb/index.json": f"failed: {str(exc)[:160]}"}
    listed: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for bank, feeds in FEEDS.items():
        for kind, url in feeds:
            url = url.format(year=today.year)
            try:
                body = get(url, user_agent=F.BROWSER_UA if bank == "rba" else F.PLAIN_UA)
                items = parse_rss(body) if kind == "rss" else parse_rba_index(body, url)
                if kind == "index" and not re.search(rb"<title[^>]*>[^<]*(?:Reserve Bank|\| RBA)", body, re.I) and not items:
                    raise ValueError("unexpected RBA index format or empty listing")
                for it in items:
                    listed.setdefault(it["url"], (bank, url, it))
                    # The Bank publishes a separate audio recording for its
                    # policy announcements. The source slug supplies the exact date.
                    announced = re.search(r"/fad-press-release-(\d{4}-\d{2}-\d{2})/$", it["url"])
                    if bank == "boc" and announced:
                        released = dt.date.fromisoformat(announced[1])
                        audio = BOC_AUDIO.format(y=released.year, m=released.month, d=released.day)
                        listed.setdefault(audio, (bank, it["url"], {
                            "title": f"Bank of Canada press conference audio {released}",
                            "url": audio, "published": released.isoformat(), "kind": "press_conference_audio",
                        }))
                report[f"cb/listing {url}"] = f"ok {len(items)}"
            except Exception as exc:
                report[f"cb/listing {url}"] = f"failed: {str(exc)[:160]}"
    try:
        items = fed_presconf_pdfs(get(FOMC_CALENDAR))
        if not items:
            raise ValueError("no FOMC press conference transcripts listed")
        for it in items:
            listed[it["url"]] = ("fed", FOMC_CALENDAR, it)
        report[f"cb/listing {FOMC_CALENDAR}"] = f"ok {len(items)}"
    except Exception as exc:
        report[f"cb/listing {FOMC_CALENDAR}"] = f"failed: {str(exc)[:160]}"
    for d in boc_decision_dates or []:
        y, m, dd = (int(x) for x in d.split("-"))
        url = BOC_AUDIO.format(y=y, m=m, d=dd)
        listed[url] = ("boc", "boc-audio", {"title": f"Bank of Canada press conference audio {d}",
                                            "url": url, "published": d, "kind": "press_conference_audio"})
    pending = []
    ordered = sorted(listed.values(), key=lambda item: item[2].get("published") or "", reverse=True)
    for bank, source, it in ordered:
        iid = _item_id(bank, it["url"])
        path = os.path.join(out, bank, iid)
        record_path = path + ".json"
        if it["url"] not in index["seen"] or not os.path.isfile(record_path):
            pending.append((bank, source, it, iid))

    def publication(item):
        bank, source, it, iid = item
        path = os.path.join(out, bank, iid)
        record_path = path + ".json"
        rec = dict(it, bank=bank, listing=source, retrieved_at=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        ext = ""
        try:
            if it.get("kind") == "press_conference_audio" and not download_audio:
                rec["stored"] = "link only"
            else:
                agent = F.BROWSER_UA if bank == "rba" else F.PLAIN_UA
                url = it["url"]
                body = get(url, user_agent=agent, timeout=12, retries=1)
                ext = urlsplit(url).path.rsplit(".", 1)[-1].lower()
                if it.get("kind") == "press_conference_qa" and ext != "pdf":
                    page = body.decode("utf-8", errors="replace")
                    expected = it["published"].replace("-", "")
                    transcript = next((href for href, ymd in FED_PRESSCONF.findall(page) if ymd == expected), None)
                    if not transcript:
                        raise ValueError("no transcript PDF found on the Fed press conference page")
                    url = urljoin(url, transcript)
                    body = get(url, user_agent=agent, timeout=12, retries=1)
                    rec["transcript_url"] = url
                    ext = "pdf"
                if ext in ("pdf", "mp3"):
                    if ext == "pdf" and (not body.startswith(b"%PDF-") or b"%%EOF" not in body[-2048:]):
                        raise ValueError("invalid or incomplete PDF")
                    if ext == "mp3" and not (body.startswith(b"ID3") or
                                             (len(body) > 2 and body[0] == 255 and body[1] & 224 == 224)):
                        raise ValueError("invalid MP3")
                    F.atomic_write(f"{path}.{ext}", body)
                    rec["stored"] = f"{iid}.{ext}"
                else:
                    page = body.decode("utf-8", errors="replace")
                    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
                    if not F.looks_like_html(body) or (title and re.search(
                        r"access denied|page not found|request blocked|service unavailable|(?:403|404|429|503)",
                        title[1], re.I
                    )):
                        raise ValueError("unexpected publication response")
                    rec["text"] = _text(page)
                    if not rec["text"]:
                        raise ValueError("empty publication text")
                    rec["pdf_links"] = sorted({urljoin(it["url"], h) for h in re.findall(r'href="([^"]+\.pdf)"', page)})[:10]
            F.write_json(record_path, rec)
        except Exception as exc:
            return it["url"], iid, bank, None, "", f"failed: {str(exc)[:160]}"
        return it["url"], iid, bank, rec, ext, "written"

    new = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for url, iid, bank, rec, ext, status in pool.map(publication, pending[:MAX_NEW_PER_RUN]):
            report[f"cb/raw/{bank}/{iid}.json"] = status
            if rec is None:
                continue
            index["seen"][url] = {"id": iid, "bank": bank, "retrieved_at": rec["retrieved_at"], "published": rec.get("published")}
            if ext in ("pdf", "mp3"):
                report[f"cb/raw/{bank}/{iid}.{ext}"] = "written"
            new += 1
    F.write_json(idx_path, index)
    deferred = len(pending) - MAX_NEW_PER_RUN
    if deferred > 0:
        report["cb/pending_items"] = f"deferred: {deferred} publications beyond the per-run limit"
    report["cb/new_items"] = str(new)
    return report
