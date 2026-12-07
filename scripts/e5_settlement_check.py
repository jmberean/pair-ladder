"""E5, definition check: K and the close against the venue's official settlement series.

Run from the repo root:
    uv run python scripts/e5_settlement_check.py [--start 2026-11-21T22:00] [--end 2026-12-06T22:00]

The public series GET /v1/asset-prices/history (bucket 1S, `from`/`to` in epoch seconds, up
to 3,600 candles a call, no key) is the rolling 60-print BRTI average. For every settled BTC
5m and 15m window with a start in [start, end):
  - K check: the stamped `price_to_beat` against the series close at windowStart - 1 s
  - close check: outcome implied by the series close at windowEnd - 1 s (Up if >= K, a tie
    pays Up) against the settled outcome; also at windowEnd, to test the alignment
  - candles with tickCount below 60 (an average over fewer prints) at either instant
Series candles are cached per hour under data/us/asset_prices/btc/.
"""
import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import httpx
import polars as pl

from recorder.us_settle import load_markets

URL = "https://gateway.polymarket.us/v1/asset-prices/history"
CACHE = Path("data/us/asset_prices/btc")


def ts(s: str) -> int:
    return int(datetime.fromisoformat(s + "+00:00").timestamp())


def hour(client: httpx.Client, h0: int) -> pl.DataFrame:
    """Candles for [h0, h0 + 3600), from cache or the API."""
    p = CACHE / f"{h0}.parquet"
    if p.exists():
        return pl.read_parquet(p)
    for attempt in range(3):
        r = client.get(URL, params={"assets": "crypto:btc", "bucket": "ASSET_PRICE_BUCKET_1S",
                                    "from": str(h0), "to": str(h0 + 3599)})
        if r.status_code == 200:
            break
        time.sleep(2 * (attempt + 1))
    r.raise_for_status()
    rows = [(int(c["timestamp"]), float(c["close"]), int(c.get("tickCount", 0)))
            for s in r.json().get("series", []) for c in s.get("candles", [])]
    df = pl.DataFrame(rows, schema=["t", "close", "ticks"], orient="row")
    if h0 + 3600 < time.time() - 120:          # cache only complete hours
        CACHE.mkdir(parents=True, exist_ok=True)
        df.write_parquet(p)
    time.sleep(0.5)
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-11-21T22:00")
    ap.add_argument("--end", default="2026-12-06T22:00")
    a = ap.parse_args()
    start, end = ts(a.start), ts(a.end)

    mk = pl.concat([load_markets(Path("data"), p).select(
        "product", "window_start", "window_end", "up_won", "price_to_beat")
        for p in ("btc-5m", "btc-15m")]).filter(
        pl.col("window_start").is_between(start, end - 1) & pl.col("up_won").is_not_null())

    lo, hi = (start - 60) // 3600 * 3600, (int(mk["window_end"].max()) // 3600 + 1) * 3600
    with httpx.Client(timeout=20, headers={"User-Agent": "pair-ladder/0.1 (research)"}) as c:
        series = pl.concat([hour(c, h) for h in range(lo, hi, 3600)]).unique("t").sort("t")
    s = series.rename({"t": "t", "close": "v", "ticks": "n"})

    def at(col: str, offset: int, name: str) -> pl.DataFrame:
        return mk.with_columns(t=pl.col(col) + offset).join(
            s.rename({"v": name, "n": f"{name}_n"}), on="t", how="left").drop("t")

    df = at("window_start", -1, "k_series")
    df = df.join(at("window_end", -1, "c_series").select("product", "window_start", "c_series",
                                                          "c_series_n"),
                 on=["product", "window_start"])
    df = df.join(at("window_end", 0, "c_at_end").select("product", "window_start", "c_at_end"),
                 on=["product", "window_start"])
    df = df.with_columns(
        k_match=(pl.col("k_series") - pl.col("price_to_beat")).abs() < 0.005,
        up_pred=pl.col("c_series") >= pl.col("price_to_beat"),
        up_pred_end=pl.col("c_at_end") >= pl.col("price_to_beat"),
        margin=(pl.col("c_series") - pl.col("price_to_beat")).abs())

    print(f"series: {s.height:,} seconds, {s['t'].min()} to {s['t'].max()}; "
          f"candles with fewer than 60 prints: {s.filter(pl.col('n') < 60).height}")
    for prod in ("btc-5m", "btc-15m"):
        d = df.filter(pl.col("product") == prod)
        have = d.filter(pl.col("k_series").is_not_null() & pl.col("c_series").is_not_null())
        km = have.filter(pl.col("k_match")).height
        om = have.filter(pl.col("up_pred") == pl.col("up_won")).height
        oe = have.filter(pl.col("up_pred_end") == pl.col("up_won")).height
        print(f"\n== {prod}: {d.height} settled windows, {have.height} with series at both ends")
        print(f"  K = series at windowStart-1:   {km}/{have.height}")
        print(f"  outcome from series at End-1:  {om}/{have.height}")
        print(f"  outcome from series at End:    {oe}/{have.height}  (alignment check)")
        print(f"  windows within $0.50 of K at the close: "
              f"{have.filter(pl.col('margin') < 0.5).height}")
        short = have.filter((pl.col("k_series_n") < 60) | (pl.col("c_series_n") < 60)).height
        print(f"  windows whose K or close candle has fewer than 60 prints: {short}")
        bad = have.filter(~pl.col("k_match") | (pl.col("up_pred") != pl.col("up_won")))
        for r in bad.head(10).iter_rows(named=True):
            print("  MISMATCH", json.dumps({k: r[k] for k in (
                "window_start", "price_to_beat", "k_series", "c_series", "up_won",
                "k_series_n", "c_series_n")}))


if __name__ == "__main__":
    main()
