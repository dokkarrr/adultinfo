"""
Fast concurrent Vixen Media Group scraper -> <site>.json

Supports all 8 Vixen Media Group sites using their Next.js data endpoint
discovered in in.jsonl:
  https://www.<site>.com/_next/data/<buildId>/videos.json?page=<N>

Sites:
  1. vixen       -> https://www.vixen.com/videos       -> vixen.json
  2. blacked     -> https://www.blacked.com/videos     -> blacked.json
  3. blackedraw  -> https://www.blackedraw.com/videos  -> blackedraw.json
  4. tushy       -> https://www.tushy.com/videos       -> tushy.json
  5. tushyraw    -> https://www.tushyraw.com/videos    -> tushyraw.json
  6. deeper      -> https://www.deeper.com/videos      -> deeper.json
  7. slayed      -> https://www.slayed.com/videos      -> slayed.json
  8. milfy       -> https://www.milfy.com/videos       -> milfy.json
  9. wifey       -> https://www.wifey.com/videos       -> wifey.json

Saves each site in the exact same structure as naughtyamerica.json.
Skips pages already saved in <site>.json by default (pass --force to re-scrape).
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import itertools
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

SITES: dict[str, tuple[str, str, str]] = {
    "vixen": ("Vixen", "https://www.vixen.com", "Cp8fNsieRdJx4oM24DfKY"),
    "blacked": ("Blacked", "https://www.blacked.com", "MkzUeKWY2F4TRuYoGoVSe"),
    "blackedraw": ("Blacked Raw", "https://www.blackedraw.com", "km2Dm_0tkZbvz7DNg7j4z"),
    "tushy": ("Tushy", "https://www.tushy.com", "VAzTOsz6kFlwfB89Wc8N9"),
    "tushyraw": ("Tushy Raw", "https://www.tushyraw.com", "wJeBsTCV8iMjqt24tm82L"),
    "deeper": ("Deeper", "https://www.deeper.com", "6rUA9PGYNZBRrazRwxEfH"),
    "slayed": ("Slayed", "https://www.slayed.com", "1xduAq6J8zfc_7uE78S79"),
    "milfy": ("MILFY", "https://www.milfy.com", "mqY8GhheH_9RwuOr7l8MF"),
    "wifey": ("WIFEY", "https://www.wifey.com", "XCWHhPHB3MUahO_wWuKpD"),
}

HERE = Path(__file__).parent
GITHUB_REPO = "dokkarrr/adultinfo"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
DEFAULT_PER_PAGE = 12
DEFAULT_WORKERS = 8
COOLDOWNS = (5, 15, 45)
TIME_LIMIT = 40 * 60
CHECKPOINT_EVERY = 25

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LABEL = "video no of this page {} /total video no of total videos /entire site no "
PREFIX = "video no of this page "
FIELD_NAMES = (
    "video url",
    "video title, model name, date runtitme",
    "main video thumnail url",
)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_THREAD_LOCAL = threading.local()


def load_proxies(raw: str) -> list[str]:
    """One proxy URL per line: socks4://, socks5h:// or http:// ([user:password@]host:port)"""
    proxies = []
    for item in re.split(r"[\s,]+", raw.strip()):
        if not item:
            continue
        if not re.match(r"^(socks4|socks5h|http)://([^@/]+@)?[^:@/]+:\d+$", item):
            raise SystemExit("Bad proxy entry; expected scheme://[user:password@]host:port")
        proxies.append(item)
    return proxies


DEFAULT_PROXIES = """
socks4://202.5.50.214:1080
socks4://103.81.175.210:1080
socks5h://202.4.101.249:9090
socks5h://101.2.166.41:1080
socks5h://61.247.178.146:1080
socks5h://103.118.85.146:1080
http://103.174.23.81:8092
http://144.79.38.80:8080
"""
PROXIES = load_proxies(os.environ.get("PROXIES") or DEFAULT_PROXIES)
if cffi_requests is None and any(p.startswith("socks") for p in PROXIES):
    raise SystemExit("SOCKS proxies need curl_cffi: pip install curl_cffi")
_PROXY_COUNTER = itertools.count()
DIRECT_PREFIXES = ("https://www.vixen.com/",)  # fetched from the runner's own IP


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


