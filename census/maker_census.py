"""Maker census on international public trades (plan_v2.md E2, E8; review section 0c.3).

Every fill has one taker and one maker, so maker gross P&L to resolution is minus the
taker's. Taker records give the bucket tables; maker records (all minus taker) give the
wallet split. The two totals must agree, which checks the maker/taker split.

International data is context for E2, not the gate: the gate runs on Polymarket US.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import polars as pl

from census.fills import fee_params, split_maker_records, with_outcome_pnl
from census.stats import MeanStat, RatioStat, mean_stat, ratio_stat
from config.loader import Product
from metadata.regime import RULE_FIELDS, changes, regime_id


@dataclass(frozen=True)
class CensusParams:
    moneyness_edges: tuple[float, ...]
    hour_block_h: int
    bootstrap_reps: int
    bootstrap_seed: int
    top_wallets: int
    target_max_abs_moneyness: float
    target_min_seconds_left: int
    stop_point_below_c: float
    stop_lower_at_or_below_c: float
    go_point_at_least_c: float
    go_lower_at_least_c: float

    @classmethod
    def from_config(cls, cfg: dict) -> CensusParams:
        c, e = cfg["census"], cfg["census"]["e2"]
        return cls(
            moneyness_edges=tuple(c["moneyness_edges"]),
            hour_block_h=int(c["hour_block_h"]),
            bootstrap_reps=int(c["bootstrap_reps"]),
            bootstrap_seed=int(c["bootstrap_seed"]),
            top_wallets=int(c["top_wallets"]),
            **{k: e[k] for k in (
                "target_max_abs_moneyness", "target_min_seconds_left", "stop_point_below_c",
                "stop_lower_at_or_below_c", "go_point_at_least_c", "go_lower_at_least_c")},
        )


# ---- bucketing ---------------------------------------------------------------------------


def _edge_labels(edges: tuple, fmt) -> list[str]:
    return [f"{fmt(a)}-{fmt(b)}" for a, b in zip(edges[:-1], edges[1:], strict=True)]


def time_bucket(product: Product) -> pl.Expr:
    e = product.time_edges
    sec = pl.col("sec")
    expr = pl.when(sec < e[0]).then(pl.lit("pre"))
    for lab, a, b in zip(_edge_labels(e, str), e[:-1], e[1:], strict=True):
        expr = expr.when((sec >= a) & (sec < b)).then(pl.lit(lab))
    return expr.otherwise(pl.lit("post"))


def time_bucket_order(product: Product) -> list[str]:
    return ["pre", *_edge_labels(product.time_edges, str), "post"]


def moneyness_bucket(edges: tuple[float, ...]) -> pl.Expr:
    m = (pl.col("p_up") - 0.5).abs()
    labels = _edge_labels(edges, lambda x: f"{x:.2f}") + [f"{edges[-1]:.2f}+"]
    expr = pl.when(m < edges[1]).then(pl.lit(labels[0]))
    for lab, a, b in zip(labels[1:-1], edges[1:-1], edges[2:], strict=True):
        expr = expr.when((m >= a) & (m < b)).then(pl.lit(lab))
    return expr.otherwise(pl.lit(labels[-1]))


def moneyness_order(edges: tuple[float, ...]) -> list[str]:
    return _edge_labels(edges, lambda x: f"{x:.2f}") + [f"{edges[-1]:.2f}+"]


def hour_block(h: int) -> pl.Expr:
    start = (pl.from_epoch("window_start", time_unit="s").dt.hour() // h) * h
    return pl.format("{}-{}", start.cast(pl.String).str.zfill(2),
                     (start + h).cast(pl.String).str.zfill(2))


# ---- core frames -------------------------------------------------------------------------


def prepare_markets(markets: pl.DataFrame) -> pl.DataFrame:
    rid = [regime_id(r) for r in markets.select(RULE_FIELDS).iter_rows(named=True)]
    return markets.with_columns(regime=pl.Series(rid, dtype=pl.String)).sort("window_start")


def taker_fills(markets: pl.DataFrame, taker: pl.DataFrame, product: Product,
                p: CensusParams) -> pl.DataFrame:
    """One row per taker fill with maker P&L (= minus taker P&L) and bucket labels."""
    df = with_outcome_pnl(taker, markets).join(fee_params(markets), on="window_start")
    return df.with_columns(
        maker_pnl=-pl.col("pnl"),
        notional=pl.col("size") * pl.col("price"),
        taker_fee=pl.col("fee_rate") * pl.col("size")
        * (pl.col("price") * (1 - pl.col("price"))).pow(pl.col("fee_exponent")),
        sec=pl.col("timestamp") - pl.col("window_start"),
    ).with_columns(
        time_bucket=time_bucket(product),
        mny_bucket=moneyness_bucket(p.moneyness_edges),
        hour_block=hour_block(p.hour_block_h),
    )


def maker_fills(markets: pl.DataFrame, all_: pl.DataFrame, taker: pl.DataFrame,
                product: Product, p: CensusParams) -> pl.DataFrame:
    """One row per maker record, P&L from the maker's own side."""
    mk = split_maker_records(all_, taker)
    df = with_outcome_pnl(mk, markets)
    return df.with_columns(
        maker_pnl=pl.col("pnl"),
        sec=pl.col("timestamp") - pl.col("window_start"),
    ).with_columns(time_bucket=time_bucket(product), mny_bucket=moneyness_bucket(
        p.moneyness_edges))


