"""Maker-wallet split over long ranges, one day at a time (bounded memory).

Pass 1 ranks maker wallets by shares over the whole regime. Pass 2 builds per-window
P&L and shares in the E2 target buckets for the top wallets and the rest. The window
stays the statistical unit, so the result matches the in-memory wallet_split.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import polars as pl

from census.maker_census import (
    CensusParams,
    WalletSplit,
    maker_fills,
    taker_fills,
    target_filter,
)
from census.stats import ratio_stat
from config.loader import Product

Loader = Callable[[str, int, int], pl.DataFrame]


def day_ranges(start: int, end: int) -> list[tuple[int, int]]:
    out, lo = [], start
    while lo < end:
        hi = min(end, (lo // 86400 + 1) * 86400)
        out.append((lo, hi))
        lo = hi
    return out


def wallet_split_chunked(load: Loader, markets: pl.DataFrame, product: Product,
                         p: CensusParams, rng: np.random.Generator
                         ) -> tuple[WalletSplit, float]:
    """markets: prepared (regime column) markets of ONE regime.
    Returns the split and the maker-minus-taker P&L reconciliation."""
    windows = markets["window_start"].to_numpy()
    lo, hi = int(windows.min()), int(windows.max()) + 1
    chunks = day_ranges(lo, hi)

    def frames(a: int, b: int):
        mk = markets.filter(pl.col("window_start").is_between(a, b - 1))
        if not mk.height:
            return None
        tk = load("trades_taker", a, b)
        al = load("trades_all", a, b)
        return mk, tk, al

    totals: list[pl.DataFrame] = []
    recon = 0.0
    for a, b in chunks:
        f = frames(a, b)
        if f is None:
            continue
        mk, tk, al = f
        mf = maker_fills(mk, al, tk, product, p)
        recon += float(mf["maker_pnl"].sum() - taker_fills(mk, tk, product, p)["maker_pnl"].sum())
        totals.append(mf.group_by("proxy_wallet").agg(S=pl.col("size").sum(),
                                                      P=pl.col("maker_pnl").sum()))
    by_w = (pl.concat(totals).group_by("proxy_wallet").agg(pl.col("S").sum(), pl.col("P").sum())
            .sort("S", descending=True))
    top_df = by_w.head(p.top_wallets)
    top_ids = top_df["proxy_wallet"].to_list()
    top = [(w, s, 100 * pnl / s) for w, s, pnl in top_df.select("proxy_wallet", "S", "P")
           .iter_rows()]

    per_window: list[pl.DataFrame] = []
    for a, b in chunks:
        f = frames(a, b)
        if f is None:
            continue
        mk, tk, al = f
        tgt = maker_fills(mk, al, tk, product, p).filter(target_filter(product, p))
        per_window.append(tgt.group_by("window_start", top=pl.col("proxy_wallet")
                                       .is_in(top_ids))
                          .agg(P=pl.col("maker_pnl").sum(), S=pl.col("size").sum()))
    pw = pl.concat(per_window)

    def stat(is_top: bool):
        g = pw.filter(pl.col("top") == is_top)
        full = pl.DataFrame({"window_start": windows}).join(g, on="window_start", how="left")
        full = full.fill_null(0.0)
        return ratio_stat(full["P"].to_numpy(), full["S"].to_numpy(), reps=p.bootstrap_reps,
                          rng=rng)

    ts, rs = stat(True), stat(False)
    split = WalletSplit(top, ts, rs, by_w.height,
                        concentrated=bool(ts.edge_c > 0 and rs.edge_c <= 0))
    return split, recon
