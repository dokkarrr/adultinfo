"""
Fast concurrent Naughty America scraper -> naughtyamerica.json

Uses thread-pooled curl_cffi sessions + targeted HTML parsing for high-speed
single-page, range, or full-site (1..550) scraping with clean page-level merging.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import random
import re
import sys
import threading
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
DEFAULT_WORKERS = 8
COOLDOWNS = (5, 15, 45)
TIME_LIMIT = 40 * 60
CHECKPOINT_EVERY = 25

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)

PAGE_NUM_RE = re.compile(r"[?&]page=(\d+)")
_THREAD_LOCAL = threading.local()


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    return "https:" + url if url.startswith("//") else url


def page_url(page: int) -> str:
    return BASE_URL if page <= 1 else f"{BASE_URL}?page={page}"


def page_link(page: int) -> str:
    return f"{BASE_URL}?page={page}#feedTop"


def get_last_page_from_html(raw_html: str) -> int:
    nums = [int(m) for m in PAGE_NUM_RE.findall(raw_html)]
    last = max(nums, default=0)
    return last if last > 1 else FALLBACK_LAST_PAGE


def text_of(item, selector: str) -> str:
    el = item.select_one(selector)
    return el.get_text(strip=True) if el else ""


def parse_scenes(raw_html: str) -> list[dict]:
    idx = raw_html.find("scene-grid-item")
    if idx == -1:
        return []
    soup = BeautifulSoup(raw_html[max(0, idx - 64):], "html.parser")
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

        image_url = ""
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
                image_url = normalize_url(raw.split(",")[0].split()[0])
        if not image_url:
            for source in item.select("picture source"):
                srcset = source.get("srcset") or source.get("data-srcset") or ""
                if srcset:
                    tokens = srcset.split(",")[0].split()
                    if tokens:
                        image_url = normalize_url(tokens[0])
                        break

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
            "image_url": image_url,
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


def get_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session(impersonate="chrome")
        _THREAD_LOCAL.session = sess
    return sess


def fetch_page(page: int, deadline: float, delay: float = 0.0) -> tuple[int, list[dict], str]:
    url = page_url(page)
    sess = get_session()
    error = "unknown error"
    for attempt, wait in enumerate((*COOLDOWNS, None)):
        if time.monotonic() > deadline:
            raise RuntimeError("time limit reached")
        if attempt == 0 and delay > 0:
            time.sleep(random.uniform(0, delay))
        try:
            resp = sess.get(url, timeout=20)
            error = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                items = parse_scenes(resp.text)
                if items:
                    return page, items, resp.text
                error = "no video cards"
            retry_after = resp.headers.get("Retry-After", "")
            if wait and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        except Exception as exc:
            error = str(exc)
        if wait is None:
            break
        print(f"Page {page}: {error}. Retrying in {wait}s.", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"page {page}: {error}")


def run(
    full: bool = False,
    start: str = "",
    end: str = "",
    workers: int = DEFAULT_WORKERS,
    force: bool = False,
) -> int:
    t0 = time.monotonic()
    deadline = t0 + TIME_LIMIT
    pages = load_pages()
    fetched_pages = 0
    fetched_videos = 0
    skipped_pages = 0
    errors: list[str] = []

    target_pages: list[int] = []

    if start.isdigit() and (not end or end.isdigit()):
        a = int(start)
        b = int(end) if end.isdigit() else a
        if a < 1 or b < a:
            print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
            return 1
        target_pages = list(range(a, b + 1))
    else:
        need_page1_for_total = bool(full or (start and start.lower() == "last") or (end and end.lower() == "last"))
        first_items: list[dict] = []
        total_pages = FALLBACK_LAST_PAGE

        if need_page1_for_total or not pages.get(1) or force:
            _, first_items, first_html = fetch_page(1, deadline)
            total_pages = get_last_page_from_html(first_html)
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
            if a == 1 and first_items and (force or not pages.get(1)):
                pages[1] = [entry(v) for v in first_items]
                fetched_pages += 1
                fetched_videos += len(first_items)
                print(f"Read page 1 ({len(first_items)} videos)", flush=True)
                target_pages = list(range(2, b + 1))
            else:
                target_pages = list(range(a, b + 1))
        elif full:
            if first_items and (force or not pages.get(1)):
                pages[1] = [entry(v) for v in first_items]
                fetched_pages += 1
                fetched_videos += len(first_items)
                print(f"Read page 1 ({len(first_items)} videos)", flush=True)
            elif pages.get(1):
                skipped_pages += 1
            target_pages = list(range(2, total_pages + 1))
        else:
            if force or not pages.get(1):
                pages[1] = [entry(v) for v in first_items]
                fetched_pages += 1
                fetched_videos += len(first_items)
                print(f"Read page 1 ({len(first_items)} videos)", flush=True)
            else:
                skipped_pages += 1
            target_pages = []

    if not force and target_pages:
        before = len(target_pages)
        target_pages = [p for p in target_pages if not pages.get(p)]
        skipped_pages += before - len(target_pages)
        if skipped_pages:
            print(f"Skipped {skipped_pages} page(s) already in {DB.name}.", flush=True)

    if not target_pages and fetched_videos == 0 and skipped_pages > 0:
        print(f"All requested page(s) already in {DB.name} — nothing to scrape.", flush=True)
        return 0

    if target_pages:
        max_workers = max(1, min(workers, len(target_pages)))
        # Small jitter only when fetching many pages concurrently
        jitter = 0.25 if len(target_pages) > 4 else 0.0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(fetch_page, p, deadline, jitter): p for p in target_pages}
            for fut in concurrent.futures.as_completed(futs):
                p = futs[fut]
                try:
                    page_no, items, _ = fut.result()
                    pages[page_no] = [entry(v) for v in items]
                    fetched_pages += 1
                    fetched_videos += len(items)
                    print(f"Read page {page_no} ({len(items)} videos)", flush=True)
                    if fetched_pages % CHECKPOINT_EVERY == 0:
                        save_pages(pages)
                except Exception as exc:
                    errors.append(str(exc))
                    print(f"WARN: {exc}", flush=True)

    if fetched_videos == 0:
        print(f"ERROR: {'; '.join(errors) or 'nothing was read'}", file=sys.stderr)
        return 1

    save_pages(pages)
    elapsed = time.monotonic() - t0
    total_saved = sum(len(v) for v in pages.values())
    print(
        f"Done in {elapsed:.1f}s: read {fetched_pages} new page(s) ({fetched_videos} videos), "
        f"skipped {skipped_pages} existing; saved {len(pages)} page(s), {total_saved} total videos to {DB.name}",
        flush=True,
    )
    if errors:
        print(f"::warning::{len(errors)} page(s) failed ({errors[0]}). Progress saved.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="naughtyamerica", help="Naughty America only")
    ap.add_argument("--full", action="store_true", help="read every missing page")
    ap.add_argument("--start-page", default="", help='page number or "last"')
    ap.add_argument("--end-page", default="", help='page number or "last"')
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel threads (default 8)")
    ap.add_argument("--force", action="store_true", help="re-scrape pages even if already in naughtyamerica.json")
    a = ap.parse_args()
    print(f"--- naughtyamerica (workers={a.workers}, skip_existing={not a.force}) ---", flush=True)
    raise SystemExit(run(a.full, a.start_page.strip(), a.end_page.strip(), a.workers, a.force))