def target_filter(product: Product, p: CensusParams) -> pl.Expr:
    """E2 target buckets: p between 0.2 and 0.8, inside the window, > 15 s left."""
    return (
        (pl.col("sec") >= 0)
        & (pl.col("sec") < product.tenor_s - p.target_min_seconds_left)
        & ((pl.col("p_up") - 0.5).abs() < p.target_max_abs_moneyness)
    )


# ---- aggregation -------------------------------------------------------------------------


def _per_window(df: pl.DataFrame, windows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    g = df.group_by("window_start").agg(P=pl.col("maker_pnl").sum(), S=pl.col("size").sum())
    full = pl.DataFrame({"window_start": windows}).join(g, on="window_start", how="left")
    full = full.fill_null(0.0)
    return full["P"].to_numpy(), full["S"].to_numpy()


def stat_for(df: pl.DataFrame, windows: np.ndarray, p: CensusParams,
             rng: np.random.Generator) -> RatioStat:
    P, S = _per_window(df, windows)
    return ratio_stat(P, S, reps=p.bootstrap_reps, rng=rng)


def bucket_table(df: pl.DataFrame, col: str, order: list[str], windows: np.ndarray,
                 p: CensusParams, rng: np.random.Generator) -> list[tuple[str, RatioStat]]:
    out = []
    for lab in order:
        sub = df.filter(pl.col(col) == lab)
        if sub.height:
            out.append((lab, stat_for(sub, windows, p, rng)))
    return out


@dataclass
class E2Verdict:
    decision: str  # "GO", "STOP", "EXTEND"
    stat: RatioStat
    reasons: list[str] = field(default_factory=list)


def e2_decision(s: RatioStat, p: CensusParams) -> E2Verdict:
    """plan_v2.md E2: Stop if point < 0.3c or lower bound <= 0; Go if point >= 0.5c and
    lower >= 0.2c; otherwise extend 30 days."""
    reasons = []
    if not np.isfinite(s.edge_c):
        return E2Verdict("STOP", s, ["no fills in target buckets"])
    if s.edge_c < p.stop_point_below_c:
        reasons.append(f"point {s.edge_c:.2f}c < {p.stop_point_below_c}c")
    if s.lo_c <= p.stop_lower_at_or_below_c:
        reasons.append(f"lower bound {s.lo_c:.2f}c <= {p.stop_lower_at_or_below_c}c")
    if reasons:
        return E2Verdict("STOP", s, reasons)
    if s.edge_c >= p.go_point_at_least_c and s.lo_c >= p.go_lower_at_least_c:
        return E2Verdict("GO", s, ["point and lower bound in the Go band"])
    return E2Verdict("EXTEND", s, ["between Stop and Go bands"])


@dataclass
class WalletSplit:
    top: list[tuple[str, float, float]]  # wallet, shares, edge c/share (whole sample)
    top_stat: RatioStat
    rest_stat: RatioStat
    n_wallets: int
    concentrated: bool  # top wallets positive while the rest lose (E2 stop flag)


def wallet_split(mf: pl.DataFrame, windows: np.ndarray, product: Product, p: CensusParams,
                 rng: np.random.Generator) -> WalletSplit:
    by_w = (
        mf.group_by("proxy_wallet")
        .agg(S=pl.col("size").sum(), P=pl.col("maker_pnl").sum())
        .sort("S", descending=True)
    )
    top_ids = by_w.head(p.top_wallets)["proxy_wallet"].to_list()
    top = [(w, s, 100 * pnl / s) for w, s, pnl in
           by_w.head(p.top_wallets).select("proxy_wallet", "S", "P").iter_rows()]
    tgt = mf.filter(target_filter(product, p))
    is_top = pl.col("proxy_wallet").is_in(top_ids)
    ts = stat_for(tgt.filter(is_top), windows, p, rng)
    rs = stat_for(tgt.filter(~is_top), windows, p, rng)
    return WalletSplit(top, ts, rs, by_w.height,
                       concentrated=bool(ts.edge_c > 0 and rs.edge_c <= 0))


@dataclass
class RegimeCensus:
    regime: str
    rules: dict
    first_window: int
    last_window: int
    n_windows: int
    up_wins: int
    taker_notional: float
    taker_fills: int
    est_taker_fees: float
    window_pnl: MeanStat
    overall: RatioStat
    by_time: list[tuple[str, RatioStat]]
    by_moneyness: list[tuple[str, RatioStat]]
    by_hour: list[tuple[str, RatioStat]]
    e2: E2Verdict
    e8_pre: RatioStat | None
    wallets: WalletSplit | None
    maker_minus_taker_pnl: float | None  # reconciliation: should be ~0
    blocks: list[tuple[str, RatioStat]] = field(default_factory=list)  # E2 target, weekly
    blocks_positive: int = 0


@dataclass
class CensusResult:
    product: str
    regimes: list[RegimeCensus]
    rule_changes: list[dict]


BLOCK_S = 7 * 86400


def block_table(tgt: pl.DataFrame, windows: np.ndarray, p: CensusParams,
                rng: np.random.Generator, block_s: int = BLOCK_S
                ) -> list[tuple[str, RatioStat]]:
    """E2 target-bucket edge in consecutive blocks from the regime's first window.
    Phase 1b wants the sign stable in at least 3 of 4 weekly blocks."""
    from datetime import UTC, datetime

    start = int(windows.min())
    out = []
    lo = start
    while lo <= windows.max():
        hi = lo + block_s
        w = windows[(windows >= lo) & (windows < hi)]
        if len(w):
            sub = tgt.filter(pl.col("window_start").is_between(lo, hi - 1))
            lab = (datetime.fromtimestamp(lo, UTC).strftime("%m-%d %H:%M") + " +"
                   + f"{len(w)}w")
            out.append((lab, stat_for(sub, w, p, rng)))
        lo = hi
    return out


CELL_KEYS = ["window_start", "regime", "time_bucket", "mny_bucket", "hour_block", "target"]


def census_cells(markets: pl.DataFrame, taker: pl.DataFrame, product: Product,
                 p: CensusParams) -> pl.DataFrame:
    """Reduce taker fills to per-window bucket totals (at most ~40 rows per window).

    Every census statistic is a sum over fills within (window, bucket), so the cells
    carry everything the report needs while a month fits in memory. `markets` must be
    prepared (regime column). Column names match the fill frame (maker_pnl, size), so
    stat_for and bucket_table work on cells unchanged.
    """
    tf = taker_fills(markets, taker, product, p).with_columns(target=target_filter(product, p))
    return tf.group_by(CELL_KEYS).agg(
        maker_pnl=pl.col("maker_pnl").sum(),
        size=pl.col("size").sum(),
        notional=pl.col("notional").sum(),
        taker_fee=pl.col("taker_fee").sum(),
        n_fills=pl.len(),
    )


def run_census(markets: pl.DataFrame, taker: pl.DataFrame, all_: pl.DataFrame | None,
               product: Product, p: CensusParams) -> CensusResult:
    """Census per rule regime from in-memory fills. Regimes are never pooled."""
    markets = prepare_markets(markets.filter(pl.col("up_won").is_not_null()))
    cells = census_cells(markets, taker, product, p)
    res = run_census_cells(markets, cells, product, p)
    if all_ is not None:
        rng = np.random.default_rng(p.bootstrap_seed + 1)
        mf_all = maker_fills(markets, all_, taker, product, p)
        for r in res.regimes:
            mk = markets.filter(pl.col("regime") == r.regime)
            mf = mf_all.filter(pl.col("regime") == r.regime)
            r.wallets = wallet_split(mf, mk["window_start"].to_numpy(), product, p, rng)
            tf_pnl = cells.filter(pl.col("regime") == r.regime)["maker_pnl"].sum()
            r.maker_minus_taker_pnl = float(mf["maker_pnl"].sum() - tf_pnl)
    return res


def run_census_cells(markets: pl.DataFrame, cells: pl.DataFrame, product: Product,
                     p: CensusParams) -> CensusResult:
    """Census per rule regime from census_cells output. `markets` must be prepared."""
    rng = np.random.default_rng(p.bootstrap_seed)
    out = []
    for regime in markets["regime"].unique(maintain_order=True).to_list():
        mk = markets.filter(pl.col("regime") == regime)
        windows = mk["window_start"].to_numpy()
        tf = cells.filter(pl.col("regime") == regime)
        per_w = _per_window(tf, windows)[0]
        tgt = tf.filter(pl.col("target"))
        pre = tf.filter(pl.col("time_bucket") == "pre")
        rules = {k: mk[k][0] for k in RULE_FIELDS}
        blocks = block_table(tgt, windows, p, rng)
        out.append(RegimeCensus(
            regime=regime,
            rules=rules,
            first_window=int(windows.min()),
            last_window=int(windows.max()),
            n_windows=len(windows),
            up_wins=int(mk["up_won"].sum()),
            taker_notional=float(tf["notional"].sum()),
            taker_fills=int(tf["n_fills"].sum()),
            est_taker_fees=float(tf["taker_fee"].sum()),
            window_pnl=mean_stat(per_w),
            overall=stat_for(tf, windows, p, rng),
            by_time=bucket_table(tf, "time_bucket", time_bucket_order(product), windows, p,
                                 rng),
            by_moneyness=bucket_table(tf, "mny_bucket", moneyness_order(p.moneyness_edges),
                                      windows, p, rng),
            by_hour=bucket_table(tf, "hour_block", sorted(tf["hour_block"].unique()), windows,
                                 p, rng),
            e2=e2_decision(stat_for(tgt, windows, p, rng), p),
            e8_pre=stat_for(pre, windows, p, rng) if pre.height else None,
            wallets=None,
            maker_minus_taker_pnl=None,
            blocks=blocks,
            blocks_positive=sum(1 for _, b in blocks if b.edge_c > 0),
        ))
    return CensusResult(product.name, out, changes(markets.to_dicts()))
