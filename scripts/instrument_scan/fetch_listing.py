"""Fetch the public Polymarket US market listing once, gently, and cache each page.

GET https://gateway.polymarket.us/v1/markets?limit=200&offset=N (no key). One request per
1.2 s, pages saved as data/scan/listing/page_<offset>.json; existing pages are reused, so a
rerun only fetches what is missing. Stops at the first empty page (a short page is not the end). A 429 backs off 30 s and
gives up after three tries, so the shared IP is not hammered.

Usage: uv run python scripts/instrument_scan/fetch_listing.py [--max-pages 400]
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "scan" / "listing"
URL = "https://gateway.polymarket.us/v1/markets"
LIMIT = 200
GAP_S = 1.2


def fetch_page(client: httpx.Client, offset: int) -> list[dict]:
    path = OUT / f"page_{offset:06d}.json"
    if path.exists():
        return json.loads(path.read_text()).get("markets", [])
    for attempt in range(3):
        r = client.get(URL, params={"limit": LIMIT, "offset": offset})
        if r.status_code == 429:
            time.sleep(30)
            continue
        r.raise_for_status()
        path.write_bytes(r.content)
        time.sleep(GAP_S)
        return r.json().get("markets", [])
    raise RuntimeError(f"429 at offset {offset} after 3 tries; stopping")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-pages", type=int, default=400)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    n = 0
    with httpx.Client(timeout=30, headers={"User-Agent": "instrument-scan/0.1"}) as c:
        for i in range(a.max_pages):
            offset = i * LIMIT
            page = fetch_page(c, offset)
            n += len(page)
            if not page:  # a short page is not the end: the API has returned 199 mid-list
                break
    print(f"pages through offset {offset} ({i + 1} pages), markets {n:,}")


if __name__ == "__main__":
    main()
