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
TOTAL_VIDEOS_RE = re.compile(r"([\d,]+)\s+Videos\b", re.I)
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


def get_total_videos_from_html(raw_html: str) -> int:
    m = TOTAL_VIDEOS_RE.search(raw_html)
    return int(m.group(1).replace(",", "")) if m else 0


def reset_session() -> None:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is not None:
        try:
            sess.close()
        except Exception:
            pass
    _THREAD_LOCAL.session = None


def page_urls_of(entries: list[list[tuple[str, str]]]) -> list[str]:
    out = []
    for fields in entries:
        for k, v in fields:
            if k == "video url":
                out.append(v)
                break
    return out


def find_bad_pages(
    pages: dict[int, list[list[tuple[str, str]]]],
    total_pages: int,
    total_videos: int,
) -> set[int]:
    """Return page numbers that are incomplete or contain duplicate URLs across pages."""
    bad: set[int] = set()
    expected_last = (
        total_videos - (total_pages - 1) * DEFAULT_PER_PAGE
        if total_videos > 0 and total_pages > 0
        else 0
    )
    url_to_pages: dict[str, list[int]] = {}
    for p, vids in pages.items():
        if p < total_pages and len(vids) != DEFAULT_PER_PAGE:
            bad.add(p)
        elif p == total_pages and expected_last > 0 and len(vids) != expected_last:
            bad.add(p)
        for u in page_urls_of(vids):
            url_to_pages.setdefault(u, []).append(p)
    for plist in url_to_pages.values():
        if len(plist) > 1:
            bad.update(plist)
    return bad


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


