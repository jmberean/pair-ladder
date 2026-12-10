"""Phase 3 event-driven backtester and Dec 6 benchmark runner (plan_v2.md section 7.10).

Design rule (CLAUDE.md):
    "Same strategy code in sim, paper and live; only the execution gateway changes."

This module implements the simulated execution gateway, causal index/spot replay feed,
and event-driven matching engine, while delegating all fair-value, quoting, exit, risk,
and fee logic directly to the production strategy modules:
  - `strategy/live/fair.py`   (`fair`, `propagate`, `spot_propagated_mid`)
  - `strategy/live/quoter.py` (`Want`, `half_spread`, `keep_resting`, `no_quote_reason`,
                               `reservation`, `target_quotes`)
  - `strategy/live/exits.py`  (`Exit`, `exit_decision`)
  - `strategy/live/risk.py`   (`Risk`)
  - `strategy/live/params.py` (`LiveParams`)
  - `ledger/fees.py`          (`us_taker_fee` with banker's rounding to the cent)
  - `census/e3_analysis.py`   (`attribute_window` FIFO round-trip vs leftover attribution)

Execution & latency mechanics (plan 7.10):
  - Separate `order_latency_ms` and `cancel_latency_ms` (plus optional `book_lag_ms`,
    `spot_lead_ms`, `index_lag_ms`, and recorded `recv_ms` delivery timestamps).
  - Post-only resting quotes arrive at `t_decision + order_latency_ms` at the back of the
    displayed venue queue at that price, or are rejected if post-only would cross the true
    venue touch at arrival.
  - Cancel-first with realistic in-flight cancel race: a cancel sent at `t_cancel` removes
    the resting order at `t_cancel + cancel_latency_ms`. Any historical taker fill in
    `[t_cancel, t_cancel + cancel_latency_ms)` STILL hits our resting quote and is tagged
    `in_cancel_race=True`. Replacement orders wait until cancel ack.
  - Conservative queue depletion: taker volume at our price depletes `queue_ahead` first;
    trade-through fills remaining leaves in full; displayed book depth dropping below
    `queue_ahead` shrinks `queue_ahead` to displayed depth (no pro-rata credit for cancels
    behind us).
  - Aggressive taker exits cross the true venue touch at `t_decision + order_latency_ms`
    and pay exact Polymarket US taker fees (`ledger.fees.us_taker_fee`, banker's rounded
    to the cent per order, net of `taker_rebate`).
  - Live rules as app.py calls them (Dec 6 rerun): a post-only order that crosses the true
    touch on arrival is reported to `Risk.on_order(postonly=True)`; `exit_decision` gets the
    `[live]` exit guards (buffer, min_qty, fee_unrebated, and the book age against the nowcast
    time); `Risk.blocked_sides` gets the resting bid and ask quantities and the order size.
  - Historical recorded books do NOT contain our simulated orders, so they already
    represent "others' book"; `own={"bid": {}, "ask": {}}` is passed to `target_quotes`
    and `keep_resting` so we never subtract other makers' displayed liquidity.
"""

from __future__ import annotations

import heapq
import math
import statistics
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import numpy as np
import polars as pl

from census.e3_analysis import WindowAttribution, attribute_window
from census.queue_sim import EPS, SimFill
from census.stats import RatioStat, ratio_stat
from census.us_data import day_bounds, load_prints
from census.us_sides import infer_sides
from ledger.fees import us_taker_fee
from model.blend_fit import load_index_span
from recorder import tns as tns_mod
from recorder.store import Store
from recorder.us_settle import load_markets
from strategy.live.exits import Exit, exit_decision
from strategy.live.fair import fair, propagate, spot_propagated_mid
from strategy.live.params import LiveParams
from strategy.live.quoter import (
    Want,
    half_spread,
    keep_resting,
    no_quote_reason,
    target_quotes,
)
from strategy.live.risk import Risk
from venues.pm_us.books import Book

# Event priority ordering within the exact same millisecond `t_ms`.
# Key invariant:
#   - ORDER_ARRIVE (2) and CANCEL_ACK (3) run BEFORE TAKER_FILL (4), so:
#       * a cancel sent at `t_cancel` leaves the order exposed on `[t_cancel, t_cancel + L)`
#         and removed at `t_ms == t_cancel + L` (fill at `t_cancel + L` does NOT hit);
#       * an order sent at `t_dec` enters the book at `t_ms == t_dec + L`.
_PRI_INDEX_PRINT = 0
_PRI_VENUE_BOOK = 1
_PRI_ORDER_ARRIVE = 2
_PRI_EXIT_ARRIVE = 2
_PRI_CANCEL_ACK = 3
_PRI_TAKER_FILL = 4
# Queue shrink from a venue book runs after the same-millisecond prints (audit #24): a book
# recorded after a print already shows the print's volume gone, so shrinking before the print
# would consume that volume twice.
_PRI_QUEUE_SYNC = 5
_PRI_MARKOUT = 6
_PRI_SPOT_TICK = 7
_PRI_STRATEGY_BOOK = 8
_PRI_BOUNDARY = 9


# ---- Configuration & data structures -----------------------------------------------------


@dataclass(frozen=True)
class LatencyModel:
    """Latency parameters (all in milliseconds)."""

    order_latency_ms: int = 150
    cancel_latency_ms: int = 150
    book_lag_ms: int = 0
    spot_lead_ms: int = 0
    index_lag_ms: int = 0
    use_recorded_recv_ms: bool = True


@dataclass(frozen=True)
class BacktestConfig:
    """Configuration for an event-driven window or multi-window backtest."""

    params: LiveParams = LiveParams()
    latency: LatencyModel = LatencyModel()
    strategy_mode: Literal["plan", "naive_touch"] = "plan"
    spot_cancel_first: bool = True
    use_risk_manager: bool = True
    use_exit_manager: bool = True
    fixed_s_e_bp: float | None = None
    tick: float = 0.01
    # Naive touch-joiner settings (for apples-to-apples E3 reproduction)
    naive_max_abs_moneyness: float = 0.30
    naive_min_seconds_left: float = 15.0
    naive_instant_cancel: bool = False
    # Experiment (Dec 8 live 23:00 window, not in live code): outside the moneyness band, keep
    # quoting the side that reduces inventory, with every other no-quote rule still applied.
    reduce_outside_band: bool = False
    # Room v2b C1: the band exception only while the position is on the losing side of fair
    # (q > 0 and p < 0.5, or q < 0 and p > 0.5). Needs reduce_outside_band.
    reduce_outside_band_losing_only: bool = False
    # Room v2b C5: inside the last `stop_quoting_s`, keep quoting only the reducing side until
    # `reduce_to_close_stop_s` before the close (every other rule still applies).
    reduce_to_close: bool = False
    reduce_to_close_stop_s: float = 5.0
    # Room v2c C1: in the last `late_open_gate_s`, no quote that adds to a position already on
    # the losing side of fair (q > 0 and p < 0.5, or q < 0 and p > 0.5). 0 = off.
    late_open_gate_s: float = 0.0
    # Rule-compliant "resting exit": inside the band, with inventory held, the reducing quote rests
    # `reduce_wider_c` further from the reservation price (ask up, bid down). Outside the band
    # (reduce_outside_band) it is left at the normal price. 0 = off.
    reduce_wider_c: float = 0.0
    # Consistency round (Dec 9): with a position, price the closing quote this many cents more
    # aggressively (bid up / ask down), never crossing the other side's touch. 0 = off.
    close_inside_c: float = 0.0
    # Ramped version (room consistency C2): the concession grows linearly from 0 when the
    # position opened to `close_ramp_c` cents at the flatten time (or window end). 0 = off.
    close_ramp_c: float = 0.0
    # Quote only while the venue spread is at least this wide (cents); with a position, the
    # closing side keeps quoting. 0 = off. (2c+ spread windows won more, Dec 6 to 8.)
    min_spread_c: float = 0.0
    # Flatten at T-x: at `flatten_at_s` before the close, cancel everything, stop quoting for the
    # rest of the window, and close any position with one taker order that walks the book (forced
    # exit, order latency and the taker fee as `api_taker_theta`/`taker_rebate`). 0 = off.
    flatten_at_s: float = 0.0
    # Consistency round (Dec 9): lock in a won window. Once flat with the window's realized
    # cash (fills, net of taker fees) at least `lock_win_c` cents, stop quoting for the rest of
    # the window. 0 = off. `lock_flat_after_s`: once flat with any fill done and fewer than this
    # many seconds left, don't reopen. 0 = off.
    lock_win_c: float = 0.0
    lock_flat_after_s: float = 0.0
    # Room meanpos C4: also lock while holding. Once the window's cash plus the position marked at
    # the touch it would close at (bid for a long, ask for a short), less the taker fee, is up
    # >= `lock_win_c` cents, quote only the side that reduces the position; flat, the flat lock
    # above then holds. Needs lock_win_c > 0.
    lock_mark: bool = False
    # Window stop-loss (Dec 9 loss anatomy: losing windows avg -17.7c vs wins +9.7c, all in round
    # trips closed after an adverse move): once the window's cash plus the position marked at the
    # touch it would close at, less the taker fee, is down `stop_loss_c` cents or more, close the
    # position with one taker order (a risk exit) and quote nothing more in the window. 0 = off.
    stop_loss_c: float = 0.0
    # No averaging down (room losssize C1): while holding and the window's marked P&L (cash plus the
    # position at the touch it would close at, less the taker fee) is down `add_gate_loss_c` cents
    # or more, quote only the side that reduces the position. 0 = off.
    add_gate_loss_c: float = 0.0
    # z gates (room winsloss C1/C2, Dec 9). z = inverse-normal of the model's P(Up) for the
    # averaged settlement (index vs K in sd units of what is left). `open_z_gate`: no OPENING quote
    # (one that adds to |q|, or any quote when flat) against z when |z| >= it: no opening bid with
    # z < 0, no opening ask with z > 0. 0 = off. `lock_release_z`: the flat lock (lock_win_c) is
    # skipped while the last position's direction (long Up = +) agrees with z, |z| >= this, and at
    # least `lock_release_min_s` are left. 0 = off.
    open_z_gate: float = 0.0
    lock_release_z: float = 0.0
    lock_release_min_s: float = 120.0
    # Open on one side only (Dec 9 round-trip decomposition: favourite-side opens -0.45c a trip and
    # all 10 trips losing > 30c; longshot opens +0.62c). "longshot": an opening quote (adds to |q|,
    # or any quote when flat) only on the cheap side, i.e. bid while the mid is below 0.50 and ask
    # while it is above. "favourite": the reverse. "" = both (live).
    open_only: str = ""
    # Loss round 2 (Dec 9, outside review + decomposition):
    # `flatten_hold_absz`: at the T-90 flatten, hold a position of at most `flatten_hold_maxq`
    # contracts to settlement (no taker) while |z| >= this. Favourite trips flattened at T-90
    # averaged -9.4c vs -5.4c held. 0 = off.
    flatten_hold_absz: float = 0.0
    flatten_hold_maxq: float = 1.0
    # `fav_extra_c`: an opening quote on the favourite side (bid while mid > 0.50, ask while < 0.50)
    # rests this many cents further back, so it only fills after a bigger move. 0 = off.
    fav_extra_c: float = 0.0
    # `delta_cap_c`: no opening quote while a 1-sd 10 s BTC move would move Up by more than this
    # many cents: 100 * phi(z) * sqrt(10 / max(20, T_left - 40)) (the averaged settlement). 0 = off.
    delta_cap_c: float = 0.0
    # `ramp_losing_only`: the close ramp concedes only while the window is marked down (cash plus
    # the position at the touch it would close at < 0) or inside the last `ramp_losing_until_s`
    # before close; a winning position closes at full price (bigger wins). False = off.
    ramp_losing_only: bool = False
    # Adding to a position (outside review Q3.2): `add_block_toward_k` blocks a quote that adds
    # to |q| while the mid has moved toward 0.50 since the position opened; `add_cooldown_s`
    # blocks it for this many seconds after the position opened. Closing quotes untouched.
    add_block_toward_k: bool = False
    add_cooldown_s: float = 0.0
    # Far behind the touch (outside review exp 5): an opening quote rests `far_back_c` cents
    # behind the best price of others (bid below their best bid, ask above their best ask) and is
    # only re-priced once that target has moved `far_back_deadband_c` cents or more, so quotes age
    # and fill only on sweeps. Closing quotes keep the normal logic. 0 = off.
    far_back_c: float = 0.0
    far_back_deadband_c: float = 3.0
    # Sim fidelity (audit + outside review, Dec 9). `live_cadence`: the live app's per-side
    # placement cooldown (`min_requote_ms`) and good-till-date refresh (a quote is cancel-replaced
    # `gtd_refresh_s` before its `gtd_s` expiry). `queue_credit` False: no queue advance when
    # orders behind ours cancel (only trades ahead of us move us up). Off/True = the old sim.
    live_cadence: bool = False
    queue_credit: bool = True
    # Where the 10 s move cap takes z from: "model" (the model's P(Up)) or "mid" (the venue mid,
    # z = inverse-normal of the mid; no dependence on our vol/nowcast; outside review).
    delta_cap_src: str = "model"
    ramp_losing_until_s: float = 120.0
    # Audit #26, as-of K. None = K known from the window's first second (the old replay). A number
    # = the venue stamps K that many seconds after `window_start`; no quote before that (live waits
    # for the stamp: "K not stamped yet"). Each run starts with this unset, so the default is old.
    k_stamp_delay_s: float | None = None
    # Audit #26, mismatch veto: once K is stamped, no quoting in the window if the proxy opening
    # average (mean of the 60 one-second prints ending at window_start - 1) differs from the
    # stamped K by more than `params.k_match_bp`, as live's K-mismatch check does. Off by default.
    k_match_veto: bool = False


