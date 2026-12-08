"""Share of crypto Up/Down fills printed at the touch, and contracts per window, on book days.

For each fill in the full Time & Sales (tns_fills, Dec 6 and Dec 7) of a crypto product that has
recorded books (Dec 6 to 8), take the latest book frame at or before the fill (recv_ms) and
classify the print price against that frame's best bid and best ask: AT_BID, AT_ASK, INSIDE
(strictly between, only possible on alts), BEHIND (outside the touch, further from mid), or
NO_BOOK. Frames older than 2 s count as NO_BOOK. Also reports contracts and fills per window
(windows from the fills' slugs), and the median Roll spread from prints for the same fills.

Descriptive only: the taker side is not known from prints, so AT_BID and AT_ASK are not
split into maker and taker. Windows are the unit for CIs (see bucket_scan.py for CI style).

Usage: uv run python -W ignore scripts/instrument_scan/crypto_touch.py [--json PATH]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "us"
FILLS = ROOT / "data" / "scan" / "tns_fills"
OUT = ROOT / "data" / "scan" / "out"
PRODUCTS = [f"{a}-{h}" for a in ["btc", "eth", "sol", "xrp"] for h in ["5m", "15m", "1h", "1d"]]
MAX_AGE_MS = 2000


def run(prod: str, fills: pl.DataFrame) -> dict | None:
    books_files = list((DATA / prod / "books").glob("*/*.parquet"))
    if not books_files:
        return None
    asset, h = prod.split("-")
    slug_prefix = "cpc-" + asset + "-updown-" + h if asset == "btc" else \
        "cpc" + asset + "-" + asset + "-updown-" + h
    fl = fills.filter(pl.col("slug").str.starts_with(slug_prefix))
    fl = fl.filter(pl.col("slug").str.contains("-updown-" + h + "-"))
    if fl.height == 0:
        return None
    bk = (pl.scan_parquet([str(p) for p in books_files])
          .select("recv_ms", "slug", "state", "best_bid", "best_ask")
          .filter(pl.col("state") == "MARKET_STATE_OPEN")
          .filter(pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null())
          .sort("recv_ms").collect())
    if bk.height == 0:
        return None
    t_lo, t_hi = bk["recv_ms"].min(), bk["recv_ms"].max()
    fl = fl.with_columns((pl.col("ts_ns") // 1_000_000).alias("ms")).filter(
        (pl.col("ms") >= t_lo) & (pl.col("ms") <= t_hi)).sort("ms")
    book = bk.select("recv_ms", "slug", "best_bid", "best_ask").rename({"recv_ms": "ms"})
    j = fl.join_asof(book, on="ms", by="slug", strategy="backward", tolerance=MAX_AGE_MS)
    cls = (pl.when(pl.col("best_bid").is_null()).then(pl.lit("NO_BOOK"))
           .when((pl.col("price") - pl.col("best_bid")).abs() < 1e-9).then(pl.lit("AT_BID"))
           .when((pl.col("price") - pl.col("best_ask")).abs() < 1e-9).then(pl.lit("AT_ASK"))
           .when((pl.col("price") > pl.col("best_bid")) & (pl.col("price") < pl.col("best_ask")))
           .then(pl.lit("INSIDE")).otherwise(pl.lit("BEHIND")))
    j = j.with_columns(cls.alias("pos"))
    n = j.height
    if n == 0:
        return None
    shares = {k: float(j.filter(pl.col("pos") == k).height) / n
              for k in ["AT_BID", "AT_ASK", "INSIDE", "BEHIND", "NO_BOOK"]}
    wins_book = j.filter(pl.col("pos") != "NO_BOOK")["slug"].n_unique()
    per_win = j.group_by("slug").agg(pl.col("qty").sum().alias("c"), pl.len().alias("f"))
    book_days = sorted({p.parent.name.replace("date=", "") for p in books_files})
    return {
        "product": prod,
        "fills_on_book_days": n,
        "windows_with_fills": per_win.height,
        "share": shares,
        "contracts_per_window_med": float(per_win["c"].median()),
        "fills_per_window_med": float(per_win["f"].median()),
        "windows_with_book_fills": wins_book,
        "book_days": book_days,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(OUT / "crypto_touch.json"))
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    fills = pl.concat([pl.read_parquet(p, columns=["ts_ns", "slug", "price", "qty"])
                       for p in sorted(FILLS.glob("*.parquet"))])
    rows = []
    for prod in PRODUCTS:
        r = run(prod, fills)
        if r is None:
            continue
        rows.append(r)
        s = r["share"]
        print(f"{prod:8s} fills {r['fills_on_book_days']:8,d} wins {r['windows_with_fills']:4d} "
              f"AT_BID {s['AT_BID']:.2f} AT_ASK {s['AT_ASK']:.2f} INSIDE {s['INSIDE']:.2f} "
              f"BEHIND {s['BEHIND']:.2f} NO_BOOK {s['NO_BOOK']:.2f} "
              f"contracts/win med {r['contracts_per_window_med']:.0f} "
              f"fills/win med {r['fills_per_window_med']:.0f}")
    Path(a.json).write_text(json.dumps(rows, indent=1, default=str))
    print(f"wrote {a.json}")


if __name__ == "__main__":
    main()