def fetch_page(
    page: int,
    deadline: float,
    delay: float = 0.0,
    total_pages: int = 0,
) -> tuple[int, list[dict], str]:
    url = page_url(page)
    error = "unknown error"
    for attempt, wait in enumerate((*COOLDOWNS, None)):
        if time.monotonic() > deadline:
            raise RuntimeError("time limit reached")
        if attempt == 0 and delay > 0:
            time.sleep(random.uniform(0, delay))
        sess = get_session()
        try:
            resp = sess.get(url, timeout=20)
            error = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                final_path = urlparse(str(resp.url)).path.rstrip("/")
                if final_path != "/new-porn-videos":
                    error = f"redirected to {resp.url}"
                    reset_session()
                else:
                    items = parse_scenes(resp.text)
                    if not items:
                        error = "no video cards"
                        reset_session()
                    elif (page == 1 or (total_pages > 1 and page < total_pages)) and len(items) < DEFAULT_PER_PAGE:
                        error = f"incomplete page ({len(items)}/{DEFAULT_PER_PAGE} videos)"
                        reset_session()
                    else:
                        return page, items, resp.text
            retry_after = resp.headers.get("Retry-After", "")
            if wait and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        except Exception as exc:
            error = str(exc)
            reset_session()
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
    total_pages = 0
    total_videos = 0
    bad_pages: set[int] = set()

    if start.isdigit() and (not end or end.isdigit()):
        a = int(start)
        b = int(end) if end.isdigit() else a
        if a < 1 or b < a:
            print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
            return 1
        target_pages = list(range(a, b + 1))
        if pages:
            bad_pages = find_bad_pages(pages, max(pages), 0)
    else:
        _, first_items, first_html = fetch_page(1, deadline)
        total_pages = get_last_page_from_html(first_html)
        total_videos = get_total_videos_from_html(first_html)
        print(
            f"Detected {total_pages} pages ({total_videos:,} videos) on Naughty America.",
            flush=True,
        )

        # Only run full-catalog pruning & bad-page checks when doing a full/range scrape
        if full or start or end:
            for stale in [p for p in list(pages) if p > total_pages]:
                del pages[stale]

            bad_pages = find_bad_pages(pages, total_pages, total_videos)
            if bad_pages:
                print(
                    f"Detected {len(bad_pages)} incomplete/duplicate page(s) in {DB.name} to repair.",
                    flush=True,
                )

        def parse_bound(val: str, default: int) -> int:
            if not val:
                return default
            return total_pages if val.lower() == "last" else int(val)

        new_page1 = [entry(v) for v in first_items]
        page1_changed = page_urls_of(pages.get(1, [])) != page_urls_of(new_page1)

        if start or end:
            a = parse_bound(start, 1)
            b = min(parse_bound(end, total_pages), total_pages)
            if not 1 <= a <= b:
                print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
                return 1
            if a == 1 and (force or not pages.get(1) or 1 in bad_pages or page1_changed):
                pages[1] = new_page1
                fetched_pages += 1
                fetched_videos += len(first_items)
                print(f"Read page 1 ({len(first_items)} videos)", flush=True)
                target_pages = list(range(2, b + 1))
            else:
                target_pages = list(range(a, b + 1))
        elif full:
            if force or not pages.get(1) or 1 in bad_pages or page1_changed:
                pages[1] = new_page1
                fetched_pages += 1
                fetched_videos += len(first_items)
                print(f"Read page 1 ({len(first_items)} videos)", flush=True)
                if page1_changed:
                    # New videos shifted pagination across all subsequent pages
                    force = True
            else:
                skipped_pages += 1
            target_pages = list(range(2, total_pages + 1))
        else:
            # Default daily mode: fetch ONLY page 1, prepend any new videos, and re-paginate cleanly
            if not pages:
                pages[1] = new_page1
                fetched_pages = 1
                fetched_videos = len(new_page1)
                print(f"Read page 1 ({len(new_page1)} videos)", flush=True)
            else:
                existing_videos = [v for p in sorted(pages) for v in pages[p]]
                existing_urls = {u for u in page_urls_of(existing_videos)}
                new_videos = [
                    v for v in new_page1
                    if not (page_urls_of([v]) and page_urls_of([v])[0] in existing_urls)
                ]
                if not new_videos:
                    if not force:
                        print(
                            f"No new videos on page 1 — {DB.name} is already up to date "
                            f"({len(existing_videos)} videos across {len(pages)} pages).",
                            flush=True,
                        )
                        return 0
                    pages[1] = new_page1
                    fetched_pages = 1
                    fetched_videos = len(new_page1)
                    print(f"Refreshed page 1 ({len(new_page1)} videos)", flush=True)
                else:
                    combined = new_videos + existing_videos
                    pages = {
                        idx: combined[i : i + DEFAULT_PER_PAGE]
                        for idx, i in enumerate(range(0, len(combined), DEFAULT_PER_PAGE), 1)
                    }
                    fetched_pages = 1
                    fetched_videos = len(new_videos)
                    print(
                        f"Found {len(new_videos)} new video(s) on page 1; "
                        f"prepended to {DB.name} ({len(combined)} total videos across {len(pages)} pages).",
                        flush=True,
                    )
            target_pages = []

    if not force and target_pages:
        before = len(target_pages)
        target_pages = [p for p in target_pages if not pages.get(p) or p in bad_pages]
        skipped_pages += before - len(target_pages)
        if skipped_pages:
            print(f"Skipped {skipped_pages} valid page(s) already in {DB.name}.", flush=True)

    if not target_pages and fetched_videos == 0 and skipped_pages > 0:
        print(f"All requested page(s) already up to date in {DB.name} — nothing to scrape.", flush=True)
        return 0

    if target_pages:
        max_workers = max(1, min(workers, len(target_pages)))
        # Small jitter only when fetching many pages concurrently
        jitter = 0.25 if len(target_pages) > 4 else 0.0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                pool.submit(fetch_page, p, deadline, jitter, total_pages): p
                for p in target_pages
            }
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
    unique_saved = len({u for v in pages.values() for u in page_urls_of(v)})
    missing_note = ""
    if total_videos > 0:
        missing = max(0, total_videos - unique_saved)
        missing_note = f", expected {total_videos} (missing {missing})"
    print(
        f"Done in {elapsed:.1f}s: read {fetched_pages} page(s) ({fetched_videos} videos), "
        f"skipped {skipped_pages} existing; saved {len(pages)} page(s), "
        f"{total_saved} total ({unique_saved} unique) videos{missing_note} to {DB.name}",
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