@dataclass(frozen=True)
class BacktestFill:
    """One simulated fill (passive maker fill or aggressive taker exit)."""

    window_start: int
    ts_ns: int
    maker_buys_up: bool
    price: float
    qty: float
    is_exit: bool = False
    fee_usd: float = 0.0
    in_cancel_race: bool = False
    trade_through: bool = False
    queue_at_place: float = 0.0
    arrive_ms: int = 0          # when the filled quote reached the book (0 for exits)


@dataclass(frozen=True)
class WindowResult:
    """Complete simulation output and Section 4.1 attribution for one window."""

    slug: str
    window_start: int
    window_end: int
    up_won: bool
    fills: tuple[BacktestFill, ...]
    attribution: WindowAttribution
    exit_fees_usd: float
    net_settlement_pnl: float
    exit_contracts: float
    cancel_race_fills: int
    cancel_race_contracts: float
    cancel_race_pnl: float
    post_only_rejects: int
    orders_placed: int
    cancels_sent: int
    exits_triggered: int
    peak_abs_q: float
    quote_uptime_s: float
    resting_uptime_s: float
    window_duration_s: float
    reason_seconds: dict[str, float]


@dataclass(frozen=True)
class BacktestSummary:
    """Aggregated Section 4.1 P&L attribution and diagnostics with window bootstrap CIs."""

    windows: int
    fills: int
    total_contracts: float
    per_window_contracts: float
    peak_abs_q: float
    round_trip_pairs: float
    round_trip_contracts: float
    leftover_contracts: float
    round_trip_share: float
    leftover_share: float
    net_edge: RatioStat
    gross_edge: RatioStat
    round_trip_capture_per_pair: RatioStat
    round_trip_contrib: RatioStat
    leftover_markout: RatioStat
    leftover_contrib: RatioStat
    leftover_win_rate: RatioStat
    exit_fee_drag: RatioStat
    exit_contracts: float
    exit_volume_share: float
    exit_fees_usd: float
    cancel_race_fills: int
    cancel_race_contracts: float
    cancel_race_fill_share: float
    cancel_race_edge: RatioStat
    post_only_rejects: int
    orders_placed: int
    cancels_sent: int
    exits_triggered: int
    quote_uptime_share: float
    resting_uptime_share: float
    reason_time_share: dict[str, float]
    max_identity_error: float
    per_window: tuple[WindowResult, ...]


# ---- Causal index & spot feed (mirrors strategy/live/index_feed.py) ----------------------


class SimIndexFeed:
    """Strictly causal replica of `strategy/live/index_feed.py` for historical replay."""

    def __init__(
        self,
        *,
        ret_s: int = 5,
        halflife_s: float = 300.0,
        keep_s: int = 1800,
    ) -> None:
        self.prints: dict[int, float] = {}
        self.ret_s = ret_s
        self.halflife_s = halflife_s
        self.keep_s = keep_s
        self.var_ewma: float | None = None
        self.n_ret: int = 0
        self.resid_bp: deque[float] = deque(maxlen=120)
        self.now_val: float | None = None
        self.now_t: float | None = None
        self.now_hist: deque[tuple[float, float]] = deque(maxlen=4000)
        self._now_at_print: float | None = None
        self.last_print_t: int | None = None

    def on_nowcast(self, t: float, v: float) -> None:
        self.now_val = float(v)
        self.now_t = float(t)
        self.now_hist.append((self.now_t, self.now_val))

    def on_print(self, s: int, v: float) -> None:
        val = float(v)
        ih = self.i_hat()
        if ih is not None and val > 0:
            self.resid_bp.append((val - ih) / val * 1e4)
        prev = self.prints.get(s - self.ret_s)
        if prev and prev > 0 and val > 0:
            r = math.log(val / prev)
            a = 1.0 - 0.5 ** (1.0 / self.halflife_s)
            x = r * r / self.ret_s
            self.var_ewma = x if self.var_ewma is None else (1.0 - a) * self.var_ewma + a * x
            self.n_ret += 1
        self.prints[s] = val
        self.last_print_t = s
        self._now_at_print = self.now_val
        if s % 60 == 0:
            cutoff = s - self.keep_s
            for old_k in [k for k in self.prints if k < cutoff]:
                del self.prints[old_k]

    def warmup(
        self,
        print_lookup: Callable[[int], float | None],
        start_sec: int,
        end_sec: int,
        spot_updates: Sequence[tuple[int, float]] = (),
    ) -> None:
        """Feed causal historical prints and spot updates in `[start_sec, end_sec]`."""
        sp_idx = 0
        n_sp = len(spot_updates)
        start_ms = start_sec * 1000
        while sp_idx < n_sp and spot_updates[sp_idx][0] < start_ms:
            sp_idx += 1
        for sec in range(start_sec, end_sec + 1):
            sec_ms = sec * 1000
            while sp_idx < n_sp and spot_updates[sp_idx][0] <= sec_ms:
                t_ms, sv = spot_updates[sp_idx]
                self.on_nowcast(t_ms / 1000.0, sv)
                sp_idx += 1
            pv = print_lookup(sec)
            if pv is not None:
                self.on_print(sec, pv)

    def print_at(self, t: float) -> float | None:
        return self.prints.get(int(round(t)))

    def i_hat(self) -> float | None:
        if self.last_print_t is None:
            return None
        v = self.prints[self.last_print_t]
        if self.now_val is None or self._now_at_print is None:
            return v
        return v + (self.now_val - self._now_at_print)

    def sigma(self, floor_bp: float, cap_bp: float) -> float:
        bp = 1e4 * math.sqrt(self.var_ewma) if self.var_ewma else floor_bp
        return min(max(bp, floor_bp), cap_bp) * 1e-4

    def s_e_bp(self) -> float | None:
        r = list(self.resid_bp)[-60:]
        return statistics.pstdev(r) if len(r) >= 10 else None

    def last_resid_bp(self, n: int = 3) -> list[float]:
        return list(self.resid_bp)[-n:]

    def move_bp(self, now: float, window_s: float) -> float | None:
        if self.now_val is None:
            return None
        cutoff = now - window_s
        old = next((v for t, v in self.now_hist if t >= cutoff), None)
        if old is None or old <= 0:
            return None
        return (self.now_val - old) / old * 1e4

    def staleness(self, now: float, index_max_s: float, spot_max_s: float) -> str | None:
        if self.last_print_t is None or now - self.last_print_t > index_max_s:
            return "index print stale"
        if self.now_t is None or now - self.now_t > spot_max_s:
            return "spot nowcast stale"
        return None


# ---- Internal matching-engine helpers ----------------------------------------------------


@dataclass
class _SimOrder:
    oid: int
    side: str               # "bid" | "ask" (Up terms)
    price: float
    qty: float
    leaves: float
    decision_ms: int
    arrive_ms: int
    p_at_quote: float
    state: str = "pending_new"   # "pending_new" | "open" | "closed"
    queue_ahead: float = 0.0
    initial_queue: float = 0.0
    cancel_sent_ms: int | None = None
    cancel_ack_ms: int | None = None


@dataclass
class _SimExitOrder:
    oid: int
    side: str               # "ask" sells Up (reduces long); "bid" buys Up (reduces short)
    qty: float
    price: float
    reason: str
    decision_ms: int
    arrive_ms: int
    done: bool = False


def _make_book(
    t_ms: int,
    best_bid: float | None,
    best_ask: float | None,
    bid_px: Sequence[float] | None,
    bid_sz: Sequence[float] | None,
    ask_px: Sequence[float] | None,
    ask_sz: Sequence[float] | None,
) -> Book:
    bids: list[tuple[float, float]] = []
    if bid_px is not None and bid_sz is not None:
        for p, s in zip(bid_px, bid_sz, strict=False):
            if p is not None and s is not None and s > 0:
                bids.append((float(p), float(s)))
    if not bids and best_bid is not None:
        bids.append((float(best_bid), 1.0))
    bids.sort(key=lambda x: x[0], reverse=True)

    asks: list[tuple[float, float]] = []
    if ask_px is not None and ask_sz is not None:
        for p, s in zip(ask_px, ask_sz, strict=False):
            if p is not None and s is not None and s > 0:
                asks.append((float(p), float(s)))
    if not asks and best_ask is not None:
        asks.append((float(best_ask), 1.0))
    asks.sort(key=lambda x: x[0])

    return Book(tuple(bids), tuple(asks), t_ms / 1000.0)


def _displayed_size(book: Book | None, side: str, price: float) -> float:
    if book is None:
        return 0.0
    levels = book.bids if side == "bid" else book.asks
    for px, sz in levels:
        if abs(px - price) < EPS:
            return sz
    return 0.0


def _make_print_lookup(
    index_prints: dict[int, float] | tuple[int, np.ndarray] | None,
) -> Callable[[int], float | None]:
    if index_prints is None:
        return lambda _s: None
    if isinstance(index_prints, tuple):
        t0, arr = index_prints
        n = int(arr.size)

        def lookup_arr(sec: int) -> float | None:
            idx = sec - t0
            if 0 <= idx < n:
                v = float(arr[idx])
                return v if math.isfinite(v) else None
            return None

        return lookup_arr
    return lambda sec: index_prints.get(sec)


