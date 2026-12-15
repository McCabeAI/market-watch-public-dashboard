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

import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import xml.etree.ElementTree as ET
from typing import Any, Callable
from urllib.parse import urljoin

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
FED_PRESSCONF = re.compile(r'href="(/mediacenter/files/FOMCpresconf(\d{8})\.pdf)"')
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
    out = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        if link:
            out.append({"title": (it.findtext("title") or "").strip(), "url": link,
                        "published": _date(it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date"))})
    return out


def parse_rba_index(body: bytes, base: str) -> list[dict[str, Any]]:
    out, seen = [], set()
    for href, label in RBA_INDEX_LINK.findall(body.decode("utf-8", errors="replace")):
        url = urljoin(base, href)
        if url not in seen:
            seen.add(url)
            out.append({"title": _text(label), "url": url, "published": None})
    return out


def fed_presconf_pdfs(body: bytes) -> list[dict[str, Any]]:
    out = []
    for href, ymd in FED_PRESSCONF.findall(body.decode("utf-8", errors="replace")):
        out.append({"title": f"FOMC press conference transcript {ymd[:4]}-{ymd[4:6]}-{ymd[6:]}",
                    "url": urljoin(FOMC_CALENDAR, href), "published": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}", "kind": "press_conference_qa"})
    return out


def _item_id(bank: str, url: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", url.lower().split("//", 1)[-1])[-80:].strip("-")
    return f"{bank}-{hashlib.sha1(url.encode()).hexdigest()[:10]}-{slug}"


def collect(out: str, *, get: Callable[..., bytes] = F.get, today: dt.date | None = None,
            boc_decision_dates: list[str] | None = None, download_audio: bool = False) -> dict[str, str]:
    today = today or dt.date.today()
    os.makedirs(out, exist_ok=True)
    idx_path = os.path.join(out, "index.json")
    index = json.load(open(idx_path)) if os.path.exists(idx_path) else {"seen": {}}
    report: dict[str, str] = {}
    listed: list[tuple[str, str, dict[str, Any]]] = []
    for bank, feeds in FEEDS.items():
        for kind, url in feeds:
            url = url.format(year=today.year)
            try:
                body = get(url, user_agent=F.BROWSER_UA if bank == "rba" else F.PLAIN_UA)
                items = parse_rss(body) if kind == "rss" else parse_rba_index(body, url)
                listed += [(bank, url, it) for it in items]
                report[f"cb/listing {url}"] = f"ok {len(items)}"
            except Exception as exc:
                report[f"cb/listing {url}"] = f"failed: {str(exc)[:160]}"
    try:
        listed += [("fed", FOMC_CALENDAR, it) for it in fed_presconf_pdfs(get(FOMC_CALENDAR))]
    except Exception as exc:
        report[f"cb/listing {FOMC_CALENDAR}"] = f"failed: {str(exc)[:160]}"
    for d in boc_decision_dates or []:
        y, m, dd = (int(x) for x in d.split("-"))
        listed.append(("boc", "boc-audio", {"title": f"Bank of Canada press conference audio {d}",
                                            "url": BOC_AUDIO.format(y=y, m=m, d=dd), "published": d, "kind": "press_conference_audio"}))
    new = 0
    for bank, source, it in listed:
        if it["url"] in index["seen"] or new >= MAX_NEW_PER_RUN:
            continue
        rec = dict(it, bank=bank, listing=source, retrieved_at=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        iid = _item_id(bank, it["url"])
        path = os.path.join(out, bank, iid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if it.get("kind") == "press_conference_audio" and not download_audio:
                rec["stored"] = "link only"
            else:
                body = get(it["url"], user_agent=F.BROWSER_UA if bank == "rba" else F.PLAIN_UA, timeout=300)
                if it["url"].lower().endswith((".pdf", ".mp3")):
                    ext = it["url"].rsplit(".", 1)[-1].lower()
                    with open(f"{path}.{ext}", "wb") as f:
                        f.write(body)
                    rec["stored"] = f"{iid}.{ext}"
                else:
                    page = body.decode("utf-8", errors="replace")
                    rec["text"] = _text(page)
                    rec["pdf_links"] = sorted({urljoin(it["url"], h) for h in re.findall(r'href="([^"]+\.pdf)"', page)})[:10]
            with open(path + ".json", "w") as f:
                json.dump(rec, f, indent=1)
            index["seen"][it["url"]] = {"id": iid, "bank": bank, "retrieved_at": rec["retrieved_at"], "published": it.get("published")}
            report[f"cb/{iid}"] = "written"
            new += 1
        except Exception as exc:
            report[f"cb/{iid}"] = f"failed: {str(exc)[:160]}"
    with open(idx_path, "w") as f:
        json.dump(index, f, indent=1, sort_keys=True)
    report["cb/new_items"] = str(new)
    return report
