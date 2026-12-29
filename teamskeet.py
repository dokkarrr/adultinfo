"""
Fast concurrent TeamSkeet scraper -> teamskeet.json

- Default daily mode (no flags): checks https://www.teamskeet.com/movies (latest 28),
  fetches JSON-LD VideoObject metadata only for newly published movies, prepends
  them to teamskeet.json, and re-paginates cleanly (24 videos/page).
- --full: reads all /movies/... URLs from https://www.teamskeet.com/sitemap.xml
  (~14,820 movies), skips any URL already saved in teamskeet.json (resumable),
  fetches VideoObject JSON-LD concurrently, sorts newest-first by uploadDate,
  and checkpoints progress every 200 movies.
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

from bs4 import BeautifulSoup
from curl_cffi import requests

BASE_URL = "https://www.teamskeet.com"
MOVIES_URL = f"{BASE_URL}/movies"
SITEMAP_URL = f"{BASE_URL}/sitemap.xml"
HERE = Path(__file__).parent
DB = HERE / "teamskeet.json"

PER_PAGE = 24
DEFAULT_WORKERS = 12
COOLDOWNS = (3, 10, 25)
TIME_LIMIT = 42 * 60
CHECKPOINT_EVERY = 200

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTH_TO_NUM = {m: i + 1 for i, m in enumerate(MONTHS)}
DATE_IN_META_RE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2}),\s+(\d{4})\b")
JSONLD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)

_THREAD_LOCAL = threading.local()


def get_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session(impersonate="chrome")
        _THREAD_LOCAL.session = sess
    return sess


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


def format_iso_duration(dur: str) -> str:
    if not dur:
        return ""
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", str(dur).strip(), re.I)
    if not m:
        return ""
    hrs = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    total_mins = hrs * 60 + mins + (1 if secs >= 30 else 0)
    return f"{max(1, total_mins)} min" if (hrs or mins or secs) else ""


def page_link(page: int) -> str:
    return MOVIES_URL if page <= 1 else f"{MOVIES_URL}?page={page}"


def parse_movie_html(url: str, raw_html: str) -> list[tuple[str, str]] | None:
    title = ""
    actors: list[str] = []
    date_str = ""
    runtime = ""
    thumb = ""

    for m in JSONLD_RE.findall(raw_html):
        try:
            obj = json.loads(m.strip())
        except Exception:
            continue
        objs = obj if isinstance(obj, list) else [obj]
        for d in objs:
            if not isinstance(d, dict) or d.get("@type") != "VideoObject":
                continue
            title = html.unescape(str(d.get("name") or "")).strip()
            date_str = format_date(str(d.get("uploadDate") or ""))
            runtime = format_iso_duration(str(d.get("duration") or ""))
            t = d.get("thumbnailUrl")
            if isinstance(t, list) and t:
                thumb = str(t[0]).strip()
            elif isinstance(t, str):
                thumb = t.strip()
            raw_actors = d.get("actor") or []
            if isinstance(raw_actors, dict):
                raw_actors = [raw_actors]
            for a in raw_actors:
                if isinstance(a, dict):
                    n = html.unescape(str(a.get("name") or "")).strip()
                    if n and n not in actors:
                        actors.append(n)
                elif isinstance(a, str) and a.strip() and a.strip() not in actors:
                    actors.append(a.strip())
            break

    if not title:
        m_og = re.search(r'property="og:title"\s+content="([^"]+)"', raw_html)
        if m_og:
            title = html.unescape(m_og.group(1)).split("|")[0].strip()
    if not thumb:
        m_img = re.search(r'property="og:image"\s+content="([^"]+)"', raw_html)
        if m_img:
            thumb = m_img.group(1).strip()

    if not title:
        return None

    details = [title, ", ".join(actors), date_str, runtime]
    return [
        ("video url", url),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", thumb),
    ]


def fetch_movie(url: str, deadline: float, delay: float = 0.0) -> list[tuple[str, str]] | None:
    error = "unknown error"
    for attempt, wait in enumerate((*COOLDOWNS, None)):
        if time.monotonic() > deadline:
            raise RuntimeError("time limit reached")
        if attempt == 0 and delay > 0:
            time.sleep(random.uniform(0, delay))
        try:
            sess = get_session()
            resp = sess.get(url, timeout=20)
            error = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                return parse_movie_html(url, resp.text)
            if resp.status_code == 404:
                return None
            retry_after = resp.headers.get("Retry-After", "")
            if wait and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        except Exception as exc:
            error = str(exc)
        if wait is None:
            break
        time.sleep(wait)
    raise RuntimeError(f"{url}: {error}")


def entry_url(fields: list[tuple[str, str]]) -> str:
    for k, v in fields:
        if k == "video url":
            return v
    return ""


def entry_sort_key(fields: list[tuple[str, str]]) -> tuple[int, int, int]:
    for k, v in fields:
        if k == "video title, model name, date runtitme":
            m = DATE_IN_META_RE.search(v)
            if m:
                return (int(m.group(3)), MONTH_TO_NUM[m.group(1)], int(m.group(2)))
    return (0, 0, 0)


def load_entries() -> list[list[tuple[str, str]]]:
    if not DB.exists():
        return []
    entries: list[list[tuple[str, str]]] = []
    try:
        blocks = json.loads(DB.read_text(encoding="utf-8"), object_pairs_hook=list)
    except Exception as exc:
        print(f"WARNING: could not parse existing {DB.name}: {exc}", flush=True)
        return []
    if not isinstance(blocks, list):
        return []

    for block in blocks:
        if not isinstance(block, list):
            continue
        cur: list[tuple[str, str]] = []
        for key, value in block:
            if str(key).lower().startswith("page no ") or str(key).startswith(PREFIX):
                cur = []
                continue
            if key in FIELD_NAMES:
                cur.append((key, value))
                if len(cur) == 3:
                    entries.append(cur)
                    cur = []
    return entries


def save_entries(entries: list[list[tuple[str, str]]]) -> None:
    def line(key: str, value: str) -> str:
        return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"

    blocks = []
    for page, i in enumerate(range(0, len(entries), PER_PAGE), 1):
        chunk = entries[i : i + PER_PAGE]
        count = len(chunk)
        parts = [line(f"page no {page}", page_link(page))]
        for on_page, fields in enumerate(chunk, 1):
            entire_no = (page - 1) * PER_PAGE + on_page
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{entire_no}"), *fields]
            parts.append(",\n".join(line(k, v) for k, v in pairs))
        blocks.append("{\n" + ",\n\n".join(parts) + "\n}")

    tmp = DB.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, DB)


def run(full: bool = False, workers: int = DEFAULT_WORKERS, max_videos: int = 0) -> int:
    t0 = time.monotonic()
    deadline = t0 + TIME_LIMIT
    existing = load_entries()
    existing_urls = {entry_url(e) for e in existing}
    sess = get_session()

    if full:
        resp = sess.get(SITEMAP_URL, timeout=30)
        if resp.status_code != 200:
            print(f"ERROR: sitemap returned HTTP {resp.status_code}", file=sys.stderr)
            return 1
        all_urls = [u for u in re.findall(r"<loc>([^<]+)</loc>", resp.text) if "/movies/" in u]
        todo = [u for u in all_urls if u not in existing_urls]
        if max_videos > 0:
            todo = todo[:max_videos]
        print(
            f"Sitemap has {len(all_urls):,} movies; {len(existing_urls):,} already saved; "
            f"fetching {len(todo):,} remaining.",
            flush=True,
        )
        if not todo:
            print(f"All {len(existing_urls):,} TeamSkeet movies already in {DB.name}.", flush=True)
            return 0

        fetched: list[list[tuple[str, str]]] = []
        errors = 0
        max_workers = max(1, min(workers, len(todo)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(fetch_movie, u, deadline, 0.1): u for u in todo}
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                done += 1
                try:
                    item = fut.result()
                    if item:
                        fetched.append(item)
                except Exception:
                    errors += 1
                if done % CHECKPOINT_EVERY == 0 or done == len(todo):
                    combined = existing + fetched
                    combined.sort(key=entry_sort_key, reverse=True)
                    save_entries(combined)
                    print(
                        f"Progress {done}/{len(todo)}: +{len(fetched)} saved ({errors} errors), "
                        f"total {len(combined):,} in {DB.name}",
                        flush=True,
                    )

        print(
            f"Done in {time.monotonic() - t0:.1f}s: added {len(fetched):,} movies "
            f"({errors} errors), total {len(existing) + len(fetched):,} in {DB.name}.",
            flush=True,
        )
        return 0

    # Default daily mode: fetch ONLY /movies (latest 28) and grab any new URLs
    resp = sess.get(MOVIES_URL, timeout=20)
    if resp.status_code != 200:
        print(f"ERROR: {MOVIES_URL} returned HTTP {resp.status_code}", file=sys.stderr)
        return 1
    soup = BeautifulSoup(resp.text, "html.parser")
    latest_urls: list[str] = []
    for a in soup.select('a.vcard[href^="/movies/"]'):
        u = BASE_URL + a["href"].split("?")[0]
        if u not in latest_urls:
            latest_urls.append(u)

    new_urls = [u for u in latest_urls if u not in existing_urls]
    if not new_urls:
        print(
            f"No new TeamSkeet movies on /movies — {DB.name} is up to date ({len(existing):,} videos).",
            flush=True,
        )
        return 0

    new_entries: list[list[tuple[str, str]]] = []
    for u in new_urls:
        try:
            item = fetch_movie(u, deadline)
            if item:
                new_entries.append(item)
        except Exception as exc:
            print(f"WARN: {exc}", flush=True)

    if not new_entries:
        print("ERROR: failed to fetch new movie details", file=sys.stderr)
        return 1

    combined = new_entries + existing
    save_entries(combined)
    print(
        f"Done in {time.monotonic() - t0:.1f}s: added {len(new_entries)} new movie(s); "
        f"total {len(combined):,} videos in {DB.name}.",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="fetch remaining movies from sitemap.xml")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel threads (default 12)")
    ap.add_argument("--max-videos", type=int, default=0, help="limit movies fetched per --full run (0 = all)")
    a = ap.parse_args()
    print(f"--- teamskeet (full={a.full}, workers={a.workers}) ---", flush=True)
    raise SystemExit(run(a.full, a.workers, a.max_videos))
