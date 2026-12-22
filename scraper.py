"""
Collects listing metadata into videos.json.

First run (or --full) reads every page. Later runs stop once they reach
videos that are already saved.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

BASE_URL = "https://www.naughtyamerica.com/new-porn-videos"
DB = Path(__file__).with_name("videos.json")
WORKERS = 4      # pages fetched at once
PAUSE = 0.5      # seconds between batches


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


async def fetch(session, page: int):
    url = BASE_URL if page == 1 else f"{BASE_URL}?page={page}"
    for attempt in range(3):
        try:
            resp = await session.get(url, timeout=30)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                if parse_scenes(soup):
                    return soup
                error = "no video cards"
            else:
                error = f"HTTP {resp.status_code}"
                if resp.status_code in (403, 429):  # blocked: do not retry
                    break
        except Exception as exc:
            error = str(exc)
        await asyncio.sleep(2 * (attempt + 1))
    raise RuntimeError(f"page {page}: {error}")


def page_url(page: int) -> str:
    return f"{BASE_URL}?page={page}#feedTop"


NO_LABEL = "video no of this page {} /total video no of total videos"
NO_PREFIX = "video no of this page "
SITE_LABEL = "total video no of entire site"


def entry(video: dict) -> list:
    details = [html.unescape(video["video_title"]), ", ".join(video["models"]),
               video["date"], video["runtime"]]
    return [
        ("video url", video["scene_url"]),
        ("video title, model name, date runtitme", " | ".join(d for d in details if d)),
        ("main video thumnail url", video["image_url"]),
    ]


def load() -> dict:
    """Read videos.json as {url: (position on the site, fields)}.

    Each page object repeats its keys, so it is read as a list of pairs.
    """
    if not DB.exists():
        return {}
    data = json.loads(DB.read_text(encoding="utf-8"), object_pairs_hook=list)
    pages = []
    for block in data:
        if isinstance(block, list) and block and block[0][0].startswith("page no "):
            pages.append((int(block[0][0].split()[-1]), block[1:]))
    if not pages:
        return {}   # empty, or a file from an older format
    # The site shows 24 per page; the last page alone can show fewer
    per_page = max([24] + [int(v.split("/")[1]) for _, pairs in pages
                           for k, v in pairs if k.startswith(NO_PREFIX)])
    records = {}
    for page, pairs in pages:
        for i, (label, value) in enumerate(pairs):
            if label.startswith(NO_PREFIX):
                on_page = int(value.split("/")[0])
                fields = [p for p in pairs[i + 1:i + 5] if p[0] != SITE_LABEL][:3]
                records[fields[0][1]] = ((page - 1) * per_page + on_page, fields)
    return records


def line(key: str, value: str) -> str:
    return f" {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"


def save(new: dict, old: dict, shift: int, total: int, per_page: int) -> None:
    # New uploads push saved videos down by "shift" places
    merged = {url: (no + shift, f) for url, (no, f) in old.items()}
    merged.update(new)
    pages: dict = {}
    for no, fields in sorted(merged.values(), key=lambda r: r[0]):
        page, on_page = divmod(no - 1, per_page)
        pages.setdefault(page + 1, []).append((on_page + 1, no, fields))

    blocks = []
    for page in sorted(pages):
        count = min(per_page, total - (page - 1) * per_page)
        videos = []
        for on_page, no, fields in pages[page]:
            pairs = [(NO_LABEL.format(on_page), f"{on_page}/{count}"),
                     (SITE_LABEL, f"{no}/{total}"), *fields]
            videos.append(",\n".join(line(k, v) for k, v in pairs))
        head = line(f"page no {page}", page_url(page))
        blocks.append("{\n" + head + ",\n\n" + ",\n\n".join(videos) + "\n}")

    tmp = DB.with_suffix(".tmp")
    tmp.write_text("[\n" + ",\n\n".join(blocks) + "\n]\n", encoding="utf-8")
    os.replace(tmp, DB)
    print(f"{len(merged) - len(old)} new, {len(merged)}/{total} saved")


async def run(full: bool, start: str = "", end: str = "") -> int:
    old = load()
    ranged = bool(start or end)
    full = full or ranged or not old   # a range reads every page in it
    new: dict = {}

    total = total_pages = per_page = shift = 0

    def add(soup, page: int) -> bool:
        """Store a page's videos; return True if all were already saved."""
        items = parse_scenes(soup)
        for i, video in enumerate(items, 1):
            no = (page - 1) * per_page + i
            new[video["scene_url"]] = (no, entry(video))
        return all(v["scene_url"] in old for v in items)

    try:
        async with AsyncSession(impersonate="chrome") as session:
            first = await fetch(session, 1)
            total_pages = get_last_page(first)
            per_page = len(parse_scenes(first))
            final = first if total_pages == 1 else await fetch(session, total_pages)
            total = (total_pages - 1) * per_page + len(parse_scenes(final))

            def number(value: str, default: int) -> int:
                if not value:
                    return default
                return total_pages if value.lower() == "last" else int(value)

            page, last = number(start, 1), min(number(end, total_pages), total_pages)
            if not 1 <= page <= last:
                print(f"ERROR: bad range {page}-{last} (site has {total_pages} pages)",
                      file=sys.stderr)
                return 1
            print(f"Site has {total_pages} pages, {total} videos. Reading from {page} to {last}.")
            # Page 1 shows how far saved videos have moved since the last run
            for no, video in enumerate(parse_scenes(first), 1):
                if video["scene_url"] in old:
                    shift = no - old[video["scene_url"]][0]
                    break
            caught_up = False
            if page == 1:
                caught_up = add(first, 1)
                page = 2
            while page <= last and (full or not caught_up):
                batch = range(page, min(page + WORKERS, last + 1))
                results = await asyncio.gather(*(fetch(session, p) for p in batch),
                                               return_exceptions=True)
                errors = []
                for number_, result in zip(batch, results):
                    if isinstance(result, BaseException):
                        errors.append(str(result))
                    else:
                        caught_up = add(result, number_) or caught_up
                if errors:
                    raise RuntimeError("; ".join(errors))
                page = batch.stop
                print(f"Read up to page {page - 1} of {last}")
                await asyncio.sleep(PAUSE)
    except RuntimeError as err:
        print(f"ERROR: {err}. Incomplete run; rerun the same range, or use --full.", file=sys.stderr)
        return 1
    finally:
        if new:
            save(new, old, shift, total, per_page)
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="read every page")
    ap.add_argument("--start-page", default="", help='number or "last" (default 1)')
    ap.add_argument("--end-page", default="", help='number or "last" (default last)')
    a = ap.parse_args()
    raise SystemExit(asyncio.run(run(a.full, a.start_page.strip(), a.end_page.strip())))