def _taker_fee_net(theta: float, rebate: float, qty: float, price: float) -> float:
    """Exact US banker's-rounded per-order taker fee in USD, net of rebate. `price` is not
    rounded to the cent first: an order's average price can carry more decimals."""
    if qty <= EPS:
        return 0.0
    gross = float(us_taker_fee(f"{theta}", f"{qty:.6f}", f"{price:.6f}"))
    return gross * (1.0 - rebate)


def _open_average(feed: SimIndexFeed, window_start: float, n: int = 60) -> float | None:
    """Mean of the `n` one-second prints ending at `window_start - 1` (the proxy opening
    average live compares with the stamped K), or None when any is missing."""
    vals = [feed.print_at(int(window_start) - 1 - i) for i in range(n)]
    return None if any(v is None for v in vals) else sum(vals) / n


# The between-book propagation (audit B5) lives in `strategy/live/fair.py`, shared with the
# live app. The sim's old name stays as an alias for existing imports and the equivalence test.
_spot_propagated_mid = spot_propagated_mid


# ---- Core event-driven window simulator --------------------------------------------------


def simulate_window(
    books: pl.DataFrame,
    fills: pl.DataFrame,
    *,
    slug: str = "window",
    window_start: int,
    window_end: int,
    k: float | None,
    up_won: bool,
    index_prints: dict[int, float] | tuple[int, np.ndarray] | None = None,
    spot_updates: Sequence[tuple[int, float]] = (),
    config: BacktestConfig | None = None,
    risk: Risk | None = None,
    warmup_s: int = 3600,
) -> WindowResult:
    """Event-driven causal simulation of one window using the production strategy code.

    Parameters
    ----------
    books:
        One window's recorded book frames with columns `server_ms`, `best_bid`, `best_ask`,
        `bid_px`, `bid_sz`, `ask_px`, `ask_sz` (and optionally `recv_ms`, `state`).
    fills:
        One window's complete sided Time & Sales fills with columns `ts_ns`, `price`, `qty`,
        `taker_buys_up`.
    window_start, window_end:
        Window open and close epoch seconds.
    k:
        Opening benchmark `priceToBeat` (or `None` to compute from opening grid prints).
    up_won:
        Settled binary outcome (`True` if Up won, `False` if Down won).
    index_prints:
        1-second BRTI prints (`dict[int, float]` or `(t0, np.ndarray)`). Only prints with
        `sec <= floor(now)` are ever visible to the strategy.
    spot_updates:
        Sorted sequence of `(t_ms, price)` fast spot ticks (e.g. Coinbase BTC-USD ticker
        at local `recv_ms`, or `brti_nowcast_ws` at `calc_ms`). Strictly causal.
    config:
        `BacktestConfig` containing `LiveParams` and `LatencyModel`.
    risk:
        Optional persistent `strategy.live.risk.Risk` instance across windows. If `None`,
        a fresh `Risk(config.params)` is created for this window.
    warmup_s:
        Seconds before `window_start` to causally warm up `SimIndexFeed` (EWMA sigma and
        nowcast residuals).
    """
    cfg = config or BacktestConfig()
    p = cfg.params
    lat = cfg.latency
    risk_mgr = risk if risk is not None else Risk(p)
    print_lookup = _make_print_lookup(index_prints)

    start_ms = int(window_start) * 1000
    end_ms = int(window_end) * 1000

    # 1. Warm up causal index/spot feed strictly BEFORE `window_start`
    feed = SimIndexFeed(ret_s=p.sigma_return_s, halflife_s=p.sigma_halflife_s)
    if cfg.strategy_mode == "plan":
        warm_start = int(window_start) - max(warmup_s, 120)
        # Apply spot_lead_ms shift to spot stream consistently
        shifted_spot = (
            [(int(t) - lat.spot_lead_ms, float(v)) for t, v in spot_updates]
            if lat.spot_lead_ms != 0
            else [(int(t), float(v)) for t, v in spot_updates]
        )
        shifted_spot.sort(key=lambda x: x[0])
        feed.warmup(print_lookup, warm_start, int(window_start) - 1, shifted_spot)
    else:
        shifted_spot = []

    # 2. Build causal priority queue of exogenous market events
    heap: list[tuple[int, int, int, str, object]] = []
    ev_seq = 0

    def push(t_ms: int, pri: int, kind: str, payload: object = None) -> None:
        nonlocal ev_seq
        heapq.heappush(heap, (int(t_ms), pri, ev_seq, kind, payload))
        ev_seq += 1

    # 2a. Books -> VENUE_BOOK at `server_ms`, STRATEGY_BOOK at `book_seen_ms`
    if not books.is_empty():
        has_recv = "recv_ms" in books.columns and lat.use_recorded_recv_ms
        has_state = "state" in books.columns
        cols = ["server_ms", "best_bid", "best_ask", "bid_px", "bid_sz", "ask_px", "ask_sz"]
        if has_recv:
            cols.append("recv_ms")
        if has_state:
            cols.append("state")
        bk = books.filter(pl.col("server_ms").is_not_null()).sort("server_ms")
        for row in bk.select(cols).iter_rows():
            srv_ms = int(row[0])
            if srv_ms > end_ms + 5000:
                continue
            bb, ba, bpx, bsz, apx, asz = row[1:7]
            idx_extra = 7
            recv_ms = srv_ms
            if has_recv:
                rv = row[idx_extra]
                if rv is not None:
                    recv_ms = max(srv_ms, int(rv))
                idx_extra += 1
            state = "MARKET_STATE_OPEN"
            if has_state:
                st = row[idx_extra]
                if st is not None:
                    state = str(st)
            seen_ms = recv_ms + lat.book_lag_ms
            venue_b = _make_book(srv_ms, bb, ba, bpx, bsz, apx, asz)
            push(srv_ms, _PRI_VENUE_BOOK, "venue_book", (venue_b, state))
            if seen_ms <= end_ms:
                seen_b = _make_book(seen_ms, bb, ba, bpx, bsz, apx, asz)
                push(seen_ms, _PRI_STRATEGY_BOOK, "strategy_book", (seen_b, state))

    # 2b. Complete sided Time & Sales fills -> TAKER_FILL at `ts_ns // 1_000_000`
    if not fills.is_empty():
        fl = fills.filter(pl.col("taker_buys_up").is_not_null()).sort("ts_ns")
        for ts_ns, price, qty, taker_buys_up in fl.select(
            "ts_ns", "price", "qty", "taker_buys_up"
        ).iter_rows():
            t_ms = int(ts_ns) // 1_000_000
            if t_ms < start_ms or t_ms > end_ms:
                continue
            push(
                t_ms,
                _PRI_TAKER_FILL,
                "taker_fill",
                (int(ts_ns), float(price), float(qty), bool(taker_buys_up)),
            )

    # 2c. 1-second BRTI index prints inside `[window_start, window_end]`
    if cfg.strategy_mode == "plan":
        for sec in range(int(window_start), int(window_end) + 1):
            pv = print_lookup(sec)
            if pv is not None:
                push(sec * 1000 + lat.index_lag_ms, _PRI_INDEX_PRINT, "index_print", (sec, pv))

        # 2d. Fast spot updates inside `(window_start - 1s, window_end]`
        for t_ms, sv in shifted_spot:
            if start_ms - 1000 <= t_ms <= end_ms:
                push(t_ms, _PRI_SPOT_TICK, "spot_tick", sv)

        # 2e. Exact time-boundary triggers for no-quote zones & window close
        for b_s in (
            window_start + p.min_seconds_after_open,
            window_end - p.late_zone_s,
            window_end - p.stop_quoting_s,
            window_end - cfg.flatten_at_s if cfg.flatten_at_s > 0 else window_end,
            window_end,
        ):
            b_ms = int(round(b_s * 1000))
            if start_ms <= b_ms <= end_ms:
                push(b_ms, _PRI_BOUNDARY, "boundary", None)
    else:
        # Naive touch-joiner window close boundary
        stop_ms = int(round((window_end - cfg.naive_min_seconds_left) * 1000))
        if start_ms <= stop_ms <= end_ms:
            push(stop_ms, _PRI_BOUNDARY, "boundary", None)
        push(end_ms, _PRI_BOUNDARY, "boundary", None)

    # 3. Mutable matching engine & strategy state
    venue_book: Book | None = None
    venue_state: str = "MARKET_STATE_OPEN"
    seen_book: Book | None = None
    seen_state: str = "MARKET_STATE_OPEN"
    p_model_at_book: float | None = None

    orders: dict[int, _SimOrder] = {}
    active_exit: _SimExitOrder | None = None
    next_oid = 1

    inventory = 0.0
    peak_abs_q = 0.0
    last_fill_ms: dict[str, int] = {}   # side -> last maker fill (fill_pause_s)
    last_place_ms: dict[str, int] = {}  # side -> last placement (live_cadence cooldown)
    pos_open_ms = [None]                # when the current position opened (close_ramp_c)
    open_dir = [0]                      # +1 long Up / -1 short Up for the last position opened
    # Gemini audit #6: the win lock latches for the rest of the window, as live `_locked` does.
    # Once the lock_win_c condition has fired, flat means no quotes and holding means only the
    # quotes that reduce the position, even if a later fill and a losing close take the cash
    # back below lock_win_c. Never set when lock_win_c == 0.
    win_locked = [False]
    open_mid = [None]                   # venue mid when the current position opened
    last_z = [None]                     # z from the latest model fair (open_z_gate, lock_release_z)
    k_mismatch: list[bool | None] = [None]   # proxy K vs stamped K (k_match_veto), once known
    sim_fills: list[BacktestFill] = []

    post_only_rejects = 0
    orders_placed = 0
    cancels_sent = 0
    exits_triggered = 0

    # Uptime and no-quote breakdown accounting over `[start_ms, end_ms]`
    reason_ms: dict[str, int] = {}
    current_state_label = "initializing"
    last_accounting_ms = start_ms
    resting_uptime_ms = 0

    def has_open_maker() -> bool:
        return any(o.state == "open" for o in orders.values())

    def advance_accounting(t_ms: int, new_label: str | None = None) -> None:
        nonlocal last_accounting_ms, current_state_label, resting_uptime_ms
        clamped = min(max(t_ms, start_ms), end_ms)
        if clamped > last_accounting_ms:
            dt = clamped - last_accounting_ms
            reason_ms[current_state_label] = reason_ms.get(current_state_label, 0) + dt
            if has_open_maker():
                resting_uptime_ms += dt
            last_accounting_ms = clamped
        if new_label is not None:
            current_state_label = new_label

    def side_orders(side: str) -> list[_SimOrder]:
        return [o for o in orders.values() if o.side == side and o.state != "closed"]

    def send_cancel(o: _SimOrder, t_ms: int) -> None:
        nonlocal cancels_sent
        if o.state == "closed" or o.cancel_sent_ms is not None:
            return
        o.cancel_sent_ms = t_ms
        ack_ms = max(o.arrive_ms, t_ms + lat.cancel_latency_ms)
        o.cancel_ack_ms = ack_ms
        cancels_sent += 1
        push(ack_ms, _PRI_CANCEL_ACK, "cancel_ack", o.oid)

    def cancel_all(t_ms: int) -> None:
        for o in list(orders.values()):
            send_cancel(o, t_ms)

    def send_order(want: Want, t_ms: int, p_at_quote: float) -> None:
        nonlocal next_oid, orders_placed
        if want.qty <= EPS:
            return
        oid = next_oid
        next_oid += 1
        arrive_ms = t_ms + lat.order_latency_ms
        o = _SimOrder(
            oid=oid,
            side=want.side,
            price=round(want.price, 2),
            qty=want.qty,
            leaves=want.qty,
            decision_ms=t_ms,
            arrive_ms=arrive_ms,
            p_at_quote=p_at_quote,
        )
        orders[oid] = o
        orders_placed += 1
        push(arrive_ms, _PRI_ORDER_ARRIVE, "order_arrive", oid)

    def send_exit(ext: Exit, t_ms: int) -> None:
        nonlocal active_exit, next_oid, exits_triggered
        if active_exit is not None and not active_exit.done:
            return
        cancel_all(t_ms)
        oid = next_oid
        next_oid += 1
        arrive_ms = t_ms + lat.order_latency_ms
        if ext.reason.startswith("forced"):
            # Live flattens only after every cancel is acknowledged and the position is read
            # back (audit #23: "orders still settling after the cancel; try again"). Our cancels
            # are acked at their ack times, so the flatten leaves after the last of them.
            acks = [o.cancel_ack_ms for o in orders.values() if o.cancel_ack_ms is not None]
            arrive_ms = max(arrive_ms, max(acks, default=t_ms))
        active_exit = _SimExitOrder(
            oid=oid,
            side=ext.side,
            qty=ext.qty,
            price=round(ext.price, 2),
            reason=ext.reason,
            decision_ms=t_ms,
            arrive_ms=arrive_ms,
        )
        exits_triggered += 1
        push(arrive_ms, _PRI_EXIT_ARRIVE, "exit_arrive", oid)

    def _eval_naive_touch(t_ms: int) -> None:
        """Naive venue-reactive touch-joiner with inventory cap `p.q_max` (E3 baseline)."""
        if t_ms < start_ms or t_ms >= end_ms:
            return
        now = t_ms / 1000.0
        b = seen_book
        ok = (
            b is not None
            and seen_state == "MARKET_STATE_OPEN"
            and b.bid is not None
            and b.ask is not None
            and (window_end - now) > cfg.naive_min_seconds_left
            and abs(b.mid - 0.5) < cfg.naive_max_abs_moneyness
        )
        advance_accounting(t_ms, "quoting" if ok else "outside naive target")
        for side in ("bid", "ask"):
            touch = None if b is None else (b.bid if side == "bid" else b.ask)
            avail = (
                max(0.0, p.q_max - inventory)
                if side == "bid"
                else max(0.0, p.q_max + inventory)
            )
            order_sz = min(p.size, avail)
            allowed = ok and touch is not None and order_sz > EPS
            existing = side_orders(side)
            for o in existing:
                if not allowed or abs(touch - o.price) > EPS:
                    if cfg.naive_instant_cancel and o.state == "open":
                        o.state = "closed"
                        orders.pop(o.oid, None)
                    else:
                        send_cancel(o, t_ms)
            if allowed and not side_orders(side):
                send_order(Want(side, float(touch), order_sz), t_ms, float(b.mid))

    def _eval_plan_strategy(t_ms: int, *, book_refreshed: bool = False) -> None:
        """Production strategy decision using `fair.py`, `quoter.py`, `exits.py`, `risk.py`."""
        nonlocal p_model_at_book
        if t_ms < start_ms or t_ms >= end_ms:
            if t_ms >= end_ms:
                cancel_all(t_ms)
            return
        now = t_ms / 1000.0

        if cfg.use_risk_manager and (reason := risk_mgr.paused(now)):
            advance_accounting(t_ms, f"breaker: {reason}")
            cancel_all(t_ms)
            return

        if seen_book is None:
            advance_accounting(t_ms, "no venue book")
            cancel_all(t_ms)
            return
        if seen_state != "MARKET_STATE_OPEN":
            advance_accounting(t_ms, f"market {seen_state.removeprefix('MARKET_STATE_').lower()}")
            cancel_all(t_ms)
            return
        if now - seen_book.recv > p.book_stale_s:
            advance_accounting(t_ms, "venue book stale")
            cancel_all(t_ms)
            return

        late = (
            window_end - now < 120.0
            and seen_book.mid is not None
            and p.late_zone_lo < seen_book.mid < p.late_zone_hi
        )
        spot_max = p.spot_stale_late_s if late else p.spot_stale_s
        if bad := feed.staleness(now, p.index_stale_s, spot_max):
            advance_accounting(t_ms, bad)
            cancel_all(t_ms)
            return

        if feed.n_ret < p.sigma_min_obs:
            advance_accounting(t_ms, "warming up: volatility")
            cancel_all(t_ms)
            return

        s_e = cfg.fixed_s_e_bp if cfg.fixed_s_e_bp is not None else feed.s_e_bp()
        if s_e is None:
            advance_accounting(t_ms, "warming up: nowcast residuals")
            cancel_all(t_ms)
            return

        sigma = feed.sigma(p.sigma_floor_bp, p.sigma_cap_bp)
        sigma_bp = sigma * 1e4
        if cfg.use_risk_manager and risk_mgr.spot_shock(
            feed.move_bp(now, p.spot_shock_window_s), sigma_bp
        ):
            advance_accounting(t_ms, "spot shock")
            cancel_all(t_ms)
            return

        i_hat = feed.i_hat()
        if i_hat is None:
            advance_accounting(t_ms, "no index print")
            cancel_all(t_ms)
            return

        # As-of K (audit #26): live quotes only once the venue has stamped K, and not at all when
        # the stamped K disagrees with our proxy opening average (`k_match_bp`).
        if cfg.k_stamp_delay_s is not None and (
                k is None or now < float(window_start) + cfg.k_stamp_delay_s):
            advance_accounting(t_ms, "K not stamped yet")
            cancel_all(t_ms)
            return
        if cfg.k_match_veto and k is not None and k_mismatch[0] is None:
            ko = _open_average(feed, window_start)
            k_mismatch[0] = ko is not None and abs(ko - k) / k * 1e4 > p.k_match_bp
        if k_mismatch[0]:
            advance_accounting(t_ms, "K mismatch")
            cancel_all(t_ms)
            return

        # Compute base discrete-grid model fair value via `strategy/live/fair.py`
        try:
            fv_base = fair(
                now,
                float(window_start),
                float(window_end),
                k,
                feed.print_at,
                i_hat,
                sigma,
                s_e,
                seen_book.mid,
                p.model_weight,
            )
        except ValueError:
            advance_accounting(t_ms, "missing index print")
            cancel_all(t_ms)
            return

        if book_refreshed or p_model_at_book is None:
            p_model_at_book = fv_base.p_model
        pm = fv_base.p_model
        last_z[0] = (statistics.NormalDist().inv_cdf(min(max(pm, 1e-6), 1 - 1e-6))
                     if pm is not None else None)

        # Spot-driven cancel-first: when quoting centers on mid (`model_weight == 0.0`),
        # propagate between-book spot innovations (`fair.propagate`, the live app's function)
        # so stale resting quotes are cancelled immediately via `keep_resting()` BEFORE the
        # venue book updates.
        if cfg.spot_cancel_first and p.model_weight == 0.0:
            fv = propagate(fv_base, seen_book.mid, p_model_at_book)
        else:
            fv = fv_base

        if cfg.fixed_s_e_bp is not None:
            nowcast_ok = cfg.fixed_s_e_bp < p.s_e_max_bp
        else:
            last3 = feed.last_resid_bp(3)
            nowcast_ok = (
                len(last3) == 3
                and all(abs(e) < p.nowcast_resid_bp for e in last3)
                and s_e < p.s_e_max_bp
            )
        widen = 0.0 if nowcast_ok else abs(fv.delta_c_per_bp) / 100.0 * s_e
        h = half_spread(p, fv.delta_c_per_bp, sigma_bp, widen)

        # Historical book does NOT include our simulated orders -> already "others' book".
        empty_own: dict[str, dict[float, float]] = {"bid": {}, "ask": {}}

        ext: Exit | None = None
        if cfg.use_exit_manager:
            # Evaluate exit_decision against `fv_base.p` (never against a spot-shifted
            # `propagate` output paired with a stale pre-move `seen_book`, which would mistake a
            # stale venue touch for a profitable taker exit; spot_cancel_first is strictly
            # cancel-first for resting quotes per plan 7.4).
            # Book age as app.py `_exit`: the strategy's view of the venue book (its receive
            # time, `seen_book.recv`) against the time of the spot nowcast the fair value uses.
            fair_t = feed.now_t if feed.now_t is not None else now
            book_age = max(0.0, fair_t - seen_book.recv)
            ext = exit_decision(
                inventory,
                fv_base.p,
                h,
                p.q_max,
                seen_book.best_excluding("bid", empty_own["bid"]),
                seen_book.best_excluding("ask", empty_own["ask"]),
                p.api_taker_theta,
                p.taker_rebate,
                buffer=p.exit_buffer,
                min_qty=p.exit_min_qty,
                fee_unrebated=p.exit_fee_unrebated,
                book_age_s=book_age,
                max_book_age_s=p.exit_book_max_age_s,
                gamma=p.inv_gamma,                 # flat, as live `_exit` (council 2026-12-08)
            )

        if ext is not None and (active_exit is None or active_exit.done):
            advance_accounting(t_ms, f"exit: {ext.reason}")
            send_exit(ext, t_ms)
            return

        reason = no_quote_reason(
            p,
            now=now,
            start=float(window_start),
            end=float(window_end),
            p_fair=fv.p,
            mid=seen_book.mid,
            delta_c_per_bp=fv.delta_c_per_bp,
            sigma_bp=sigma_bp,
            h=h,
            nowcast_ok=nowcast_ok,
            resting=any(o.state != "closed" and o.cancel_sent_ms is None
                        for o in orders.values()),
        )
        reduce_only = False
        losing = (inventory > 0 and fv.p < 0.5) or (inventory < 0 and fv.p > 0.5)
        if (reason == "last seconds" and cfg.reduce_to_close and abs(inventory) > 1e-9):
            reason = no_quote_reason(
                replace(p, stop_quoting_s=cfg.reduce_to_close_stop_s, late_zone_s=0.0),
                now=now, start=float(window_start), end=float(window_end), p_fair=fv.p,
                mid=seen_book.mid, delta_c_per_bp=fv.delta_c_per_bp, sigma_bp=sigma_bp, h=h,
                nowcast_ok=nowcast_ok, resting=False,
            )
            reduce_only = reason is None
        if (reason == "outside moneyness band"
                and (cfg.reduce_outside_band or p.reduce_outside_band)
                and abs(inventory) > 1e-9
                and (losing or not cfg.reduce_outside_band_losing_only)):
            reason = no_quote_reason(
                replace(p, min_abs_moneyness=0.0, max_abs_moneyness=0.5),
                now=now, start=float(window_start), end=float(window_end), p_fair=fv.p,
                mid=seen_book.mid, delta_c_per_bp=fv.delta_c_per_bp, sigma_bp=sigma_bp, h=h,
                nowcast_ok=nowcast_ok, resting=False,
            )
            reduce_only = reason is None
        if reason is not None:
            advance_accounting(t_ms, reason)
            cancel_all(t_ms)
            return

        wants, r = target_quotes(p, fv.p, h, inventory, seen_book, empty_own, cfg.tick,
                                 left_s=float(window_end) - now)
        if (cfg.min_spread_c > 0 and seen_book.bid is not None and seen_book.ask is not None
                and (seen_book.ask - seen_book.bid) * 100 < cfg.min_spread_c - 1e-6):
            wants = [w for w in wants
                     if abs(inventory) > 1e-9 and (w.side == "ask") == (inventory > 0)]
        if reduce_only:
            wants = [w for w in wants if (w.side == "ask") == (inventory > 0)]
        elif cfg.reduce_wider_c > 0 and abs(inventory) > 1e-9:
            x = cfg.reduce_wider_c / 100
            def wider(w):
                if w.side == "ask" and inventory > 0:
                    return replace(w, price=min(0.99, round(w.price + x, 2)))
                if w.side == "bid" and inventory < 0:
                    return replace(w, price=max(0.01, round(w.price - x, 2)))
                return w
            wants = [wider(w) for w in wants]
        if win_locked[0] and abs(inventory) > 1e-9:
            # Latched win lock (Gemini audit #6): only the quote that reduces the position, sized
            # to it as live `_decide` does (`min(x.qty, abs(q))`), so it cannot flip the sign.
            wants = [replace(w, qty=min(w.qty, abs(inventory)))
                     for w in wants if (w.side == "ask") == (inventory > 0)]
        ramp_x = 0.0
        if cfg.close_ramp_c > 0 and abs(inventory) > 1e-9 and pos_open_ms[0] is not None:
            t_close = end_ms - int(cfg.flatten_at_s * 1000)
            span = max(t_close - pos_open_ms[0], 1)
            ramp_x = cfg.close_ramp_c * min(1.0, max(0.0, (t_ms - pos_open_ms[0]) / span))
            if cfg.ramp_losing_only and end_ms - t_ms > cfg.ramp_losing_until_s * 1000:
                px_c = seen_book.bid if inventory > 0 else seen_book.ask
                if px_c is not None:
                    cash = sum((-1 if f.maker_buys_up else 1) * f.price * f.qty - f.fee_usd
                               for f in sim_fills)
                    if cash + inventory * px_c >= 0:
                        ramp_x = 0.0
        if (cfg.close_inside_c > 0 or ramp_x > 0) and abs(inventory) > 1e-9:
            x = (cfg.close_inside_c + ramp_x) / 100
            def inside(w):
                if w.side == "ask" and inventory > 0:
                    floor = (seen_book.bid + cfg.tick) if seen_book.bid is not None else w.price
                    return replace(w, price=round(max(w.price - x, floor, 0.01), 2))
                if w.side == "bid" and inventory < 0:
                    cap = (seen_book.ask - cfg.tick) if seen_book.ask is not None else w.price
                    return replace(w, price=round(min(w.price + x, cap, 0.99), 2))
                return w
            wants = [inside(w) for w in wants]
        def _opening(w):
            return abs(inventory) <= 1e-9 or (w.side == "bid") == (inventory > 0)
        if abs(inventory) > 1e-9 and (cfg.add_block_toward_k or cfg.add_cooldown_s > 0):
            def adding(w):
                return (w.side == "bid") == (inventory > 0)
            block = (cfg.add_cooldown_s > 0 and pos_open_ms[0] is not None
                     and t_ms - pos_open_ms[0] < cfg.add_cooldown_s * 1000)
            if (cfg.add_block_toward_k and open_mid[0] is not None and seen_book.mid is not None
                    and abs(seen_book.mid - 0.5) < abs(open_mid[0] - 0.5) - 1e-9):
                block = True
            if block:
                wants = [w for w in wants if not adding(w)]
        if cfg.fav_extra_c > 0 and seen_book.mid is not None:
            fav = "bid" if seen_book.mid > 0.5 else "ask"
            x = cfg.fav_extra_c / 100

            def back(w):
                if w.side != fav or not _opening(w):
                    return w
                px = w.price - x if fav == "bid" else w.price + x
                return replace(w, price=round(min(0.99, max(0.01, px)), 2))
            wants = [back(w) for w in wants]
        cap = cfg.delta_cap_c or p.delta_cap_c          # same name in [live]: the live app's cap
        src = cfg.delta_cap_src if cfg.delta_cap_src != "model" else p.delta_cap_src
        zc = last_z[0]
        if src == "mid" and seen_book.mid is not None:
            zc = statistics.NormalDist().inv_cdf(min(max(seen_book.mid, 1e-6), 1 - 1e-6))
        if cap > 0 and zc is not None:
            nd = statistics.NormalDist()
            t_eff = max(20.0, float(window_end) - now - 40.0)
            d10 = 100 * nd.pdf(zc) * math.sqrt(10.0 / t_eff)
            if d10 > cap:
                wants = [w for w in wants if not _opening(w)]
        if cfg.open_only in ("longshot", "favourite") and seen_book.mid is not None:
            fav_side = "bid" if seen_book.mid > 0.5 else "ask"
            blocked_side = fav_side if cfg.open_only == "longshot" else (
                "ask" if fav_side == "bid" else "bid")
            def opening_(w):
                return abs(inventory) <= 1e-9 or (w.side == "bid") == (inventory > 0)
            wants = [w for w in wants if not (opening_(w) and w.side == blocked_side)]
        if cfg.open_z_gate > 0 and last_z[0] is not None and abs(last_z[0]) >= cfg.open_z_gate:
            z = last_z[0]
            def opening(w):
                return abs(inventory) <= 1e-9 or (w.side == "bid") == (inventory > 0)
            wants = [w for w in wants if not (opening(w) and (w.side == "bid") == (z < 0))]
        if cfg.add_gate_loss_c > 0 and abs(inventory) > 1e-9 and sim_fills:
            px = seen_book.bid if inventory > 0 else seen_book.ask
            if px is not None:
                cash = sum((-1 if f.maker_buys_up else 1) * f.price * f.qty - f.fee_usd
                           for f in sim_fills)
                fee = _taker_fee_net(p.api_taker_theta, p.taker_rebate, abs(inventory), px)
                if (cash + inventory * px - fee) * 100 <= -cfg.add_gate_loss_c + 1e-9:
                    wants = [w for w in wants if (w.side == "ask") == (inventory > 0)]
        if cfg.lock_mark and cfg.lock_win_c > 0 and abs(inventory) > 1e-9 and sim_fills:
            px = seen_book.bid if inventory > 0 else seen_book.ask
            if px is not None:
                cash = sum((-1 if f.maker_buys_up else 1) * f.price * f.qty - f.fee_usd
                           for f in sim_fills)
                fee = _taker_fee_net(p.api_taker_theta, p.taker_rebate, abs(inventory), px)
                if (cash + inventory * px - fee) * 100 >= cfg.lock_win_c - 1e-9:
                    wants = [w for w in wants if (w.side == "ask") == (inventory > 0)]
        if p.fill_pause_s > 0:
            wants = [w for w in wants
                     if t_ms - last_fill_ms.get(w.side, -10**18) >= p.fill_pause_s * 1000]
        if (cfg.late_open_gate_s > 0 and float(window_end) - now < cfg.late_open_gate_s
                and losing):
            wants = [w for w in wants if (w.side == "ask") == (inventory > 0)]
        if cfg.use_risk_manager:
            # Resting quantities as app.py `_own` sums them: every order we still have up,
            # pending or not yet cancel-acked.
            rest_bid = sum(o.leaves for o in orders.values() if o.side == "bid")
            rest_ask = sum(o.leaves for o in orders.values() if o.side == "ask")
            blocked = risk_mgr.blocked_sides(
                inventory, fv.p, fv.delta_c_per_bp,
                resting_bid=rest_bid, resting_ask=rest_ask, size=p.size,
                left_s=float(window_end) - now,
            )
            wants = [w for w in wants if w.side not in blocked]
        else:
            blocked = {}

        if wants:
            advance_accounting(t_ms, "quoting")
        else:
            why = "; ".join(f"{s} blocked: {r_}" for s, r_ in blocked.items()) or "inventory limit"
            advance_accounting(t_ms, why)

        def opening_side(side):
            return abs(inventory) <= 1e-9 or (side == "bid") == (inventory > 0)
        if cfg.far_back_c > 0:
            x = cfg.far_back_c / 100

            def far(w):
                if not opening_side(w.side):
                    return w
                ob = seen_book.best_excluding(w.side, empty_own[w.side])
                if ob is None:
                    return w
                px = ob - x if w.side == "bid" else ob + x
                return replace(w, price=round(min(0.99, max(0.01, px)), 2))
            wants = [far(w) for w in wants]
        wanted = {w.side: w for w in wants}
        # Cancel-first evaluation of existing resting / pending orders
        for side in ("bid", "ask"):
            want = wanted.get(side)
            others_best = seen_book.best_excluding(side, empty_own[side])
            for o in side_orders(side):
                if o.cancel_sent_ms is not None:
                    continue
                if (cfg.live_cadence and p.gtd_s > 0
                        and t_ms - o.arrive_ms >= (p.gtd_s - p.gtd_refresh_s) * 1000):
                    send_cancel(o, t_ms)          # live refreshes good-till-date quotes
                    continue
                if cfg.far_back_c > 0 and opening_side(side):
                    band = cfg.far_back_deadband_c / 100 - 1e-9
                    if want is None or abs(o.price - want.price) >= band:
                        send_cancel(o, t_ms)
                    continue
                if not keep_resting(
                    o.side,
                    o.price,
                    want.price if want is not None else None,
                    p_fair=fv.p,
                    p_at_quote=o.p_at_quote,
                    r=r,
                    h=h,
                    theta=p.theta,
                    others_best=others_best,
                    chase_touch=p.chase_touch,
                ):
                    send_cancel(o, t_ms)

        # Place new quotes only on sides with no active/pending/cancelling order (cancel-first)
        for side, want in wanted.items():
            if not side_orders(side):
                if (cfg.live_cadence and p.min_requote_ms > 0
                        and t_ms - last_place_ms.get(side, -10**18) < p.min_requote_ms):
                    continue
                last_place_ms[side] = t_ms
                send_order(want, t_ms, fv.p)

    flat_done = [False]
    stopped = [False]

    def evaluate(t_ms: int, *, book_refreshed: bool = False) -> None:
        if cfg.stop_loss_c > 0 and cfg.strategy_mode != "naive_touch" and seen_book is not None:
            if stopped[0]:
                advance_accounting(t_ms, "window stop-loss: no quotes")
                cancel_all(t_ms)
                return
            if sim_fills and active_exit is None:
                cash = sum((-1 if f.maker_buys_up else 1) * f.price * f.qty - f.fee_usd
                           for f in sim_fills)
                held = abs(inventory) > 1e-9
                px = (seen_book.bid if inventory > 0 else seen_book.ask) if held else 0.0
                if px is not None:
                    fee = (_taker_fee_net(p.api_taker_theta, p.taker_rebate, abs(inventory), px)
                           if abs(inventory) > 1e-9 else 0.0)
                    if (cash + inventory * px - fee) * 100 <= -cfg.stop_loss_c + 1e-9:
                        stopped[0] = True
                        advance_accounting(t_ms, "window stop-loss")
                        cancel_all(t_ms)
                        if abs(inventory) > 1e-9:
                            send_exit(Exit(side="ask" if inventory > 0 else "bid",
                                           qty=abs(inventory), price=float(px),
                                           reason="window stop-loss"), t_ms)
                        return
        if (cfg.flatten_at_s > 0 and cfg.strategy_mode != "naive_touch"
                and t_ms >= end_ms - int(cfg.flatten_at_s * 1000)):
            if (not flat_done[0] and cfg.flatten_hold_absz > 0 and abs(inventory) > 1e-9
                    and abs(inventory) <= cfg.flatten_hold_maxq + 1e-9 and last_z[0] is not None
                    and abs(last_z[0]) >= cfg.flatten_hold_absz):
                flat_done[0] = True           # hold to settlement: no taker order
            if not flat_done[0] and abs(inventory) > 1e-9 and seen_book is not None:
                # Live refuses a flatten off a stale or closed book ("book not usable") and
                # retries; the sim waits for the next event the same way (audit #23).
                usable = (seen_state == "MARKET_STATE_OPEN"
                          and t_ms / 1000.0 - seen_book.recv <= p.book_stale_s)
                side = "ask" if inventory > 0 else "bid"
                px = seen_book.bid if side == "ask" else seen_book.ask
                if not usable:
                    advance_accounting(t_ms, "flatten: no usable book")
                    cancel_all(t_ms)
                    return
                if px is not None:
                    flat_done[0] = True
                    advance_accounting(t_ms, "flatten at T-x")
                    send_exit(Exit(side=side, qty=abs(inventory), price=float(px),
                                   reason="forced flatten at T-x"), t_ms)
                    return
            advance_accounting(t_ms, "flattened: no quotes")
            cancel_all(t_ms)
            return
        # Gemini audit #6: a latched win lock stays latched (live `_locked`). Flat, it quotes
        # nothing; holding, `_eval_plan_strategy` keeps only the reducing quote.
        if (cfg.lock_win_c > 0 and win_locked[0] and cfg.strategy_mode != "naive_touch"
                and abs(inventory) <= 1e-9):
            advance_accounting(t_ms, "locked: flat")
            cancel_all(t_ms)
            return
        if ((cfg.lock_win_c > 0 or cfg.lock_flat_after_s > 0)
                and cfg.strategy_mode != "naive_touch" and sim_fills and abs(inventory) <= 1e-9):
            cash = sum((-1 if f.maker_buys_up else 1) * f.price * f.qty - f.fee_usd
                       for f in sim_fills)
            z = last_z[0]
            release = (cfg.lock_release_z > 0 and z is not None and abs(z) >= cfg.lock_release_z
                       and open_dir[0] * z > 0
                       and end_ms - t_ms >= cfg.lock_release_min_s * 1000)
            win_hit = cfg.lock_win_c > 0 and cash * 100 >= cfg.lock_win_c - 1e-9 and not release
            if win_hit:
                # Live has no z-release, so only the lock_win_c condition latches (not the
                # lock_flat_after_s path, which is a time rule).
                win_locked[0] = True
            if win_hit or (cfg.lock_flat_after_s > 0
                           and end_ms - t_ms < cfg.lock_flat_after_s * 1000):
                advance_accounting(t_ms, "locked: flat")
                cancel_all(t_ms)
                return
        if cfg.strategy_mode == "naive_touch":
            _eval_naive_touch(t_ms)
        else:
            _eval_plan_strategy(t_ms, book_refreshed=book_refreshed)

    # 4. Run strict causal event loop
    last_t_ms = -10**18
    while heap:
        t_ms, _pri, _seq, kind, payload = heapq.heappop(heap)
        if t_ms < last_t_ms:
            raise AssertionError(f"causality violation: {t_ms} < {last_t_ms}")
        last_t_ms = t_ms

        if kind == "index_print":
            sec, pv = payload  # type: ignore[misc]
            feed.on_print(int(sec), float(pv))
            if start_ms <= t_ms < end_ms:
                evaluate(t_ms)

        elif kind == "venue_book":
            vb, vst = payload  # type: ignore[misc]
            venue_book = vb
            venue_state = vst
            # Conservative queue shrinkage on true venue depth changes: applied after this
            # millisecond's prints (`queue_sync`, audit #24)
            if cfg.queue_credit:
                push(t_ms, _PRI_QUEUE_SYNC, "queue_sync", None)

        elif kind == "queue_sync":
            for o in orders.values():
                if o.state != "open":
                    continue
                shown = _displayed_size(venue_book, o.side, o.price)
                touch = venue_book.bid if o.side == "bid" else venue_book.ask
                if touch is not None:
                    at_or_behind = (
                        o.price <= touch + EPS if o.side == "bid" else o.price >= touch - EPS
                    )
                    if at_or_behind:
                        o.queue_ahead = min(o.queue_ahead, shown)

        elif kind == "order_arrive":
            oid = int(payload)  # type: ignore[arg-type]
            o = orders.get(oid)
            if o is None or o.state != "pending_new":
                continue
            # Reject on arrival against the true current venue book. A post-only order that
            # would cross the touch is the routine post-only reject: `on_order(postonly=True)`,
            # as app.py `_is_postonly_reject` classifies it. A market that is not open refuses
            # for another reason (ASSUMPTION: a genuine error, counted toward the error-rate
            # breaker, not the post-only one).
            closed_venue = venue_book is None or venue_state != "MARKET_STATE_OPEN"
            crosses = False
            if not closed_venue:
                if o.side == "bid":
                    crosses = venue_book.ask is not None and o.price >= venue_book.ask - EPS
                else:
                    crosses = venue_book.bid is not None and o.price <= venue_book.bid + EPS

            if closed_venue or crosses:
                if crosses:
                    post_only_rejects += 1
                o.state = "closed"
                orders.pop(oid, None)
                if cfg.use_risk_manager and cfg.strategy_mode == "plan":
                    risk_mgr.on_order(t_ms / 1000.0, False, postonly=crosses)
                continue

            if cfg.use_risk_manager and cfg.strategy_mode == "plan":
                risk_mgr.on_order(t_ms / 1000.0, True)

            # Determine initial back-of-queue position
            touch = venue_book.bid if o.side == "bid" else venue_book.ask
            if touch is not None and (
                (o.side == "bid" and o.price > touch + EPS)
                or (o.side == "ask" and o.price < touch - EPS)
            ):
                q_ahead = 0.0
            else:
                q_ahead = _displayed_size(venue_book, o.side, o.price)
            o.queue_ahead = q_ahead
            o.initial_queue = q_ahead
            o.state = "open"
            advance_accounting(t_ms)

        elif kind == "exit_arrive":
            oid = int(payload)  # type: ignore[arg-type]
            if active_exit is None or active_exit.oid != oid or active_exit.done:
                continue
            active_exit.done = True
            if venue_book is None or venue_state != "MARKET_STATE_OPEN":
                continue
            # Ensure we only reduce current inventory (never flip sign)
            if active_exit.side == "ask":
                max_red = max(0.0, inventory)
                opp_levels = venue_book.bids
                crosses_fn = lambda px, lim=active_exit.price: px >= lim - EPS  # noqa: E731
            else:
                max_red = max(0.0, -inventory)
                opp_levels = venue_book.asks
                crosses_fn = lambda px, lim=active_exit.price: px <= lim + EPS  # noqa: E731
            # One limit order at the touch it was sent with (audit #23): it fills at that price or
            # better against the book on arrival, and any remainder is unfilled. Forced flattens
            # are limited the same way (they used to walk every deeper level).
            rem = min(active_exit.qty, max_red)
            maker_buys = active_exit.side == "bid"
            exit_fills: list[tuple[float, float]] = []
            for lv_px, lv_sz in opp_levels:
                if rem <= EPS:
                    break
                if not crosses_fn(lv_px):
                    break
                got = min(rem, lv_sz) if lv_sz > EPS else rem
                if got <= EPS:
                    continue
                exit_fills.append((float(lv_px), got))
                rem -= got
            # The commission is rounded once per order, on its total quantity at the average
            # price, not once per level (audit #23).
            tot_q = sum(q for _, q in exit_fills)
            order_fee = (_taker_fee_net(p.api_taker_theta, p.taker_rebate, tot_q,
                                        sum(px * q for px, q in exit_fills) / tot_q)
                         if tot_q > EPS else 0.0)
            for i, (lv_px, got) in enumerate(exit_fills):
                inventory += got if maker_buys else -got
                peak_abs_q = max(peak_abs_q, abs(inventory))
                sim_fills.append(
                    BacktestFill(
                        window_start=window_start,
                        ts_ns=t_ms * 1_000_000,
                        maker_buys_up=maker_buys,
                        price=lv_px,
                        qty=got,
                        is_exit=True,
                        fee_usd=order_fee if i == 0 else 0.0,
                        in_cancel_race=False,
                        trade_through=False,
                        queue_at_place=0.0,
                    )
                )
            evaluate(t_ms)

        elif kind == "cancel_ack":
            oid = int(payload)  # type: ignore[arg-type]
            o = orders.pop(oid, None)
            if o is not None:
                advance_accounting(t_ms)
                o.state = "closed"
                if start_ms <= t_ms < end_ms:
                    evaluate(t_ms)

        elif kind == "taker_fill":
            ts_ns, price, qty, taker_buys_up = payload  # type: ignore[misc]
            # Taker buying Up lifts asks; taker selling Up hits bids
            hit_side = "ask" if taker_buys_up else "bid"
            matched_any = False
            # Audit #24: the print's own volume is the most any of our orders can take from it.
            # Orders are offered the print in price priority (the level nearest the print first),
            # and each fill draws down the budget, so one print never fills more than it traded.
            budget = float(qty)
            cands = [o for o in orders.values() if o.state == "open" and o.side == hit_side]
            cands.sort(key=lambda o: -o.price if hit_side == "bid" else o.price)
            for o in cands:
                if budget <= EPS:
                    break
                is_bid = o.side == "bid"
                not_ours = (price > o.price + EPS) if is_bid else (price < o.price - EPS)
                if not_ours:
                    continue
                through = (price < o.price - EPS) if is_bid else (price > o.price + EPS)
                if through:
                    got = min(o.leaves, budget)
                else:
                    ahead = min(o.queue_ahead, budget)     # the print clears the queue first
                    o.queue_ahead = max(0.0, o.queue_ahead - budget)
                    budget -= ahead
                    got = min(budget, o.leaves)
                budget -= got
                if got > EPS:
                    matched_any = True
                    o.leaves -= got
                    was_flat = abs(inventory) <= 1e-9
                    inventory += got if is_bid else -got
                    peak_abs_q = max(peak_abs_q, abs(inventory))
                    last_fill_ms[o.side] = t_ms
                    if abs(inventory) <= 1e-9:
                        pos_open_ms[0] = None
                    elif was_flat or pos_open_ms[0] is None:
                        pos_open_ms[0] = t_ms
                        open_dir[0] = 1 if inventory > 0 else -1
                        open_mid[0] = seen_book.mid if seen_book is not None else None
                    in_race = o.cancel_sent_ms is not None
                    sim_fills.append(
                        BacktestFill(
                            window_start=window_start,
                            ts_ns=ts_ns,
                            maker_buys_up=is_bid,
                            price=o.price,
                            qty=got,
                            is_exit=False,
                            fee_usd=0.0,
                            in_cancel_race=in_race,
                            trade_through=through,
                            queue_at_place=o.initial_queue,
                            arrive_ms=o.arrive_ms,
                        )
                    )
                    if cfg.use_risk_manager and cfg.strategy_mode == "plan":
                        risk_mgr.on_fill(t_ms / 1000.0, o.side)
                        mo_t = t_ms + 5000
                        if mo_t <= end_ms:
                            push(mo_t, _PRI_MARKOUT, "markout", (is_bid, o.price))
                    if o.leaves <= EPS:
                        advance_accounting(t_ms)
                        o.state = "closed"
                        orders.pop(o.oid, None)
            if matched_any and start_ms <= t_ms < end_ms:
                evaluate(t_ms)

        elif kind == "markout":
            is_bid, fill_px = payload  # type: ignore[misc]
            if seen_book is not None and seen_book.mid is not None:
                mo_c = 100.0 * (
                    (seen_book.mid - fill_px) if is_bid else (fill_px - seen_book.mid)
                )
                risk_mgr.on_markout(t_ms / 1000.0, mo_c)

        elif kind == "spot_tick":
            feed.on_nowcast(t_ms / 1000.0, float(payload))  # type: ignore[arg-type]
            if start_ms <= t_ms < end_ms:
                evaluate(t_ms)

        elif kind == "strategy_book":
            sb, sst = payload  # type: ignore[misc]
            seen_book = sb
            seen_state = sst
            if start_ms <= t_ms < end_ms:
                evaluate(t_ms, book_refreshed=True)

        elif kind == "boundary":
            if t_ms >= end_ms:
                advance_accounting(end_ms)
                cancel_all(end_ms)
            else:
                evaluate(t_ms)

    advance_accounting(end_ms)

    # 5. Exact Section 4.1 FIFO attribution + exit fees
    plain_fills = [
        SimFill(f.window_start, f.ts_ns, f.maker_buys_up, f.price, f.qty) for f in sim_fills
    ]
    attr = attribute_window(plain_fills, window_start, up_won)
    exit_fees = sum(f.fee_usd for f in sim_fills if f.is_exit)
    net_pnl = attr.settlement_pnl - exit_fees
    exit_contracts = sum(f.qty for f in sim_fills if f.is_exit)

    payout = 1.0 if up_won else 0.0
    race_fills = [f for f in sim_fills if f.in_cancel_race]
    race_contracts = sum(f.qty for f in race_fills)
    race_pnl = sum(
        f.qty * ((payout - f.price) if f.maker_buys_up else (f.price - payout))
        for f in race_fills
    )

    if cfg.use_risk_manager and cfg.strategy_mode == "plan":
        risk_mgr.on_window(float(window_end), net_pnl if sim_fills else None)

    reason_s = {k_r: v / 1000.0 for k_r, v in reason_ms.items()}
    win_dur = max((end_ms - start_ms) / 1000.0, 1.0)
    return WindowResult(
        slug=slug,
        window_start=window_start,
        window_end=window_end,
        up_won=up_won,
        fills=tuple(sim_fills),
        attribution=attr,
        exit_fees_usd=exit_fees,
        net_settlement_pnl=net_pnl,
        exit_contracts=exit_contracts,
        cancel_race_fills=len(race_fills),
        cancel_race_contracts=race_contracts,
        cancel_race_pnl=race_pnl,
        post_only_rejects=post_only_rejects,
        orders_placed=orders_placed,
        cancels_sent=cancels_sent,
        exits_triggered=exits_triggered,
        peak_abs_q=peak_abs_q,
        quote_uptime_s=reason_s.get("quoting", 0.0),
        resting_uptime_s=resting_uptime_ms / 1000.0,
        window_duration_s=win_dur,
        reason_seconds=reason_s,
    )


