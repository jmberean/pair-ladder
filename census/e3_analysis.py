"""E2 side-bias diagnostics and E3 P&L attribution & sensitivity analysis.

Implements:
  1. Plan section 4.1 P&L attribution on any sequence of simulated maker fills:
     FIFO pairing of buys and sells into round-trip spread capture vs leftover
     inventory markout, preserving the exact identity
       round_trip_pnl + leftover_pnl == settlement_pnl
     per window, with window-clustered bootstrap 95% CIs.
  2. Inventory-capped back-of-queue simulation (`simulate_window_capped`) and
     latency / quote-size / inventory-cap sensitivity sweeps (`run_e3_sweep`).
  3. Direct E2 side-assignment bias measurement (`compare_side_modes`): scores the
     exact same Time & Sales fills under `tick_only`, `quote_rule` (book <= 2 s old
     with tick fallback), `quote_only` (strictly fresh-book quote rule), and
     `stream_exact` (venue trade-stream taker side), with paired window-clustered
     bootstrap bias CIs and error-vs-P&L correlation tests.
"""

from __future__ import annotations

import bisect
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import polars as pl

from census.maker_census import CensusParams, target_filter
from census.queue_sim import EPS, SimFill, SimParams, _size_at
from census.stats import RatioStat, ratio_stat
from config.loader import Product

# ---- 1. Section 4.1 P&L attribution -------------------------------------------------------


@dataclass(frozen=True)
class WindowAttribution:
    """FIFO round-trip vs leftover settlement P&L breakdown for one window."""

    window_start: int
    fills: int
    total_contracts: float
    buy_contracts: float
    sell_contracts: float
    round_trip_pairs: float
    round_trip_contracts: float     # 2 * round_trip_pairs (both legs)
    leftover_contracts: float       # |buy_contracts - sell_contracts|
    leftover_win_contracts: float   # leftover contracts with settlement P&L > 0
    round_trip_pnl: float           # USD
    leftover_pnl: float             # USD
    settlement_pnl: float           # USD; equals round_trip_pnl + leftover_pnl


@dataclass(frozen=True)
class AttributionSummary:
    """Window-clustered E3 P&L attribution summary (plan_v2.md section 4.1 & E3)."""

    windows: int
    fills: int
    total_contracts: float
    per_window_contracts: float
    round_trip_pairs: float
    round_trip_contracts: float
    leftover_contracts: float
    round_trip_share: float                 # round_trip_contracts / total_contracts
    leftover_share: float                   # leftover_contracts / total_contracts
    round_trip_capture_per_pair: RatioStat  # c per round-trip pair (sell - buy)
    round_trip_capture_per_contract: RatioStat  # c per round-trip leg
    round_trip_contrib: RatioStat           # c per total traded contract
    leftover_markout: RatioStat             # c per leftover contract
    leftover_contrib: RatioStat             # c per total traded contract
    leftover_win_rate: RatioStat            # % of leftover contracts that won (edge_c = %)
    total_edge: RatioStat                   # c per total traded contract (matches queue_sim)
    max_identity_error: float               # max_w |rt_pnl + lo_pnl - settle_pnl|
    per_window: tuple[WindowAttribution, ...]


