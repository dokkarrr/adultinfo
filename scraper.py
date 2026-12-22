"""
Saves each site's video list to <site>.json.

A normal run reads new videos first, then any pages still missing, so a run
that was stopped by the site continues where it left off next time.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests

BASE_URL = "https://www.naughtyamerica.com/new-porn-videos"
HERE = Path(__file__).parent
NUBILE = "https://nubilefilms.com/video/recent"
NUBILE_PER_PAGE = 12
DELAY = 1.5                  # seconds between pages
COOLDOWNS = (60, 180, 300)   # waits after the site refuses a request
TIME_LIMIT = 40 * 60         # per site; stop and save before the job times out

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "


def normalize_url(url: str) -> str:
    url = url.strip()
    return "https:" + url if url.startswith("//") else url


def get_last_page(soup) -> int:
    last = 1
    for a in soup.select("ul.pagination a[href]"):
        qs = parse_qs(urlparse(a["href"]).query)
        value = qs.get("page", [a.get_text(strip=True)])[0]
        if value.isdigit():
            last = max(last, int(value))
    return last


def text_of(item, selector: str) -> str:
    el = item.select_one(selector)
    return el.get_text(strip=True) if el else ""


def parse_scenes(soup) -> list[dict]:
    results = []
    for item in soup.select(".scene-grid-item"):
        link = item.select_one("a.contain-img")

        date_el = item.select_one("p.entry-date")
        date = "".join(date_el.find_all(string=True, recursive=False)).strip() if date_el else ""

        image_urls = []
        img = item.select_one("img.main-scene-img")
        if img:
            raw = (img.get("srcset") or img.get("data-srcset")
                   or img.get("src") or img.get("data-src") or "").strip()
            if raw:
                image_urls.append(normalize_url(raw.split(",")[0].split()[0]))
        for source in item.select("a.contain-img > picture source"):
            srcset = source.get("srcset") or source.get("data-srcset") or ""
            for part in srcset.split(","):
                tokens = part.split()
                if tokens and normalize_url(tokens[0]) not in image_urls:
                    image_urls.append(normalize_url(tokens[0]))

        results.append({
            "scene_id": link.get("data-scene-id", "") if link else "",
            "video_title": link.get("title", "").strip() if link else "",
            "site": text_of(item, "a.site-title"),
            "models": [a.get_text(strip=True) for a in item.select("p.contain-actors a")],
            "runtime": text_of(item, "p.scene-runtime"),
            "date": date,
            "image_url": image_urls[0] if image_urls else "",
            "image_urls": image_urls,
            "scene_url": normalize_url(link.get("href", "")) if link else "",
        })
    return results



def parse_nubile(soup) -> list[dict]:
    """Find video cards by their links, without relying on CSS class names."""
    def video_id(a) -> str:
        match = re.search(r"/video/watch/(\d+)", a.get("href", ""))
        return match.group(1) if match else ""

    def absolute(url: str) -> str:
        return urljoin(NUBILE, url)

    date_pattern = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}, \d{4}"
    results, seen = [], set()
    for link in soup.select('a[href*="/video/watch/"]'):
        vid = video_id(link)
        if not vid or vid in seen:
            continue
        seen.add(vid)
        # Widen to the largest block that still belongs to this one video
        card = link
        while card.parent is not None:
            if card.find("img") and re.search(date_pattern, card.get_text(" ")):
                break
            others = {video_id(a) for a in card.parent.select('a[href*="/video/watch/"]')}
            if others - {vid, ""}:
                break
            card = card.parent
        date = re.search(date_pattern, card.get_text(" "))
        if not date:
            continue
        titles = [a.get_text(strip=True) or a.get("title", "")
                  for a in card.select('a[href*="/video/watch/"]')]
        image = ""
        for img in card.find_all("img"):
            for attr in ("data-srcset", "data-src", "data-original", "srcset", "src"):
                value = (img.get(attr) or "").strip()
                if value and not value.startswith("data:") and ".svg" not in value:
                    image = absolute(value.split(",")[0].split()[0])
                    break
            if image:
                break
        results.append({
            "scene_url": absolute(link["href"]),
            "video_title": next((t for t in titles if t and not t.startswith("/")), ""),
            "models": [a.get_text(strip=True)
                       for a in card.select('a[href*="/model/profile/"]')
                       if a.get_text(strip=True)],
            "date": date.group(0),
            "runtime": "",   # the listing does not show one
            "image_url": image,
        })
    return results


class Source(NamedTuple):
    url: Callable       # page number -> address to fetch
    link: Callable      # page number -> address written to the JSON
    parse: Callable
    last_page: Callable


def naughty_america() -> Source:
    return Source(
        lambda p: BASE_URL if p == 1 else f"{BASE_URL}?page={p}",
        lambda p: f"{BASE_URL}?page={p}#feedTop",
        parse_scenes, get_last_page)


def nubile(path: str = "") -> Source:
    """A listing on nubilefilms.com; path filters it to one network site."""
    base = NUBILE + path

    def url(page: int) -> str:
        offset = (page - 1) * NUBILE_PER_PAGE
        return f"{base}/{offset}" if offset or not path else base

    def last_page(soup) -> int:
        pattern = re.escape(urlparse(base).path) + r"/(\d+)$"
        offsets = [int(m.group(1)) for a in soup.select("a[href]")
                   if (m := re.search(pattern, a["href"]))]
        return max(offsets, default=0) // NUBILE_PER_PAGE + 1

    return Source(url, url, parse_nubile, last_page)


# To add a site: add it here and to the list in scrape.yml. Saved as <name>.json
SOURCES = {
    "naughtyamerica": naughty_america(),
    "nubilefilms": nubile(),                 # whole network
    "girlsonlyporn": nubile("/website/71"),
    "hotcrazymess": nubile("/website/29"),
    "nfbusty": nubile("/website/20"),
    "thatsitcomshow": nubile("/website/30"),
}
SRC = SOURCES["naughtyamerica"]
DB = HERE / "naughtyamerica.json"


def entry(video: dict) -> list:
    details = [html.unescape(video["video_title"]), ", ".join(video["models"]),
               video["date"], video["runtime"]]
    return [
        ("video url", video["scene_url"]),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", video["image_url"]),
    ]


def load() -> dict:
    """Read videos.json as {url: (number on the entire site, fields)}."""
    if not DB.exists():
        return {}
    records = {}
    names = ("video url", "video title, model name, date runtitme",
             "main video thumnail url")
    # Keys repeat inside a page block, so read each block as a list of pairs
    for block in json.loads(DB.read_text(encoding="utf-8"), object_pairs_hook=list):
        if not isinstance(block, list):
            continue
        number, fields = None, []
        for key, value in block:
            if key.startswith(PREFIX):
                parts = value.split("/")
                number = int(parts[2]) if len(parts) == 3 else None
                fields = []
            elif key == "total video no of entire site":   # previous format
                number = int(value.split("/")[0])
            elif key in names:
                fields.append((key, value))
                if len(fields) == 3 and number:
                    records[fields[0][1]] = (number, fields)
    return records


def save(records: dict, total: int, per_page: int) -> None:
    def line(key: str, value: str) -> str:
        return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"

    pages: dict = {}
    for no, fields in sorted(records.values(), key=lambda r: r[0]):
        page, index = divmod(no - 1, per_page)
        pages.setdefault(page + 1, []).append((index + 1, no, fields))

    blocks = []
    for page, videos in sorted(pages.items()):
        count = min(per_page, total - (page - 1) * per_page)
        parts = [line(f"page no {page}", SRC.link(page))]
        for on_page, no, fields in videos:
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{no}"), *fields]
            parts.append(",\n".join(line(k, v) for k, v in pairs))
        blocks.append("{\n" + ",\n\n".join(parts) + "\n}")

    tmp = DB.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, DB)


class Site:
    def __init__(self):
        self.session = requests.Session(impersonate="chrome")
        self.delay = DELAY
        self.deadline = time.monotonic() + TIME_LIMIT

    def fetch(self, page: int):
        url = SRC.url(page)
        for wait in (*COOLDOWNS, None):
            if time.monotonic() > self.deadline:
                raise RuntimeError("time limit reached")
            time.sleep(self.delay + random.uniform(0, 1))
            try:
                resp = self.session.get(url, timeout=30)
                error = f"HTTP {resp.status_code}"
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    if SRC.parse(soup):
                        return soup
                    error = "no video cards"
                retry_after = resp.headers.get("Retry-After", "")
                if wait and retry_after.isdigit():
                    wait = max(wait, int(retry_after))
            except Exception as exc:
                error = str(exc)
            if wait is None:
                break
            self.delay = min(self.delay * 1.5, 10)   # stay slower from now on
            print(f"Page {page}: {error}. Waiting {wait}s.", flush=True)
            time.sleep(wait)
        raise RuntimeError(f"page {page}: {error}")


def run(full: bool = False, start: str = "", end: str = "") -> int:
    old = load()
    new: dict = {}
    site = Site()
    total = per_page = 0
    shift = None          # how far saved videos moved since the last run
    stopped = ""

    def read(page: int, soup=None) -> bool:
        """Store one page; return True if all its videos were already saved."""
        nonlocal shift
        items = SRC.parse(soup or site.fetch(page))
        for i, video in enumerate(items, 1):
            url, no = video["scene_url"], (page - 1) * per_page + i
            if shift is None and url in old:
                shift = no - old[url][0]
            new[url] = (no, entry(video))
        print(f"Read page {page}", flush=True)
        return all(v["scene_url"] in old for v in items)

    def merged() -> dict:
        moved = {u: (no + (shift or 0), f) for u, (no, f) in old.items()}
        return {**moved, **new}

    try:
        first = site.fetch(1)
        total_pages = SRC.last_page(first)
        per_page = len(SRC.parse(first))
        final = first if total_pages == 1 else site.fetch(total_pages)
        total = (total_pages - 1) * per_page + len(SRC.parse(final))
        print(f"Site has {total_pages} pages, {total} videos.")

        def number(value: str, default: int) -> int:
            if not value:
                return default
            return total_pages if value.lower() == "last" else int(value)

        if start or end:
            a, b = number(start, 1), min(number(end, total_pages), total_pages)
            if not 1 <= a <= b:
                print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
                return 1
            for page in range(a, b + 1):
                read(page, first if page == 1 else None)
        elif full or not old:
            for page in range(1, total_pages + 1):
                read(page, first if page == 1 else None)
        else:
            page, caught_up = 1, read(1, first)
            while not caught_up and page < total_pages:
                page += 1
                caught_up = read(page)
            # Fill the pages an earlier run did not reach
            have = {no for no, _ in merged().values()}
            for p in range(1, total_pages + 1):
                last_no = min(p * per_page, total)
                if any(n not in have for n in range((p - 1) * per_page + 1, last_no + 1)):
                    read(p)
    except RuntimeError as err:
        stopped = str(err)

    if not new:
        print(f"ERROR: {stopped or 'nothing was read'}", file=sys.stderr)
        return 1
    records = merged()
    save(records, total, per_page)
    print(f"{len(records) - len(old)} new, {len(records)}/{total} saved")
    if stopped:   # progress is saved, so this is a warning, not a failure
        print(f"::warning::Stopped early ({stopped}). Run again to continue.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="all", choices=["all", *SOURCES])
    ap.add_argument("--full", action="store_true", help="read every page again")
    ap.add_argument("--start-page", default="", help='number or "last"')
    ap.add_argument("--end-page", default="", help='number or "last"')
    a = ap.parse_args()
    code = 0
    for name in SOURCES if a.site == "all" else [a.site]:
        print(f"--- {name} ---", flush=True)
        SRC, DB = SOURCES[name], HERE / f"{name}.json"
        old_file = HERE / "videos.json"      # earlier name for Naughty America
        if name == "naughtyamerica" and old_file.exists() and not DB.exists():
            old_file.rename(DB)
        code = max(code, run(a.full, a.start_page.strip(), a.end_page.strip()))
    raise SystemExit(code)
