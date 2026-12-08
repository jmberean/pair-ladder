"""W2 Audit Part 7: Dec 6-8 recorded US books+trades moneyness check and 81211 venue check wait."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from census.us_sides import infer_sides  # noqa: E402
from strategy.live import kpi  # noqa: E402

LIVE_DIR = ROOT / "data" / "live_us" / "live"
US_BTC5M = ROOT / "data" / "us" / "btc-5m"


def read_cols(files: list[Path], cols: list[str]) -> pl.DataFrame:
    dfs = []
    for f in files:
        sc = pl.read_parquet_schema(f)
        keep = [c for c in cols if c in sc]
        if keep:
            dfs.append(pl.read_parquet(f, columns=keep))
    return pl.concat(dfs, how="diagonal_relaxed")


def main() -> None:
    print("=== 1. 81211 'venue checks wait' REASON BREAKDOWN ===")
    c = Counter()
    for p in sorted(LIVE_DIR.glob("decisions_*.jsonl")):
        rows = []
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("run") == "20261208T052827Z-81211":
                        rows.append(r)
        rows.sort(key=lambda x: x["t"])
        for a, b in zip(rows, rows[1:], strict=False):
            if a.get("key") == "venue checks wait":
                c[str(a.get("reason"))] += min(b["t"] - a["t"], 5.0)
    for k, v in c.most_common(15):
        print(f"  {k:70s}: {v:.1f} s")

    print("\n=== 2. DEC 6-8 RECORDED US BOOKS & TRADES: MONEYNESS BUCKETS ===")
    mkt_files = [
        p for d in ("date=2026-12-06", "date=2026-12-07", "date=2026-12-08")
        for p in sorted((US_BTC5M / "markets" / d).glob("*.parquet"))
    ]
    mkts = (
        read_cols(mkt_files, ["slug", "up_won", "window_start", "window_end"])
        .filter(pl.col("up_won").is_not_null())
        .unique("slug")
    )
    print(f"  Settled markets Dec 6-8: {mkts.height}")

    tr_files = [
        p for d in ("date=2026-12-06", "date=2026-12-07", "date=2026-12-08")
        for p in sorted((US_BTC5M / "trades" / d).glob("*.parquet"))
    ]
    bk_files = [
        p for d in ("date=2026-12-06", "date=2026-12-07", "date=2026-12-08")
        for p in sorted((US_BTC5M / "books" / d).glob("*.parquet"))
    ]
    print(f"  Trade files: {len(tr_files)}, Book files: {len(bk_files)}")

    bk = (
        read_cols(bk_files, ["slug", "server_ms", "best_bid", "best_ask"])
        .filter(pl.col("server_ms").is_not_null())
        .with_columns(mid=(pl.col("best_bid") + pl.col("best_ask")) / 2.0)
        .sort("slug", "server_ms")
    )
    bk_win = bk.join(mkts, on="slug", how="inner").filter(
        (pl.col("server_ms") >= pl.col("window_start") * 1000)
        & (pl.col("server_ms") < pl.col("window_end") * 1000)
    ).with_columns(
        dt_ms=(pl.col("server_ms").shift(-1).over("slug") - pl.col("server_ms")).clip(0, 5000)
    ).filter(pl.col("dt_ms").is_not_null())
    bk_time = bk_win.with_columns(
        bucket=pl.when(pl.col("mid").is_null()).then(pl.lit("one_sided"))
        .when((pl.col("mid") - 0.5).abs() < 0.20).then(pl.lit("[0.00, 0.20)"))
        .when((pl.col("mid") - 0.5).abs() <= 0.40).then(pl.lit("[0.20, 0.40]"))
        .otherwise(pl.lit("(0.40, 0.50]"))
    ).group_by("bucket").agg(sec=pl.col("dt_ms").sum() / 1000.0, n_wins=pl.col("slug").n_unique())
    tot_s = bk_time["sec"].sum()
    print(f"\n  Recorded book time distribution (total {tot_s:.0f} s across Dec 6-8):")
    for row in bk_time.sort("bucket").iter_rows(named=True):
        print(f"    {row['bucket']:16s}: {row['sec']:8.1f} s ({row['sec']/tot_s*100:5.1f}%), wins={row['n_wins']}")

    # 2a: Stream-sided prints joined to recorded books (Dec 6-8)
    tr = read_cols(tr_files, ["slug", "price", "qty", "taker_buys_up", "trade_ms", "trade_ns"]).filter(
        pl.col("taker_buys_up").is_not_null()
    )
    tr = tr.join(mkts, on="slug", how="inner").with_columns(
        ms=pl.coalesce(pl.col("trade_ns") // 1_000_000, pl.col("trade_ms")),
    ).filter(
        (pl.col("ms") >= pl.col("window_start") * 1000) & (pl.col("ms") < pl.col("window_end") * 1000)
    ).sort("ms")
    bk_s = bk.sort("server_ms")
    tr_j = tr.join_asof(
        bk_s.select("slug", "server_ms", "mid"),
        left_on="ms", right_on="server_ms", by="slug", strategy="backward",
        tolerance=2000, check_sortedness=False,
    ).filter(pl.col("mid").is_not_null())
    tr_j = tr_j.with_columns(
        up=pl.col("up_won").cast(pl.Float64),
        m=(pl.col("mid") - 0.5).abs(),
    ).with_columns(
        edge_c=pl.when(pl.col("taker_buys_up")).then((pl.col("price") - pl.col("up")) * 100.0)
        .otherwise((pl.col("up") - pl.col("price")) * 100.0),
        bucket=pl.when(pl.col("m") < 0.20).then(pl.lit("[0.00, 0.20)"))
        .when(pl.col("m") <= 0.40).then(pl.lit("[0.20, 0.40]"))
        .otherwise(pl.lit("(0.40, 0.50]")),
    )
    print(f"\n  Stream-sided maker settlement edge by moneyness (Dec 6-8, ALL makers, n_fills={tr_j.height}):")
    for bname in ("[0.00, 0.20)", "[0.20, 0.40]", "(0.40, 0.50]"):
        sub = tr_j.filter(pl.col("bucket") == bname)
        by_w = sub.group_by("slug").agg(num=(pl.col("edge_c") * pl.col("qty")).sum(), den=pl.col("qty").sum())
        ci = kpi.ratio_ci([(r["slug"], r["num"], r["den"]) for r in by_w.iter_rows(named=True)])
        print(f"    {bname:16s}: fills={sub.height:6d} qty={ci['den']:9.1f} | settle {ci['value']:+.2f}c [{ci['lo']:+.2f}, {ci['hi']:+.2f}] (n_w={ci['n_clusters']})")

    # 2b: Quote-rule / stream-sided ALL T&S fills on Dec 6-7 where recorded book <= 2s exists
    tns_files = [
        p for d in ("date=2026-12-06", "date=2026-12-07")
        for p in sorted((US_BTC5M / "tns" / d).glob("*.parquet"))
    ]
    if tns_files:
        tns = pl.concat([pl.read_parquet(f) for f in tns_files], how="diagonal_relaxed").join(
            mkts.select("slug"), on="slug", how="inner"
        )
        tr_all = read_cols(
            [p for d in ("date=2026-12-06", "date=2026-12-07") for p in sorted((US_BTC5M / "trades" / d).glob("*.parquet"))],
            ["slug", "price", "qty", "taker_buys_up", "trade_ms", "trade_ns", "maker_action", "taker_action"],
        ).filter(pl.col("taker_buys_up").is_not_null())
        sided = infer_sides(tns, tr_all, bk).filter(
            pl.col("side_source").is_in(["stream", "quote"]) & pl.col("taker_buys_up").is_not_null()
        ).with_columns(ms=pl.col("ts_ns") // 1_000_000).sort("ms")
        sided_j = sided.join_asof(
            bk_s.select("slug", "server_ms", "mid"),
            left_on="ms", right_on="server_ms", by="slug", strategy="backward",
            tolerance=2000, check_sortedness=False,
        ).filter(pl.col("mid").is_not_null()).join(mkts.select("slug", "up_won"), on="slug", how="inner")
        sided_j = sided_j.with_columns(
            up=pl.col("up_won").cast(pl.Float64),
            m=(pl.col("mid") - 0.5).abs(),
        ).with_columns(
            edge_c=pl.when(pl.col("taker_buys_up")).then((pl.col("price") - pl.col("up")) * 100.0)
            .otherwise((pl.col("up") - pl.col("price")) * 100.0),
            bucket=pl.when(pl.col("m") < 0.20).then(pl.lit("[0.00, 0.20)"))
            .when(pl.col("m") <= 0.40).then(pl.lit("[0.20, 0.40]"))
            .otherwise(pl.lit("(0.40, 0.50]")),
        )
        print(f"\n  ALL T&S fills with stream/quote side (Dec 6-7, ALL makers, n_fills={sided_j.height}):")
        for bname in ("[0.00, 0.20)", "[0.20, 0.40]", "(0.40, 0.50]"):
            sub = sided_j.filter(pl.col("bucket") == bname)
            by_w = sub.group_by("slug").agg(num=(pl.col("edge_c") * pl.col("qty")).sum(), den=pl.col("qty").sum())
            ci = kpi.ratio_ci([(r["slug"], r["num"], r["den"]) for r in by_w.iter_rows(named=True)])
            print(f"    {bname:16s}: fills={sub.height:6d} qty={ci['den']:11.1f} | settle {ci['value']:+.2f}c [{ci['lo']:+.2f}, {ci['hi']:+.2f}] (n_w={ci['n_clusters']})")


if __name__ == "__main__":
    main()
