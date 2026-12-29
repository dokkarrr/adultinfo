"""
Fast concurrent Nubiles Network scraper (via ThePornDB API) -> <site>.json

Populates all 7 Nubiles Network sites in the exact same structure as naughtyamerica.json
(12 videos per page, matching Nubiles' native pagination) without hitting Cloudflare Turnstile:
  1. nubilefilms     -> nubilefilms.json     (nubile-films)
  2. nubilesporn     -> nubilesporn.json     (nubiles-porn)
  3. momsteachsex    -> momsteachsex.json    (moms-teach-sex)
  4. girlsonlyporn   -> girlsonlyporn.json   (girls-only-porn)
  5. nfbusty         -> nfbusty.json         (nf-busty)
  6. hotcrazymess    -> hotcrazymess.json    (hot-crazy-mess)
  7. thatsitcomshow  -> thatsitcomshow.json  (that-sitcom-show)

Skips pages already saved in <site>.json by default (pass --force to re-scrape).
Pass --push to automatically upload updated <site>.json files to dokkarrr/adultinfo.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SITES: dict[str, tuple[str, str, str]] = {
    "nubilefilms": ("Nubile Films", "nubile-films", "https://nubilefilms.com"),
    "nubilesporn": ("Nubiles Porn", "nubiles-porn", "https://nubiles-porn.com"),
    "momsteachsex": ("Moms Teach Sex", "moms-teach-sex", "https://momsteachsex.com"),
    "girlsonlyporn": ("Girls Only Porn", "girls-only-porn", "https://girlsonlyporn.com"),
    "nfbusty": ("NF Busty", "nf-busty", "https://nfbusty.com"),
    "hotcrazymess": ("Hot Crazy Mess", "hot-crazy-mess", "https://hotcrazymess.com"),
    "thatsitcomshow": ("That Sitcom Show", "that-sitcom-show", "https://thatsitcomshow.com"),
}

HERE = Path(__file__).parent
TPDB_API = "https://api.theporndb.net"
TPDB_KEY = os.environ.get("TPDB_API_KEY") or "PtiKfhDr8QiUS0DkaRkMp52vhtJWfwX6hZKCdsHe44d21535"
GITHUB_REPO = "dokkarrr/adultinfo"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")

PER_PAGE = 12
API_PER_PAGE = 25
DEFAULT_WORKERS = 1
COOLDOWNS = (15, 35, 65)
CHECKPOINT_EVERY = 10

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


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


def page_link(base_url: str, page: int) -> str:
    offset = (page - 1) * PER_PAGE
    return f"{base_url}/video/recent" if offset == 0 else f"{base_url}/video/recent/{offset}"


def tpdb_get_page(slug: str, page: int, per_page: int = API_PER_PAGE, delay: float = 0.25) -> tuple[int, list[dict], int]:
    params = urllib.parse.urlencode({"site": slug, "per_page": per_page, "page": page})
    url = f"{TPDB_API}/scenes?{params}"
    headers = {
        "Authorization": f"Bearer {TPDB_KEY}",
        "Accept": "application/json",
        "User-Agent": "nubiles-scraper",
    }
    error = "unknown error"
    for attempt, wait in enumerate((*COOLDOWNS, None)):
        if attempt == 0 and delay > 0:
            time.sleep(delay)
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                meta = data.get("meta") or {}
                last_page = int(meta.get("last_page") or 1)
                return page, data.get("data") or [], last_page
        except urllib.error.HTTPError as exc:
            error = f"HTTP {exc.code}"
            ra = exc.headers.get("Retry-After", "") if exc.headers else ""
            if wait and ra.isdigit():
                wait = max(wait, int(ra) + 1)
        except Exception as exc:
            error = str(exc)
        if wait is None:
            break
        print(f"[{slug}] API page {page}: {error}. Retrying in {wait}s.", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"api page {page}: {error}")


def scene_to_entry(scene: dict, base_url: str) -> list[tuple[str, str]]:
    title = html.unescape((scene.get("title") or "").strip())
    performers = []
    for p in scene.get("performers") or []:
        if isinstance(p, dict):
            name = (p.get("name") or (p.get("parent") or {}).get("name") or "").strip()
            if name and name not in performers:
                performers.append(name)
    date_str = format_date(scene.get("date") or "")
    runtime = format_runtime(scene.get("duration"))
    scene_url = (scene.get("url") or "").strip()
    if not scene_url:
        slug_part = (scene.get("slug") or scene.get("id") or "").strip()
        scene_url = f"{base_url}/video/watch/{slug_part}" if slug_part else base_url
    bg = scene.get("background") if isinstance(scene.get("background"), dict) else {}
    poster = (
        bg.get("large")
        or bg.get("medium")
        or bg.get("full")
        or scene.get("poster")
        or scene.get("image")
        or ""
    )
    details = [title, ", ".join(performers), date_str, runtime]
    return [
        ("video url", scene_url),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", str(poster or "")),
    ]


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


def save_pages(db_path: Path, base_url: str, pages: dict[int, list[list[tuple[str, str]]]]) -> None:
    def line(key: str, value: str) -> str:
        return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"

    blocks = []
    for page, videos in sorted(pages.items()):
        if not videos:
            continue
        count = len(videos)
        parts = [line(f"page no {page}", page_link(base_url, page))]
        for on_page, fields in enumerate(videos, 1):
            entire_no = (page - 1) * PER_PAGE + on_page
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{entire_no}"), *fields]
            parts.append(",\n".join(line(k, v) for k, v in pairs))
        blocks.append("{\n" + ",\n\n".join(parts) + "\n}")

    tmp = db_path.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, db_path)


def push_to_github(local_path: Path, repo_path: str, message: str) -> None:
    if not GITHUB_TOKEN:
        raise RuntimeError("--push needs the GITHUB_TOKEN environment variable")
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_path}"
    hdrs = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "nubiles-scraper",
        "Content-Type": "application/json",
    }
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=20) as resp:
            sha = json.loads(resp.read().decode("utf-8")).get("sha")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    payload = {
        "message": message,
        "content": base64.b64encode(local_path.read_bytes()).decode("ascii"),
        "branch": "main",
    }
    if sha:
        payload["sha"] = sha
    put_req = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        method="PUT",
        headers=hdrs,
    )
    with urllib.request.urlopen(put_req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        commit_sha = (res.get("commit") or {}).get("sha", "")[:7]
        print(f"[github] Pushed {repo_path} -> {commit_sha}", flush=True)


def page_urls_of(entries: list[list[tuple[str, str]]]) -> list[str]:
    out = []
    for fields in entries:
        for k, v in fields:
            if k == "video url":
                out.append(v)
                break
    return out


def run_site(
    site_key: str,
    full: bool = False,
    start: str = "",
    end: str = "",
    workers: int = DEFAULT_WORKERS,
    force: bool = False,
    push: bool = False,
) -> int:
    label, slug, base_url = SITES[site_key]
    db_path = HERE / f"{site_key}.json"
    t0 = time.monotonic()
    pages = load_pages(db_path)
    fetched_pages = 0
    fetched_videos = 0
    skipped_pages = 0
    errors: list[str] = []

    print(f"--- {label} ({site_key} -> {db_path.name}, workers={workers}, skip_existing={not force}) ---", flush=True)
    _, page1_scenes, api_last_page = tpdb_get_page(slug, 1, API_PER_PAGE, delay=0.5)
    print(f"{label}: {api_last_page} API chunk(s) ({API_PER_PAGE}/req -> sliced to {PER_PAGE}/page)", flush=True)

    # Fast default mode: fetch ONLY API page 1 (latest 25), prepend any new scenes, and re-paginate cleanly
    if not full and not start and not end:
        latest_entries = [scene_to_entry(s, base_url) for s in page1_scenes]
        if not pages:
            pages = {
                idx: latest_entries[i : i + PER_PAGE]
                for idx, i in enumerate(range(0, len(latest_entries), PER_PAGE), 1)
            }
            fetched_pages = len(pages)
            fetched_videos = len(latest_entries)
        else:
            existing_videos = [v for p in sorted(pages) for v in pages[p]]
            existing_urls = set(page_urls_of(existing_videos))
            new_videos = [
                v for v in latest_entries
                if not (page_urls_of([v]) and page_urls_of([v])[0] in existing_urls)
            ]
            if not new_videos and not force:
                print(
                    f"[{site_key}] No new videos on page 1 — {db_path.name} is up to date "
                    f"({len(existing_videos)} videos across {len(pages)} pages).",
                    flush=True,
                )
                return 0
            combined = new_videos + existing_videos
            pages = {
                idx: combined[i : i + PER_PAGE]
                for idx, i in enumerate(range(0, len(combined), PER_PAGE), 1)
            }
            fetched_pages = 1
            fetched_videos = len(new_videos) if new_videos else len(latest_entries)
            print(
                f"[{site_key}] Found {len(new_videos)} new video(s); prepended to {db_path.name} "
                f"({len(combined)} total videos across {len(pages)} pages).",
                flush=True,
            )
    # Full-catalog fetch via 25/req chunks, then slice into exact 12/page blocks
    elif full:
        chunks: dict[int, list[dict]] = {1: page1_scenes}
        target_chunks = list(range(2, api_last_page + 1))
        if target_chunks:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(target_chunks)))) as pool:
                futs = {pool.submit(tpdb_get_page, slug, p, API_PER_PAGE, 1.15): p for p in target_chunks}
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        pno, scenes, _ = fut.result()
                        chunks[pno] = scenes
                    except Exception as exc:
                        errors.append(str(exc))
                        print(f"WARN [{site_key}]: {exc}", flush=True)

        all_scenes: list[dict] = []
        for pno in sorted(chunks.keys()):
            all_scenes.extend(chunks[pno])

        for idx in range(0, len(all_scenes), PER_PAGE):
            out_page = idx // PER_PAGE + 1
            if not force and pages.get(out_page):
                skipped_pages += 1
                continue
            chunk = all_scenes[idx:idx + PER_PAGE]
            if chunk:
                pages[out_page] = [scene_to_entry(s, base_url) for s in chunk]
                fetched_pages += 1
                fetched_videos += len(chunk)
    else:
        _, p1_12, total_pages = tpdb_get_page(slug, 1, PER_PAGE, delay=0.2)
        def parse_bound(val: str, default: int) -> int:
            if not val:
                return default
            return total_pages if val.lower() == "last" else int(val)
        a = parse_bound(start, 1)
        b = min(parse_bound(end, total_pages), total_pages)
        if not 1 <= a <= b:
            print(f"ERROR [{site_key}]: bad range {a}-{b}", file=sys.stderr)
            return 1
        for p in range(a, b + 1):
            if not force and pages.get(p):
                skipped_pages += 1
                continue
            scenes = p1_12 if p == 1 else tpdb_get_page(slug, p, PER_PAGE, delay=0.35)[1]
            if scenes:
                pages[p] = [scene_to_entry(s, base_url) for s in scenes]
                fetched_pages += 1
                fetched_videos += len(scenes)

    if skipped_pages:
        print(f"[{site_key}] Skipped {skipped_pages} page(s) already in {db_path.name}.", flush=True)

    if fetched_videos == 0 and skipped_pages > 0:
        print(f"[{site_key}] All requested page(s) already in {db_path.name} — nothing to scrape.", flush=True)
        return 0

    if fetched_videos == 0:
        print(f"ERROR [{site_key}]: {'; '.join(errors) or 'nothing was read'}", file=sys.stderr)
        return 1

    save_pages(db_path, base_url, pages)
    elapsed = time.monotonic() - t0
    total_saved = sum(len(v) for v in pages.values())
    print(
        f"[{site_key}] Done in {elapsed:.1f}s: read {fetched_pages} new page(s) ({fetched_videos} videos), "
        f"skipped {skipped_pages} existing; saved {len(pages)} page(s), {total_saved} total videos to {db_path.name}",
        flush=True,
    )
    if push:
        push_to_github(db_path, db_path.name, f"Update {db_path.name} ({len(pages)} pages, {total_saved} videos)")
    if errors:
        print(f"::warning::[{site_key}] {len(errors)} page(s) failed ({errors[0]}). Progress saved.")
    return 0


def resolve_sites(site_arg: str) -> list[str]:
    raw = (site_arg or "all").strip().lower()
    if raw == "all":
        return list(SITES.keys())
    selected = []
    for part in raw.split(","):
        k = re.sub(r"[^a-z0-9]+", "", part.strip().lower())
        if k in SITES and k not in selected:
            selected.append(k)
        elif k:
            raise SystemExit(f"Unknown site '{part.strip()}'. Valid: all, {', '.join(SITES.keys())}")
    return selected or list(SITES.keys())


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Scrape all 7 Nubiles Network sites into <site>.json")
    ap.add_argument(
        "--site",
        default="all",
        help="all, or one/comma-separated: nubilefilms, nubilesporn, momsteachsex, girlsonlyporn, nfbusty, hotcrazymess, thatsitcomshow",
    )
    ap.add_argument("--full", action="store_true", help="scrape all missing pages (1..last)")
    ap.add_argument("--start-page", default="", help='first page number or "last"')
    ap.add_argument("--end-page", default="", help='last page number or "last"')
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel threads (default 6)")
    ap.add_argument("--force", action="store_true", help="re-scrape pages even if already saved")
    ap.add_argument("--push", action="store_true", help="auto-push updated <site>.json to GitHub (dokkarrr/adultinfo)")
    a = ap.parse_args()

    sites = resolve_sites(a.site)
    exit_code = 0
    for sk in sites:
        rc = run_site(sk, a.full, a.start_page.strip(), a.end_page.strip(), a.workers, a.force, a.push)
        exit_code = max(exit_code, rc)
    raise SystemExit(exit_code)