def pick_thumbnail(images_obj: dict | None) -> str:
    if not isinstance(images_obj, dict):
        return ""
    listing = images_obj.get("listing")
    if not isinstance(listing, list) or not listing:
        return ""
    chosen = None
    for img in listing:
        if not isinstance(img, dict):
            continue
        w = img.get("width") or 0
        h = img.get("height") or 0
        src = str(img.get("src") or "")
        if "mainLandscape" in src or w > h:
            chosen = img
            break
    if chosen is None:
        chosen = listing[0] if isinstance(listing[0], dict) else {}

    webp = chosen.get("webp") if isinstance(chosen.get("webp"), dict) else {}
    if webp.get("src"):
        return str(webp["src"])
    if chosen.get("src"):
        return str(chosen["src"])
    highdpi = chosen.get("highdpi") if isinstance(chosen.get("highdpi"), dict) else {}
    return str(highdpi.get("double") or "")


def parse_edges(page_props: dict, videos_url: str) -> list[dict]:
    edges = page_props.get("edges") or []
    results = []
    for edge in edges:
        node = edge.get("node") if isinstance(edge, dict) and "node" in edge else edge
        if not isinstance(node, dict):
            continue
        slug = (node.get("slug") or "").strip()
        if not slug:
            continue
        title = html.unescape((node.get("title") or "").strip())
        models = [
            (m.get("name") or "").strip()
            for m in (node.get("modelsSlugged") or [])
            if isinstance(m, dict) and (m.get("name") or "").strip()
        ]
        date_str = format_date(node.get("releaseDate") or "")
        runtime = (node.get("runLengthFormatted") or "").strip()
        thumb = pick_thumbnail(node.get("images"))
        results.append({
            "video_title": title,
            "models": models,
            "date": date_str,
            "runtime": runtime,
            "image_url": thumb,
            "scene_url": f"{videos_url}/{slug}",
        })
    return results


def entry(video: dict) -> list[tuple[str, str]]:
    details = [
        video["video_title"],
        ", ".join(video["models"]),
        video["date"],
        video["runtime"],
    ]
    return [
        ("video url", video["scene_url"]),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", video["image_url"]),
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


def save_pages(
    db_path: Path,
    videos_url: str,
    pages: dict[int, list[list[tuple[str, str]]]],
    per_page: int = DEFAULT_PER_PAGE,
) -> None:
    def line(key: str, value: str) -> str:
        return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"

    blocks = []
    for page, videos in sorted(pages.items()):
        if not videos:
            continue
        count = len(videos)
        parts = [line(f"page no {page}", f"{videos_url}?page={page}")]
        for on_page, fields in enumerate(videos, 1):
            entire_no = (page - 1) * per_page + on_page
            pairs = [(LABEL.format(page), f"{on_page}/{count}/{entire_no}"), *fields]
            parts.append(",\n".join(line(k, v) for k, v in pairs))
        blocks.append("{\n" + ",\n\n".join(parts) + "\n}")

    tmp = db_path.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, db_path)


def _get_once(url: str, referer: str, timeout: int, proxy: str | None) -> tuple[int, str, str]:
    if cffi_requests is not None:
        # One session per thread and proxy, so cookies never move between IPs.
        sessions = _THREAD_LOCAL.__dict__.setdefault("sessions", {})
        if proxy not in sessions:
            sessions[proxy] = cffi_requests.Session(impersonate="chrome")
        kwargs = {"proxies": {"http": proxy, "https": proxy}} if proxy else {}
        resp = sessions[proxy].get(url, timeout=timeout, headers={"Referer": referer}, **kwargs)
        return resp.status_code, resp.text, resp.headers.get("Retry-After", "")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Referer": referer,
        },
    )
    handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore"), resp.headers.get("Retry-After", "")
    except urllib.error.HTTPError as exc:
        return exc.code, "", exc.headers.get("Retry-After", "") if exc.headers else ""


def http_get_text(url: str, referer: str, timeout: int = 20) -> tuple[int, str, str]:
    """vixen.com goes direct; other sites use the proxies, with no direct fallback."""
    if not PROXIES or url.startswith(DIRECT_PREFIXES):
        return _get_once(url, referer, timeout, None)

    start = next(_PROXY_COUNTER)
    result = None
    error = ""
    for offset in range(len(PROXIES)):
        proxy = PROXIES[(start + offset) % len(PROXIES)]
        name = proxy.split("://", 1)[1].rsplit("@", 1)[-1]  # host:port only, never log credentials
        try:
            result = _get_once(url, referer, timeout, proxy)
        except Exception as exc:
            error = f"proxy {name}: {type(exc).__name__}"
            print(f"[proxy] {name} failed ({type(exc).__name__})", flush=True)
            continue
        if result[0] == 200:
            return result
        print(f"[proxy] {name} returned HTTP {result[0]}", flush=True)
    if result is not None:
        return result
    raise RuntimeError(f"all proxies failed; last was {error}")