# ---- Multi-window aggregation with window-clustered bootstrap CIs ------------------------


def summarize_backtest(
    results: Sequence[WindowResult],
    *,
    reps: int = 2000,
    seed: int = 20261130,
) -> BacktestSummary:
    """Aggregate Section 4.1 attribution and execution metrics across windows."""
    res = tuple(results)
    n_win = len(res)

    tot_q = np.array([r.attribution.total_contracts for r in res], dtype=float)
    rt_pairs = np.array([r.attribution.round_trip_pairs for r in res], dtype=float)
    rt_q = np.array([r.attribution.round_trip_contracts for r in res], dtype=float)
    lo_q = np.array([r.attribution.leftover_contracts for r in res], dtype=float)
    lo_win = np.array([r.attribution.leftover_win_contracts for r in res], dtype=float)
    rt_pnl = np.array([r.attribution.round_trip_pnl for r in res], dtype=float)
    lo_pnl = np.array([r.attribution.leftover_pnl for r in res], dtype=float)
    gross_pnl = np.array([r.attribution.settlement_pnl for r in res], dtype=float)
    exit_fees = np.array([r.exit_fees_usd for r in res], dtype=float)
    net_pnl = np.array([r.net_settlement_pnl for r in res], dtype=float)
    race_q = np.array([r.cancel_race_contracts for r in res], dtype=float)
    race_pnl = np.array([r.cancel_race_pnl for r in res], dtype=float)

    net_edge = ratio_stat(net_pnl, tot_q, reps=reps, rng=np.random.default_rng(seed))
    rng = np.random.default_rng(seed + 1)
    gross_edge = ratio_stat(gross_pnl, tot_q, reps=reps, rng=rng)
    rt_pair_stat = ratio_stat(rt_pnl, rt_pairs, reps=reps, rng=rng)
    rt_contrib = ratio_stat(rt_pnl, tot_q, reps=reps, rng=rng)
    lo_markout = ratio_stat(lo_pnl, lo_q, reps=reps, rng=rng)
    lo_contrib = ratio_stat(lo_pnl, tot_q, reps=reps, rng=rng)
    lo_win_rate = ratio_stat(lo_win, lo_q, reps=reps, rng=rng)
    exit_fee_drag = ratio_stat(exit_fees, tot_q, reps=reps, rng=rng)
    race_edge = ratio_stat(race_pnl, race_q, reps=reps, rng=rng)

    sum_tot = float(tot_q.sum())
    sum_rt_q = float(rt_q.sum())
    sum_lo_q = float(lo_q.sum())
    sum_exit_q = float(sum(r.exit_contracts for r in res))
    sum_race_q = float(race_q.sum())

    total_dur = sum(r.window_duration_s for r in res)
    reason_totals: dict[str, float] = {}
    for r in res:
        for k_r, v in r.reason_seconds.items():
            reason_totals[k_r] = reason_totals.get(k_r, 0.0) + v
    reason_shares = (
        {
            k_r: v / total_dur
            for k_r, v in sorted(reason_totals.items(), key=lambda kv: -kv[1])
        }
        if total_dur > 0
        else {}
    )

    max_err = (
        float(np.max(np.abs((rt_pnl + lo_pnl - exit_fees) - net_pnl))) if n_win else 0.0
    )

    return BacktestSummary(
        windows=n_win,
        fills=sum(len(r.fills) for r in res),
        total_contracts=sum_tot,
        per_window_contracts=sum_tot / max(n_win, 1),
        peak_abs_q=max((r.peak_abs_q for r in res), default=0.0),
        round_trip_pairs=float(rt_pairs.sum()),
        round_trip_contracts=sum_rt_q,
        leftover_contracts=sum_lo_q,
        round_trip_share=sum_rt_q / sum_tot if sum_tot > 0 else float("nan"),
        leftover_share=sum_lo_q / sum_tot if sum_tot > 0 else float("nan"),
        net_edge=net_edge,
        gross_edge=gross_edge,
        round_trip_capture_per_pair=rt_pair_stat,
        round_trip_contrib=rt_contrib,
        leftover_markout=lo_markout,
        leftover_contrib=lo_contrib,
        leftover_win_rate=lo_win_rate,
        exit_fee_drag=exit_fee_drag,
        exit_contracts=sum_exit_q,
        exit_volume_share=sum_exit_q / sum_tot if sum_tot > 0 else float("nan"),
        exit_fees_usd=float(exit_fees.sum()),
        cancel_race_fills=sum(r.cancel_race_fills for r in res),
        cancel_race_contracts=sum_race_q,
        cancel_race_fill_share=sum_race_q / sum_tot if sum_tot > 0 else float("nan"),
        cancel_race_edge=race_edge,
        post_only_rejects=sum(r.post_only_rejects for r in res),
        orders_placed=sum(r.orders_placed for r in res),
        cancels_sent=sum(r.cancels_sent for r in res),
        exits_triggered=sum(r.exits_triggered for r in res),
        quote_uptime_share=(
            sum(r.quote_uptime_s for r in res) / total_dur if total_dur > 0 else float("nan")
        ),
        resting_uptime_share=(
            sum(r.resting_uptime_s for r in res) / total_dur if total_dur > 0 else float("nan")
        ),
        reason_time_share=reason_shares,
        max_identity_error=max_err,
        per_window=res,
    )


