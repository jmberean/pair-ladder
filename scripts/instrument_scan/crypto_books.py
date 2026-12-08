"""Quoted spread, touch depth and book activity for the 16 crypto Up/Down instruments.

Reads the recorded books (data/us/<asset>-<horizon>/books, days Dec 6 to 8; recorder frames
are one row per change or 1 s snapshot, see CLAUDE.md) and reports, per instrument, on open
frames with both sides present: median quoted spread in cents, share of frames at a 1-tick
spread, median best-bid and best-ask size in contracts, median two-level depth per side, and
the number of distinct windows. Windows are the unit for CIs; these are descriptive.

Usage: uv run python -W ignore scripts/instrument_scan/crypto_books.py [--json PATH]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "us"
OUT = ROOT / "data" / "scan" / "out"
PRODUCTS = [f"{a}-{h}" for a in ["btc", "eth", "sol", "xrp"] for h in ["5m", "15m", "1h", "1d"]]


def summarize(prod: str) -> dict | None:
    files = list((DATA / prod / "books").glob("*/*.parquet"))
    if not files:
        return None
    b = (pl.scan_parquet([str(p) for p in files])
         .select("recv_ms", "slug", "state", "best_bid", "best_ask", "bid_size", "ask_size",
                 "bid_sz", "ask_sz")
         .filter(pl.col("state") == "MARKET_STATE_OPEN")
         .filter(pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null())
         .with_columns(
             ((pl.col("best_ask") - pl.col("best_bid")) * 100).round(4).alias("spread_c"),
             (pl.col("bid_sz").list.get(0, null_on_oob=True)).alias("bid_l1"),
             (pl.col("ask_sz").list.get(0, null_on_oob=True)).alias("ask_l1"),
             (pl.col("bid_sz").list.get(0, null_on_oob=True) + pl.col("bid_sz").list.get(1, null_on_oob=True)).alias("bid_l2"),
             (pl.col("ask_sz").list.get(0, null_on_oob=True) + pl.col("ask_sz").list.get(1, null_on_oob=True)).alias("ask_l2"),
         )
         .collect())
    if b.height == 0:
        return None
    crossed = b.filter(pl.col("best_ask") <= pl.col("best_bid")).height
    days = sorted({p.parent.name for p in files})
    return {
        "product": prod,
        "days": ",".join(d.replace("date=", "") for d in days),
        "open_frames": b.height,
        "windows": b["slug"].n_unique(),
        "spread_c_med": float(b["spread_c"].median()),
        "share_spread_1tick": float((b["spread_c"] <= 1.0001).mean()),
        "share_spread_ge3c": float((b["spread_c"] >= 3).mean()),
        "bid_l1_med": float(b["bid_l1"].median()),
        "ask_l1_med": float(b["ask_l1"].median()),
        "bid_l2_med": float(b["bid_l2"].median()),
        "ask_l2_med": float(b["ask_l2"].median()),
        "crossed_frames": crossed,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(OUT / "crypto_books.json"))
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for prod in PRODUCTS:
        r = summarize(prod)
        if r:
            rows.append(r)
            print(f"{prod:8s} windows {r['windows']:4d} frames {r['open_frames']:8,d} "
                  f"spread_c med {r['spread_c_med']:.2f} 1tick {r['share_spread_1tick']:.2f} "
                  f">=3c {r['share_spread_ge3c']:.2f} touch bid/ask {r['bid_l1_med']:.0f}/"
                  f"{r['ask_l1_med']:.0f} 2-level {r['bid_l2_med']:.0f}/{r['ask_l2_med']:.0f} "
                  f"crossed {r['crossed_frames']}")
    Path(a.json).write_text(json.dumps(rows, indent=1))
    print(f"wrote {a.json}")


if __name__ == "__main__":
    main()