def push_to_github(local_path: Path, repo_path: str, message: str) -> None:
    if not GITHUB_TOKEN:
        raise RuntimeError("--push needs the GITHUB_TOKEN environment variable")
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_path}"
    hdrs = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "vixen-scraper",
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


def get_build_info(base_url: str, fallback_build_id: str = "") -> tuple[str, int, int, list[dict]]:
    videos_url = f"{base_url}/videos"
    detected_bid = ""
    last_status = 0
    last_html = ""

    for probe_url in (videos_url, f"{base_url}/"):
        try:
            status, raw_html, _ = http_get_text(probe_url, referer=base_url, timeout=25)
        except Exception as exc:
            print(f"Probe {probe_url}: {exc}", flush=True)
            continue
        last_status, last_html = status, raw_html
        if status == 200 and raw_html:
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>([\s\S]*?)</script>', raw_html)
            if m:
                nd = json.loads(m.group(1))
                build_id = nd.get("buildId") or fallback_build_id
                pp = nd.get("props", {}).get("pageProps", {})
                page1_items = parse_edges(pp, videos_url)
                if build_id and page1_items:
                    page_size = int(pp.get("pageSize") or DEFAULT_PER_PAGE)
                    total_count = int(pp.get("totalCount") or 0)
                    total_pages = max(1, math.ceil(total_count / page_size)) if total_count else 1
                    return build_id, total_pages, page_size, page1_items
                if build_id:
                    detected_bid = build_id
            if not detected_bid:
                bm = (
                    re.search(r'"buildId"\s*:\s*"([^"]+)"', raw_html)
                    or re.search(r'/_next/static/([^/]+)/_buildManifest\.js', raw_html)
                )
                if bm:
                    detected_bid = bm.group(1)
            if detected_bid:
                break

    # Direct _next/data/<buildId>/videos.json fetch (works even when "/" was used for buildId)
    for bid in dict.fromkeys([b for b in (detected_bid, fallback_build_id) if b]):
        data_url = f"{base_url}/_next/data/{bid}/videos.json"
        d_status, d_body, _ = http_get_text(data_url, referer=videos_url, timeout=25)
        if d_status == 200 and d_body and d_body.lstrip().startswith("{"):
            data = json.loads(d_body)
            pp = data.get("pageProps") or {}
            page_size = int(pp.get("pageSize") or DEFAULT_PER_PAGE)
            total_count = int(pp.get("totalCount") or 0)
            total_pages = max(1, math.ceil(total_count / page_size)) if total_count else 1
            page1_items = parse_edges(pp, videos_url)
            if page1_items:
                return bid, total_pages, page_size, page1_items

    title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", last_html or "", re.I)
    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip()[:120] if title_m else "no title"
    raise RuntimeError(
        f"Could not load Vixen data on {videos_url} (HTML HTTP {last_status}, title={page_title!r}; "
        f"site may be serving a geo/age/bot gate to this runner IP)"
    )


def fetch_page(
    base_url: str,
    build_id: str,
    page: int,
    deadline: float,
    delay: float = 0.0,
) -> tuple[int, list[dict]]:
    videos_url = f"{base_url}/videos"
    url = (
        f"{base_url}/_next/data/{build_id}/videos.json"
        if page <= 1
        else f"{base_url}/_next/data/{build_id}/videos.json?page={page}"
    )
    error = "unknown error"
    for attempt, wait in enumerate((*COOLDOWNS, None)):
        if time.monotonic() > deadline:
            raise RuntimeError("time limit reached")
        if attempt == 0 and delay > 0:
            time.sleep(random.uniform(0, delay))
        try:
            status, body, retry_after = http_get_text(url, referer=videos_url, timeout=20)
            error = f"HTTP {status}"
            if status == 200 and body:
                data = json.loads(body)
                pp = data.get("pageProps") or {}
                items = parse_edges(pp, videos_url)
                if items:
                    return page, items
                error = "no video edges"
            if wait and retry_after.isdigit():
                wait = max(wait, int(retry_after))
        except Exception as exc:
            error = str(exc)
        if wait is None:
            break
        print(f"Page {page}: {error}. Retrying in {wait}s.", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"page {page}: {error}")