# ---- Dec 6 recorded dataset loader & apples-to-apples benchmark --------------------------


@dataclass(frozen=True)
class Dec6Dataset:
    """Recorded Dec 6 BTC 5m windows, books, sided T&S, 1s BRTI prints, and Coinbase spot."""

    windows: pl.DataFrame
    books_by_slug: dict[str, pl.DataFrame]
    fills_by_slug: dict[str, pl.DataFrame]
    index_prints: tuple[int, np.ndarray]
    spot_updates: list[tuple[int, float]]
    spot_source: str
    # Audit #22: the reconstructed index is two-sided below this second (exclusive end). Windows
    # whose warm-up reaches below it are dropped from `windows` and listed here.
    index_noncausal_until: int | None = None
    dropped_noncausal: tuple[str, ...] = ()


def window_is_causal(window_start: int, noncausal_until: int | None,
                     warmup_s: int = 3600) -> bool:
    """True when every index print a replay of this window reads (its warm-up from
    `window_start - max(warmup_s, 120)` on, then the window) comes after `noncausal_until`."""
    if noncausal_until is None:
        return True
    return int(window_start) - max(int(warmup_s), 120) >= int(noncausal_until)


def _max_book_gap_s(server_ms: np.ndarray, lo_ms: int, hi_ms: int) -> float:
    """Longest stretch in seconds, from `lo_ms` to `hi_ms`, with no book frame (book frames
    at `server_ms`; the window's two ends count as frames). A book that is up at both ends
    can still be silent for minutes inside the window, which the end-point check misses."""
    t = server_ms[(server_ms >= lo_ms) & (server_ms <= hi_ms)]
    pts = np.concatenate(([lo_ms], np.sort(t), [hi_ms]))
    return float(np.diff(pts).max()) / 1000.0


