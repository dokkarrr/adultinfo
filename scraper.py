"""
Collects listing metadata into videos.json.

First run (or --full) reads every page. Later runs stop once they reach
videos that are already saved.
"""

from __future__ import annotations

import argparse
import asyncio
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


def page_url(page: int) -> str:
    return f"{BASE_URL}?page={page}#feedTop"


NO_PAGE = "video no of this page"
NO_TOTAL = "total video no of total videos"


def entry(video: dict) -> dict:
    details = [video["video_title"], ", ".join(video["models"]),
               video["date"], video["runtime"]]
    return {
        "video url": video["scene_url"],
        "video title, model name, date runtime": " | ".join(d for d in details if d),
        "main video thumbnail url": video["image_url"],
    }


def load() -> dict:
    """Read videos.json as {url: (distance from oldest video, details)}."""
    if not DB.exists():
        return {}
    records = {}
    for item in json.loads(DB.read_text(encoding="utf-8")):
        if not isinstance(item, dict) or NO_TOTAL not in item:
            continue   # page links, or a file from an older format
        no, total = map(int, item.pop(NO_TOTAL).split("/"))
        item.pop(NO_PAGE)
        records[item["video url"]] = (total - no, item)
    return records


def write_text(pages: dict) -> None:
    """Write videos.txt: page link, its videos, then the page link again."""
    blocks = []
    for page in sorted(pages):
        videos = "\n\n".join(
            f"video no of this page {v[NO_PAGE]} /total video no of total videos  : {v[NO_TOTAL]}\n"
            f"video url: {v['video url']}\n"
            f"video title, model name, date runtitme: "
            f"{v['video title, model name, date runtime'].replace(' | ', ', ')}\n"
            f"main video thumnail url: {v['main video thumbnail url']}"
            for v in pages[page])
        blocks.append(f"{page_url(page)}\n{videos}\n{page_url(page)}")
    DB.with_suffix(".txt").write_text("\n\n\n".join(blocks) + "\n", encoding="utf-8")


def save(new: dict, old: dict, total: int, per_page: int) -> None:
    merged = {**old, **new}
    pages: dict = {}
    # Counting from the oldest video keeps numbers right when new ones are added
    for from_oldest, v in sorted(merged.values(), key=lambda r: -r[0]):
        no = total - from_oldest
        page, on_page = divmod(no - 1, per_page)
        pages.setdefault(page + 1, []).append(
            {NO_PAGE: on_page + 1, NO_TOTAL: f"{no}/{total}", **v})
    data: list = []
    for page in sorted(pages):
        data += [page_url(page), *pages[page], page_url(page)]
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DB)
    write_text(pages)
    print(f"{len(merged) - len(old)} new, {len(merged)}/{total} saved")


async def run(full: bool, start: str = "", end: str = "") -> int:
    old = load()
    ranged = bool(start or end)
    full = full or ranged or not old   # a range reads every page in it
    new: dict = {}

    total = total_pages = per_page = 0

    def add(soup, page: int) -> bool:
        """Store a page's videos; return True if all were already saved."""
        items = parse_scenes(soup)
        for i, video in enumerate(items, 1):
            no = (page - 1) * per_page + i
            new[video["scene_url"]] = (total - no, entry(video))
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
            save(new, old, total, per_page)
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="read every page")
    ap.add_argument("--start-page", default="", help='number or "last" (default 1)')
    ap.add_argument("--end-page", default="", help='number or "last" (default last)')
    a = ap.parse_args()
    raise SystemExit(asyncio.run(run(a.full, a.start_page.strip(), a.end_page.strip())))
