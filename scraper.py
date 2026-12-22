"""
Naughty America video scraper -> naughtyamerica.json

Fast single-page or multi-page scraping with clean page-level merging so
any requested page (1..550) can be fetched on demand without overwriting
already-saved pages.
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
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests

BASE_URL = "https://www.naughtyamerica.com/new-porn-videos"
HERE = Path(__file__).parent
DB = HERE / "naughtyamerica.json"
DEFAULT_PER_PAGE = 24
FALLBACK_LAST_PAGE = 550
DELAY = 1.2
COOLDOWNS = (15, 45, 120)
TIME_LIMIT = 40 * 60

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    return "https:" + url if url.startswith("//") else url


def page_url(page: int) -> str:
    return BASE_URL if page <= 1 else f"{BASE_URL}?page={page}"


def page_link(page: int) -> str:
    return f"{BASE_URL}?page={page}#feedTop"


def get_last_page(soup) -> int:
    last = 0
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        if "page=" in href:
            qs = parse_qs(urlparse(href).query)
            for v in qs.get("page", []):
                if str(v).isdigit():
                    last = max(last, int(v))
        txt = a.get_text(strip=True)
        parent_cls = " ".join(a.parent.get("class", [])) if a.parent else ""
        if txt.isdigit() and "pagination" in parent_cls:
            last = max(last, int(txt))
    for el in soup.select("[data-page]"):
        v = str(el.get("data-page", "")).strip()
        if v.isdigit():
            last = max(last, int(v))
    return last if last > 1 else FALLBACK_LAST_PAGE


def text_of(item, selector: str) -> str:
    el = item.select_one(selector)
    return el.get_text(strip=True) if el else ""


def parse_scenes(soup) -> list[dict]:
    results = []
    for item in soup.select(".scene-grid-item"):
        link = item.select_one("a.contain-img") or item.select_one('a[href*="/scene/"]')
        if not link:
            continue
        scene_url = normalize_url(link.get("href", ""))
        if not scene_url:
            continue

        date_el = item.select_one("p.entry-date")
        date = "".join(date_el.find_all(string=True, recursive=False)).strip() if date_el else ""

        image_urls = []
        img = item.select_one("img.main-scene-img") or item.select_one("img")
        if img:
            raw = (
                img.get("srcset")
                or img.get("data-srcset")
                or img.get("src")
                or img.get("data-src")
                or ""
            ).strip()
            if raw:
                image_urls.append(normalize_url(raw.split(",")[0].split()[0]))
        for source in item.select("picture source"):
            srcset = source.get("srcset") or source.get("data-srcset") or ""
            for part in srcset.split(","):
                tokens = part.split()
                if tokens:
                    u = normalize_url(tokens[0])
                    if u not in image_urls:
                        image_urls.append(u)

        results.append({
            "scene_id": link.get("data-scene-id", ""),
            "video_title": (link.get("title") or "").strip(),
            "site": text_of(item, "a.site-title"),
            "models": [
                a.get_text(strip=True)
                for a in item.select("p.contain-actors a")
                if a.get_text(strip=True)
            ],
            "runtime": text_of(item, "p.scene-runtime"),
            "date": date,
            "image_url": image_urls[0] if image_urls else "",
            "scene_url": scene_url,
        })
    return results


def entry(video: dict) -> list[tuple[str, str]]:
    details = [
        html.unescape(video["video_title"]),
        ", ".join(video["models"]),
        video["date"],
        video["runtime"],
    ]
    return [
        ("video url", video["scene_url"]),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", video["image_url"]),
    ]


def load_pages() -> dict[int, list[list[tuple[str, str]]]]:
    """Read naughtyamerica.json as {page_no: [entry_fields, ...]}."""
    if not DB.exists():
        return {}
    pages: dict[int, list[list[tuple[str, str]]]] = {}
    try:
        blocks = json.loads(DB.read_text(encoding="utf-8"), object_pairs_hook=list)
    except Exception as exc:
        print(f"WARNING: could not parse existing {DB.name}: {exc}", flush=True)
        return {}
    if not isinstance(blocks, list):
        return {}

    for block in blocks:
        if not isinstance(block, list):
            continue
        cur_page = 1
        cur_fields: list[tuple[str, str]] = []
        for key, value in block:
            m = re.match(r"^page\s+no\s+(\d+)$", str(key).strip(), re.I)
            if m:
                cur_page = int(m.group(1))
                pages.setdefault(cur_page, [])
                continue
            if str(key).startswith(PREFIX):
                cur_fields = []
                continue
            if key in FIELD_NAMES:
                cur_fields.append((key, value))
                if len(cur_fields) == 3:
                    pages.setdefault(cur_page, []).append(cur_fields)
                    cur_fields = []
    return pages


def save_pages(pages: dict[int, list[list[tuple[str, str]]]]) -> None:
    def line(key: str, value: str) -> str:
        return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"

    blocks = []
    for page, videos in sorted(pages.items()):
        if not videos:
            continue
        count = len(videos)
        parts = [line(f"page no {page}", page_link(page))]
        for on_page, fields in enumerate(videos, 1):
            entire_no = (page - 1) * DEFAULT_PER_PAGE + on_page
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{entire_no}"), *fields]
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
        url = page_url(page)
        error = "unknown error"
        for attempt, wait in enumerate((*COOLDOWNS, None)):
            if time.monotonic() > self.deadline:
                raise RuntimeError("time limit reached")
            if attempt > 0:
                time.sleep(self.delay + random.uniform(0, 1))
            try:
                resp = self.session.get(url, timeout=30)
                error = f"HTTP {resp.status_code}"
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    if parse_scenes(soup):
                        return soup
                    error = "no video cards"
                retry_after = resp.headers.get("Retry-After", "")
                if wait and retry_after.isdigit():
                    wait = max(wait, int(retry_after))
            except Exception as exc:
                error = str(exc)
            if wait is None:
                break
            self.delay = min(self.delay * 1.5, 10)
            print(f"Page {page}: {error}. Waiting {wait}s.", flush=True)
            time.sleep(wait)
        raise RuntimeError(f"page {page}: {error}")


def run(full: bool = False, start: str = "", end: str = "") -> int:
    pages = load_pages()
    site = Site()
    fetched_count = 0
    stopped = ""

    def read_page(p: int, soup=None) -> int:
        nonlocal fetched_count
        items = parse_scenes(soup or site.fetch(p))
        if not items:
            return 0
        pages[p] = [entry(v) for v in items]
        fetched_count += len(items)
        print(f"Read page {p} ({len(items)} videos)", flush=True)
        return len(items)

    try:
        # Fast path: explicit numeric start/end (e.g. --start-page 2 --end-page 2)
        if start.isdigit() and (not end or end.isdigit()):
            a = int(start)
            b = int(end) if end.isdigit() else a
            if a < 1 or b < a:
                print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
                return 1
            for p in range(a, b + 1):
                if p > a:
                    time.sleep(site.delay + random.uniform(0, 0.8))
                read_page(p)
        else:
            first = site.fetch(1)
            total_pages = get_last_page(first)
            print(f"Detected {total_pages} pages on Naughty America.", flush=True)

            def parse_bound(val: str, default: int) -> int:
                if not val:
                    return default
                return total_pages if val.lower() == "last" else int(val)

            if start or end:
                a = parse_bound(start, 1)
                b = min(parse_bound(end, total_pages), total_pages)
                if not 1 <= a <= b:
                    print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
                    return 1
                for p in range(a, b + 1):
                    if p > a:
                        time.sleep(site.delay + random.uniform(0, 0.8))
                    read_page(p, first if p == 1 else None)
            elif full:
                for p in range(1, total_pages + 1):
                    if p > 1:
                        time.sleep(site.delay + random.uniform(0, 0.8))
                    read_page(p, first if p == 1 else None)
            else:
                # Default scheduled run: refresh page 1
                read_page(1, first)
    except RuntimeError as err:
        stopped = str(err)

    if fetched_count == 0:
        print(f"ERROR: {stopped or 'nothing was read'}", file=sys.stderr)
        return 1

    save_pages(pages)
    total_saved = sum(len(v) for v in pages.values())
    print(f"Saved {len(pages)} page(s), {total_saved} total videos to {DB.name}", flush=True)
    if stopped:
        print(f"::warning::Stopped early ({stopped}). Progress saved.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="naughtyamerica", help="Naughty America only")
    ap.add_argument("--full", action="store_true", help="read every page")
    ap.add_argument("--start-page", default="", help='page number or "last"')
    ap.add_argument("--end-page", default="", help='page number or "last"')
    a = ap.parse_args()
    print("--- naughtyamerica ---", flush=True)
    raise SystemExit(run(a.full, a.start_page.strip(), a.end_page.strip()))