def _load_coinbase_spot(root: Path, lo_s: int, hi_s: int) -> list[tuple[int, float]]:
    """Causal Coinbase BTC-USD spot series from public signals (`data/signals/coinbase/`).

    Uses ticker mid `(best_bid + best_ask) / 2` (11 ms p50 arrival lag) merged with trade
    prints that carry a strictly newer Coinbase exchange timestamp, both indexed by local
    `recv_ms`. Never touches Kalshi directories.
    """
    cb_store = Store(root, "coinbase", venue="signals")
    raw_events: list[tuple[int, int, float]] = []  # (recv_ms, exch_ts_ns, price)

    try:
        tk = (
            cb_store.scan("ticker", lo_s, hi_s)
            .collect()
            .filter(pl.col("product") == "BTC-USD")
            .filter(pl.col("recv_ms").is_between(lo_s * 1000, hi_s * 1000))
        )
        for recv_ms, ts_ns, bb, ba, px in tk.select(
            "recv_ms", "ts_ns", "best_bid", "best_ask", "price"
        ).iter_rows():
            mid = (
                (float(bb) + float(ba)) / 2.0
                if bb is not None and ba is not None and bb > 0 and ba > 0
                else (float(px) if px is not None and px > 0 else None)
            )
            if mid is not None:
                raw_events.append((int(recv_ms), int(ts_ns or 0), mid))
    except FileNotFoundError:
        pass

    try:
        tr = (
            cb_store.scan("trades", lo_s, hi_s)
            .collect()
            .filter(pl.col("product") == "BTC-USD")
            .filter(pl.col("recv_ms").is_between(lo_s * 1000, hi_s * 1000))
        )
        for recv_ms, ts_ns, px in tr.select("recv_ms", "ts_ns", "price").iter_rows():
            if px is not None and px > 0:
                raw_events.append((int(recv_ms), int(ts_ns or 0), float(px)))
    except FileNotFoundError:
        pass

    raw_events.sort(key=lambda x: (x[0], x[1]))
    # Keep strictly causal, exchange-time monotonic prices (avoids stale batched trades
    # overwriting a fresher ticker mid already received).
    out: list[tuple[int, float]] = []
    max_exch_ns = -1
    for recv_ms, exch_ns, price in raw_events:
        if exch_ns > 0 and exch_ns < max_exch_ns:
            continue
        if exch_ns > max_exch_ns:
            max_exch_ns = exch_ns
        if out and out[-1][0] == recv_ms:
            out[-1] = (recv_ms, price)
        else:
            out.append((recv_ms, price))
    return out