def attribute_window(
    fills: Sequence[SimFill], window_start: int, up_won: bool
) -> WindowAttribution:
    """Decompose one window's fills via FIFO pairing into round-trip and leftover P&L."""
    payout = 1.0 if up_won else 0.0
    ordered = sorted(fills, key=lambda f: f.ts_ns)

    open_side: bool | None = None   # True = open long Up lots, False = open short Up lots
    lots: deque[list[float]] = deque()  # [price, qty]

    buy_q = 0.0
    sell_q = 0.0
    rt_pairs = 0.0
    rt_pnl = 0.0
    settle_pnl = 0.0

    for f in ordered:
        q = float(f.qty)
        if q <= EPS:
            continue
        px = float(f.price)
        if f.maker_buys_up:
            buy_q += q
            settle_pnl += q * (payout - px)
        else:
            sell_q += q
            settle_pnl += q * (px - payout)

        rem = q
        while rem > EPS and lots and open_side is not None and open_side != f.maker_buys_up:
            open_px, open_q = lots[0]
            matched = min(rem, open_q)
            rt_pairs += matched
            if open_side:  # closing long Up with a sell
                rt_pnl += matched * (px - open_px)
            else:          # closing short Up with a buy
                rt_pnl += matched * (open_px - px)
            rem -= matched
            open_q -= matched
            if open_q <= EPS:
                lots.popleft()
                if not lots:
                    open_side = None
            else:
                lots[0][1] = open_q

        if rem > EPS:
            open_side = f.maker_buys_up
            lots.append([px, rem])

    lo_q = 0.0
    lo_win_q = 0.0
    lo_pnl = 0.0
    for open_px, open_q in lots:
        lot_pnl = open_q * (payout - open_px) if open_side else open_q * (open_px - payout)
        lo_q += open_q
        lo_pnl += lot_pnl
        if lot_pnl > EPS:
            lo_win_q += open_q

    return WindowAttribution(
        window_start=window_start,
        fills=len(ordered),
        total_contracts=buy_q + sell_q,
        buy_contracts=buy_q,
        sell_contracts=sell_q,
        round_trip_pairs=rt_pairs,
        round_trip_contracts=2.0 * rt_pairs,
        leftover_contracts=lo_q,
        leftover_win_contracts=lo_win_q,
        round_trip_pnl=rt_pnl,
        leftover_pnl=lo_pnl,
        settlement_pnl=settle_pnl,
    )


def peak_abs_inventory(fills: Sequence[SimFill]) -> float:
    """Maximum |q| reached across all windows (within-window signed net position)."""
    by_win: dict[int, list[SimFill]] = {}
    for f in fills:
        by_win.setdefault(f.window_start, []).append(f)
    peak = 0.0
    for wf in by_win.values():
        q = 0.0
        for f in sorted(wf, key=lambda x: x.ts_ns):
            q += f.qty if f.maker_buys_up else -f.qty
            if abs(q) > peak:
                peak = abs(q)
    return peak


def summarize_attribution(
    fills: Sequence[SimFill],
    markets: pl.DataFrame,
    *,
    reps: int = 2000,
    seed: int = 20261130,
) -> AttributionSummary:
    """Aggregate Section 4.1 P&L attribution across settled windows with bootstrap CIs."""
    mk = markets.filter(pl.col("up_won").is_not_null()).select("window_start", "up_won")
    by_win: dict[int, list[SimFill]] = {}
    for f in fills:
        by_win.setdefault(f.window_start, []).append(f)

    attrs: list[WindowAttribution] = []
    for ws, up_won in mk.iter_rows():
        attrs.append(attribute_window(by_win.get(int(ws), ()), int(ws), bool(up_won)))

    n_win = len(attrs)
    tot_q = np.array([a.total_contracts for a in attrs], dtype=float)
    rt_pairs_w = np.array([a.round_trip_pairs for a in attrs], dtype=float)
    rt_q_w = np.array([a.round_trip_contracts for a in attrs], dtype=float)
    lo_q_w = np.array([a.leftover_contracts for a in attrs], dtype=float)
    lo_win_w = np.array([a.leftover_win_contracts for a in attrs], dtype=float)
    rt_pnl_w = np.array([a.round_trip_pnl for a in attrs], dtype=float)
    lo_pnl_w = np.array([a.leftover_pnl for a in attrs], dtype=float)
    settle_w = np.array([a.settlement_pnl for a in attrs], dtype=float)

    # Use seed directly on total_edge so it matches census.queue_sim.summarize identically.
    total_edge = ratio_stat(settle_w, tot_q, reps=reps, rng=np.random.default_rng(seed))
    rng = np.random.default_rng(seed + 1)
    rt_pair_stat = ratio_stat(rt_pnl_w, rt_pairs_w, reps=reps, rng=rng)
    rt_leg_stat = ratio_stat(rt_pnl_w, rt_q_w, reps=reps, rng=rng)
    rt_contrib = ratio_stat(rt_pnl_w, tot_q, reps=reps, rng=rng)
    lo_markout = ratio_stat(lo_pnl_w, lo_q_w, reps=reps, rng=rng)
    lo_contrib = ratio_stat(lo_pnl_w, tot_q, reps=reps, rng=rng)
    lo_win_rate = ratio_stat(lo_win_w, lo_q_w, reps=reps, rng=rng)

    sum_tot = float(tot_q.sum())
    sum_rt_q = float(rt_q_w.sum())
    sum_lo_q = float(lo_q_w.sum())
    max_err = float(np.max(np.abs((rt_pnl_w + lo_pnl_w) - settle_w))) if n_win else 0.0

    return AttributionSummary(
        windows=n_win,
        fills=sum(a.fills for a in attrs),
        total_contracts=sum_tot,
        per_window_contracts=sum_tot / max(n_win, 1),
        round_trip_pairs=float(rt_pairs_w.sum()),
        round_trip_contracts=sum_rt_q,
        leftover_contracts=sum_lo_q,
        round_trip_share=sum_rt_q / sum_tot if sum_tot > 0 else float("nan"),
        leftover_share=sum_lo_q / sum_tot if sum_tot > 0 else float("nan"),
        round_trip_capture_per_pair=rt_pair_stat,
        round_trip_capture_per_contract=rt_leg_stat,
        round_trip_contrib=rt_contrib,
        leftover_markout=lo_markout,
        leftover_contrib=lo_contrib,
        leftover_win_rate=lo_win_rate,
        total_edge=total_edge,
        max_identity_error=max_err,
        per_window=tuple(attrs),
    )


