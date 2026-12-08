"""Per-market metadata for the Dec 6 to 7 markets that matter, one gentle request at a time.

The public listing pages are sorted ascending by start date with no working order parameter,
so December markets sit behind hundreds of pages. Instead: pick the non-crypto slugs with the
most notional on the two full Time & Sales days (plus a small sample of hashed `crossd-` slugs)
and any crypto slug not already in data/us/<product>/markets, then GET
/v1/market/slug/<slug> (public, no key) for each. Crypto up/down windows are not fetched. Records go to data/scan/slug_meta/<slug>.json.

Limits: 1.2 s between requests, a 429 backs off 30 s and gives up after three tries.

Usage: uv run python scripts/instrument_scan/fetch_slugs.py [--top 250] [--crossd 10] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
FILLS = ROOT / "data" / "scan" / "tns_fills"
DATA = ROOT / "data" / "us"
SCAN = ROOT / "data" / "scan"
META = SCAN / "slug_meta"
URL = "https://gateway.polymarket.us/v1/market/slug/{slug}"
GAP_S = 1.2


def select(top: int, crossd: int, crypto_other: int) -> list[str]:
    """Non-crypto top slugs by notional, a crossd sample, and the top non-up/down crypto slugs
    (price-ladder families). Crypto up/down windows are NOT fetched: BTC outcomes come from
    data/us/<product>/markets and the other coins from final-print proxies (bucket_scan.py)."""
    f = pl.concat([pl.read_parquet(p) for p in sorted(FILLS.glob("*.parquet"))])
    by = f.group_by("slug").agg(pl.col("notional").sum()).sort("notional", descending=True)
    is_cpc = pl.col("slug").str.starts_with("cpc")
    is_cd = pl.col("slug").str.starts_with("crossd-")
    is_ud = pl.col("slug").str.contains("updown")
    nc = by.filter(~is_cpc & ~is_cd)["slug"].head(top).to_list()
    cd = by.filter(is_cd)["slug"].head(crossd).to_list()
    cx = by.filter(is_cpc & ~is_ud)["slug"].head(crypto_other).to_list()
    return sorted(set(nc + cd + cx))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=250)
    ap.add_argument("--crossd", type=int, default=10)
    ap.add_argument("--crypto-other", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    slugs = select(a.top, a.crossd, a.crypto_other)
    SCAN.mkdir(parents=True, exist_ok=True)
    (SCAN / "slug_list.txt").write_text("\n".join(slugs) + "\n")
    todo = [s for s in slugs if not (META / f"{s}.json").exists()]
    print(f"selected {len(slugs)} slugs, to fetch {len(todo)}")
    if a.dry_run:
        return
    META.mkdir(parents=True, exist_ok=True)
    ok = bad = 0
    with httpx.Client(timeout=30, headers={"User-Agent": "instrument-scan/0.1"}) as c:
        for s in todo:
            for attempt in range(3):
                r = c.get(URL.format(slug=s))
                if r.status_code == 429:
                    time.sleep(30)
                    continue
                break
            if r.status_code == 200:
                (META / f"{s}.json").write_bytes(r.content)
                ok += 1
            else:
                bad += 1
                (META / f"{s}.err").write_text(f"{r.status_code}\n")
            time.sleep(GAP_S)
    print(f"fetched ok {ok}, failed {bad}")


if __name__ == "__main__":
    main()