def load_dec6_dataset(
    root: Path = Path("data"),
    *,
    day: str = "2026-12-06",
    product: str = "btc-5m",
    require_spot: bool = True,
    causal_only: bool = True,
) -> Dec6Dataset:
    """Load Dec 6 BTC 5m full-book windows with US books, T&S, 1s BRTI prints, and Coinbase spot.

    `causal_only` (audit #22): the reconstructed index before the end of the settlement cache
    uses later averages, so windows whose warm-up reaches into it are dropped (listed in
    `dropped_noncausal`). Pass False only for settlement checks that never read the sim."""
    lo, hi = day_bounds(day)
    us_store = Store(root, product, venue="us")
    book_cols = [
        "slug",
        "server_ms",
        "recv_ms",
        "state",
        "best_bid",
        "best_ask",
        "bid_px",
        "bid_sz",
        "ask_px",
        "ask_sz",
    ]
    lf = us_store.scan("books", lo, hi)
    have = lf.collect_schema().names()
    books = (
        lf.select([c for c in book_cols if c in have])
        .collect()
        .filter(pl.col("server_ms").is_between(lo * 1000 - 5000, hi * 1000))
    )
    mk = load_markets(root, product).filter(pl.col("up_won").is_not_null())
    cov = books.group_by("slug").agg(
        b0=pl.col("server_ms").min(),
        b1=pl.col("server_ms").max(),
    )
    win = (
        mk.join(cov, on="slug")
        .filter(
            (pl.col("b0") <= pl.col("window_start") * 1000 + 5000)
            & (pl.col("b1") >= pl.col("window_end") * 1000 - 20000)
        )
        .sort("window_start")
    )

    # Audit #37: the window's book coverage between its ends, not only at the ends
    bk_ms = {k[0]: np.sort(g["server_ms"].to_numpy()) for k, g in
             books.partition_by("slug", as_dict=True).items()}
    empty_ms = np.empty(0, dtype=np.int64)
    gap = [_max_book_gap_s(bk_ms.get(str(r["slug"]), empty_ms),
                           int(r["window_start"]) * 1000, int(r["window_end"]) * 1000)
           if str(r["slug"]) in bk_ms else float("nan")
           for r in win.iter_rows(named=True)]
    win = win.with_columns(max_book_gap_s=pl.Series("max_book_gap_s", gap, dtype=pl.Float64))

    index_t0, index_x, index_end = load_index_span(root, asset="btc")
    dropped: list[str] = []
    if causal_only:
        keep = []
        for r in win.iter_rows(named=True):
            if window_is_causal(int(r["window_start"]), index_end):
                keep.append(True)
            else:
                keep.append(False)
                dropped.append(str(r["slug"]))
        win = win.filter(pl.Series(keep, dtype=pl.Boolean))

    t_min = int(win["window_start"].min())
    t_max = int(win["window_end"].max())
    spot = _load_coinbase_spot(root, t_min - 3600, t_max + 60)

    if require_spot and spot:
        spot_ts = np.array([t for t, _ in spot], dtype=np.int64)
        keep_slugs = []
        for r in win.iter_rows(named=True):
            ws_ms = int(r["window_start"]) * 1000
            we_ms = int(r["window_end"]) * 1000
            c = int(
                np.searchsorted(spot_ts, we_ms, side="left")
                - np.searchsorted(spot_ts, ws_ms, side="left")
            )
            if c >= 100:
                keep_slugs.append(r["slug"])
        win = win.filter(pl.col("slug").is_in(keep_slugs)).sort("window_start")

    slugs = win["slug"].to_list()
    tns_df = tns_mod.load(root, product, day, day).filter(pl.col("slug").is_in(slugs))
    prints_df = load_prints(root, product, lo, hi)
    sided = infer_sides(tns_df, prints_df, books)

    books_by_slug = {
        k_s[0]: df
        for k_s, df in books.filter(pl.col("slug").is_in(slugs))
        .partition_by("slug", as_dict=True)
        .items()
    }
    fills_by_slug = {
        k_s[0]: df
        for k_s, df in sided.filter(pl.col("slug").is_in(slugs))
        .partition_by("slug", as_dict=True)
        .items()
    }
    return Dec6Dataset(
        windows=win,
        books_by_slug=books_by_slug,
        fills_by_slug=fills_by_slug,
        index_prints=(index_t0, index_x),
        spot_updates=spot,
        spot_source="coinbase_btc_usd_ticker_trades",
        index_noncausal_until=index_end,
        dropped_noncausal=tuple(dropped),
    )


