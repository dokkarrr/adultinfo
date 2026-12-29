"""
Fast concurrent Aylo (MindGeek) Network scraper (excluding Brazzers) -> <site>.json

Uses Aylo's official site-api (via instance_token cookie from each site's /videos page)
to fetch all scenes with title, models, date, runtime, thumbnail, and URL in the
exact same page-grouped JSON format as naughtyamerica.json (24 videos per page):

  1. realitykings      -> realitykings.json
  2. mofos             -> mofos.json
  3. digitalplayground -> digitalplayground.json
  4. twistys           -> twistys.json
  5. babes             -> babes.json
  6. fakehub           -> fakehub.json
  7. sexyhub           -> sexyhub.json

- Default daily mode (no flags): fetches only Page 1 (24 latest videos) per site,
  prepends any new scenes not already in <site>.json, and re-paginates cleanly.
- --full: fetches the entire catalog in 100-item API batches concurrently.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import math
import os
import random
import re
import sys
import threading
import time
from pathlib import Path

from curl_cffi import requests

API_URL = "https://site-api.project1service.com/v2/releases"
HERE = Path(__file__).parent

# site_key -> (display_name, origin_url, output_filename, min_expected_total)
SITES: dict[str, tuple[str, str, str, int]] = {
    "realitykings": ("Reality Kings", "https://www.realitykings.com", "realitykings.json", 5000),
    "mofos": ("Mofos", "https://www.mofos.com", "mofos.json", 2000),
    "digitalplayground": ("Digital Playground", "https://www.digitalplayground.com", "digitalplayground.json", 1500),
    "twistys": ("Twistys", "https://www.twistys.com", "twistys.json", 1500),
    "babes": ("Babes", "https://www.babes.com", "babes.json", 800),
    "fakehub": ("Fake Hub", "https://www.fakehub.com", "fakehub.json", 2000),
    "sexyhub": ("SexyHub", "https://www.sexyhub.com", "sexyhub.json", 1500),
}

PER_PAGE = 24
API_BATCH = 100
DEFAULT_WORKERS = 6
COOLDOWNS = (5, 15, 45)
TIME_LIMIT = 45 * 60

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_THREAD_LOCAL = threading.local()
_TOKEN_LOCK = threading.Lock()
_TOKENS: dict[str, str] = {}


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "video"


def format_date(iso_str: str) -> str:
    if not iso_str:
        return ""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(iso_str).strip())
    if not m:
        return str(iso_str).strip()
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if 1 <= month <= 12:
        return f"{MONTHS[month - 1]} {day}, {year}"
    return str(iso_str).strip()


def format_runtime(seconds) -> str:
    try:
        sec = int(seconds or 0)
    except Exception:
        return ""
    if sec <= 0:
        return ""
    mins = max(1, round(sec / 60))
    return f"{mins} min"


def page_link(origin: str, page: int) -> str:
    base = f"{origin}/videos"
    return base if page <= 1 else f"{base}/page/{page}"


def get_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session(impersonate="chrome")
        _THREAD_LOCAL.session = sess
    return sess


def get_instance_token(origin: str, refresh: bool = False) -> str:
    with _TOKEN_LOCK:
        if _TOKENS.get(origin) and not refresh:
            return _TOKENS[origin]
        sess = requests.Session(impersonate="chrome")
        resp = sess.get(f"{origin}/videos", timeout=20)
        tok = sess.cookies.get("instance_token") or ""
        if not tok:
            m = re.findall(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", resp.text)
            tok = m[0] if m else ""
        if not tok:
            raise RuntimeError(f"Could not obtain instance_token for {origin} (HTTP {resp.status_code})")
        _TOKENS[origin] = tok
        return tok


def fetch_batch(
    origin: str,
    offset: int,
    limit: int,
    deadline: float,
    delay: float = 0.0,
) -> tuple[list[dict], int]:
    error = "unknown error"
    for attempt, wait in enumerate((*COOLDOWNS, None)):
        if time.monotonic() > deadline:
            raise RuntimeError("time limit reached")
        if attempt == 0 and delay > 0:
            time.sleep(random.uniform(0, delay))
        try:
            tok = get_instance_token(origin, refresh=(attempt > 0))
            sess = get_session()
            resp = sess.get(
                API_URL,
                params={
                    "type": "scene",
                    "limit": limit,
                    "offset": offset,
                    "orderBy": "-dateReleased",
                },
                headers={
                    "instance": tok,
                    "Origin": origin,
                    "Referer": f"{origin}/",
                },
                timeout=20,
            )
            error = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                payload = resp.json()
                items = payload.get("result") or []
                total = int((payload.get("meta") or {}).get("total") or 0)
                return items, total
            if resp.status_code in (401, 403):
                get_instance_token(origin, refresh=True)
            retry_after = resp.headers.get("Retry-After", "")
            if wait and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        except Exception as exc:
            error = str(exc)
        if wait is None:
            break
        print(f"[{origin}] Offset {offset}: {error}. Retrying in {wait}s.", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"[{origin}] offset {offset}: {error}")


def pick_thumbnail(item: dict) -> str:
    imgs = item.get("images") or {}
    for bucket_name in ("poster", "card_main_rect", "cover"):
        bucket = imgs.get(bucket_name)
        if not isinstance(bucket, dict):
            continue
        first = bucket.get("0") or next(iter(bucket.values()), None)
        if not isinstance(first, dict):
            continue
        for size in ("lg", "xl", "md", "xx", "sm", "xs"):
            entry_obj = first.get(size)
            if isinstance(entry_obj, dict) and entry_obj.get("url"):
                return str(entry_obj["url"]).strip()
    return ""


def pick_runtime(item: dict) -> str:
    vids = item.get("videos") or {}
    if isinstance(vids, dict):
        for key in ("full", "mediabook", "trailer"):
            v = vids.get(key)
            if isinstance(v, dict) and v.get("length"):
                rt = format_runtime(v.get("length"))
                if rt:
                    return rt
    return format_runtime(item.get("duration"))


def scene_to_entry(origin: str, item: dict) -> list[tuple[str, str]]:
    scene_id = item.get("id", "")
    title = html.unescape((item.get("title") or "").strip())
    actors = []
    for a in item.get("actors") or []:
        if isinstance(a, dict):
            name = (a.get("name") or "").strip()
            if name and name not in actors:
                actors.append(name)
    date_str = format_date(item.get("dateReleased") or "")
    runtime = pick_runtime(item)
    scene_url = f"{origin}/video/{scene_id}/{slugify(title)}"
    thumb = pick_thumbnail(item)
    details = [title, ", ".join(actors), date_str, runtime]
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


def load_pages(db_path: Path) -> dict[int, list[list[tuple[str, str]]]]:
    if not db_path.exists():
        return {}
    pages: dict[int, list[list[tuple[str, str]]]] = {}
    try:
        blocks = json.loads(db_path.read_text(encoding="utf-8"), object_pairs_hook=list)
    except Exception as exc:
        print(f"WARNING: could not parse existing {db_path.name}: {exc}", flush=True)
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


def save_pages(db_path: Path, origin: str, pages: dict[int, list[list[tuple[str, str]]]]) -> None:
    def line(key: str, value: str) -> str:
        return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"

    blocks = []
    for page, videos in sorted(pages.items()):
        if not videos:
            continue
        count = len(videos)
        parts = [line(f"page no {page}", page_link(origin, page))]
        for on_page, fields in enumerate(videos, 1):
            entire_no = (page - 1) * PER_PAGE + on_page
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{entire_no}"), *fields]
            parts.append(",\n".join(line(k, v) for k, v in pairs))
        blocks.append("{\n" + ",\n\n".join(parts) + "\n}")

    tmp = db_path.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, db_path)


def run_site(
    site_key: str,
    full: bool = False,
    start: str = "",
    end: str = "",
    workers: int = DEFAULT_WORKERS,
    force: bool = False,
) -> int:
    name, origin, filename, min_expected = SITES[site_key]
    db_path = HERE / filename
    t0 = time.monotonic()
    deadline = t0 + TIME_LIMIT
    pages = load_pages(db_path)
    print(f"=== {site_key} ({name} -> {filename}) ===", flush=True)

    if full:
        first_batch, total_videos = fetch_batch(origin, 0, API_BATCH, deadline)
        if total_videos < min_expected:
            print(
                f"ERROR: {name} API returned only {total_videos} videos (likely geo-restricted US IP). "
                f"Refusing to overwrite {db_path.name}.",
                file=sys.stderr,
            )
            return 1
        total_pages = max(1, math.ceil(total_videos / PER_PAGE))
        print(f"[{site_key}] Detected {total_videos:,} videos ({total_pages} pages).", flush=True)

        batches: dict[int, list[dict]] = {0: first_batch}
        offsets = list(range(API_BATCH, total_videos, API_BATCH))
        errors: list[str] = []

        if offsets:
            max_workers = max(1, min(workers, len(offsets)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {
                    pool.submit(fetch_batch, origin, off, API_BATCH, deadline, 0.2): off
                    for off in offsets
                }
                done = 1
                total_batches = len(offsets) + 1
                for fut in concurrent.futures.as_completed(futs):
                    off = futs[fut]
                    try:
                        items, _ = fut.result()
                        batches[off] = items
                        done += 1
                        if done % 20 == 0 or done == total_batches:
                            print(f"[{site_key}] Fetched batch {done}/{total_batches}", flush=True)
                    except Exception as exc:
                        errors.append(str(exc))
                        print(f"[{site_key}] WARN: {exc}", flush=True)

        all_entries: list[list[tuple[str, str]]] = []
        for off in sorted(batches):
            all_entries.extend(scene_to_entry(origin, it) for it in batches[off])

        if not all_entries:
            print(f"[{site_key}] ERROR: {'; '.join(errors) or 'nothing was read'}", file=sys.stderr)
            return 1

        pages = {
            idx: all_entries[i : i + PER_PAGE]
            for idx, i in enumerate(range(0, len(all_entries), PER_PAGE), 1)
        }
        save_pages(db_path, origin, pages)
        unique_saved = len(set(page_urls_of(all_entries)))
        print(
            f"[{site_key}] Done in {time.monotonic() - t0:.1f}s: saved {len(pages)} page(s), "
            f"{len(all_entries)} total ({unique_saved} unique) videos, expected {total_videos} to {db_path.name}",
            flush=True,
        )
        if errors:
            print(f"::warning::[{site_key}] {len(errors)} batch(es) failed ({errors[0]}).")
        return 0

    if start or end:
        _, total_videos = fetch_batch(origin, 0, 1, deadline)
        total_pages = max(1, math.ceil(total_videos / PER_PAGE))
        a = total_pages if start.lower() == "last" else (int(start) if start else 1)
        b = total_pages if end.lower() == "last" else (int(end) if end else a)
        b = min(b, total_pages)
        if not 1 <= a <= b:
            print(f"ERROR: bad range {a}-{b}", file=sys.stderr)
            return 1
        target_pages = [p for p in range(a, b + 1) if force or not pages.get(p)]
        if not target_pages:
            print(f"[{site_key}] All requested page(s) already in {db_path.name}.", flush=True)
            return 0
        fetched = 0
        for p in target_pages:
            items, _ = fetch_batch(origin, (p - 1) * PER_PAGE, PER_PAGE, deadline)
            pages[p] = [scene_to_entry(origin, it) for it in items]
            fetched += len(items)
        save_pages(db_path, origin, pages)
        print(f"[{site_key}] Done in {time.monotonic() - t0:.1f}s: read {len(target_pages)} page(s) ({fetched} videos).", flush=True)
        return 0

    # Default daily mode: fetch ONLY Page 1, prepend any new videos, and re-paginate cleanly
    p1_items, total_videos = fetch_batch(origin, 0, PER_PAGE, deadline)
    if total_videos < min_expected:
        print(
            f"[{site_key}] WARN: API returned only {total_videos} videos (likely geo-restricted US IP). Skipping.",
            flush=True,
        )
        return 0
    new_page1 = [scene_to_entry(origin, it) for it in p1_items]

    if not pages:
        pages[1] = new_page1
        save_pages(db_path, origin, pages)
        print(f"[{site_key}] Read page 1 ({len(new_page1)} videos) -> saved to {db_path.name}", flush=True)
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
                f"[{site_key}] No new videos on page 1 — {db_path.name} is up to date "
                f"({len(existing_videos)} videos across {len(pages)} pages).",
                flush=True,
            )
            return 0
        pages[1] = new_page1
        save_pages(db_path, origin, pages)
        print(f"[{site_key}] Refreshed page 1 ({len(new_page1)} videos) in {db_path.name}", flush=True)
        return 0

    combined = new_videos + existing_videos
    pages = {
        idx: combined[i : i + PER_PAGE]
        for idx, i in enumerate(range(0, len(combined), PER_PAGE), 1)
    }
    save_pages(db_path, origin, pages)
    print(
        f"[{site_key}] Done in {time.monotonic() - t0:.1f}s: found {len(new_videos)} new video(s); "
        f"prepended to {db_path.name} ({len(combined)} total videos across {len(pages)} pages).",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="all", choices=["all", *SITES.keys()], help="Aylo site or 'all'")
    ap.add_argument("--full", action="store_true", help="fetch entire catalog")
    ap.add_argument("--start-page", default="", help='page number or "last"')
    ap.add_argument("--end-page", default="", help='page number or "last"')
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel threads (default 6)")
    ap.add_argument("--force", action="store_true", help="re-scrape even if already saved")
    a = ap.parse_args()
    targets = list(SITES.keys()) if a.site == "all" else [a.site]
    rc = 0
    for s in targets:
        try:
            rc |= run_site(s, a.full, a.start_page.strip(), a.end_page.strip(), a.workers, a.force)
        except Exception as exc:
            print(f"[{s}] ERROR: {exc}", file=sys.stderr)
            rc = 1
    raise SystemExit(rc)
