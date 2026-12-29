"""
Fast Bellesa House scraper -> bellesahouse.json

Uses Bellesa's public REST API (filter[provider]=bellesa-house) to fetch all
Bellesa House videos with title, models, date, runtime, thumbnail, and URL
in the same page-grouped JSON format as naughtyamerica.json (24 videos per page).

- Default daily mode (no flags): fetches only Page 1 (24 latest videos), prepends
  any new scenes not already in bellesahouse.json, and re-paginates cleanly.
- --full: fetches the entire Bellesa House catalog in 100-item API batches.
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import math
import os
import re
import sys
import time
from pathlib import Path

from curl_cffi import requests

API_URL = "https://www.bellesaplus.co/api/rest/v1/videos"
SITE_URL = "https://www.bellesa.co/videos"
PROVIDER = "bellesa-house"
HERE = Path(__file__).parent
DB = HERE / "bellesahouse.json"

PER_PAGE = 24
API_BATCH = 100
COOLDOWNS = (5, 15, 45)

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "video"


def format_date(ts) -> str:
    try:
        dt = datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc)
        return f"{MONTHS[dt.month - 1]} {dt.day}, {dt.year}"
    except Exception:
        return ""


def format_runtime(seconds) -> str:
    try:
        sec = int(seconds or 0)
    except Exception:
        return ""
    if sec <= 0:
        return ""
    mins = max(1, round(sec / 60))
    return f"{mins} min"


def page_link(page: int) -> str:
    base = f"https://www.bellesaplus.co/videos?filter[provider]={PROVIDER}"
    return base if page <= 1 else f"{base}&page={page}"


def fetch_api_page(sess: requests.Session, page: int, limit: int) -> tuple[list[dict], int, int]:
    error = "unknown error"
    for wait in (*COOLDOWNS, None):
        try:
            resp = sess.get(
                API_URL,
                params={
                    "limit": limit,
                    "page": page,
                    "filter[provider]": PROVIDER,
                },
                timeout=20,
            )
            error = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                items = resp.json()
                if not isinstance(items, list):
                    items = []
                total_items = int(resp.headers.get("x-pagination-items-total") or len(items))
                total_pages = int(resp.headers.get("x-pagination-pages-total") or 1)
                return items, total_items, total_pages
            retry_after = resp.headers.get("Retry-After", "")
            if wait and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        except Exception as exc:
            error = str(exc)
        if wait is None:
            break
        print(f"API page {page}: {error}. Retrying in {wait}s.", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"API page {page}: {error}")


def pick_runtime(item: dict) -> str:
    media = item.get("media")
    if isinstance(media, list):
        for m in media:
            if isinstance(m, dict) and m.get("duration"):
                rt = format_runtime(m.get("duration"))
                if rt:
                    return rt
    elif isinstance(media, dict) and media.get("duration"):
        return format_runtime(media.get("duration"))
    return format_runtime(item.get("duration"))


def scene_to_entry(item: dict) -> list[tuple[str, str]]:
    vid_id = item.get("id", "")
    title = html.unescape((item.get("title") or "").strip())
    performers = []
    for p in item.get("performers") or []:
        if isinstance(p, dict):
            name = (p.get("name") or "").strip()
            if name and name not in performers:
                performers.append(name)
    date_str = format_date(item.get("posted_on"))
    runtime = pick_runtime(item)
    scene_url = f"{SITE_URL}/{vid_id}/{slugify(title)}"
    thumb = (item.get("image") or "").strip()
    details = [title, ", ".join(performers), date_str, runtime]
    return [
        ("video url", scene_url),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", thumb),
    ]


def page_urls_of(entries: list[list[tuple[str, str]]]) -> list[str]:
    out = []
    for fields in entries:
        for k, v in fields:
            if k == "video url":
                out.append(v)
                break
    return out


def load_pages() -> dict[int, list[list[tuple[str, str]]]]:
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
            entire_no = (page - 1) * PER_PAGE + on_page
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{entire_no}"), *fields]
            parts.append(",\n".join(line(k, v) for k, v in pairs))
        blocks.append("{\n" + ",\n\n".join(parts) + "\n}")

    tmp = DB.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, DB)


def run(full: bool = False, start: str = "", end: str = "", force: bool = False) -> int:
    t0 = time.monotonic()
    sess = requests.Session(impersonate="chrome")
    pages = load_pages()

    if full:
        first_items, total_videos, api_pages = fetch_api_page(sess, 1, API_BATCH)
        print(f"Detected {total_videos:,} Bellesa House videos ({api_pages} API batches).", flush=True)
        all_items = list(first_items)
        for ap in range(2, api_pages + 1):
            items, _, _ = fetch_api_page(sess, ap, API_BATCH)
            all_items.extend(items)
            print(f"Fetched batch {ap}/{api_pages} ({len(items)} videos)", flush=True)

        entries = [scene_to_entry(it) for it in all_items]
        if not entries:
            print("ERROR: nothing was read", file=sys.stderr)
            return 1

        pages = {
            idx: entries[i : i + PER_PAGE]
            for idx, i in enumerate(range(0, len(entries), PER_PAGE), 1)
        }
        save_pages(pages)
        unique_saved = len(set(page_urls_of(entries)))
        print(
            f"Done in {time.monotonic() - t0:.1f}s: saved {len(pages)} page(s), "
            f"{len(entries)} total ({unique_saved} unique) videos, expected {total_videos} to {DB.name}",
            flush=True,
        )
        return 0

    if start or end:
        _, total_videos, _ = fetch_api_page(sess, 1, PER_PAGE)
        total_pages = max(1, math.ceil(total_videos / PER_PAGE))
        a = total_pages if start.lower() == "last" else (int(start) if start else 1)
        b = total_pages if end.lower() == "last" else (int(end) if end else a)
        b = min(b, total_pages)
        if not 1 <= a <= b:
            print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
            return 1
        target_pages = [p for p in range(a, b + 1) if force or not pages.get(p)]
        if not target_pages:
            print(f"All requested page(s) already in {DB.name} — nothing to scrape.", flush=True)
            return 0
        fetched = 0
        for p in target_pages:
            items, _, _ = fetch_api_page(sess, p, PER_PAGE)
            pages[p] = [scene_to_entry(it) for it in items]
            fetched += len(items)
            print(f"Read page {p} ({len(items)} videos)", flush=True)
        save_pages(pages)
        print(f"Done in {time.monotonic() - t0:.1f}s: read {len(target_pages)} page(s) ({fetched} videos).", flush=True)
        return 0

    # Default daily mode: fetch ONLY Page 1, prepend any new videos, and re-paginate cleanly
    p1_items, total_videos, _ = fetch_api_page(sess, 1, PER_PAGE)
    new_page1 = [scene_to_entry(it) for it in p1_items]
    print(f"Detected {total_videos:,} Bellesa House videos on site.", flush=True)

    if not pages:
        pages[1] = new_page1
        save_pages(pages)
        print(f"Read page 1 ({len(new_page1)} videos) -> saved to {DB.name}", flush=True)
        return 0

    existing_videos = [v for p in sorted(pages) for v in pages[p]]
    existing_urls = set(page_urls_of(existing_videos))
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
        save_pages(pages)
        print(f"Refreshed page 1 ({len(new_page1)} videos) in {DB.name}", flush=True)
        return 0

    combined = new_videos + existing_videos
    pages = {
        idx: combined[i : i + PER_PAGE]
        for idx, i in enumerate(range(0, len(combined), PER_PAGE), 1)
    }
    save_pages(pages)
    print(
        f"Done in {time.monotonic() - t0:.1f}s: found {len(new_videos)} new video(s) on page 1; "
        f"prepended to {DB.name} ({len(combined)} total videos across {len(pages)} pages).",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="fetch entire Bellesa House catalog")
    ap.add_argument("--start-page", default="", help='page number or "last"')
    ap.add_argument("--end-page", default="", help='page number or "last"')
    ap.add_argument("--force", action="store_true", help="re-scrape even if already in bellesahouse.json")
    a = ap.parse_args()
    print(f"--- bellesahouse (skip_existing={not a.force}) ---", flush=True)
    raise SystemExit(run(a.full, a.start_page.strip(), a.end_page.strip(), a.force))