def run_dataset(
    ds: Dec6Dataset,
    config: BacktestConfig,
    *,
    reps: int = 2000,
    seed: int = 20261130,
    persist_risk: bool = True,
) -> BacktestSummary:
    """Run one `BacktestConfig` across every window in `ds`."""
    risk_mgr = Risk(config.params) if persist_risk else None
    results: list[WindowResult] = []
    for r in ds.windows.iter_rows(named=True):
        slug = str(r["slug"])
        bk_w = ds.books_by_slug.get(slug)
        fl_w = ds.fills_by_slug.get(slug)
        if bk_w is None or fl_w is None:
            continue
        k_val = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        results.append(
            simulate_window(
                bk_w,
                fl_w,
                slug=slug,
                window_start=int(r["window_start"]),
                window_end=int(r["window_end"]),
                k=k_val,
                up_won=bool(r["up_won"]),
                index_prints=ds.index_prints,
                spot_updates=ds.spot_updates,
                config=config,
                risk=risk_mgr if persist_risk else Risk(config.params),
            )
        )
    return summarize_backtest(results, reps=reps, seed=seed)


def _phase5_params(**overrides) -> LiveParams:
    """Section 9 Phase 5 parameter preset (`q_max=50, size=10`)."""
    base = LiveParams(
        size=10.0,
        q_max=50.0,
        d_max_usd_per_bp=2.0,
        v_max_usd=25.0,
        l_w_usd=25.0,
        model_weight=0.0,
        min_abs_moneyness=0.20,
        max_abs_moneyness=0.40,
        our_reaction_p95_s=0.15,
    )
    return replace(base, **overrides)


def _live10_params(**overrides) -> LiveParams:
    """$10 live guard parameter preset (`q_max=10, size=1`)."""
    base = LiveParams(
        size=1.0,
        q_max=10.0,
        d_max_usd_per_bp=1.0,
        v_max_usd=5.0,
        l_w_usd=5.0,
        model_weight=0.0,
        min_abs_moneyness=0.20,
        max_abs_moneyness=0.40,
        our_reaction_p95_s=0.15,
    )
    return replace(base, **overrides)


def run_dec6_comparison(
    root: Path = Path("data"),
    *,
    require_spot: bool = True,
    reps: int = 2000,
    seed: int = 20261130,
) -> dict[str, BacktestSummary]:
    """Run apples-to-apples Dec 6 BTC 5m comparison across strategies and latencies.

    Strategies compared on the exact same recorded windows:
      1. `naive_touch_e3_q50_p95`: E3 instant-cancel back-of-queue touch joiner (reproduces
         `census/e3_analysis.py` on identical windows).
      2. `naive_touch_q50_p50/p95/p99`: realistic cancel-race naive touch joiner (`q_max=50`,
         `size=10`) at 50 / 150 / 250 ms latency.
      3. `plan_mid_q50_p50/p95/p99`: plan strategy (`model_weight=0.0`, band `[0.20, 0.40]`,
         skew, delta/latency no-quote, spot-driven cancel-first, exit manager, `q_max=50`,
         `size=10`) at 50 / 150 / 250 ms latency.
      4. `plan_mid_q10_p50/p95/p99`: same with `$10` live params (`q_max=10, size=1`).
      5. `plan_blend_q50_p50/p95/p99`: same with `model_weight=0.5` (`q_max=50, size=10`).
      6. `plan_mid_fullband_q50_p95`: `model_weight=0.0` on `[0.00, 0.40]` band at 150 ms
         (isolates the `[0.20, 0.40]` band vs skew + spot cancel-first).
      7. `plan_mid_nospotcancel_q50_p95`: `model_weight=0.0` on `[0.20, 0.40]` with
         `spot_cancel_first=False` at 150 ms (isolates spot-driven cancel-first).
      8. `plan_mid_proxy_se_q50_p95`: sensitivity check using the E5 7-exchange Kalman proxy
         residual `s_e = 0.26 bp` instead of single-exchange Coinbase's `~0.97 bp`.
    """
    ds = load_dec6_dataset(root, require_spot=require_spot)
    configs: dict[str, BacktestConfig] = {
        "naive_touch_e3_q50_p95": BacktestConfig(
            params=_phase5_params(),
            latency=LatencyModel(
                order_latency_ms=150,
                cancel_latency_ms=0,
                use_recorded_recv_ms=False,
            ),
            strategy_mode="naive_touch",
            naive_instant_cancel=True,
        ),
        "naive_touch_q50_p50": BacktestConfig(
            params=_phase5_params(),
            latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50),
            strategy_mode="naive_touch",
        ),
        "naive_touch_q50_p95": BacktestConfig(
            params=_phase5_params(),
            latency=LatencyModel(order_latency_ms=150, cancel_latency_ms=150),
            strategy_mode="naive_touch",
        ),
        "naive_touch_q50_p99": BacktestConfig(
            params=_phase5_params(),
            latency=LatencyModel(order_latency_ms=250, cancel_latency_ms=250),
            strategy_mode="naive_touch",
        ),
    }

    for tag, lat_ms in (("p50", 50), ("p95", 150), ("p99", 250)):
        lat = LatencyModel(order_latency_ms=lat_ms, cancel_latency_ms=lat_ms)
        configs[f"plan_mid_q50_{tag}"] = BacktestConfig(
            params=_phase5_params(model_weight=0.0),
            latency=lat,
            spot_cancel_first=True,
        )
        configs[f"plan_mid_q10_{tag}"] = BacktestConfig(
            params=_live10_params(model_weight=0.0),
            latency=lat,
            spot_cancel_first=True,
        )
        configs[f"plan_blend_q50_{tag}"] = BacktestConfig(
            params=_phase5_params(model_weight=0.5),
            latency=lat,
            spot_cancel_first=True,
        )

    lat_p95 = LatencyModel(order_latency_ms=150, cancel_latency_ms=150)
    configs["plan_mid_fullband_q50_p95"] = BacktestConfig(
        params=_phase5_params(model_weight=0.0, min_abs_moneyness=0.0, max_abs_moneyness=0.40),
        latency=lat_p95,
        spot_cancel_first=True,
    )
    configs["plan_mid_nospotcancel_q50_p95"] = BacktestConfig(
        params=_phase5_params(model_weight=0.0),
        latency=lat_p95,
        spot_cancel_first=False,
    )
    configs["plan_mid_proxy_se_q50_p95"] = BacktestConfig(
        params=_phase5_params(model_weight=0.0),
        latency=lat_p95,
        spot_cancel_first=True,
        fixed_s_e_bp=0.26,
    )
    configs["plan_blend_proxy_se_q50_p95"] = BacktestConfig(
        params=_phase5_params(model_weight=0.5),
        latency=lat_p95,
        spot_cancel_first=True,
        fixed_s_e_bp=0.26,
    )

    return {
        name: run_dataset(ds, cfg, reps=reps, seed=seed)
        for name, cfg in configs.items()
    }