def run_site(
    site_key: str,
    full: bool = False,
    start: str = "",
    end: str = "",
    workers: int = DEFAULT_WORKERS,
    force: bool = False,
    push: bool = False,
) -> int:
    label, base_url, fallback_build_id = SITES[site_key]
    videos_url = f"{base_url}/videos"
    db_path = HERE / f"{site_key}.json"
    t0 = time.monotonic()
    deadline = t0 + TIME_LIMIT
    pages = load_pages(db_path)
    fetched_pages = 0
    fetched_videos = 0
    skipped_pages = 0
    errors: list[str] = []

    print(f"--- {label} ({site_key} -> {db_path.name}, workers={workers}, skip_existing={not force}) ---", flush=True)
    try:
        build_id, total_pages, per_page, page1_items = get_build_info(base_url, fallback_build_id)
    except Exception as exc:
        print(f"ERROR [{site_key}]: {exc}", file=sys.stderr)
        return 1

    print(f"{label}: buildId={build_id} | {total_pages} pages ({per_page}/page)", flush=True)

    def parse_bound(val: str, default: int) -> int:
        if not val:
            return default
        return total_pages if val.lower() == "last" else int(val)

    target_pages: list[int] = []
    if start or end:
        a = parse_bound(start, 1)
        b = min(parse_bound(end, total_pages), total_pages)
        if not 1 <= a <= b:
            print(f"ERROR [{site_key}]: bad range {a}-{b}", file=sys.stderr)
            return 1
        target_pages = list(range(a, b + 1))
    elif full:
        target_pages = list(range(1, total_pages + 1))
    else:
        target_pages = [1]

    if 1 in target_pages:
        target_pages = [p for p in target_pages if p != 1]
        if force or not pages.get(1):
            if page1_items:
                pages[1] = [entry(v) for v in page1_items]
                fetched_pages += 1
                fetched_videos += len(page1_items)
                print(f"[{site_key}] Read page 1 ({len(page1_items)} videos)", flush=True)
        else:
            skipped_pages += 1

    if not force and target_pages:
        before = len(target_pages)
        target_pages = [p for p in target_pages if not pages.get(p)]
        skipped_pages += before - len(target_pages)

    if skipped_pages:
        print(f"[{site_key}] Skipped {skipped_pages} page(s) already in {db_path.name}.", flush=True)

    if not target_pages and fetched_videos == 0 and skipped_pages > 0:
        print(f"[{site_key}] All requested page(s) already in {db_path.name} — nothing to scrape.", flush=True)
        return 0

    if target_pages:
        max_workers = max(1, min(workers, len(target_pages)))
        jitter = 0.2 if len(target_pages) > 4 else 0.0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(fetch_page, base_url, build_id, p, deadline, jitter): p for p in target_pages}
            for fut in concurrent.futures.as_completed(futs):
                try:
                    page_no, items = fut.result()
                    pages[page_no] = [entry(v) for v in items]
                    fetched_pages += 1
                    fetched_videos += len(items)
                    print(f"[{site_key}] Read page {page_no} ({len(items)} videos)", flush=True)
                    if fetched_pages % CHECKPOINT_EVERY == 0:
                        save_pages(db_path, videos_url, pages, per_page)
                except Exception as exc:
                    errors.append(str(exc))
                    print(f"WARN [{site_key}]: {exc}", flush=True)

    if fetched_videos == 0:
        print(f"ERROR [{site_key}]: {'; '.join(errors) or 'nothing was read'}", file=sys.stderr)
        return 1

    save_pages(db_path, videos_url, pages, per_page)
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
    ap = argparse.ArgumentParser(
        description="Scrape Vixen Media Group (8 sites) into <site>.json in naughtyamerica.json format"
    )
    ap.add_argument(
        "--site",
        default="all",
        help="all, or one/comma-separated: vixen, blacked, blackedraw, tushy, tushyraw, deeper, slayed, milfy, wifey",
    )
    ap.add_argument("--full", action="store_true", help="scrape all missing pages (1..last)")
    ap.add_argument("--start-page", default="", help='first page number or "last"')
    ap.add_argument("--end-page", default="", help='last page number or "last"')
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="parallel threads (default 8)")
    ap.add_argument("--force", action="store_true", help="re-scrape pages even if already saved")
    ap.add_argument("--push", action="store_true", help="auto-push updated <site>.json to GitHub (dokkarrr/adultinfo)")
    a = ap.parse_args()

    if os.environ.get("GITHUB_ACTIONS") == "true" and not PROXIES:
        raise SystemExit("No proxies configured; refusing to scrape from the GitHub runner IP")

    sites = resolve_sites(a.site)
    exit_code = 0
    for sk in sites:
        rc = run_site(sk, a.full, a.start_page.strip(), a.end_page.strip(), a.workers, a.force, a.push)
        exit_code = max(exit_code, rc)
    raise SystemExit(exit_code)