# ---- 2. Inventory-capped queue simulation & sensitivity sweep ----------------------------


@dataclass
class _CappedOrder:
    price: float
    active_ms: int
    queue: float
    size: float
    filled: float = 0.0


def simulate_window_capped(
    books: pl.DataFrame,
    fills: pl.DataFrame,
    window_start: int,
    window_end: int,
    p: SimParams,
    q_max: float | None = None,
) -> list[SimFill]:
    """Back-of-queue phantom maker with an optional worst-case inventory cap `q_max`.

    When `q_max is None`, behaves identically to `census.queue_sim.simulate_window`.
    When `q_max` is set, the order size on each side is capped at available headroom
    (`q_max - q` for bids, `q_max + q` for asks) and the increasing side is pulled
    whenever `|q| >= q_max`, guaranteeing `|q| <= q_max` at every instant.
    """
    if q_max is not None and q_max <= 0:
        raise ValueError(f"q_max must be positive, got {q_max}")

    bk = books.filter(pl.col("server_ms").is_not_null()).sort("server_ms")
    fl = fills.filter(pl.col("taker_buys_up").is_not_null()).sort("ts_ns")
    b_t = bk["server_ms"].to_list()
    b_rows = bk.select("best_bid", "best_ask", "bid_px", "bid_sz", "ask_px", "ask_sz").rows()
    events = [(t, 0, i) for i, t in enumerate(b_t)]
    events += [(int(ts) // 1_000_000, 1, i) for i, ts in enumerate(fl["ts_ns"].to_list())]
    events.sort()
    f_rows = fl.select("ts_ns", "price", "qty", "taker_buys_up").rows()

    out: list[SimFill] = []
    orders: dict[bool, _CappedOrder | None] = {True: None, False: None}
    pending: dict[bool, int | None] = {True: None, False: None}
    end_ms = window_end * 1000
    inventory = 0.0  # signed Up contracts (+ = long Up, - = short Up)

    def book_at(t_ms: int):
        idx = bisect.bisect_right(b_t, t_ms) - 1
        return b_rows[idx] if idx >= 0 else None

    def quotable(t_ms: int, bb, ba) -> bool:
        if bb is None or ba is None or t_ms < window_start * 1000:
            return False
        if (end_ms - t_ms) / 1000 <= p.min_seconds_left:
            return False
        return abs((bb + ba) / 2 - 0.5) < p.max_abs_moneyness

    def headroom(side: bool) -> float:
        if q_max is None:
            return p.size
        return max(0.0, q_max - inventory) if side else max(0.0, q_max + inventory)

    def place(side: bool, t_ms: int) -> None:
        avail = headroom(side)
        order_size = min(p.size, avail)
        if order_size <= EPS:
            return
        b = book_at(t_ms + p.latency_ms)
        if b is None:
            return
        bb, ba, bpx, bsz, apx, asz = b
        if not quotable(t_ms + p.latency_ms, bb, ba):
            return
        price = bb if side else ba
        queue = _size_at(bpx, bsz, price) if side else _size_at(apx, asz, price)
        orders[side] = _CappedOrder(price, t_ms + p.latency_ms, queue, order_size)

    for t_ms, kind, i in events:
        for side in (True, False):
            if pending[side] is not None and t_ms >= pending[side] + p.latency_ms:
                place(side, pending[side])
                pending[side] = None

        if kind == 0:
            bb, ba, bpx, bsz, apx, asz = b_rows[i]
            ok = quotable(t_ms, bb, ba)
            for side in (True, False):
                o = orders[side]
                touch = bb if side else ba
                allowed = headroom(side) > EPS
                if o is not None and t_ms >= o.active_ms:
                    if not ok or not allowed or touch is None or abs(touch - o.price) > EPS:
                        orders[side] = None
                    else:
                        shown = _size_at(bpx, bsz, o.price) if side else _size_at(
                            apx, asz, o.price
                        )
                        o.queue = min(o.queue, shown)
                if orders[side] is None and pending[side] is None and ok and allowed:
                    pending[side] = t_ms
        else:
            ts_ns, price, qty, taker_buys_up = f_rows[i]
            side = not taker_buys_up
            o = orders[side]
            if o is None or t_ms < o.active_ms:
                continue
            not_ours = (price > o.price + EPS) if side else (price < o.price - EPS)
            if not_ours:
                continue
            through = (price < o.price - EPS) if side else (price > o.price + EPS)
            if through:
                got = o.size - o.filled
            else:
                left = qty - o.queue
                o.queue = max(0.0, o.queue - qty)
                got = min(max(left, 0.0), o.size - o.filled)
            if got > EPS:
                o.filled += got
                inventory += got if side else -got
                out.append(SimFill(window_start, ts_ns, side, o.price, got))
                if o.filled >= o.size - EPS:
                    orders[side] = None
                    if headroom(side) > EPS:
                        pending[side] = t_ms
                # If the opposite side was pulled due to the cap, let it requote now.
                other = not side
                if orders[other] is None and pending[other] is None and headroom(other) > EPS:
                    pending[other] = t_ms
    return out


@dataclass(frozen=True)
class SweepRow:
    """One configuration point from an E3 latency / size / cap sensitivity sweep."""

    latency_ms: int
    size: float
    q_max: float | None
    max_abs_q: float
    attribution: AttributionSummary


def run_e3_configs(
    books: pl.DataFrame,
    sided_fills: pl.DataFrame,
    markets: pl.DataFrame,
    configs: Sequence[tuple[int, float, float | None]],
    *,
    base_params: SimParams | None = None,
    reps: int = 2000,
    seed: int = 20261130,
) -> list[SweepRow]:
    """Run `simulate_window_capped` and `summarize_attribution` for each (lat, size, q_max)."""
    bp = base_params or SimParams()
    mk = markets.filter(pl.col("up_won").is_not_null())
    slugs = set(mk["slug"].to_list())

    bk_by_slug = {
        slug[0]: df
        for slug, df in books.filter(pl.col("slug").is_in(list(slugs))).partition_by(
            "slug", as_dict=True
        ).items()
    }
    fl_by_slug = {
        slug[0]: df
        for slug, df in sided_fills.filter(pl.col("slug").is_in(list(slugs))).partition_by(
            "slug", as_dict=True
        ).items()
    }
    win_rows = list(mk.select("slug", "window_start", "window_end").iter_rows())

    out: list[SweepRow] = []
    for latency_ms, size, q_max in configs:
        sp = SimParams(
            size=size,
            latency_ms=latency_ms,
            max_abs_moneyness=bp.max_abs_moneyness,
            min_seconds_left=bp.min_seconds_left,
        )
        sim_fills: list[SimFill] = []
        for slug, ws, we in win_rows:
            bk_w = bk_by_slug.get(slug)
            fl_w = fl_by_slug.get(slug)
            if bk_w is None or fl_w is None or bk_w.is_empty() or fl_w.is_empty():
                continue
            sim_fills.extend(simulate_window_capped(bk_w, fl_w, int(ws), int(we), sp, q_max=q_max))
        attr = summarize_attribution(sim_fills, mk, reps=reps, seed=seed)
        out.append(
            SweepRow(
                latency_ms=latency_ms,
                size=size,
                q_max=q_max,
                max_abs_q=peak_abs_inventory(sim_fills),
                attribution=attr,
            )
        )
    return out


def run_e3_sweep(
    books: pl.DataFrame,
    sided_fills: pl.DataFrame,
    markets: pl.DataFrame,
    *,
    latencies_ms: Sequence[int] = (50, 150, 250, 500),
    sizes: Sequence[float] = (1.0, 10.0, 50.0),
    q_caps: Sequence[float | None] = (None, 50.0),
    base_params: SimParams | None = None,
    reps: int = 2000,
    seed: int = 20261130,
) -> list[SweepRow]:
    """Cartesian latency x size x inventory-cap sensitivity sweep on recorded windows."""
    configs = [(lat, sz, qm) for qm in q_caps for sz in sizes for lat in latencies_ms]
    return run_e3_configs(
        books, sided_fills, markets, configs, base_params=base_params, reps=reps, seed=seed
    )


# ---- 3. E2 side-mode bias comparator & error-P&L correlation test ------------------------


@dataclass(frozen=True)
class SideModeMetrics:
    """Maker edge (settlement + fixed-horizon markouts) under one side-assignment mode."""

    mode: str
    windows: int
    fills: int
    contracts: float
    settlement: RatioStat
    markouts: dict[int, RatioStat]


@dataclass(frozen=True)
class PairedBias:
    """Exact paired signed bias `edge(candidate) - edge(reference)` on the same fills."""

    candidate: str
    reference: str
    settlement_bias: RatioStat
    markout_biases: dict[int, RatioStat]


@dataclass(frozen=True)
class ErrorCorrelation:
    """Test whether candidate side-inference errors correlate with true maker P&L."""

    candidate: str
    reference: str
    horizon: str                            # "settlement" or "mo_<h>"
    fills: int
    contracts: float
    agreement_fills: float
    agreement_contracts: float
    error_rate_contracts: float
    ref_edge_all: RatioStat
    cand_edge_all: RatioStat
    ref_edge_correct: RatioStat
    ref_edge_wrong: RatioStat
    wrong_minus_correct_c: float
    wrong_minus_correct_ci_c: tuple[float, float]
    naive_uncorrelated_cand_c: float        # (1 - 2 * err_rate) * ref_edge_all
    excess_over_naive_c: float              # cand_edge_all - naive_uncorrelated_cand_c
    weighted_corr: float                    # contract-weighted corr(error_i, ref_pnl_per_c_i)


@dataclass(frozen=True)
class SideBiasComparison:
    """Apples-to-apples comparison of side modes on an identical set of fills."""

    scope: str
    windows: int
    fills: int
    contracts: float
    quote_covered_share: float              # fraction of contracts with fresh-book quote side
    modes: dict[str, SideModeMetrics]
    biases: tuple[PairedBias, ...]
    error_correlations: tuple[ErrorCorrelation, ...]


def attach_future_prices(
    fills: pl.DataFrame, horizons: tuple[int, ...] = (5, 30)
) -> pl.DataFrame:
    """Attach side-independent future reference prices `p_fut_<h>` using all fills per slug."""
    if fills.is_empty():
        extra = [pl.lit(None, dtype=pl.Float64).alias(f"p_fut_{h}") for h in horizons]
        return fills.with_columns(extra)

    path = fills.select("slug", t=pl.col("ts_ns"), p_path=pl.col("price")).sort("t")
    out = fills.sort("ts_ns")
    for h in horizons:
        tgt = f"_t{h}"
        out = out.with_columns((pl.col("ts_ns") + h * 1_000_000_000).alias(tgt)).sort(tgt)
        out = out.join_asof(
            path.rename({"t": tgt, "p_path": f"_p{h}"}),
            on=tgt,
            by="slug",
            strategy="backward",
            check_sortedness=False,
        )
        ended = pl.col(tgt) >= pl.col("window_end") * 1_000_000_000
        fut = pl.when(ended).then(pl.col("up_won").cast(pl.Float64)).otherwise(pl.col(f"_p{h}"))
        out = out.with_columns(fut.alias(f"p_fut_{h}")).drop(tgt, f"_p{h}")
    return out


def _maker_pnl_expr(side_col: str, ref_price: pl.Expr) -> pl.Expr:
    return (
        pl.when(pl.col(side_col))
        .then(pl.col("qty") * (pl.col("price") - ref_price))
        .otherwise(pl.col("qty") * (ref_price - pl.col("price")))
    )


def _window_arrays(
    df: pl.DataFrame, windows: np.ndarray, val_col: str
) -> tuple[np.ndarray, np.ndarray]:
    g = df.group_by("window_start").agg(P=pl.col(val_col).sum(), S=pl.col("qty").sum())
    full = pl.DataFrame({"window_start": windows}).join(g, on="window_start", how="left").fill_null(
        0.0
    )
    return full["P"].to_numpy(), full["S"].to_numpy()


def _weighted_corr(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> float:
    wsum = float(w.sum())
    if wsum <= 0:
        return float("nan")
    mx = float(np.sum(w * x) / wsum)
    my = float(np.sum(w * y) / wsum)
    dx = x - mx
    dy = y - my
    vx = float(np.sum(w * dx * dx))
    vy = float(np.sum(w * dy * dy))
    if vx <= 0 or vy <= 0:
        return float("nan")
    return float(np.sum(w * dx * dy) / np.sqrt(vx * vy))


def analyze_error_correlation(
    df: pl.DataFrame,
    windows: np.ndarray,
    cand_col: str,
    ref_col: str,
    cand_name: str,
    ref_name: str,
    ref_price_expr: pl.Expr,
    horizon: str,
    *,
    reps: int = 2000,
    seed: int = 20261130,
) -> ErrorCorrelation:
    """Measure agreement, error-subset edge, and error-P&L correlation on identical fills."""
    sub = df.filter(pl.col(cand_col).is_not_null() & pl.col(ref_col).is_not_null()).with_columns(
        _err=(pl.col(cand_col) != pl.col(ref_col)),
        _ref_pnl=_maker_pnl_expr(ref_col, ref_price_expr),
        _cand_pnl=_maker_pnl_expr(cand_col, ref_price_expr),
    )
    n_fills = sub.height
    tot_q = float(sub["qty"].sum()) if n_fills else 0.0
    if n_fills == 0 or tot_q <= 0:
        nan = float("nan")
        empty = ratio_stat(np.zeros(len(windows)), np.zeros(len(windows)), reps=0,
                           rng=np.random.default_rng(seed))
        return ErrorCorrelation(
            cand_name, ref_name, horizon, 0, 0.0, nan, nan, nan,
            empty, empty, empty, empty, nan, (nan, nan), nan, nan, nan,
        )

    agree_fills = float((~sub["_err"]).mean())
    err_q = float(sub.filter(pl.col("_err"))["qty"].sum())
    err_rate = err_q / tot_q
    agree_q = 1.0 - err_rate

    rng = np.random.default_rng(seed)
    p_ref, q_all = _window_arrays(sub, windows, "_ref_pnl")
    p_cand, _ = _window_arrays(sub, windows, "_cand_pnl")
    p_ok, q_ok = _window_arrays(sub.filter(~pl.col("_err")), windows, "_ref_pnl")
    p_bad, q_bad = _window_arrays(sub.filter(pl.col("_err")), windows, "_ref_pnl")

    st_ref = ratio_stat(p_ref, q_all, reps=reps, rng=rng)
    st_cand = ratio_stat(p_cand, q_all, reps=reps, rng=rng)
    st_ok = ratio_stat(p_ok, q_ok, reps=reps, rng=rng)
    st_bad = ratio_stat(p_bad, q_bad, reps=reps, rng=rng)

    diff_c = st_bad.edge_c - st_ok.edge_c
    ci_lo = ci_hi = float("nan")
    n_w = len(windows)
    if reps > 0 and n_w >= 2 and q_ok.sum() > 0 and q_bad.sum() > 0:
        idx = rng.integers(0, n_w, size=(reps, n_w))
        sq_ok = q_ok[idx].sum(axis=1)
        sq_bad = q_bad[idx].sum(axis=1)
        valid = (sq_ok > 0) & (sq_bad > 0)
        if valid.any():
            boot = 100.0 * (
                p_bad[idx].sum(axis=1)[valid] / sq_bad[valid]
                - p_ok[idx].sum(axis=1)[valid] / sq_ok[valid]
            )
            ci_lo, ci_hi = (float(x) for x in np.percentile(boot, [2.5, 97.5]))

    naive_c = (1.0 - 2.0 * err_rate) * st_ref.edge_c
    excess_c = st_cand.edge_c - naive_c

    err_arr = sub["_err"].cast(pl.Float64).to_numpy()
    q_arr = sub["qty"].to_numpy()
    pnl_per_c = sub["_ref_pnl"].to_numpy() / np.where(q_arr > 0, q_arr, 1.0)
    w_corr = _weighted_corr(err_arr, pnl_per_c, q_arr)

    return ErrorCorrelation(
        candidate=cand_name,
        reference=ref_name,
        horizon=horizon,
        fills=n_fills,
        contracts=tot_q,
        agreement_fills=agree_fills,
        agreement_contracts=agree_q,
        error_rate_contracts=err_rate,
        ref_edge_all=st_ref,
        cand_edge_all=st_cand,
        ref_edge_correct=st_ok,
        ref_edge_wrong=st_bad,
        wrong_minus_correct_c=diff_c,
        wrong_minus_correct_ci_c=(ci_lo, ci_hi),
        naive_uncorrelated_cand_c=naive_c,
        excess_over_naive_c=excess_c,
        weighted_corr=w_corr,
    )


def _score_scope(
    scope: str,
    df: pl.DataFrame,
    windows: np.ndarray,
    mode_cols: Sequence[tuple[str, str]],
    pairs: Sequence[tuple[str, str]],
    horizons: tuple[int, ...],
    *,
    reps: int,
    seed: int,
) -> SideBiasComparison:
    """Evaluate modes, paired biases, and error correlations on the exact same fill rows."""
    req = [col for _, col in mode_cols]
    cond = pl.lit(True)
    for col in req:
        cond = cond & pl.col(col).is_not_null()
    sub = df.filter(cond)

    n_fills = sub.height
    tot_q = float(sub["qty"].sum()) if n_fills else 0.0
    quote_q = float(sub.filter(pl.col("quote").is_not_null())["qty"].sum()) if n_fills else 0.0
    quote_share = quote_q / tot_q if tot_q > 0 else float("nan")

    pay_expr = pl.col("up_won").cast(pl.Float64)
    pnl_cols: dict[tuple[str, str], str] = {}
    exprs: list[pl.Expr] = []
    for name, col in mode_cols:
        cname = f"_pnl_{name}_settle"
        pnl_cols[(name, "settlement")] = cname
        exprs.append(_maker_pnl_expr(col, pay_expr).alias(cname))
        for h in horizons:
            mname = f"_pnl_{name}_mo_{h}"
            pnl_cols[(name, f"mo_{h}")] = mname
            exprs.append(_maker_pnl_expr(col, pl.col(f"p_fut_{h}")).alias(mname))
    scored = sub.with_columns(exprs) if n_fills else sub

    modes_out: dict[str, SideModeMetrics] = {}
    for idx_m, (name, _) in enumerate(mode_cols):
        rng = np.random.default_rng(seed + 100 * idx_m)
        if n_fills:
            p_s, q_w = _window_arrays(scored, windows, pnl_cols[(name, "settlement")])
            st_s = ratio_stat(p_s, q_w, reps=reps, rng=rng)
            mos = {}
            for h in horizons:
                p_m, q_m = _window_arrays(scored, windows, pnl_cols[(name, f"mo_{h}")])
                mos[h] = ratio_stat(p_m, q_m, reps=reps, rng=rng)
        else:
            z = np.zeros(len(windows))
            st_s = ratio_stat(z, z, reps=0, rng=rng)
            mos = {h: ratio_stat(z, z, reps=0, rng=rng) for h in horizons}
        modes_out[name] = SideModeMetrics(
            mode=name,
            windows=len(windows),
            fills=n_fills,
            contracts=tot_q,
            settlement=st_s,
            markouts=mos,
        )

    col_map = dict(mode_cols)
    biases: list[PairedBias] = []
    corrs: list[ErrorCorrelation] = []
    for idx_p, (cand, ref) in enumerate(pairs):
        rng = np.random.default_rng(seed + 1000 + 100 * idx_p)
        if n_fills:
            d_s = scored.with_columns(
                _diff=pl.col(pnl_cols[(cand, "settlement")]) - pl.col(pnl_cols[(ref, "settlement")])
            )
            ps_diff, qw = _window_arrays(d_s, windows, "_diff")
            st_diff = ratio_stat(ps_diff, qw, reps=reps, rng=rng)
            mo_diffs = {}
            for h in horizons:
                dm = scored.with_columns(
                    _diff=pl.col(pnl_cols[(cand, f"mo_{h}")]) - pl.col(pnl_cols[(ref, f"mo_{h}")])
                )
                pm_diff, qm = _window_arrays(dm, windows, "_diff")
                mo_diffs[h] = ratio_stat(pm_diff, qm, reps=reps, rng=rng)
        else:
            z = np.zeros(len(windows))
            st_diff = ratio_stat(z, z, reps=0, rng=rng)
            mo_diffs = {h: ratio_stat(z, z, reps=0, rng=rng) for h in horizons}
        biases.append(PairedBias(cand, ref, st_diff, mo_diffs))

        corrs.append(
            analyze_error_correlation(
                sub, windows, col_map[cand], col_map[ref], cand, ref, pay_expr, "settlement",
                reps=reps, seed=seed + 2000 + 100 * idx_p,
            )
        )
        for j, h in enumerate(horizons):
            corrs.append(
                analyze_error_correlation(
                    sub, windows, col_map[cand], col_map[ref], cand, ref,
                    pl.col(f"p_fut_{h}"), f"mo_{h}",
                    reps=reps, seed=seed + 2100 + 100 * idx_p + j,
                )
            )

    return SideBiasComparison(
        scope=scope,
        windows=len(windows),
        fills=n_fills,
        contracts=tot_q,
        quote_covered_share=quote_share,
        modes=modes_out,
        biases=tuple(biases),
        error_correlations=tuple(corrs),
    )


def compare_side_modes(
    sided: pl.DataFrame,
    markets: pl.DataFrame,
    product: Product,
    params: CensusParams,
    *,
    horizons: tuple[int, ...] = (5, 30),
    target_only: bool = True,
    reps: int = 2000,
    seed: int = 20261130,
) -> dict[str, SideBiasComparison]:
    """Compare tick_only, quote_rule, quote_only, and stream_exact on identical fills.

    `sided` is the output of `census.us_sides.infer_sides(tns, prints, books)`.
    Future markout prices are computed on the full fill path before filtering to E2
    target buckets so markout reference prices match `census.us_census.with_markouts`.
    """
    mk = markets.filter(pl.col("up_won").is_not_null()).select(
        "slug", "window_start", "window_end", "up_won"
    )
    joined = sided.join(mk, on="slug", how="inner")
    with_fut = attach_future_prices(joined, horizons)
    df = with_fut.with_columns(
        sec=(pl.col("ts_ns") // 1_000_000_000 - pl.col("window_start")),
        p_up=pl.col("price"),
        side_tick=pl.col("tick"),
        side_quote_rule=pl.coalesce("quote", "tick"),
        side_quote_only=pl.col("quote"),
        side_stream_exact=pl.col("group_stream"),
    )
    if target_only:
        df = df.filter(target_filter(product, params))

    windows = mk["window_start"].sort().to_numpy()
    out: dict[str, SideBiasComparison] = {}
    out["all_fills"] = _score_scope(
        "all_fills",
        df,
        windows,
        mode_cols=[("tick_only", "side_tick"), ("quote_rule", "side_quote_rule")],
        pairs=[("tick_only", "quote_rule")],
        horizons=horizons,
        reps=reps,
        seed=seed,
    )
    out["quote_only"] = _score_scope(
        "quote_only",
        df,
        windows,
        mode_cols=[("tick_only", "side_tick"), ("quote_only", "side_quote_only")],
        pairs=[("tick_only", "quote_only")],
        horizons=horizons,
        reps=reps,
        seed=seed + 10_000,
    )
    out["stream_subset"] = _score_scope(
        "stream_subset",
        df,
        windows,
        mode_cols=[
            ("tick_only", "side_tick"),
            ("quote_rule", "side_quote_rule"),
            ("stream_exact", "side_stream_exact"),
        ],
        pairs=[
            ("tick_only", "stream_exact"),
            ("quote_rule", "stream_exact"),
            ("tick_only", "quote_rule"),
        ],
        horizons=horizons,
        reps=reps,
        seed=seed + 20_000,
    )
    out["stream_and_quote"] = _score_scope(
        "stream_and_quote",
        df,
        windows,
        mode_cols=[
            ("tick_only", "side_tick"),
            ("quote_only", "side_quote_only"),
            ("stream_exact", "side_stream_exact"),
        ],
        pairs=[
            ("tick_only", "stream_exact"),
            ("quote_only", "stream_exact"),
            ("tick_only", "quote_only"),
        ],
        horizons=horizons,
        reps=reps,
        seed=seed + 30_000,
    )
    return out
