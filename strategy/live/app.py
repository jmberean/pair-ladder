"""The live maker's event loop (plan sections 5 and 7.7), under the $10 guard.

Every `loop_interval_s`: find the live window (by slug: the open listing is cached),
reconcile orders and positions with the venue (fills are inferred from our own orders
leaving the book, checked against the position), poll the stamped K, score markouts,
settle finished windows, run the kill switches and calendar blackouts, then decide and act:
cancel first, then place, post-only, one level a side. Taker orders are only exits from the
exit manager (7.5).

Quoting needs every input fresh and every rule passed; anything else cancels the window's
quotes. A halt (a tripped kill switch or a blackout) cancels everything and stops quoting
until it clears. Kill switch 9 requires operator review. A small balance discrepancy can
release kill switch 11 after the configured hold. The guard checks every order. Ctrl-C, the
kill file, the dashboard's STOP button or an unknown order state end the run, and every
exit path cancels all.

Before its first quote the app checks two venue facts on the wire with orders that cannot
fill (venues/pm_us/venue_checks.py): that good-till-date orders expire by themselves, and,
while `[us] short_price_convention` is "unverified", which price a short intent carries. A
verified good-till-date makes every quote a dead-man order (`gtd_s` ahead, replaced
`gtd_refresh_s` before it lapses). A verified convention enables short intents for the run.
An order that leaves the book without our cancel is looked up: only its cumQuantity counts
as a fill (expiry and venue cancels, as in a halt, are not fills).

With a ledger (plan 7.8), every booked fill is written under the id `<order>:<cumulative qty>`
(a ghost: `ghost:<slug>:<ns>`), every settlement once, and every balance read. A failed write
latches the `ledger_write` switch, which halts quoting and cancels every order, and stays queued
until `reset_ledger_halt()` retries it. The balance cross-check against the ledger only logs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import statistics
import sys
import time
import traceback
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial

import httpx

from ledger.export import trading_day
from ledger.fees import us_taker_fee
from ledger.store import Ledger
from metadata.monitor import (
    ApprovalRecord,
    ProductMonitor,
    extract_rule_snapshot,
    snapshot_regime_id,
)
from recorder.clock import ntp_offset
from recorder.us_stream import parse_trade, settlement_row
from risk.anchor import AnchorError, DayAnchor
from risk.guard import Guard, GuardError
from strategy.live import calendar, kpi, research
from strategy.live.capture import DurableLog
from strategy.live.cash import CashCheck, CashModel, payout, position_flow
from strategy.live.exits import Exit, exit_decision
from strategy.live.fair import Fair, fair, propagate
from strategy.live.index_feed import IndexFeed
from strategy.live.params import LiveParams
from strategy.live.portfolio import (
    PnlCache,
    last_known_mid,
    ledger_pnl,
    mark_value,
    open_positions,
    portfolio,
)
from strategy.live.quoter import (
    Want,
    gamma_eff,
    half_spread,
    keep_resting,
    no_quote_reason,
    reservation,
    target_quotes,
)
from strategy.live.research import size_at
from strategy.live.risk import Risk, Switch, Switches, ToxicityPull
from strategy.mvp_maker import EventLog
from venues.pm_us.account import net_up, usd_cash
from venues.pm_us.books import VenueBooks
from venues.pm_us.client import WIRE_MS, ApiError, OrderStateUnknown, SendAborted
from venues.pm_us.markets import Window, window_at
from venues.pm_us.orders import (
    ConventionUnverified,
    Quote,
    intent_for,
    order_request,
    venue_price,
    worst_case_cost,
)
from venues.pm_us.venue_checks import check_good_till, check_short_convention, parse_time
from venues.pm_us.ws import MARKET_DATA, TRADE, _ts_ns

log = logging.getLogger(__name__)

# kill switch names (plan 7.6 table numbers in the comments)
K1 = "k1_feed"                     # stale feed or book: cancels, resumes after feed_reset_s healthy
K3 = "k3_nowcast"                  # nowcast residual above kill_nowcast_bp
K7_WIDEN = "k7_ack_widen"          # ack latency above ack_widen_x: widen quotes
K7_CANCEL = "k7_ack_cancel"        # ack latency above ack_cancel_x: cancel all
K8_THROTTLE = "k8_throttle"        # rate headroom low: skip non-essential requotes
K8_CANCEL = "k8_cancel"            # rate headroom critical: cancel all
K9 = "k9_reconciliation"           # latched until reset_recon_freeze()
K10 = "k10_fill_busted"            # a fill the venue took back: reconciled; latched for review
K11 = "k11_balance"                # clears on a sustained small gap or operator review
K12 = "k12_clock"                  # NTP offset above clock_max_ms, or reading older than max age
K14_WINDOW = "k14_window_loss"     # window worst-case loss at l_w_usd: stops the window

K14_DAY = "k14_day_loss"           # daily loss at l_d_usd: stops the trading day (17:00 ET)
K_LEDGER = "ledger_write"          # a ledger write failed: latched until reset_ledger_halt()
CALENDAR = ("calendar_maintenance", "calendar_macro", "calendar_next_window")
TERMINAL_STATES = ("FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED")


def _is_terminal(state) -> bool:
    """A terminal order state. "ORDER_STATE_PARTIALLY_FILLED" ends in FILLED but is still live:
    a partly filled order stays tracked (found while testing audit #15; the old suffix test
    dropped it)."""
    return (isinstance(state, str) and state.endswith(TERMINAL_STATES)
            and "PARTIALLY" not in state)
# Orders taken off tracking stay known this long, so a fill reported after the drop (a private
# frame that trails a cancel, as on Dec 7 live run 3) is still booked.
DROPPED_KEEP_S = 30.0
# Exit reasons after which `--flatten-on-stop` may flatten: the operator's or the clock's, never
# a crash, a capture failure, an unknown order state, a failed venue check or the kill file.
# The kill file is the emergency stop: it never trades.
# Wind-down complete (dashboard WIND DOWN) is an orderly stop too, but it never flattens: nothing
# is open or held when it fires, so `_shutdown` checks for it by name (2026-12-08).
WIND_DOWN_DONE = "wind-down complete (dashboard)"
# A flatten sends at most this many orders for one position (audit #17: each is capped by the
# guard's order size).
MAX_FLATTEN_PIECES = 10
FLATTEN_AUTO_RETRIES = 5     # automatic flatten retries per window (Gemini audit #1)
ORDERLY_STOPS = ("interrupted (Ctrl-C)", "stop requested (dashboard)", "duration reached",
                 WIND_DOWN_DONE)
# A private frame for an order id this run does not track yet can beat the create response (Dec 8:
# a post-only reject arrived before `_place` stored the order, and was ignored). Such frames are
# kept this long, at most EARLY_PRIVATE_MAX of them, and replayed once the order is stored.
EARLY_PRIVATE_S = 5.0
EARLY_PRIVATE_MAX = 200
# A positions read that still shows the position from before fills the order records confirm
# (or that the private feed already shows) is a REST lag, not a mismatch, for this long (Dec 8
# live run 20261208T002653Z-51490: three reads over 1.5 s showed +1, the private POSITION frame
# showed +2 60 ms after the last one, and kill switch 9 booked a ghost fill against a fill that
# was real).
POS_LAG_GRACE_S = 10.0
# Settlement lookups per pass: a run starting with many carried-over windows must not spend
# the stage deadline (and the 4 req/s budget) on them at once (Dec 8 paper: 12 timed out).
SETTLE_LOOKUPS_PER_PASS = 3
BREAKER_MARK_MAX_AGE_S = 2.0   # a 5 s mark from a book frame older than this is not trusted
RECON_READS = 3      # reads per reconcile before a gap or balance change is acted on (B4, B6)
SETTLE_RETRY_MAX_S = 240.0   # a failing settlement lookup backs off up to this (B7)
# The open listing lags a create by about 1 s (Dec 8 live run 51490, order E6FR032G15P2: the
# lookup 404'd, the order was booked filled from absence, and it was on the book at +2 s). With
# no cumQuantity from any source an order is kept tracked, and nothing is booked from absence
# (W5-1, 2026-12-08). A cancel-acked order is kept only through YOUNG_ORDER_S (its absence is
# ours); any other until ABSENT_DROP_S, then dropped, and the positions read decides any fill.
YOUNG_ORDER_S = 3.0
ABSENT_DROP_S = 10.0
# With nothing tracked and nothing sent since the last read, the periodic open-order read is
# only a backstop for orphans (kill switch 9) at this interval (2026-12-08, W4-3).
ORPHAN_READ_S = 60.0
# The fair K's rolling offset: the median of our-minus-venue K over this many recent windows where
# both were known (W3-7, 2026-12-08). Our proxy's K sits +0.08 to +0.16 bp above the venue's.
K_OFFSET_WINDOWS = 12


@dataclass
class Order:
    id: str
    slug: str
    side: str            # Up terms
    price: float         # Up price
    qty: float
    leaves: float
    t: float
    p_at_quote: float
    exit: bool = False
    good_till: float | None = None
    intent: str = ""     # venue intent, for the cash model; "" for a booked ghost fill
    ghost: bool = False  # kill switch 9's booked fill: a fill the venue reported, not one we saw
    queue0: float | None = None   # displayed size ahead of us at our price when we quoted
    cancel_acked: float | None = None
    cancel_failed: float | None = None
    absent: bool = False          # the last open-order read did not list it (W5-1)


@dataclass
class Fill:
    t: float                     # fill time: a private frame's arrival, or an estimate (t_src)
    slug: str
    side: str
    price: float
    qty: float
    mid: float | None
    exit: bool = False
    markout_c: float | None = None
    fid: str = ""                # the ledger's fill id
    t_src: str = "detect"        # "private", "estimated" or "ghost"
    marks: dict = field(default_factory=dict)   # "1","5","30","60","settle" -> cents
    rec: dict | None = None      # the fill row written at fill time (features included)
    cash: float = 0.0            # cash the fill moved, USD, fee included (kill switch 14)
    fee_gross: float = 0.0


@dataclass
class _Recon:
    """One reconciliation: the fills it booked (cumulative over its reads) and what the last
    read saw (the fields after `inferred` are replaced by every read)."""
    q_old: float                 # the slug's position before this reconcile
    inferred: float = 0.0        # signed position change booked from orders, all reads so far
    changed: bool = False
    oo: list[dict] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    pos: dict[str, float] | None = None
    gap: float = 0.0             # venue position minus q_old + inferred, on the last read
    bal: float | None = None
    reserved: float = 0.0
    check: CashCheck | None = None

    def suspect(self) -> bool:
        return abs(self.gap) > 1e-6 or (self.check is not None
                                        and self.check.status == "unexplained")


@dataclass
class Decision:
    wants: list[Want] = field(default_factory=list)
    exit: Exit | None = None
    reason: str | None = None
    fair: Fair | None = None
    h: float | None = None
    r: float | None = None
    shock: bool = False
    halt: str | None = None      # cancel everything and stop quoting, with this reason
    throttle: bool = False       # kill switch 8: keep safe quotes, skip price-drift requotes
    reduce_only: bool = False    # quotes may only bring q toward 0, never past it (audit #10)



def delta_10s_c(p_model: float, left_s: float) -> float:
    """Cents a 1-sd 10 s BTC move would move Up, from the model's P(Up) for the averaged
    settlement: 100 * phi(z) * sqrt(10 / max(20, left - 40)), z = inverse-normal of P(Up). The
    sim's `delta_cap_c` uses the same formula (outside review, Dec 9)."""
    nd = statistics.NormalDist()
    z = nd.inv_cdf(min(max(p_model, 1e-6), 1 - 1e-6))
    return 100 * nd.pdf(z) * math.sqrt(10.0 / max(20.0, left_s - 40.0))

class LiveApp:
    def __init__(self, client, guard: Guard, p: LiveParams, convention: str,
                 events: EventLog, feed: IndexFeed, books: VenueBooks, stream,
                 clock_probe: Callable[[], tuple[float, float] | None] | None = None,
                 ledger: Ledger | None = None, *, capture: DurableLog | None = None,
                 private=None, run_info: dict | None = None,
                 anchor: DayAnchor | None = None, environment: str | None = None) -> None:
        self.c, self.g, self.p, self.conv, self.ev = client, guard, p, convention, events
        self.base_p = p
        self._arm = "A"
        self.feed, self.books, self.stream = feed, books, stream
        if isinstance(feed, IndexFeed):
            feed.configure(
                vol_model=p.vol_model if p.vol_model != "ewma" else None,
                use_kalman_nowcast=True if p.use_kalman_nowcast else None,
                shadow_weights=dict(p.nowcast_shadow_weights) or None,
                fast_nowcast=p.fast_nowcast,
            )
        self.risk = Risk(p)
        self.tox = ToxicityPull(p)
        self._tox_t = -math.inf
        self.schedule = calendar.Schedule.from_params(p)
        self.switches = Switches(
            Switch(K1, halts=False), Switch(K3), Switch(K7_WIDEN, halts=False),
            Switch(K7_CANCEL), Switch(K8_THROTTLE, halts=False), Switch(K8_CANCEL),
            Switch(K9, latch=True), Switch(K10, halts=False, latch=True),
            Switch(K11, latch=True), Switch(K12),
            Switch(K14_WINDOW, latch=True), Switch(K14_DAY, latch=True),
            Switch(CALENDAR[0]), Switch(CALENDAR[1]), Switch(CALENDAR[2]),
            *([Switch(K_LEDGER, latch=True)] if ledger is not None else []),
        )
        self.cashm = CashModel(p.balance_tol_usd, p.balance_lag_s, p.balance_reserves_resting,
                               p.k11_residual_usd)
        self.clock_probe = clock_probe or partial(ntp_offset, p.clock_server)
        self.clock_offset_ms: float | None = None
        self.clock_err_ms: float | None = None
        self._clock_read_t = -math.inf         # when the offset in force was measured (B8)
        self._clock_at = -math.inf
        self._clock_task: asyncio.Task | None = None
        self._postonly_re = re.compile(p.postonly_reject_re, re.I)
        self.recon_mismatch: dict | None = None
        self._sweep = False            # cancel venue orders we do not track, on the next halt
        self._booked: set[str] = set()  # fill ids already booked: a fill is booked once (B5)
        # order id -> booked fill legs (cumulative span lo..hi, cash per contract). A bust reverses
        # the cash of every leg it covers (audit #15: a bust over several partial fills reversed
        # only the last one).
        self._fill_legs: dict[str, list[tuple[float, float, float]]] = {}
        self._last_fill_t: dict[tuple[str, str], float] = {}   # (slug, side) -> last maker fill
        self._pos_open_t: dict[str, float] = {}   # slug -> when its position last opened
        self._trend_hist: dict[str, deque] = {}   # slug -> (book recv, mid) for the trend guard
        # windows a previous run left open in the ledger and the venue already paid: book the
        # settlement in the ledger only (the cash is already in the balance we anchored on)
        self._ledger_only_settle: set[str] = set()
        self._mid_hist: dict[str, deque[tuple[float, float]]] = {}   # slug -> (recv, mid)
        self._jump_until: dict[str, float] = {}
        self._unknown_state: str | None = None  # a create's outcome is unknown (B3)
        self._k1_healthy_t: float | None = None  # kill switch 1: start of the current healthy spell
        self._settle_fails: dict[str, int] = {}  # consecutive failed settlement lookups, per slug
        self._loss_day: str | None = None        # trading day of kill switch 14's day limit
        self._day_cash: float | None = None      # cash when that trading day began
        self._bal_status = "explained"
        self._exit_hold: str | None = None
        self._headroom: float | None = None
        self._low_since: dict[str, float] = {}      # headroom dwell start, per level
        self._ack_view: tuple[float | None, float | None, float | None] = (None, None, None)
        self.rule_monitor = ProductMonitor(venue="us")
        self._last_rule_market: dict | None = None
        self._product = f"{p.asset}-{p.horizon}"
        self.window: Window | None = None
        self.next_window: Window | None = None
        self._next_lookup = 0.0
        self._ahead_lookup_at = 0.0
        self._next_roll_recon_at = 0.0   # a failed window-roll reconcile waits before the next try
        self.subscribed: set[str] = set()
        self.k: dict[str, float] = {}
        self.k_ours: dict[str, float] = {}
        self._k_poll: dict[str, tuple[float, int]] = {}
        # our-minus-venue K of recent windows (W3-7): the offset behind the fair K when our own K
        # is missing. `_k_off_seen` keeps each window to one entry.
        self._k_offsets: deque[float] = deque(maxlen=K_OFFSET_WINDOWS)
        self._k_off_seen: set[str] = set()
        self._seed_logged = False                # `vol_seeded` logged once (W2-8)
        self._k11_clear_since: float | None = None   # K11 gap within its auto-release band since
        self._k11_read_t = -math.inf
        self.orders: dict[str, Order] = {}
        self.cancelled: set[str] = set()
        self.last_px: dict[str, float] = {}
        self.q: dict[str, float] = {}
        # Fills and busts booked since self.q was last set (a reconcile books its fills into
        # rc.inferred and moves self.q only at its end). _q_now() adds them, so the second fill
        # of one reconcile nets against the first (Dec 7 live run 20261207T223754Z-40866: a bid
        # and an ask filled in one reconcile; the ask was booked against q = 0 as a new short,
        # -0.70 instead of +0.30, and kill switch 11 latched on +1.00).
        self._q_unbooked: dict[str, float] = {}
        self.settle_pos: dict[str, float] = {}
        self.cash: float | None = None
        self.cash0: float | None = None
        self.fills: deque[Fill] = deque(maxlen=500)
        self.window_fills: dict[str, list[Fill]] = defaultdict(list)
        self.settle_due: dict[str, float] = {}
        self.results: deque[dict] = deque(maxlen=300)
        self.decision = Decision(reason="starting")
        self.hist: deque[dict] = deque(maxlen=3000)
        self.recent: deque[dict] = deque(maxlen=60)
        self.ack_ms: deque[float] = deque(maxlen=200)
        self.ack_t: deque[float] = deque(maxlen=200)
        self.lag_ms: deque[float] = deque(maxlen=200)
        self.manual_pause = False
        # Dashboard WIND DOWN: finish what is open, hold a position to settlement, then stop by
        # itself. No new quotes and no taker order while it is set (`_decide`, `_tick`).
        self.wind_down = False
        self._wd_flattened: set[str] = set()
        # Windows the profit lock has fired in (latched: a fill racing the lock's cancel can't
        # reopen the window; only reducing quotes until flat; Codex audit #30, Dec 9).
        self._locked: set[str] = set()
        self._si: dict[str, dict] = {}
        self.cancel_request = False
        self.stop_request = False
        self.session_pnl = 0.0                   # settled window P&L this run (session stop)
        # slugs holding a position the first reconciliation found (carried from an earlier run).
        # This run has no basis for that inventory, so its windows stay out of session P&L
        # (audit #19: selling it at 80c booked the proceeds as profit).
        self._carried_start: set[str] = set()
        # Operator flatten (dashboard FLATTEN; `--flatten-on-stop` at an orderly stop): one
        # taker order at the touch closes the window's position, then quoting stays paused.
        self.flatten_request = False
        self.flatten_on_stop = False
        self.flatten_result: dict | None = None
        self._last_reconcile = -math.inf
        self._last_pos_reconcile = -math.inf
        self._recon_failed = False      # the last reconcile failed: hold until one succeeds
        self._flatten_last_t: dict[str, float] = {}    # slug -> last automatic flatten or retry
        self._flatten_retries: dict[str, int] = {}     # slug -> automatic retries so far
        self._flatten_was_paused: dict[str, bool] = {}  # slug -> pause before the first try
        self._operator_pause_t: float | None = None   # when the operator last pressed PAUSE
        self._operator_resume_t: float | None = None  # when the operator last pressed RESUME
        self._flatten_started_t = math.inf
        self._last_balance = -math.inf
        self._last_place_t: dict[tuple[str, str], float] = {}
        self._last_hist = 0.0
        self.started = time.time()
        self.stats = {"loops": 0, "placed": 0, "canceled": 0, "rejected": 0, "guard_blocked": 0,
                      "fills": 0, "exits": 0, "watchdog": 0, "mismatches": 0,
                      "refreshed": 0, "expired": 0, "venue_canceled": 0,
                      "throttled": 0, "cooldown_skips": 0, "marks_no_mid": 0,
                      "rule_changes": 0, "postonly_rejected": 0,
                      "kill_trips": 0, "clock_failed": 0, "busts": 0, "stage_errors": 0}
        # venue checks (good-till-date, short convention), once per run before quoting
        self.gtd_on = False
        self.gtd_checked = p.gtd_s <= 0
        self.conv_checked = convention in ("yes", "no")
        self.checks: list[dict] = []
        self._sleep = asyncio.sleep
        # the ledger (plan 7.8); with ledger=None none of this is used
        self.ledger = ledger
        self._ledger_q: deque[tuple[float, str, str, tuple, dict]] = deque()  # writes not yet in
        self._ledger_write_t = -math.inf      # last fill or settlement written
        self._ledger_rebates = Decimal(0)     # taker rebates booked this run (balance tolerance)
        self._ledger_base: float | None = None  # venue cash minus ledger cash, at the first read
        self._ledger_status: str | None = None
        self._ledger_diff: float | None = None
        self._past_windows: dict[str, Window] = {}
        # ---- capture and research (pilot; docs/pilot_runbook.md) ----
        self.capture = capture
        self.private = private                 # passive private-socket recorder, or None
        self.run_info = dict(run_info or {})   # identity, redacted config, guard caps
        self.environment = (
            environment
            or self.run_info.get("environment")
            or getattr(ledger, "environment", None)
            or "live_us"
        )
        self.anchor = anchor
        self._force_reconcile = False
        # A forced reconcile that cannot wait for force_reconcile_min_s: a failed cancel, or a
        # private frame showing a fill on a tracked order. Unknown creates use _unknown_state.
        self._urgent_reconcile = False
        # True while `_reconcile` awaits the venue. A terminal private frame then waits for the
        # reconcile's own lookup of the order (audit #16): booking it mid-read moved the books
        # after the positions read was compared, so the same fill was booked again as a ghost.
        self._reconciling = False
        self._reserve_classified = not p.balance_reserves_classify
        self._book_p_model: dict[str, tuple[float, float]] = {}
        self._retire_mids: dict[str, float] = {}
        # slug -> markets-stream subscription ids, and when to drop them. The venue stops
        # sending frames once a connection carries ~12 subscriptions (Dec 7 paper runs: every
        # window's book and trade subscriptions piled up; from 12 on, stalls every 60 s).
        self._sub_rids: dict[str, list[str]] = {}
        self._unsub_at: dict[str, float] = {}
        self._start_activity_check: dict | None = None
        self.run_id = capture.run_id if capture is not None else "unlogged"
        self.exit_reason: str | None = None
        self.shutdown_open: int | None = None
        self.book_t: float | None = None       # receive time of the book this decision read
        self.decision_t: float | None = None   # wall time of the decision that acted
        self.attempts = 0                      # creates sent, all outcomes
        self.ack_all: list[float] = []         # every create's ack latency (ms)
        self.cancel_ms: list[float] = []
        self._prev_reconcile_t: float | None = None
        self._priv_seen: dict[str, list[tuple[float, float | None]]] = {}
        # Venue executions with `aggressor: false` per order (K11, 2026-12-09): an exit order can
        # rest and fill as maker, with no taker fee. Fee and liquidity follow the venue.
        self._exec_seen: set[str] = set()
        self._maker_q: dict[str, float] = {}
        self._exit_fee_booked: dict[str, Decimal] = {}
        # Venue truth per order from its execution frames (Dec 9: a T-90 flatten bid 0.43
        # filled at 0.41 with a 2c fee; the app booked 0.43 and 3c and K11 latched): executed
        # quantity and the commission the venue says it collected.
        self._venue_fee: dict[str, Decimal] = {}
        # order id -> quantity the venue's commission figures cover (audit #14): the fee is trued
        # up only once they cover every booked contract
        self._venue_fee_q: dict[str, float] = {}
        self._venue_q: dict[str, float] = {}
        # oid -> (terminal state, cumQuantity) from a private frame: the venue's own execution
        # report that the order is done, so a dropped order needs no lookup (Dec 8 run 77893:
        # a lookup and a positions read after every cancel ack starved creates of rate tokens)
        self._priv_final: dict[str, tuple[str, float]] = {}
        # latest private POSITION frame per slug: (receive time, net Up position)
        self._priv_pos: dict[str, tuple[float, float]] = {}
        # slug -> (since, REST position seen, books position) while a REST lag is tolerated
        self._pos_lag: dict[str, tuple[float, float, float]] = {}
        self._dropped: dict[str, tuple[Order, float]] = {}   # see DROPPED_KEEP_S
        # private frames for order ids not stored yet: (receive time, order id, parsed frame);
        # see EARLY_PRIVATE_S and `_replay_early`
        self._early_private: deque[tuple[float, str, dict]] = deque(maxlen=EARLY_PRIVATE_MAX)
        # order ids already counted as a post-only reject, from a private frame (once per order)
        self._postonly_counted: set[str] = set()
        self._cancel_sent: dict[str, float] = {}   # orders whose cancel failed (a race)
        self._all_fills: list[Fill] = []
        self._windows_out: list[dict] = []
        self._prints: deque = deque(maxlen=2000)   # (t, slug, price, qty, taker buys Up)
        self._dec_key = None
        self._dec_t = -math.inf
        self._dec_last_t: float | None = None
        self._time_by_reason: defaultdict[str, float] = defaultdict(float)
        self._win_time: defaultdict = defaultdict(lambda: defaultdict(float))
        self._quote_s = 0.0
        self._live_s = 0.0
        self._two_s = 0.0                      # time with a live bid and a live ask (W7-6)
        self._win_two: defaultdict[str, float] = defaultdict(float)
        self._win_arm: dict[str, str] = {}     # slug -> the A/B arm the window ran under (W7-1)
        self._marks_missing: set[tuple[str, str]] = set()   # (fill id, horizon) with no mid
        self._last_send_t = -math.inf          # last create sent (W4-3: idle listing reads)
        self._inv_samples: list[tuple[float, float]] = []
        self._inv_max = 0.0
        self._win_trips: defaultdict[str, int] = defaultdict(int)
        self._win_loss_max: dict[str, float] = {}
        self._win_regime: dict[str, research.Regime] = {}
        self._win_series: dict[str, list[tuple[float, float | None, float | None,
                                               float | None]]] = {}
        self._win_cap: dict[str, list[tuple[float, float]]] = {}
        self._cap_closed: list[tuple[float, float]] = []
        self._max_loss_used = 0.0
        self._shadow_n = 0
        self.shadow = research.ShadowBook(sorted({1.0, float(p.size), 2.0 * p.size}),
                                          latency_s=p.our_reaction_p95_s)
        self.comp = research.Competition()
        self.lag = research.LagProbe()
        self._kpi_t = -math.inf
        self._kpi_last: dict | None = None
        self._ws_lag_t = -math.inf
        self._start_pending = True             # the first reconciliation fills the manifest
        self._start_state: dict | None = None

    # ---- logging and switches --------------------------------------------------------------
    def log(self, kind: str, **data) -> None:
        self.ev(kind, **data)
        if kind not in ("tick",):
            self.recent.append({"t": time.time(), "kind": kind, **{
                k: v for k, v in data.items() if isinstance(v, str | int | float | bool)}})

    def _mark(self, name: str, transition: str | None) -> None:
        if transition is None:
            return
        sw = self.switches.get(name)
        if name.startswith("calendar_"):
            self.log("blackout", name=name, state=transition, reason=sw.reason)
            return
        if transition in ("tripped", "latched"):
            self.stats["kill_trips"] += 1
            if self.window is not None:
                self._win_trips[self.window.slug] += 1
        self.log("kill_switch", name=name, state=transition, reason=sw.reason, halts=sw.halts)

    def _switch(self, name: str, now: float, tripped: bool, reason: str = "") -> None:
        self._mark(name, self.switches.update(name, now, tripped, reason))

    def _latch(self, name: str, now: float, reason: str) -> None:
        self._mark(name, self.switches.latch(name, now, reason))

    # ---- windows and K ---------------------------------------------------------------------
    def approve_rule_change(
        self, approved_by: str, note: str = "", market: dict | None = None,
        expected_regime_id: str | None = None,
    ) -> ApprovalRecord:
        """Manually approve a rule change and clear Kill Switch #4's pause latch.

        With `expected_regime_id`, the market's rules must have that regime (the one the
        operator saw), or the approval is refused: the check lives here, not in the UI."""
        m = market if market is not None else self._last_rule_market
        if m is None and self.window is not None:
            m = self.window.raw
        if m is None:
            raise ValueError("no market metadata available to approve")
        if expected_regime_id is not None:
            live = snapshot_regime_id(extract_rule_snapshot(m, venue=self.rule_monitor.venue))
            if live != expected_regime_id:
                raise ValueError(f"the live rules ({live}) are not the expected regime "
                                 f"({expected_regime_id}); reload")
        rec = self.rule_monitor.approve(self._product, m, approved_by=approved_by, note=note)
        self.log(
            "rule_change_approved",
            product=self._product,
            approved_by=rec.approved_by,
            note=rec.note,
            old_regime_id=rec.old_regime_id or "",
            new_regime_id=rec.new_regime_id,
            slug=rec.slug,
        )
        return rec

    async def _windows(self, now: float) -> None:
        w = self.window
        if w is not None and now >= w.end:
            # Retire the old window as soon as it ends, even across a listing outage. Keep it
            # current until the final reconciliation succeeds so a failed read can be retried.
            # Snapshot the holding before the venue can remove a settled position. Order fills
            # booked during reconciliation update settle_pos, including fills on cancel races.
            self.settle_pos.setdefault(w.slug, self._q_now(w.slug))
            # Gemini audit #16: a failed roll reconcile is retried at force_reconcile_min_s (at
            # least 1 s), not on every 50 ms loop tick.
            if now < self._next_roll_recon_at:
                return
            self._next_roll_recon_at = now + max(self.p.force_reconcile_min_s, 1.0)
            await asyncio.wait_for(self._reconcile(w, now, force_positions=True),
                                   self.p.reconcile_deadline_s)
            self._next_roll_recon_at = 0.0
            if self.q.get(w.slug):
                self.settle_pos[w.slug] = self._q_now(w.slug)
            await self._cancel_all(w.slug, "window rolled")
            self._book_p_model.pop(w.slug, None)
            self.settle_due[w.slug] = w.end + 20
            self._unsub_at[w.slug] = w.end + 120.0
            self._past_windows[w.slug] = w
            self.window = None
            self._rolling_kpi(now, f"window rolled ({w.slug})")
        if self.window is None:
            if now < self._next_lookup:
                return
            self._next_lookup = now + 1.0
            try:
                nw = await asyncio.wait_for(
                    window_at(self.c, self.p.asset, self.p.horizon, now),
                    self.p.read_deadline_s,
                )
            except TimeoutError:
                nw = None
            if nw is not None and nw.start <= now < nw.end:
                rule_event = None
                if nw.raw:
                    self._last_rule_market = nw.raw
                    rule_event = self.rule_monitor.observe(nw.raw, product=self._product)
                if rule_event is not None:
                    self.stats["rule_changes"] += 1
                    await self._cancel_all(None, "rule change")
                    self.log(
                        "rule_change",
                        slug=nw.slug,
                        product=self._product,
                        fields=",".join(sorted(rule_event.diff)),
                        diff={k: list(v) for k, v in rule_event.diff.items()},
                        old_regime_id=rule_event.old_regime_id,
                        new_regime_id=rule_event.new_regime_id,
                    )
                self.window = nw
                if self.base_p.ab:
                    self._arm, self.p = self.base_p.arm(nw.start)
                    tox = ToxicityPull(self.p)
                    tox._moves = self.tox._moves
                    self.tox = tox
                    self.risk.p = self.p
                # The arm the window runs under is kept with it: its kpi row is written at
                # settlement, after the next window has taken its own arm (2026-12-08, W7-1).
                self._win_arm[nw.slug] = self._arm
                if self.switches.release(K14_WINDOW, now):    # kill switch 14: next window
                    self.log("kill_switch", name=K14_WINDOW, state="released",
                             approved_by="window rolled", note=nw.slug)
                self.log("window", slug=nw.slug, start=nw.start, end=nw.end,
                         status=str(nw.raw.get("status")), ab_arm=self._arm,
                         fee_coefficient=nw.fee_coefficient)
                await self._subscribe(nw.slug)
        if self.window and self.window.end - now < self.p.next_window_lead_s:
            stale = self.next_window is None or self.next_window.start <= self.window.start
            # a missing next window is retried once a second, not on every tick
            if stale and now >= self._ahead_lookup_at:
                self._ahead_lookup_at = now + 1.0
                with contextlib.suppress(TimeoutError):
                    self.next_window = await asyncio.wait_for(
                        window_at(self.c, self.p.asset, self.p.horizon, now, ahead=1),
                        self.p.read_deadline_s,
                    )
            if self.next_window:
                await self._subscribe(self.next_window.slug)

    async def _subscribe(self, slug: str) -> None:
        if slug in self.subscribed:
            return
        self.subscribed.add(slug)
        rids = list(await self.stream.add(MARKET_DATA, [slug]) or [])
        rids += list(await self.stream.add(TRADE, [slug]) or [])
        self._sub_rids[slug] = rids

    async def _retire_subscriptions(self, now: float) -> None:
        """Drop the stream subscriptions of windows that ended `unsub_after_s` ago."""
        remove = getattr(self.stream, "remove", None)
        for slug, due in list(self._unsub_at.items()):
            if now < due:
                continue
            del self._unsub_at[slug]
            for rid in self._sub_rids.pop(slug, []):
                if callable(remove):
                    await remove(rid)
            self.subscribed.discard(slug)

    def _fair_k(self, slug: str) -> tuple[float | None, str | None, float | None]:
        """The K that every K-based decision uses: the fair value and the
        K-side block (W3-7, 2026-12-08). Our own proxy's K when we have it
        ("ours", applied as is); else the venue K plus the rolling median of our-minus-venue K
        ("venue+offset"); else the venue K alone ("venue", offset 0.0, no history yet). Returns
        (K, source, difference from venue K), with None, None, None until the venue K is
        stamped. The venue K itself, the `k` event and the reports keep the venue's value."""
        k = self.k.get(slug)
        if k is None:
            return None, None, None
        # Alt feeds use a single Coinbase mid, not a reproduction of the settlement index.
        if self.p.asset != "btc":
            return k, "venue", 0.0
        ko = self.k_ours.get(slug)
        if ko is not None:
            return ko, "ours", ko - k
        off = self._k_offset()
        if off is None:
            return k, "venue", 0.0
        return k + off, "venue+offset", off

    def _k_offset(self) -> float | None:
        """Median of our-minus-venue K over the recent windows, in price units; None with none."""
        return statistics.median(self._k_offsets) if self._k_offsets else None

    def _note_k_offset(self, slug: str) -> None:
        """Record a window's our-minus-venue K once both are known (W3-7)."""
        if slug in self._k_off_seen or slug not in self.k or slug not in self.k_ours:
            return
        self._k_off_seen.add(slug)
        self._k_offsets.append(self.k_ours[slug] - self.k[slug])

    async def _k(self, w: Window, now: float) -> None:
        if w.slug not in self.k_ours:
            ko = self.feed.mean_prints(w.start - 1)
            if ko is not None:
                self.k_ours[w.slug] = ko
                self._note_k_offset(w.slug)
        if w.slug in self.k or now < w.start:
            return
        due, n = self._k_poll.get(w.slug, (w.start, 0))
        if now < due:
            return
        # docs: re-fetch at most every 2 s, stop after 60 s, then back off
        self._k_poll[w.slug] = (now + (2.0 if now - w.start < 60 else 10.0), n + 1)
        m = await self.c.market(w.slug)
        # the venue sends a money object {"value": "46616.35", "currency": "USD"} (seen Dec 7)
        k = _num((m.get("assetPriceTerms") or {}).get("priceToBeat"))
        if k is not None:
            self.k[w.slug] = k
            self._note_k_offset(w.slug)
            ko = self.k_ours.get(w.slug)
            self.log("k", slug=w.slug, k=float(k), k_ours=ko, after_s=round(now - w.start, 1),
                     diff_bp=None if ko is None else round((ko - float(k)) / float(k) * 1e4, 3))

    def _ensure_anchor(self, now: float, cash: float) -> None:
        if self.anchor is None:
            return
        day = trading_day(now)
        if day != self._loss_day:
            if self._loss_day is not None and self.switches.release(K14_DAY, now):
                self.log("kill_switch", name=K14_DAY, state="released",
                         approved_by="trading day rolled", note=day)
            anc = self.anchor.ensure(day, cash, now=now, run_id=self.run_id)
            self.g.set_anchor(anc)
            self._loss_day, self._day_cash = day, anc

    # ---- reconciliation and fills ---------------------------------------------------------
    async def _reconcile(self, w: Window, now: float, *, force_positions: bool = False) -> None:
        """Reconcile orders, positions and cash with the venue (kill switches 9, 10 and 11).

        The reads (open orders, positions, balance) happen at different moments, so a fill that
        lands between two of them shows in one and not the next. A read that does not add up (a
        position gap, or a balance the booked flows cannot explain) is read again, fresh: every
        tracked order is looked up, then positions and balance. Only what the last read still
        cannot explain is acted on: a gap books a ghost fill and latches kill switch 9, an
        unexplained balance latches kill switch 11. Each fill is booked once (`_on_fill` refuses
        an id it has booked), so a re-read never counts a fill twice. A completed reconcile
        clears the unknown-create hold (B3)."""
        self._prev_reconcile_t = (self._last_reconcile if self._last_reconcile > -math.inf
                                  else now - 5.0)
        self._last_reconcile = now
        rc = _Recon(q_old=self.q.get(w.slug, 0.0))
        # A fill booked outside a reconcile (a terminal private frame on a cancel-acked order,
        # `_settle_acked`) is not in self.q yet. This reconcile explains it as it does its own
        # fills, and reads positions for it (2026-12-08, W4-5).
        pending = self._q_unbooked.get(w.slug, 0.0)
        if abs(pending) > 1e-9:
            rc.inferred, rc.changed = pending, True
        priv_n = sum(len(v) for v in self._priv_seen.values())
        urgent, self._urgent_reconcile = self._urgent_reconcile, False
        settled = False
        self._reconciling = True
        try:
            for n in range(RECON_READS):
                await self._recon_read(w, now, rc, fresh=n > 0,
                                       force_positions=force_positions or n > 0)
                if not rc.suspect():
                    break
                if n + 1 < RECON_READS:
                    self.log("recon_reread", slug=w.slug, read=n + 1, gap=round(rc.gap, 6),
                             diff=None if rc.check is None else round(rc.check.diff, 4))
            self._recon_settle(w, now, rc)
            settled = True
            if sum(len(v) for v in self._priv_seen.values()) == priv_n:
                self._force_reconcile = False
            self._unknown_state = None
        finally:
            self._reconciling = False
            if not settled:
                self._k11_clear_since = None
                self._urgent_reconcile = self._urgent_reconcile or urgent
                if abs(rc.inferred) > 1e-9:
                    self.q[w.slug] = rc.q_old + rc.inferred
                    self._q_unbooked.pop(w.slug, None)

    def _maybe_classify_reserves(self, now: float, rc: _Recon) -> None:
        """Classify on the first quiet reconcile with resting bids whether `currentBalance`
        holds back resting-bid cost, avoiding a false K11 halt on the first bid (audit 3.3)."""
        if not (
            self.p.balance_reserves_classify
            and not self._reserve_classified
            and self.cashm.base is not None
            and not self.cashm._resync
            and not self.cashm.flows
            and abs(rc.gap) <= 1e-6
            and abs(rc.inferred) <= 1e-9
        ):
            return
        delta_res = rc.reserved - self.cashm.reserved0
        if abs(delta_res) <= max(0.05, 2 * self.p.balance_tol_usd):
            return
        diff = rc.bal - self.cashm.base
        if abs(diff + delta_res) <= self.p.balance_tol_usd:
            reserves = True
        elif abs(diff) <= self.p.balance_tol_usd:
            reserves = False
        else:
            return
        self._reserve_classified = True
        self.cashm.reserve_resting = reserves
        if self.p.balance_reserves_resting != reserves:
            self.p = replace(self.p, balance_reserves_resting=reserves)
        if self.base_p.balance_reserves_resting != reserves:
            self.base_p = replace(self.base_p, balance_reserves_resting=reserves)
        self.log(
            "balance_reserves_classified",
            reserves=reserves,
            diff=round(diff, 4),
            reserved=round(rc.reserved, 4),
        )

    async def _recon_read(self, w: Window, now: float, rc: _Recon, *, fresh: bool,
                          force_positions: bool) -> None:
        """One read of the venue: open orders, then (when `fresh`) a lookup of each tracked
        order, then positions and balance when due. Fills and busts are booked as they are seen,
        so every later check uses the flows already in the books."""
        # Every slug we hold an order on is listed, not only the current window's: an order left
        # on a rolled window is still ours to reconcile (2026-12-08, W5-2).
        slugs = sorted({o.slug for o in self.orders.values()} | {w.slug})
        oo = await self.c.open_orders(slugs)
        rc.oo, rc.orphans, rc.pos, rc.gap, rc.bal, rc.check = oo, [], None, 0.0, None, None
        open_by_id = {o["id"]: o for o in oo}
        self._late_fills(w.slug, now, rc)

        def into(o: Order, got: float) -> None:
            # Only the current window's booking moves the position `_recon_settle` checks. Another
            # window's fill is in the positions read this reconcile takes (rc.changed).
            if o.slug == w.slug:
                rc.inferred += got
            elif abs(got) > 1e-9:
                rc.changed = True

        for oid, o in list(self.orders.items()):
            v = open_by_id.get(oid)
            if v is None:   # left the book, cancel-acked, or open listing lagged
                if oid in self.cancelled:
                    self._drop(o, now)
                    rc.changed = True
                    continue
                # A new order the listing omits may have filled (the record says so: a fill
                # within the young period is booked from the lookup, not missed) or still rest
                # (the lookup 404s): `_gone` books only what the record shows and keeps it
                # tracked otherwise (W5-1, 2026-12-08).
                o.absent = True
                got, known = await self._gone(o, now)
                # Positions are read for a fill, or when no cumQuantity is known (the order
                # is kept or dropped on absence, and the positions read decides). A drop the
                # venue's records explain with no fill (a cancel ack, then a cumQuantity from
                # the lookup or a terminal private frame) changes nothing: it waits for the
                # positions cadence instead of spending rate tokens creates need.
                if abs(got) > 1e-9 or not known:
                    rc.changed = True
                into(o, got)
                continue
            o.absent = False
            leaves = float(v.get("leavesQuantity", v.get("quantity", o.leaves)))
            if leaves < o.leaves - 1e-9:
                rc.changed = True
                into(o, self._on_fill(o, o.leaves - leaves, now))
                o.leaves = leaves
            # More open on the listing than we have booked is a lagging snapshot or a bust
            # (kill switch 10). Only the order record's cumQuantity is bust evidence, so such a
            # listing is read through the lookup, which books a bust only if the record shows less
            # filled than booked (audit #15: an older listing turned into a bust and reversed a
            # fill the lookup had already booked).
            lagging = leaves > o.leaves + 1e-9
            if fresh or lagging:
                got = await self._lookup_open(o, now)
                into(o, got)
                rc.changed = rc.changed or abs(got) > 1e-9
        # kill switch 9: an open order this run did not place (a crash leftover, a manual order)
        rc.orphans = [i for i in open_by_id if i not in self.orders and i not in self.cancelled]
        if (force_positions or rc.changed or self.cash is None
                or now - self._last_pos_reconcile >= self.p.reconcile_positions_s):
            rc.pos = net_up(await self.c.positions())
            self._last_pos_reconcile = now
            actual = rc.pos.get(w.slug, 0.0)
            rc.gap = actual - (rc.q_old + rc.inferred)
            if now >= w.end and actual == 0 and abs(rc.gap) > 1e-6:
                # A settled position can disappear before we book its payout. Verify that exact
                # window has resolved before treating the removal as settlement instead of a fill.
                market = await self.c.market(w.slug)
                if (market and market.get("slug") == w.slug
                        and settlement_row(market, int(now * 1000)) is not None):
                    rc.gap = 0.0
        if (self.cash is None or rc.inferred or abs(rc.gap) > 1e-6 or self.cashm.pending
                or fresh or now - self._last_balance >= self.p.reconcile_positions_s):
            rc.bal = usd_cash(await self.c.balances())
            self._last_balance = now
            rc.reserved = sum(worst_case_cost(
                o["intent"], float(o["price"]["value"]),
                float(o.get("leavesQuantity", o.get("quantity", 0))), self.conv) for o in oo)
            self._maybe_classify_reserves(now, rc)
            rc.check = self.cashm.check(now, rc.bal, rc.reserved, self._awaiting_settlement())

    def _recon_settle(self, w: Window, now: float, rc: _Recon) -> None:
        """Act on the last read. A gap it still shows is a mismatch (kill switch 9: a ghost fill at
        our last price on that side, then a freeze). Orphans freeze. The balance is checked last,
        so it is judged against the flows booked, ghost included (kill switch 11)."""
        ghost_booked = False
        if rc.pos is not None:
            if self._start_pending:
                self._carried_start = {s for s, q in rc.pos.items() if abs(q) > 1e-9}
                self._start_capture(rc.pos, rc.oo)
            if abs(rc.gap) <= 1e-6:
                self._pos_lag.pop(w.slug, None)
            elif self._young_absent(w.slug, now):
                # W5-1 (2026-12-08): a young order the listing omits may be the fill behind this
                # gap. Its lookup decides it (booked, or not), and the gap decides only after the
                # young period.
                rc.pos = {**rc.pos, w.slug: rc.q_old + rc.inferred}
                rc.gap = 0.0
                self._force_reconcile = True
            elif self._rest_lag(w.slug, now, rc):
                rc.pos = {**rc.pos, w.slug: rc.q_old + rc.inferred}
                rc.gap = 0.0
                self._force_reconcile = True
            else:
                q_new = rc.pos.get(w.slug, 0.0)
                side = "bid" if rc.gap > 0 else "ask"
                px = self.last_px.get(side)
                self.stats["mismatches"] += 1
                self.log("position_mismatch", slug=w.slug, q_old=rc.q_old, q_new=q_new,
                         inferred=rc.inferred, booked_side=side, booked_px=px)
                self._freeze(now, f"position mismatch: venue {q_new:+g}, our books "
                                  f"{rc.q_old + rc.inferred:+g}",
                             {"slug": w.slug, "q_old": rc.q_old, "q_new": q_new,
                              "inferred": rc.inferred, "booked_side": side, "booked_px": px})
                if px is not None:
                    ghost = Order("?", w.slug, side, px, abs(rc.gap), abs(rc.gap), now, px,
                                  ghost=True)
                    self._on_fill(ghost, abs(rc.gap), now)
                    ghost_booked = True
                # The ghost stands for every unseen fill in this window: a late private report
                # on a dropped order must not book the same contracts a second time. An order the
                # listing omits is kept while it is young (W5-1), so it is dropped here too, or its
                # trailing report would book the same contracts again (2026-12-08).
                for o in list(self.orders.values()):
                    if o.absent and o.slug == w.slug:
                        self._drop(o, now)
                self._dropped = {k: v for k, v in self._dropped.items() if v[0].slug != w.slug}
            self.q = rc.pos
            self._q_unbooked.clear()
        if rc.orphans:
            self._freeze(now, f"{len(rc.orphans)} open order(s) this run did not place",
                         {"slug": w.slug, "order_ids": rc.orphans[:10]})
        if rc.bal is not None:
            self.cash = rc.bal
            if self.cash0 is None:
                self.cash0 = rc.bal
            self._ensure_anchor(now, rc.bal)
            # Gemini audit #8: the read's own CashCheck is used, so the cash model checks once per
            # balance read; only a ghost fill booked just above adds a flow it has not seen.
            self._balance_check(now, rc.bal, rc.reserved,
                                None if ghost_booked else rc.check)
            self._ledger_balance(now, rc.bal, rc.reserved)
        # Tracked orders the listing omits keep their reservation (audit #3): the guard counts them
        # as resting at their last booked leaves until they are dropped.
        listed = {o["id"] for o in rc.oo}
        carried = []
        for o in self.orders.values():
            if o.id in listed or o.leaves <= 1e-9:
                continue
            intent = o.intent or intent_for(o.side, self._q_now(o.slug))
            try:   # Gemini audit #10: the guard reads the venue's price, not the Up price
                vp = venue_price(intent, o.price, self.conv)
            except ConventionUnverified:
                vp = o.price
            carried.append({"id": o.id, "marketSlug": o.slug, "price": {"value": f"{vp}"},
                            "intent": intent, "leavesQuantity": o.leaves})
        self.g.sync(self.cash if self.cash is not None else 0.0, rc.oo + carried, self.q,
                    unposted=self.cashm.unposted_debits(now))

    def _young_absent(self, slug: str, now: float) -> bool:
        """True while an order on `slug` that the listing omits is younger than YOUNG_ORDER_S
        (W5-1, 2026-12-08)."""
        return any(o.absent and o.slug == slug and now - o.t < YOUNG_ORDER_S
                   for o in self.orders.values())

    def _rest_lag(self, slug: str, now: float, rc: _Recon) -> bool:
        """True while a positions gap is the REST listing lagging fills we already booked from
        the venue's own order records: on the first sight, the listing still shows the position
        from before this reconcile's fills, or the private feed's newer POSITION frame agrees with
        our books; afterwards, the same listing value and books for at most POS_LAG_GRACE_S."""
        q_rest = rc.pos.get(slug, 0.0) if rc.pos else 0.0
        books = rc.q_old + rc.inferred
        lag = self._pos_lag.get(slug)
        if lag is None:
            priv = self._priv_pos.get(slug)
            unchanged = abs(rc.inferred) > 1e-9 and abs(q_rest - rc.q_old) < 1e-9
            priv_agrees = (priv is not None and self._prev_reconcile_t is not None
                           and priv[0] >= self._prev_reconcile_t
                           and abs(priv[1] - books) < 1e-9)
            if not (unchanged or priv_agrees):
                return False
            self._pos_lag[slug] = (now, q_rest, books)
            self.log("position_rest_lag", slug=slug, rest=q_rest, books=books,
                     private=None if priv is None else priv[1])
            return True
        since, rest0, books0 = lag
        if (abs(q_rest - rest0) < 1e-9 and abs(books - books0) < 1e-9
                and now - since < POS_LAG_GRACE_S):
            return True
        self._pos_lag.pop(slug, None)
        return False

    def _freeze(self, now: float, reason: str, detail: dict) -> None:
        """Kill switch 9: cancel everything (on the next halt pass), latch until reset."""
        self.recon_mismatch = {"since": round(now, 3), "reason": reason, **detail}
        self._sweep = True
        self._latch(K9, now, reason)

    def reset_recon_freeze(self, approved_by: str = "operator", note: str = "") -> None:
        """Manual reset of kill switch 9. Quoting resumes only if the next reconciliation is
        clean. Raises ValueError when there is no freeze to clear (the dashboard shows it)."""
        now = time.time()
        if not self.switches.release(K9, now):
            raise ValueError("no reconciliation freeze to clear")
        self.recon_mismatch = None
        self._last_reconcile = self._last_pos_reconcile = -math.inf
        self.log("kill_switch", name=K9, state="released", approved_by=approved_by, note=note)

    def reset_balance_halt(self, approved_by: str = "operator", note: str = "") -> None:
        """Manual reset of kill switch 11. The current venue balance becomes the new anchor
        (the operator has checked the account), so the next read re-bases the cash model.
        Raises ValueError when the halt is not latched."""
        now = time.time()
        if not self.switches.release(K11, now):
            raise ValueError("no balance halt to clear")
        self._k11_clear_since = None
        self.cashm.request_resync()
        self._last_balance = -math.inf
        self.log("kill_switch", name=K11, state="released", approved_by=approved_by, note=note)

    def _drop(self, o: Order, now: float) -> None:
        """Stop tracking `o` (gone or terminal), keeping it for DROPPED_KEEP_S in case a fill on
        it is reported late."""
        self.orders.pop(o.id, None)
        self.cancelled.add(o.id)
        self._dropped[o.id] = (o, now)

    def _priv_cum(self, oid: str) -> float | None:
        """The highest cumQuantity any private frame showed for `oid`, or None."""
        cums = [c for _, c in self._priv_seen.get(oid, []) if c is not None]
        return max(cums) if cums else None

    def _late_fills(self, slug: str, now: float, rc) -> None:
        """Book fills that private frames report on orders already dropped (a cancel-all reply
        can list an order that filled just before the cancel landed: Dec 7 live run 3). Every
        window's dropped orders are checked (2026-12-08, W5-2): only `slug`'s fills move the
        position `_recon_settle` checks."""
        for oid, (o, t0) in list(self._dropped.items()):
            if now - t0 > DROPPED_KEEP_S:
                del self._dropped[oid]
                self._priv_final.pop(oid, None)
                continue
            pcum = self._priv_cum(oid)
            if pcum is None or pcum <= o.qty - o.leaves + 1e-9:
                continue
            self.log("late_fill", id=oid, side=o.side, price=o.price, cum=pcum,
                     booked=round(o.qty - o.leaves, 6))
            got = self._book_delta(o, pcum - (o.qty - o.leaves), now)
            o.leaves = max(0.0, o.qty - pcum)
            if o.slug == slug:
                rc.inferred += got
            rc.changed = True

    def _absent_keep(self, o: Order, now: float) -> bool:
        """Keep tracking an order no read finds and no cumQuantity explains (W5-1, 2026-12-08).
        A cancel-acked order is absence we caused: it is kept only through its young period. Any
        other is kept until ABSENT_DROP_S, so a new order the venue hides for a few seconds is not
        dropped while it rests (Dec 8 run 77893, E6KM2RTG15PA)."""
        return now - o.t < (YOUNG_ORDER_S if o.cancel_acked is not None else ABSENT_DROP_S)

    def _book_final(self, o: Order, state: str, cum: float, now: float) -> float:
        """A terminal order, by its record or a terminal private frame: drop it and book its
        cumulative fill delta. Returns the signed quantity booked. The one path both `_gone` and
        `_settle_acked` take (W4-5)."""
        new = cum - (o.qty - o.leaves)
        self._drop(o, now)
        if o.cancel_acked is None:
            if state.endswith("EXPIRED"):
                self.stats["expired"] += 1
            elif state.endswith(("CANCELED", "CANCELLED")):
                self.stats["venue_canceled"] += 1
            if not state.endswith("FILLED"):
                self.log("order_gone", id=o.id, side=o.side, price=o.price, state=state,
                         filled=round(max(new, 0.0), 6))
        got = self._book_delta(o, new, now)
        o.leaves = max(0.0, o.qty - cum)   # the kept record must show what is booked
        return got

    def _settle_acked(self, o: Order, now: float) -> bool:
        """A cancel-acked order whose terminal private frame carries a cumQuantity is done (W4-5,
        2026-12-08): book any fill delta from that cumQuantity and drop it now, through
        `_book_final`, so its side frees without waiting for the next reconcile. The fill reaches
        the positions at that reconcile (`_q_unbooked`). Returns whether the order was settled.
        Not while a reconcile is awaiting the venue (audit #16): the reconcile's own `_gone`
        books the terminal order, in step with the positions it compares."""
        final = self._priv_final.get(o.id)
        if final is None or o.cancel_acked is None or self.orders.get(o.id) is not o:
            return False
        if self._reconciling:
            return False
        del self._priv_final[o.id]
        cum = max(final[1], self._priv_cum(o.id) or 0.0)
        got = self._book_final(o, final[0], cum, now)
        self.log("cancel_settled", id=o.id, side=o.side, state=final[0], cum=cum,
                 booked=round(got, 6))
        if abs(got) > 1e-9:
            self._urgent_reconcile = True   # a fill: read the positions now, not at the next slot
        return True

    async def _gone(self, o: Order, now: float) -> tuple[float, bool]:
        """An order left the book without our cancel (or after our cancel ack), or the listing
        lagged. Only cumQuantity counts: a live order stays tracked; a terminal order (its record
        or a terminal private frame) moves to `cancelled` and books its cumulative fill delta.
        With no cumQuantity from any source nothing is booked from absence (W5-1): the order is
        kept while `_absent_keep` allows, and dropped after that with nothing booked, for the
        positions read to decide. Returns (signed quantity booked, whether the order record or a
        terminal frame gave a cumQuantity)."""
        final = self._priv_final.pop(o.id, None)
        if final is not None:
            cum = max(final[1], self._priv_cum(o.id) or 0.0)
            return self._book_final(o, final[0], cum, now), True
        try:
            v = await self.c.order(o.id)
        except (ApiError, httpx.TransportError) as e:
            v = {}
            self.log("order_lookup_failed", id=o.id,
                     status=e.status if isinstance(e, ApiError) else None)
        cum = _num(v.get("cumQuantity"))
        state = str(v.get("state") or "")
        # Known: the order record or a terminal frame. A cumQuantity from an earlier, non-terminal
        # frame (below) is the best guess but not proof that nothing filled after it.
        known = cum is not None
        if cum is None:
            # The lookup 404s right after a cancel (Dec 7). A private frame's cumQuantity is the
            # venue's own execution report: use it before assuming anything.
            cum = self._priv_cum(o.id)
        if cum is None:
            # Nothing says what filled (W5-1): no booking from absence.
            if not self._absent_keep(o, now):
                self._drop(o, now)
            return 0.0, False
        new = cum - (o.qty - o.leaves)
        if state and not _is_terminal(state):
            booked = self._book_delta(o, new, now)
            o.leaves = max(0.0, o.qty - cum)
            if o.leaves > 1e-9:
                return booked, known
            self._drop(o, now)
            return booked, known
        if not state and not known:
            # Only a private frame's cumQuantity and no record. That frame is not terminal (a NEW
            # ack shows 0), so the order may still rest: it is kept while `_absent_keep` allows
            # (Dec 8 run 77893 dropped such an order while it rested).
            booked = self._book_delta(o, new, now)
            o.leaves = max(0.0, o.qty - cum)
            if o.leaves > 1e-9 and self._absent_keep(o, now):
                return booked, False
            self._drop(o, now)
            return booked, False
        return self._book_final(o, state, cum, now), known

    async def _lookup_open(self, o: Order, now: float) -> float:
        """A fresh read asks the venue about an order still on the list. The listing can lag a
        fill, and the order's cumulative quantity is the record. A terminal state takes the order
        off our tracking (it is no longer ours to sweep or to quote against)."""
        try:
            v = await self.c.order(o.id)
        except (ApiError, httpx.TransportError) as e:
            self.log("order_lookup_failed", id=o.id,
                     status=e.status if isinstance(e, ApiError) else None)
            return 0.0
        cum = _num(v.get("cumQuantity"))
        if cum is None:
            return 0.0
        booked = self._book_delta(o, cum - (o.qty - o.leaves), now)
        o.leaves = max(0.0, o.qty - cum)
        if _is_terminal(str(v.get("state") or "")):
            self._drop(o, now)
        return booked

    def _taker_theta(self, slug: str | None = None) -> float:
        """The taker fee coefficient (theta) of `slug`'s window (None: the current window): its
        feeCoefficient from market metadata, else `api_taker_theta`. Dec 7 live: the one API taker
        fill (2 at 0.62) was charged $0.05 = 0.11 x 2 x 0.62 x 0.38 rounded, not the 0.0695 the
        config carried, so the window's own coefficient is what the venue charges (2026-12-08)."""
        w = self.window if slug is None else self._window_of(slug)
        if w is not None and w.fee_coefficient is not None:
            return float(w.fee_coefficient)
        return self.p.api_taker_theta

    def _taker_fee_delta(self, o: Order, q0: float, q1: float) -> Decimal:
        """Cumulative per-order taker fee share between filled quantities q0 and q1 (M12)."""
        theta = f"{self._taker_theta(o.slug)}"
        px = f"{o.price}"
        return us_taker_fee(theta, _qty_key(q1), px) - us_taker_fee(theta, _qty_key(q0), px)

    def _exit_fee_delta(self, o: Order, q0: float, q1: float) -> Decimal:
        """Taker fee share of an exit order between filled quantities q0 and q1, counting only
        the quantity the venue has not shown filled as maker (`aggressor: false`)."""
        m = self._maker_q.get(o.id, 0.0)
        return self._taker_fee_delta(o, max(0.0, q0 - m), max(0.0, q1 - m))

    def _taker_part(self, o: Order, q0: float, q1: float) -> float:
        m = self._maker_q.get(o.id, 0.0)
        return max(0.0, q1 - m) - max(0.0, q0 - m)

    def _close_inside(self, w: Window, book, own, q: float, now: float, wants: list) -> list:
        """Price the quote that closes position `q` more aggressively (params `close_inside_c`,
        `close_ramp_c`), never at or through the other side's touch (others' orders only)."""
        p = self.p
        x = p.close_inside_c
        t0 = self._pos_open_t.get(w.slug)
        if p.close_ramp_c > 0 and t0 is not None:
            t_close = w.end - (p.flatten_at_s if p.flatten_at_s > 0 else 0.0)
            span = max(t_close - t0, 1e-3)
            x += p.close_ramp_c * min(1.0, max(0.0, (now - t0) / span))
        if x <= 0:
            return wants
        tick = w.tick
        out = []
        for want in wants:
            if want.side == "ask" and q > 0:
                bid = book.best_excluding("bid", own["bid"])
                floor = bid + tick if bid is not None else want.price
                px = max(want.price - x / 100, floor, tick)
                want = replace(want, price=round(round(px / tick) * tick, 4))
            elif want.side == "bid" and q < 0:
                ask = book.best_excluding("ask", own["ask"])
                cap = ask - tick if ask is not None else want.price
                px = min(want.price + x / 100, cap, 1.0 - tick)
                want = replace(want, price=round(round(px / tick) * tick, 4))
            out.append(want)
        return out

    def _note_executions(self, t: float, msg) -> None:
        """Take each fill execution of an order this run tracks as the venue's truth.

        Maker quantity (`aggressor: false`) is recorded so exits filled as maker book no taker
        fee. A fill at a better price than the order's limit (`lastPx`; taker price
        improvement) moves the cash model by the difference at once. For exits, the fee booked
        is trued up to the venue's `commissionNotionalCollected` once every executed contract
        is booked (here or at the end of `_on_fill`), so K11 does not trip on either."""
        found: list[tuple[str, str, float, bool, float | None, Decimal | None]] = []

        def walk(obj) -> None:
            if isinstance(obj, dict):
                e = obj.get("execution")
                if isinstance(e, dict) and e.get("type") == "EXECUTION_TYPE_FILL":
                    oid = (e.get("order") or {}).get("id")
                    eid = e.get("id")
                    with contextlib.suppress(TypeError, ValueError, ArithmeticError):
                        if isinstance(oid, str) and isinstance(eid, str):
                            px = (e.get("lastPx") or {}).get("value")
                            fee = (e.get("commissionNotionalCollected") or {}).get("value")
                            found.append((oid, eid, float(e.get("lastShares") or 0.0),
                                          e.get("aggressor") is False,
                                          float(px) if px is not None else None,
                                          Decimal(str(fee)) if fee is not None else None))
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v)
        walk(msg)
        for oid, eid, qty, maker, px, fee in found:
            # A dropped order's late execution still carries its economics (audit #13); an order
            # this run does not track yet is held and replayed (`_replay_early`).
            o = self.orders.get(oid) or self._dropped.get(oid, (None, 0.0))[0]
            if eid in self._exec_seen or o is None:
                continue
            self._exec_seen.add(eid)
            if qty <= 0:
                continue
            self._venue_q[oid] = self._venue_q.get(oid, 0.0) + qty
            if fee is not None:
                self._venue_fee[oid] = self._venue_fee.get(oid, Decimal(0)) + fee
                self._venue_fee_q[oid] = self._venue_fee_q.get(oid, 0.0) + qty
            if maker:
                self._maker_q[oid] = self._maker_q.get(oid, 0.0) + qty
            if px is not None and 0.0 < px < 1.0 and abs(px - o.price) > 1e-9:
                adj = (o.price - px) * qty if o.side == "bid" else (px - o.price) * qty
                self.cashm.flow(t, adj)
                self.log("price_correction", order=oid, limit=o.price, fill_px=px, qty=qty,
                         cash=round(adj, 6), why="filled at a better price than the limit")
            if fee is not None or maker:
                self._true_up_exit_fee(t, o)

    def _true_up_exit_fee(self, t: float, o: Order, filled: float | None = None) -> None:
        """Set an exit's booked fee to what the venue collected, once all its executed
        quantity is booked. Without a venue fee figure, fall back to the maker-quantity rule."""
        booked = self._exit_fee_booked.get(o.id)
        if not o.exit or booked is None:
            return
        if filled is None:
            filled = o.qty - o.leaves
        if o.id in self._venue_fee:
            # The venue's commissions must cover exactly the booked contracts. A commission for
            # part of the fill keeps the estimate for the rest (audit #14: the first contract's fee
            # replaced the whole provisional fee).
            if abs(self._venue_fee_q.get(o.id, 0.0) - filled) > 1e-9:
                return
            should = self._venue_fee[o.id]
            why = "venue commission"
        else:
            should = self._exit_fee_delta(o, 0.0, filled)
            why = "exit filled as maker (aggressor false)"
        excess = booked - should
        if excess != 0:
            self._exit_fee_booked[o.id] = should
            self.cashm.taker_fee(t, -float(excess), self.p.taker_rebate)
            self.log("fee_correction", order=o.id, refund_gross=float(excess), why=why)

    def _book_delta(self, o: Order, delta: float, now: float) -> float:
        """Book a change in an order's cumulative fill: a fill if positive, a bust if negative.
        Returns the signed position change. The caller then sets the order's leaves."""
        if delta > 1e-9:
            return self._on_fill(o, delta, now)
        if delta < -1e-9:
            return self._on_bust(o, -delta, now)
        return 0.0

    def _on_fill(self, o: Order, qty: float, now: float) -> float:
        """Book `qty` more filled on `o`. Returns the signed position change. A fill id is booked
        once (B5): a repeat from a ghost, a re-read or a lookup of the same cumulative quantity
        is a no-op and returns 0."""
        b = self.books.get(o.slug)
        before = o.qty - o.leaves
        cum = before + qty
        if o.ghost:
            fid, t_fill, src = f"ghost:{o.slug}:{int(now * 1_000_000_000)}", now, "ghost"
        else:
            fid = f"{o.id}:{_qty_key(cum)}"
            t_fill, src = self._fill_time(o, now, cum)
        if fid in self._booked:
            return 0.0
        self._booked.add(fid)
        q_before = self._q_now(o.slug)
        intent = o.intent or intent_for(o.side, q_before)
        # by position, not intent: the venue nets opposite positions (position_flow)
        cash = position_flow(q_before, o.side, o.price, qty)
        flow = cash
        if not o.ghost:
            self._fill_legs.setdefault(o.id, []).append((before, cum, flow / qty))
        if not o.exit and not o.ghost:
            self._last_fill_t[(o.slug, o.side)] = now
        fee_gross = float(self._exit_fee_delta(o, before, cum)) if o.exit else 0.0
        if o.exit and not o.ghost:
            self._exit_fee_booked[o.id] = (self._exit_fee_booked.get(o.id, Decimal(0))
                                           + Decimal(f"{fee_gross}"))
        if o.exit:   # the taker fee, net of the rebate, is part of what the fill cost us
            cash -= fee_gross * (1.0 - self.p.taker_rebate)
        f = Fill(t_fill, o.slug, o.side, o.price, qty, b.mid if b else None, o.exit,
                 fid=fid, t_src=src, cash=cash, fee_gross=fee_gross)
        w = self._window_of(o.slug)
        f.rec = self._fill_record(f, o, qty, now, w, b, self.decision.fair)
        self.fills.append(f)
        self._all_fills.append(f)
        self.window_fills[o.slug].append(f)
        self.stats["fills"] += 1
        self.log("fill", slug=o.slug, side=o.side, price=o.price, qty=qty, exit=o.exit,
                 order=o.id, fid=fid, t_src=src, mid=f.mid, cancel_race=o.id in self._cancel_sent)
        self.cashm.flow(now, flow)
        if o.exit:
            self.cashm.taker_fee(now, fee_gross, self.p.taker_rebate)
        if reason := self.risk.on_fill(now, o.side):
            self.log("breaker", why=reason)
        self._ledger_fill(o, qty, now, intent, cum, q_before)
        self._write("fills", f.rec, sync=True)
        if o.exit and not o.ghost and o.id in self._venue_fee:
            self._true_up_exit_fee(now, o, cum)     # the caller sets leaves after this returns
        signed = qty if o.side == "bid" else -qty
        self._q_unbooked[o.slug] = self._q_unbooked.get(o.slug, 0.0) + signed
        q_after = q_before + signed
        if abs(q_after) <= 1e-9:
            self._pos_open_t.pop(o.slug, None)
        elif abs(q_before) <= 1e-9 or o.slug not in self._pos_open_t:
            self._pos_open_t[o.slug] = now
        if o.slug in self.settle_pos:   # a window already past its roll: its settlement counts this
            self.settle_pos[o.slug] += signed
        return signed

    def _on_bust(self, o: Order, qty: float, now: float) -> float:
        """Kill switch 10: the venue took `qty` of one of our fills back (busted or adjusted).

        The fill's cash, fee and position reverse, so the books agree with the venue, and the
        fill is busted in the ledger when that is a whole fill. The switch latches for a manual
        review (plan 7.6: reconcile and alert; quoting is not halted). Returns the signed position
        change."""
        b = self.books.get(o.slug)
        before = o.qty - o.leaves                       # cumulative booked before this bust
        after = max(0.0, before - qty)
        fid = f"{o.id}:{_qty_key(before)}"
        # The busted fill's id is released: a refill to the same cumulative quantity is a new
        # fill, not a repeat of this one (2026-12-08, W5-4; scripts/audit_r8/w5_c_bust_refill.py).
        self._booked.discard(fid)
        gross_d = self._taker_fee_delta(o, after, before) if o.exit else Decimal(0)
        fee_gross = float(gross_d)
        net_fee = fee_gross * (1.0 - self.p.taker_rebate) if o.exit else 0.0
        # The cash of the cumulative span (after, before] that the venue takes back, leg by leg;
        # any part no booked leg covers (not booked in this run) is assumed to have opened a
        # position, as before.
        fill_cash, covered, kept = 0.0, 0.0, []
        for lo, hi, unit in self._fill_legs.get(o.id, []):
            overlap = min(hi, before) - max(lo, after)
            if overlap > 1e-12:
                fill_cash += unit * overlap
                covered += overlap
            if lo < after - 1e-12:
                kept.append((lo, min(hi, after), unit))
        if self._fill_legs.get(o.id) is not None:
            self._fill_legs[o.id] = kept
        if qty - covered > 1e-12:
            fill_cash += position_flow(0.0, o.side, o.price, qty - covered)
        cash = -fill_cash + net_fee
        self.cashm.flow(now, cash)
        if o.exit:
            self.cashm.fee_slack = max(0.0, self.cashm.fee_slack - (fee_gross - net_fee))
            self._ledger_rebates = max(
                Decimal(0), self._ledger_rebates - gross_d * Decimal(f"{self.p.taker_rebate}")
            )
        bust_id = f"{o.id}:bust:{_qty_key(before - qty)}"
        self._booked.add(bust_id)
        f = Fill(now, o.slug, o.side, o.price, -qty, b.mid if b else None, o.exit,
                 fid=bust_id, t_src="bust", cash=cash, fee_gross=-fee_gross)
        self.window_fills[o.slug].append(f)
        self.stats["busts"] += 1
        reason = f"fill busted or adjusted: {qty:g} of order {o.id} ({o.side} {o.price:.2f})"
        self.log("fill_busted", slug=o.slug, side=o.side, price=o.price, qty=qty, order=o.id,
                 fid=fid)
        whole = next((x for x in self.window_fills.get(o.slug, []) if x.fid == fid), None)
        if self.ledger is not None:
            if whole is not None and abs(whole.qty - qty) < 1e-9:
                self._ledger_write(now, "bust", "record_bust", fid, reason, local_ts=now)
            else:
                self.log("bust_ledger_manual", fid=fid, qty=qty,
                         why="a part of a fill: the ledger busts whole fills; fix it by hand")
        self._latch(K10, now, reason)
        signed = -qty if o.side == "bid" else qty
        self._q_unbooked[o.slug] = self._q_unbooked.get(o.slug, 0.0) + signed
        if o.slug in self.settle_pos:   # as in _on_fill: a bust after the roll moves the settlement
            self.settle_pos[o.slug] += signed
        return signed

    def reset_reject_latch(self, approved_by: str = "operator", note: str = "") -> None:
        """Manual reset of kill switch 6 (repeated reject-rate pauses). Raises ValueError when
        the latch is not active."""
        if not self.risk.reject_latched:
            raise ValueError("no reject latch to clear")
        self.risk.release_reject_latch()
        self.log("kill_switch", name="k6_reject", state="released",
                 approved_by=approved_by, note=note)

    def reset_ledger_halt(self, approved_by: str = "operator", note: str = "") -> None:
        """Manual reset of the ledger halt. Retries the writes that failed, in order, and clears
        the halt only once every one is in the ledger. Raises ValueError when no ledger is
        attached or the halt is not latched, or when a write still fails."""
        if self.ledger is None or self.switches.get(K_LEDGER).state != "latched":
            raise ValueError("no ledger halt to clear")
        now = time.time()
        if not self._ledger_drain(now):
            raise ValueError(f"the ledger still fails: {self.switches.get(K_LEDGER).reason}")
        self.switches.release(K_LEDGER, now)
        self.log("kill_switch", name=K_LEDGER, state="released", approved_by=approved_by,
                 note=note)

    def reset_bust_halt(self, approved_by: str = "operator", note: str = "") -> None:
        """Manual review of kill switch 10 (a busted or adjusted fill): clears the latch. The
        books were already reconciled when it tripped. Raises ValueError when not latched."""
        now = time.time()
        if not self.switches.release(K10, now):
            raise ValueError("no fill-bust review pending")
        self.log("kill_switch", name=K10, state="released", approved_by=approved_by, note=note)

    def reset_loss_halt(self, approved_by: str = "operator", note: str = "") -> None:
        """Manual review of kill switch 14's daily limit: the operator has checked the day, so the
        day's loss is measured again from the current cash. The limit also clears by itself at
        the next trading day (17:00 ET). Raises ValueError when the day limit is not latched."""
        now = time.time()
        if not self.switches.release(K14_DAY, now):
            raise ValueError("no daily loss halt to clear")
        if self.cash is not None:
            self._day_cash = self.cash
        self.log("kill_switch", name=K14_DAY, state="released", approved_by=approved_by,
                 note=note)

    def _balance_check(self, now: float, bal: float, reserved: float,
                       check: CashCheck | None = None) -> None:
        c = check if check is not None else self.cashm.check(
            now, bal, reserved, self._awaiting_settlement())
        if c.status != self._bal_status:
            self._bal_status = c.status
            if c.status == "pending":
                self.log("balance_pending", diff=round(c.diff, 4), tol=round(c.tol, 4))
        if c.status == "unexplained":     # kill switch 11
            self._latch(K11, now, f"unexplained balance change {c.diff:+.2f} USD "
                                  f"(tolerance {c.tol:.2f})")
        self._k11_auto_release(now, c)

    def _session_stop_check(self, pnl: float) -> None:
        """Add a settled window's P&L to the run's total and stop the run once it reaches minus
        `session_stop_usd` (2026-12-08). Not an orderly stop: orders are cancelled and any position
        settles, with no flatten."""
        self.session_pnl += pnl
        lim = self.base_p.session_stop_usd
        if lim > 0 and self.session_pnl <= -lim + 1e-9 and not self.stop_request:
            self.exit_reason = self.exit_reason or (
                f"session loss stop: settled P&L {self.session_pnl:+.2f} USD, limit -{lim:g}")
            self.stop_request = True
            self.log("session_stop", pnl=round(self.session_pnl, 4), limit=lim)

    def _k11_auto_release(self, now: float, c: CashCheck) -> None:
        """Kill switch 11 clears itself once the cash gap has stayed within `k11_auto_release_usd`
        for `balance_lag_s` (W2-11, 2026-12-08, user decision). Latched cent-level gaps cost 6.7%
        of live time in five runs. The cash model re-anchors on the venue's balance, so the
        accepted gap does not latch the switch again on the next read. K9 is not touched.

        Audit #12: the accepted gap is added to the cash model's residual, and a residual beyond
        the tolerance (repeated small drifts, or a withdrawal absorbed here and seen again) keeps
        the switch latched until an operator reviews it."""
        lim = self.p.k11_auto_release_usd
        # A suspended process or unavailable balance cannot demonstrate a continuous hold.
        max_interval = self.p.reconcile_positions_s + self.p.reconcile_deadline_s
        if now - self._k11_read_t > max_interval:
            self._k11_clear_since = None
        self._k11_read_t = now
        if (lim <= 0 or not self.switches.active(K11) or self.cashm.residual_over
                or not math.isfinite(c.diff) or abs(c.diff) > lim + 1e-9):
            self._k11_clear_since = None
            return
        if self._k11_clear_since is None:
            self._k11_clear_since = now
        if now - self._k11_clear_since < self.p.balance_lag_s:
            return
        self._k11_clear_since = None
        if c.status == "unexplained":
            # Accept this observed discrepancy only. Retain booked flows and their timing.
            # A blanket resync on the next balance read could accept an unrelated withdrawal.
            assert self.cashm.base is not None
            self.cashm.base += c.diff
            self.cashm.residual += c.diff
            # Gemini audit #8: the accepted gap may push the residual past its limit; then the
            # switch stays latched for review instead of being released and tripping again.
            self.cashm.residual_over = abs(self.cashm.residual) > self.cashm.residual_usd
            if self.cashm.residual_over:
                return
        self.switches.release(K11, now)
        self.log("kill_switch", name=K11, state="released",
                 approved_by=f"auto: gap within {lim:.2f} USD",
                 note=f"cash gap {c.diff:+.4f} USD held {self.p.balance_lag_s:g} s")

    # ---- ledger (plan 7.8) -----------------------------------------------------------------
    def _window_of(self, slug: str) -> Window | None:
        for w in (self.window, self.next_window):
            if w is not None and w.slug == slug:
                return w
        return self._past_windows.get(slug)

    def _q_now(self, slug: str) -> float:
        """Net Up position including fills booked since self.q was last set."""
        return self.q.get(slug, 0.0) + self._q_unbooked.get(slug, 0.0)

    def _ledger_fill(self, o: Order, qty: float, now: float, intent: str, cum: float,
                     q_before: float) -> None:
        """Record one booked fill. The venue fill id is the order id and the cumulative filled
        quantity after this fill, so a replayed reconcile is a no-op. A ghost (kill switch 9)
        gets `ghost:<slug>:<ns>` and is booked as a maker fill, since it sits at our last quote
        price; its state says the liquidity was assumed."""
        if self.ledger is None:
            return
        theta = self._taker_theta(o.slug)
        w = self._window_of(o.slug)
        fv = self.decision.fair
        state = {
            "q_before": q_before, "p_quote": o.p_at_quote,
            "p_fair_last": None if fv is None else fv.p,
            "reservation_last": self.decision.r, "h_last": self.decision.h,
            "nowcast": self.feed.i_hat(), "s_e_bp": self.feed.s_e_bp(),
            "sigma_bp": (self.feed.sigma(self.p.sigma_floor_bp, self.p.sigma_cap_bp) * 1e4
                         if self.feed.var_ewma else None),
            "ghost": o.ghost,
        }
        rebate = Decimal(0)
        if o.ghost:
            fid = order_id = f"ghost:{o.slug}:{int(now * 1_000_000_000)}"
            liquidity = "maker"
            state["liquidity_assumed"] = "maker"
        else:
            fid, order_id = f"{o.id}:{_qty_key(cum)}", o.id
            taker = o.exit and self._taker_part(o, cum - qty, cum) > 1e-9
            liquidity = "taker" if taker else "maker"
            if taker:
                # the ledger rounds the fee per order; this fill's share, then the rebate on it
                gross = self._exit_fee_delta(o, cum - qty, cum)
                rebate = gross * Decimal(f"{self.p.taker_rebate}")
                self._ledger_rebates += rebate
        self._ledger_write(
            now, "fill", "record_fill", fid, order_id=order_id, market_slug=o.slug,
            intent=intent, side=o.side, price=o.price, qty=_qty_key(qty), liquidity=liquidity,
            fee_theta=theta, rebate_usd=rebate, local_ts=now,
            window_start=None if w is None else w.start,
            window_end=None if w is None else w.end, k=self.k.get(o.slug), state=state)

    def _ledger_write(self, now: float, label: str, method: str, *args, **kw) -> None:
        """Queue one ledger write and try the queue in order. A failure latches kill switch
        K_LEDGER (quoting halts and every order is cancelled); the write stays queued until
        reset_ledger_halt() retries it, so no fill is booked blind and then forgotten."""
        if self.ledger is None:
            return
        self._ledger_q.append((now, label, method, args, kw))
        self._ledger_drain(now)

    def _ledger_drain(self, now: float) -> bool:
        while self._ledger_q:
            _, label, method, args, kw = self._ledger_q[0]
            try:
                getattr(self.ledger, method)(*args, **kw)
            except Exception as e:   # any failure: the book is no longer the ledger
                log.exception("ledger write %s failed: quoting halted", label)
                self.log("ledger_error", write=label, error=type(e).__name__,
                         detail=str(e)[:300])
                self._latch(K_LEDGER, now, f"ledger write failed ({label}): "
                                           f"{type(e).__name__}: {str(e)[:200]}")
                return False
            self._ledger_q.popleft()
            if label in ("fill", "settlement"):
                self._ledger_write_t = now
        return True

    def _ledger_record_balance(self, now: float, bal: float) -> None:
        """A venue balance snapshot: no cash, no state. Skipped while writes are queued, so a
        halted ledger does not collect a queue of snapshots."""
        if self.ledger is not None and not self._ledger_q:
            self._ledger_write(now, "balance", "record_balance", bal, local_ts=now)

    def _ledger_settling(self, now: float) -> bool:
        """True while the venue balance may still lag the ledger: writes not yet made, a window
        awaiting its settlement, or a fill or settlement written within balance_lag_s."""
        return bool(self._ledger_q or self.settle_due
                    or now - self._ledger_write_t < self.p.balance_lag_s)

    def _ledger_balance(self, now: float, bal: float, reserved: float) -> None:
        """Record the venue balance and cross-check the ledger's cash against it (plan 7.8).

        The check is relative to this run's first quiet read: the venue balance is one number
        and the ledger holds the history behind it, so the ledger's cash at that read is the
        anchor. It waits out the posting lag, allows the taker rebates booked this run (the
        venue may charge gross), and only logs a mismatch. Kill switch 11 stays the trip."""
        if self.ledger is None:
            return
        self._ledger_record_balance(now, bal)
        adj = bal + (reserved if self.p.balance_reserves_resting else 0.0)
        if self._ledger_settling(now):
            self._set_ledger_status("pending")
            return
        if self._ledger_base is None:
            self._ledger_base = adj - float(self.ledger.expected_cash())
            self._set_ledger_status("anchored")
            return
        tol = self.p.balance_tol_usd + float(self._ledger_rebates)
        ok, diff = self.ledger.reconcile_balance(adj - self._ledger_base, tol)
        self._set_ledger_status("ok" if ok else "mismatch", float(diff), tol)

    def _set_ledger_status(self, status: str, diff: float | None = None,
                           tol: float | None = None) -> None:
        self._ledger_diff = diff
        if status == self._ledger_status:
            return
        self._ledger_status = status
        self.log("ledger_balance", status=status,
                 diff=None if diff is None else round(diff, 4),
                 tol=None if tol is None else round(tol, 4))

    def _markouts(self, now: float) -> None:
        """Markouts at 1, 5, 30 and 60 s from the venue mid at t + h (audit B3)."""
        for f in self.fills:
            for h in kpi.HORIZONS:
                key = str(h)
                if key in f.marks or now - f.t < h:
                    continue
                hit = self.books.mid_at(f.slug, f.t + h)
                if hit is None:
                    # No mid at the horizon (a one-sided book). Recorded as missing, once: the
                    # history before t + h does not change later, so the first look is the answer.
                    # Not dropped, and no price is made up (2026-12-08, W7-4).
                    if (f.fid, key) not in self._marks_missing:
                        self._marks_missing.add((f.fid, key))
                        self.stats["marks_no_mid"] += 1
                        self._write_mark("fills", f.fid, key, None, None, now - f.t - h,
                                         at_h=True, reason="no_mid")
                    continue
                mid_h, frame_t = hit
                mid_age_s = round(max(0.0, f.t + h - frame_t), 3)
                c = round(kpi.mark_c(f.side, f.price, mid_h), 3)
                f.marks[key] = c
                self._write_mark(
                    "fills", f.fid, key, c, mid_h, now - f.t - h,
                    at_h=True, mid_age_s=mid_age_s,
                )
                self.log(
                    "markout", slug=f.slug, side=f.side, price=f.price, horizon=h,
                    cents=c, fid=f.fid, at_h=True, mid_age_s=mid_age_s,
                )
                if h == 5:
                    f.markout_c = c
                    # The breaker judges our maker quotes: not taker exits or flattens (their
                    # 5 s markout is negative by construction), and not a mark taken from a
                    # stale book (Dec 8 breaker calibration).
                    if (f.t_src not in ("estimated", "ghost") and not f.exit
                            and mid_age_s <= BREAKER_MARK_MAX_AGE_S
                            and (reason := self.risk.on_markout(now, c))):
                        self.log("breaker", why=reason)

    def _awaiting_settlement(self) -> list[float]:
        """Net positions of ended windows whose settlement is not booked yet (kill switch 11
        accepts their payout as a posting lag)."""
        return [self.settle_pos.get(s, self.q.get(s, 0.0))
                for s in self.settle_due.keys() | self.settle_pos.keys()]

    async def _settlements(self, now: float) -> None:
        await self._retire_subscriptions(now)
        mids = getattr(self.books, "mids", None)
        if mids is not None:
            for slug, retire_t in list(self._retire_mids.items()):
                if now >= retire_t:
                    mids.pop(slug, None)
                    self._book_p_model.pop(slug, None)
                    self._retire_mids.pop(slug, None)
        # An expired quote can survive a failed roll cancel. Reconcile first, then retry a
        # failed or unsettled cancel on its normal cadence, even after a successor is listed.
        for oid, order in list(self.orders.items()):
            if order.slug in self.settle_due and not order.absent and oid not in self._priv_final:
                sent = self._cancel_sent.get(oid, -math.inf)
                if now - sent >= self.p.cancel_retry_s:
                    await self._cancel(oid, "window rolled")
        lookups = 0
        for slug, due in list(self.settle_due.items()):
            if now < due:
                continue
            if any(o.slug == slug for o in self.orders.values()):
                # A cancel ack can race a final fill. Drain it before fixing the payout, even
                # when this is the first settlement pass and no successor exists.
                self.settle_due[slug] = now + self.p.reconcile_orders_s
                w = self.window or self._window_of(slug)
                if w is None:
                    continue
                await self._reconcile(w, now, force_positions=True)
                if any(o.slug == slug for o in self.orders.values()):
                    continue
            if lookups >= SETTLE_LOOKUPS_PER_PASS:   # the rest wait for the next pass
                break
            lookups += 1
            self.settle_due[slug] = now + 15
            try:
                m = await self.c.market(slug)
            except (ApiError, httpx.TransportError) as e:   # B7: retry with backoff
                n = self._settle_fails[slug] = self._settle_fails.get(slug, 0) + 1
                wait = min(15.0 * 2 ** (n - 1), SETTLE_RETRY_MAX_S)
                self.settle_due[slug] = now + wait
                self.log(
                    "settle_error", slug=slug,
                    status=e.status if isinstance(e, ApiError) else None,
                    attempt=n, retry_s=wait,
                )
                continue
            self._settle_fails.pop(slug, None)
            row = settlement_row(m, int(now * 1000)) if m else None
            if row is None:
                continue
            del self.settle_due[slug]
            up = 1.0 if row["up_won"] else 0.0
            if slug in self._ledger_only_settle:
                self._ledger_only_settle.discard(slug)
                pos = self.settle_pos.pop(slug, 0.0)
                self._ledger_write(now, "settlement", "record_settlement", slug,
                                   "up" if row["up_won"] else "down",
                                   window_start=row["window_start"],
                                   window_end=row["window_end"], venue_position=pos,
                                   local_ts=now)
                self.log("settled_carryover", slug=slug, up_won=row["up_won"], position=pos,
                         ledger_only=True)
                continue
            pos = self.settle_pos.pop(slug, self.q.get(slug, 0.0))
            self.cashm.flow(now, payout(pos, up))
            self._ledger_write(now, "settlement", "record_settlement", slug,
                               "up" if row["up_won"] else "down",
                               window_start=row["window_start"], window_end=row["window_end"],
                               venue_position=pos, local_ts=now)
            fills = self.window_fills.get(slug, [])
            pnl = 0.0
            for f in fills:
                f.marks["settle"] = round(kpi.mark_c(f.side, f.price, up), 3)
                self._write_mark("fills", f.fid, "settle", f.marks["settle"], up, now - f.t)
                pnl += f.qty * ((up - f.price) if f.side == "bid" else (f.price - up))
                if f.exit:
                    pnl -= f.fee_gross * (1.0 - self.p.taker_rebate)
            n = len(fills)
            res = {"slug": slug, "up_won": row["up_won"], "fills": n, "pnl": round(pnl, 4),
                   "window_s": (row["window_end"] - row["window_start"]
                                if row.get("window_start") and row.get("window_end") else None)}
            # Gemini audit #15: a window holding a position from an earlier run has a P&L that lacks
            # that run's cost; it is marked and kept out of the app's window summary and breakers.
            carried = slug in self._carried_start
            if carried:
                res["carried"] = True
            self.results.append(res)
            if slug in self._carried_start:
                self.log("session_pnl_excluded", slug=slug, pnl=round(pnl, 4),
                         why="a position carried from an earlier run: no basis imported")
                self._session_stop_check(0.0)
            else:
                self._session_stop_check(pnl)
            self.log("window_result", **res)
            for sf in self.shadow.settle(slug, row["up_won"]):
                self._write_mark("shadow", sf["sid"], "settle", sf["marks"]["settle"], up,
                                 now - sf["t"])
            wrow = self._window_row(slug, now, row["up_won"], fills, pos)
            if carried:
                wrow["carried"] = True
            else:
                self._windows_out.append(wrow)
            self._write("kpi", {"kind": "window", **wrow}, sync=True)
            self._rolling_kpi(now, f"window settled {slug}")
            w = self._window_of(slug)
            self._retire_mids[slug] = (w.end if w is not None else now) + 120.0
            if not carried and (reason := self.risk.on_window(now, pnl if n else None)):
                self.log("breaker", why=reason)

    # ---- kill switches and blackouts -------------------------------------------------------
    def _ack_ratio(self, now: float) -> tuple[float | None, float | None, float | None]:
        """(current / baseline, current quantile ms, baseline quantile ms); None while warming up.
        Current: acks in the last `ack_window_s`. Baseline: the rolling window before that."""
        p = self.p
        pairs = list(zip(self.ack_t, self.ack_ms, strict=True))
        cur = [ms for t, ms in pairs if t >= now - p.ack_window_s]
        base = [ms for t, ms in pairs if now - p.ack_baseline_s <= t < now - p.ack_window_s]
        if len(cur) < p.ack_min_n or len(base) < p.ack_min_n:
            return None, None, None
        cm = kpi.pctl(cur, p.ack_quantile)
        bm = kpi.pctl(base, p.ack_quantile)
        if cm is None or bm is None or bm <= 0:
            return None, None, None
        return cm / bm, cm, bm

    def rate_headroom(self) -> float | None:
        """Share of the non-reserved request budget left (UsClient.rate_headroom), if the
        client reports it. 0.0 right after a 429."""
        fn = getattr(self.c, "rate_headroom", None)
        if not callable(fn):
            return None
        try:
            return float(fn())
        except Exception:
            return None

    def _headroom_low(self, name: str, now: float, hr: float | None, level: float,
                      dwell_s: float) -> bool:
        """A headroom level is breached once headroom has been below it for `dwell_s` (a single
        429 reads 0.0 for a moment and must not cancel everything). Once tripped, it clears only
        above level + `headroom_clear_margin` (hysteresis)."""
        if hr is None:
            self._low_since.pop(name, None)
            return False
        if self.switches.active(name):
            return hr < level + self.p.headroom_clear_margin
        if hr >= level:
            self._low_since.pop(name, None)
            return False
        start = self._low_since.setdefault(name, now)
        return now - start >= dwell_s

    def _rate_stats(self) -> dict | None:
        fn = getattr(self.c, "rate_stats", None)
        if not callable(fn):
            return None
        try:
            return dict(fn())
        except Exception:
            return None

    def _kill_switches(self, w: Window, now: float) -> None:
        p = self.p
        worst = max((abs(e) for e in self.feed.last_resid_bp(3)), default=0.0)
        self._switch(K3, now, worst > p.kill_nowcast_bp,
                     f"nowcast residual {worst:.2f} bp, limit {p.kill_nowcast_bp:g} bp")
        ratio, cur, base = self._ack_ratio(now)
        self._ack_view = (ratio, cur, base)
        why = (f"ack p{p.ack_quantile * 100:g} {cur:.0f} ms, {ratio:.1f}x the baseline "
               f"{base:.0f} ms" if ratio is not None else "warming up")
        self._switch(K7_WIDEN, now, ratio is not None and ratio >= p.ack_widen_x, why)
        self._switch(K7_CANCEL, now, ratio is not None and ratio >= p.ack_cancel_x, why)
        hr = self.rate_headroom()
        self._headroom = hr
        why = f"rate headroom {hr:.0%} of the non-reserved budget" if hr is not None else ""
        self._switch(K8_THROTTLE, now, self._headroom_low(
            K8_THROTTLE, now, hr, p.headroom_throttle, p.headroom_throttle_dwell_s), why)
        self._switch(K8_CANCEL, now, self._headroom_low(
            K8_CANCEL, now, hr, p.headroom_cancel, p.headroom_cancel_dwell_s), why)
        if self.clock_offset_ms is None:
            self._switch(K12, now, True, "clock offset not measured yet")
        else:
            off, age = self.clock_offset_ms, now - self._clock_read_t
            if age > p.clock_max_age_s:   # B8: a failed probe must not keep an old offset valid
                self._switch(K12, now, True, f"clock reading {age:.0f} s old, limit "
                                             f"{p.clock_max_age_s:g} s (last offset {off:+.2f} ms)")
            else:
                self._switch(K12, now, abs(off) > p.clock_max_ms,
                             f"clock offset {off:+.2f} ms, limit {p.clock_max_ms:g} ms")
        self._loss_switches(w, now)
        mt = self.schedule.maintenance(now)
        self._switch(CALENDAR[0], now, mt is not None, mt or "")
        mr = self.schedule.macro_release(now)
        self._switch(CALENDAR[1], now, mr is not None, mr or "")
        nxt = self.next_window.start if self.next_window is not None else None
        nw = self.schedule.next_window(now, w.end, nxt)
        self._switch(CALENDAR[2], now, nw is not None, nw or "")

    def window_loss(self, slug: str) -> float:
        """Plan 7.6 worst-case window loss, USD: the cash the window's fills have cost so far (fees
        included; an open position pays 0 in its worst outcome, so its cost is already in) plus
        the worst-case cost of every resting opening order, as the guard counts it."""
        fills = self.window_fills.get(slug, [])
        realized = sum(f.cash for f in fills)
        resting = sum(worst_case_cost(o.intent, venue_price(o.intent, o.price, self.conv),
                                      o.leaves, self.conv)
                      for o in self.orders.values()
                      if o.slug == slug and not o.exit and o.intent)
        return max(0.0, -realized) + resting + self._carried_loss(slug, fills)

    def _carried_loss(self, slug: str, fills: list[Fill]) -> float:
        """Worst-case loss of a position this run did not open (carried in by a restart inside
        the window, W5-5, 2026-12-08): its cost is not in this run's fills, so value it at the
        venue mid (a long pays 0 and a short pays 1 in the worst outcome), or at $1 a contract
        with no mid."""
        carried = self._q_now(slug) - sum(f.qty if f.side == "bid" else -f.qty for f in fills)
        if abs(carried) < 1e-9:
            return 0.0
        b = self.books.get(slug)
        mid = getattr(b, "mid", None) if b is not None else None
        if mid is None:
            return abs(carried)
        return carried * mid if carried > 0 else -carried * (1.0 - mid)

    def _loss_switches(self, w: Window, now: float) -> None:
        """Kill switch 14 (plan 7.6). The window's worst-case loss at l_w_usd stops the window; it
        clears when the window rolls (`_windows`). The session's loss at l_d_usd stops the trading
        day (17:00 ET); it clears at the next trading day or on a manual reset."""
        lw = self.window_loss(w.slug)
        self._switch(K14_WINDOW, now, lw >= self.p.l_w_usd,
                     f"window worst-case loss {lw:.2f} USD, limit {self.p.l_w_usd:g}")
        day = trading_day(now)
        if day != self._loss_day and self.cash is not None:   # a new trading day: loss from zero
            if self.anchor is not None:
                self._ensure_anchor(now, self.cash)
            else:
                if self._loss_day is not None and self.switches.release(K14_DAY, now):
                    self.log("kill_switch", name=K14_DAY, state="released",
                             approved_by="trading day rolled", note=day)
                self._loss_day, self._day_cash = day, self.cash
        ld = self._day_loss()
        if ld is not None:
            self._switch(K14_DAY, now, ld >= self.p.l_d_usd,
                         f"day loss {ld:.2f} USD, limit {self.p.l_d_usd:g}")

    def _day_loss(self) -> float | None:
        """Plan 7.6 daily loss, USD: the cash lost since the trading day began, plus the worst-case
        cost of resting orders and of orders sent but not yet seen (the guard's terms)."""
        if self._day_cash is None or self.cash is None:
            return None
        return max(0.0, self._day_cash - self.cash) + self.g.resting_cost + sum(self.g.pending)

    def _clock_schedule(self, now: float) -> None:
        """Start an NTP check when due. It runs off the loop, so ticks never wait for it."""
        if now - self._clock_at < self.p.clock_check_s:
            return
        if self._clock_task is not None and not self._clock_task.done():
            return
        self._clock_task = asyncio.ensure_future(self.clock_check(now))

    async def clock_check(self, now: float | None = None) -> None:
        """Kill switch 12 input: the NTP offset from `clock_probe`, run in a worker thread.
        A failed probe leaves the last reading in place and is logged."""
        now = time.time() if now is None else now
        self._clock_at = now
        err = "no answer"
        try:
            r = await asyncio.to_thread(self.clock_probe)
        except Exception as e:
            r, err = None, repr(e)
        if r is None:
            self.stats["clock_failed"] += 1
            self.log("clock_probe_failed", error=err)
            return
        self.clock_offset_ms, self.clock_err_ms = float(r[0]), float(r[1])
        self._clock_read_t = now
        self.log("clock", offset_ms=round(self.clock_offset_ms, 3),
                 err_ms=round(self.clock_err_ms, 3))

    # ---- decision --------------------------------------------------------------------------
    def _feed_gate(self, now: float, bad: str | None) -> str | None:
        """Kill switch 1 (plan 7.6): a stale feed or book cancels the market's quotes at once.
        It resets only after `feed_reset_s` of continuous health (B1): a fresh frame alone does
        not requote. Returns the reason to hold quotes, or None when quoting may go on."""
        if bad is not None:
            self._k1_healthy_t = None
            self._switch(K1, now, True, bad)
            return bad
        if not self.switches.active(K1):
            return None
        if self._k1_healthy_t is None:
            self._k1_healthy_t = now
        healthy = now - self._k1_healthy_t
        if healthy >= self.p.feed_reset_s:
            self._switch(K1, now, False)
            self._k1_healthy_t = None
            return None
        return f"feed healthy {healthy:.1f} s, quoting resumes after {self.p.feed_reset_s:g} s"

    def _feed_staleness(self, w: Window, now: float) -> tuple[object, str | None]:
        p = self.p
        book_bad = self.books.staleness(w.slug, now, p.book_stale_s, p.print_without_book_s)
        book = self.books.get(w.slug)
        late = (w.end - now < p.late_window_s and book is not None and book.mid is not None
                and p.late_zone_lo < book.mid < p.late_zone_hi)
        feed_bad = None if book_bad else self.feed.staleness(
            now, p.index_stale_s, p.spot_stale_late_s if late else p.spot_stale_s)
        return book, book_bad or feed_bad

    def _decide(self, w: Window, now: float) -> Decision:
        p = self.p
        if self.manual_pause:
            return Decision(reason="paused by operator")
        if not w.rules_ok:   # audit #33: a market's tick, size or fee not stated is not guessed
            return Decision(reason="market rules incomplete: nothing quoted")
        # WIND DOWN opens nothing new (user, 2026-12-09): flat, or in a later window, it quotes
        # nothing and `_act` cancels what rests; with a position in this window it keeps only the
        # quote that reduces it, under every normal no-quote rule, risk check and the guard.
        if self.wind_down and abs(self.q.get(w.slug, 0.0)) < 1e-9:
            return Decision(reason="winding down")
        if p.flatten_at_s > 0 and w.end - now <= p.flatten_at_s:
            return Decision(reason=f"flatten zone: no quotes in the last {p.flatten_at_s:g} s")
        if w.slug in self._locked and abs(self.q.get(w.slug, 0.0)) < 1e-9:
            return Decision(reason="locked: window already won (latched)")
        if ((p.lock_win_c > 0 or p.lock_flat_after_s > 0) and abs(self.q.get(w.slug, 0.0)) < 1e-9
                and self.window_fills.get(w.slug)):
            won_c = 100 * sum(f.cash for f in self.window_fills[w.slug])
            if p.lock_win_c > 0 and won_c >= p.lock_win_c - 1e-9:
                self._locked.add(w.slug)
                return Decision(reason=f"locked: flat and up {won_c:.1f}c in the window")
            if p.lock_flat_after_s > 0 and w.end - now < p.lock_flat_after_s:
                return Decision(reason=f"locked: flat in the last {p.lock_flat_after_s:g} s")
        if self.rule_monitor.is_paused(self._product):
            st = self.rule_monitor.state(self._product)
            ev = st.pending_event if st is not None else None
            diff_fields = ", ".join(sorted(ev.diff)) if ev is not None else "unknown"
            return Decision(reason=f"rule change paused: {diff_fields}")
        if p.require_gtd and p.gtd_s > 0 and not self.gtd_on:
            return Decision(reason="dead-man not verified",
                            halt="dead-man not verified" if self.orders else None)
        if reason := self.risk.paused(now):
            return Decision(reason=f"breaker: {reason}")
        mode = self.books.state.get(w.slug)   # kill switch 5: the venue's mode, auto when normal
        if mode is not None and mode != "MARKET_STATE_OPEN":
            return Decision(reason=f"market {mode.removeprefix('MARKET_STATE_').lower()}")
        book, raw_bad = self._feed_staleness(w, now)
        if bad := self._feed_gate(now, raw_bad):
            return Decision(reason=bad)
        if why := self._jump_pause(w.slug, book, now):
            return Decision(reason=why)
        if self.feed.n_ret < p.sigma_min_obs:
            return Decision(reason=f"warming up: volatility ({self.feed.n_ret}/{p.sigma_min_obs})")
        s_e = self.feed.s_e_bp()
        if s_e is None:
            return Decision(reason="warming up: nowcast residuals")
        sigma = self.feed.sigma(p.sigma_floor_bp, p.sigma_cap_bp)
        sigma_bp = sigma * 1e4
        if self.risk.spot_shock(self.feed.move_bp(now, p.spot_shock_window_s), sigma_bp):
            return Decision(reason="spot shock", shock=True, halt="spot shock")
        k, _, _ = self._fair_k(w.slug)
        if k is None:
            return Decision(reason="K not stamped yet")
        # This independent validation still compares the two observed opening levels.
        venue_k = self.k[w.slug]
        ko = self.k_ours.get(w.slug)
        if ko is not None and abs(ko - venue_k) / venue_k * 1e4 > p.k_match_bp:
            return Decision(reason=f"K mismatch ({(ko - venue_k) / venue_k * 1e4:+.2f} bp)")
        i_hat = self.feed.i_hat()
        if i_hat is None:
            return Decision(reason="warming up: no index nowcast")
        try:
            fv_base = fair(now, w.start, w.end, k, self.feed.print_at, i_hat, sigma, s_e,
                           book.mid, p.model_weight)
        except ValueError as e:
            return Decision(reason=f"fair value: {e}")
        prev_bp = self._book_p_model.get(w.slug)
        if prev_bp is None or book.recv != prev_bp[0]:
            self._book_p_model[w.slug] = (book.recv, fv_base.p_model)
            p_model_at_book = fv_base.p_model
        else:
            p_model_at_book = prev_bp[1]
        if p.spot_cancel_first and p.model_weight == 0.0:
            fv = propagate(fv_base, book.mid, p_model_at_book)
        else:
            fv = fv_base
        last3 = self.feed.last_resid_bp(3)
        nowcast_ok = (len(last3) == 3 and all(abs(e) < p.nowcast_resid_bp for e in last3)
                      and s_e < p.s_e_max_bp)
        widen = 0.0 if nowcast_ok else abs(fv.delta_c_per_bp) / 100 * s_e
        h = half_spread(p, fv.delta_c_per_bp, sigma_bp, widen)
        if self.switches.active(K7_WIDEN):
            h *= p.ack_widen_factor
        q = self.q.get(w.slug, 0.0)
        own = self._own(w.slug)
        left = w.end - now
        ext = self._exit(q, fv_base.p, h, book, own, now, left)
        reason = no_quote_reason(p, now=now, start=w.start, end=w.end, p_fair=fv.p, mid=book.mid,
                                 delta_c_per_bp=fv.delta_c_per_bp, sigma_bp=sigma_bp, h=h,
                                 nowcast_ok=nowcast_ok,
                                 resting=any(o.slug == w.slug and not o.exit and not o.ghost
                                             and o.cancel_acked is None
                                             for o in self.orders.values()))
        reduce_only = False
        if reason == "outside moneyness band" and p.reduce_outside_band and abs(q) > 1e-9:
            reason = no_quote_reason(replace(p, min_abs_moneyness=0.0, max_abs_moneyness=0.5),
                                     now=now, start=w.start, end=w.end, p_fair=fv.p,
                                     mid=book.mid, delta_c_per_bp=fv.delta_c_per_bp,
                                     sigma_bp=sigma_bp, h=h, nowcast_ok=nowcast_ok, resting=False)
            reduce_only = reason is None
        r_now = reservation(fv.p, q, h, p.q_max, gamma_eff(p, left))
        if reason:
            return Decision(reason=reason, fair=fv, h=h, r=r_now, exit=ext)
        if tox_why := self.tox.reason(now, self._spot_move(now, 1.0)):
            return Decision(reason=tox_why, fair=fv, h=h, r=r_now, exit=ext)
        wants, r = target_quotes(p, fv.p, h, q, book, own, w.tick, left_s=left)
        if p.step_inside_min_spread > 0:
            wants = self._step_inside_wants(w, book, own, q, now)
        if reduce_only or w.slug in self._locked:   # outside the band, or a latched lock:
            wants = [x for x in wants if (x.side == "ask") == (q > 0)]   # only toward q = 0
        if (p.close_inside_c > 0 or p.close_ramp_c > 0) and abs(q) > 1e-9:
            wants = self._close_inside(w, book, own, q, now, wants)
        if self.conv not in ("yes", "no"):   # short intents need the verified convention
            wants = [x for x in wants if not ((x.side == "ask" and q <= 0)
                                              or (x.side == "bid" and q < 0))]
        rb = sum(own["bid"].values())
        ra = sum(own["ask"].values())
        blocked = self.risk.blocked_sides(q, fv.p, fv.delta_c_per_bp, resting_bid=rb,
                                          resting_ask=ra, size=p.size, left_s=left)
        wants = [x for x in wants if x.side not in blocked]
        if p.fill_pause_s > 0:
            for side in ("bid", "ask"):
                t_f = self._last_fill_t.get((w.slug, side))
                if t_f is not None and now - t_f < p.fill_pause_s:
                    blocked[side] = f"filled {now - t_f:.1f} s ago"
            wants = [x for x in wants if x.side not in blocked]
        p_cap = book.mid if p.delta_cap_src == "mid" else fv_base.p_model
        if p.delta_cap_c > 0 and p_cap is not None:
            d10 = delta_10s_c(p_cap, left)
            if d10 > p.delta_cap_c:
                for side in ("bid", "ask"):
                    adds = abs(q) < 1e-9 or (side == "bid") == (q > 0)
                    if adds and side not in blocked:
                        blocked[side] = (f"10 s move would swing Up {d10:.1f}c "
                                         f"(cap {p.delta_cap_c:g}c)")
                wants = [x for x in wants if x.side not in blocked]
        if p.trend_guard_c > 0 and (tr := self._trend(w.slug, book, p.trend_window_s)):
            side_blocked = "bid" if tr < 0 else "ask"
            if abs(tr) * 100 >= p.trend_guard_c - 1e-9:
                blocked[side_blocked] = f"against a {tr * 100:+.1f}c {p.trend_window_s:.0f} s trend"
                wants = [x for x in wants if x.side not in blocked]
        reasons = [f"{side} blocked: {reason}" for side, reason in blocked.items()]
        if reduce_only:
            reasons.append("outside moneyness band: reduce only")
        if p.k_side_block and i_hat != k:
            side = "bid" if i_hat < k else "ask"
            reduces = (side == "ask" and q > 1e-9) or (side == "bid" and q < -1e-9)
            if reduces:
                reasons.append(f"k-side block: {side} (kept: reduces q)")
            else:
                wants = [want for want in wants if want.side != side]
                reasons.append(f"k-side block: {side}")
        if self.wind_down:   # only the side that brings q toward 0, never past it
            wants = [x for x in wants if (x.side == "ask") == (q > 0)]
            reasons.append("winding down: reduce only")
        ro = reduce_only or self.wind_down or w.slug in self._locked
        if ro:
            # Size a reducing quote to the position (Codex audit #10, #32): a 1-contract ask
            # against a 0.30 long would cross flat; a partial-sized one closes it exactly.
            # Gemini audit #23: a reducing order below the market's minimum trade quantity would
            # be refused by the venue; it is not sent.
            wants = [replace(x, qty=min(x.qty, abs(q))) for x in wants if abs(q) > 1e-9]
            small = [x for x in wants if x.qty < w.min_qty - 1e-9]
            if small:
                wants = [x for x in wants if x.qty >= w.min_qty - 1e-9]
                reasons.append(f"reducing order below the minimum trade quantity {w.min_qty:g}")
        why = "; ".join(reasons) or None
        return Decision(wants=wants, exit=ext, reason=why, fair=fv, h=h, r=r,
                        throttle=self.switches.active(K8_THROTTLE), reduce_only=ro)

    def _step_inside_wants(self, w: Window, book, own, q: float, now: float) -> list[Want]:
        """One tick inside a spread that has stayed >= step_inside_min_spread for
        step_inside_age_s with a still mid; nothing otherwise (so resting quotes are pulled)."""
        p = self.p
        st = self._si.setdefault(w.slug, {"wide_since": None, "mids": [], "posted": {}})
        bb = book.best_excluding("bid", own.get("bid", {}))
        ba = book.best_excluding("ask", own.get("ask", {}))
        if bb is None or ba is None:
            st["wide_since"] = None
            return []
        mid = (bb + ba) / 2
        st["mids"] = [(t, m) for t, m in st["mids"] if now - t <= 3.0] + [(now, mid)]
        if ba - bb >= p.step_inside_min_spread - 1e-9:
            st["wide_since"] = st["wide_since"] or now
        else:
            st["wide_since"] = None
            st["posted"].clear()
            return []
        mids = [m for _, m in st["mids"]]
        if (now - st["wide_since"] < p.step_inside_age_s
                or max(mids) - min(mids) > p.step_inside_mid_c + 1e-9):
            return []
        out = []
        for side, px in (("bid", round(bb + w.tick, 2)), ("ask", round(ba - w.tick, 2))):
            if not (0.01 <= px <= 0.99):
                continue
            if side == "bid" and q + p.size > p.q_max + 1e-9:
                continue
            if side == "ask" and q - p.size < -p.q_max - 1e-9:
                continue
            prev = st["posted"].get(side)
            if prev is None or prev[0] != px:
                st["posted"][side] = (px, now)
            elif now - prev[1] > p.step_inside_life_s:
                continue                       # rested its life at this price: pull it
            out.append(Want(side, px, p.size))
        if len(out) == 2 and out[0].price >= out[1].price:
            return []
        return out

    def _trend(self, slug: str, book, window_s: float) -> float | None:
        """Venue mid change over the last `window_s` (Up price, signed), from book frames as they
        are seen; None until the history spans the whole window."""
        if book is None or book.mid is None:
            return None
        hist = self._trend_hist.setdefault(slug, deque(maxlen=20_000))
        if not hist or hist[-1][0] != book.recv:
            hist.append((book.recv, book.mid))
        while len(hist) > 1 and hist[1][0] <= book.recv - window_s:
            hist.popleft()
        t0, m0 = hist[0]
        if t0 > book.recv - window_s:
            return None
        return book.mid - m0

    def _jump_pause(self, slug: str, book, now: float) -> str | None:
        """Whipsaw guard: both sides flat for `jump_pause_s` after a venue mid jump of
        `jump_pause_c` cents within `jump_window_ms`, or a range of `range_pause_c` cents over
        `range_window_s` (Gemini review round 5). Off when both sizes are 0."""
        p = self.p
        if p.jump_pause_c <= 0 and p.range_pause_c <= 0:
            return None
        if book is not None and book.mid is not None:
            hist = self._mid_hist.setdefault(slug, deque(maxlen=2000))
            if not hist or hist[-1][0] != book.recv:
                hist.append((book.recv, book.mid))
            keep = max(p.range_window_s, p.jump_window_ms / 1000) + 1.0
            while hist and hist[0][0] < book.recv - keep:
                hist.popleft()
            mid = book.mid
            if p.jump_pause_c > 0:
                ref = next((m for t, m in reversed(hist)
                            if t <= book.recv - p.jump_window_ms / 1000), None)
                if ref is None and hist:
                    ref = hist[0][1]
                if ref is not None and abs(mid - ref) * 100 >= p.jump_pause_c - 1e-9:
                    self._jump_until[slug] = now + p.jump_pause_s
            if p.range_pause_c > 0:
                recent = [m for t, m in hist if t >= book.recv - p.range_window_s]
                if recent and (max(recent) - min(recent)) * 100 >= p.range_pause_c - 1e-9:
                    self._jump_until[slug] = now + p.jump_pause_s
        until = self._jump_until.get(slug)
        if until is not None and now < until:
            return f"venue jump pause ({until - now:.0f} s)"
        return None

    def _exit(self, q: float, p_fair: float, h: float, book, own: dict, now: float,
              left: float | None = None) -> Exit | None:
        """Exit decision with the stale-book guard: the book's age is measured against the
        time of the spot nowcast the fair value uses."""
        p = self.p
        fair_t = self.feed.now_t if self.feed.now_t is not None else now
        age = max(0.0, fair_t - book.recv)
        if abs(q) > 1e-9 and age > p.exit_book_max_age_s:
            self._exit_hold = f"venue book {age:.2f} s behind the fair input"
        return exit_decision(
            q, p_fair, h, p.q_max, book.best_excluding("bid", own["bid"]),
            book.best_excluding("ask", own["ask"]), self._taker_theta(), p.taker_rebate,
            buffer=p.exit_buffer, min_qty=p.exit_min_qty, fee_unrebated=p.exit_fee_unrebated,
            book_age_s=age, max_book_age_s=p.exit_book_max_age_s,
            # Flat inv_gamma, not the late ramp: the 4x late gamma made exit_decision fire taker
            # exits at q >= 5 that the exit_min_qty / exit_buffer calibration never fires
            # (council review of 0b160eb, Claude + agy, 2026-12-08). `left` is kept for later.
            gamma=p.inv_gamma)

    def _own(self, slug: str) -> dict[str, dict[float, float]]:
        own: dict[str, dict[float, float]] = {"bid": {}, "ask": {}}
        for o in self.orders.values():
            if o.slug == slug:
                own[o.side][round(o.price, 2)] = own[o.side].get(round(o.price, 2), 0) + o.leaves
        return own

    # ---- acting ----------------------------------------------------------------------------
    async def _act(self, w: Window, now: float, d: Decision) -> None:
        if d.halt is not None:
            await self._halt_cancel(w, d.halt)
            return
        if d.exit is not None and d.fair is not None and not any(
                o.exit for o in self.orders.values() if o.slug == w.slug):
            await self._cancel_all(w.slug, f"exit: {d.exit.reason}")
            if any(o.slug == w.slug for o in self.orders.values()):
                return
            await self._place(w, Want(d.exit.side, d.exit.price, d.exit.qty), d.fair.p,
                              exit=True)
            self.stats["exits"] += 1
            return
        wanted = {x.side: x for x in d.wants}
        own = self._own(w.slug)
        book = self.books.get(w.slug)
        keep: set[str] = set()
        settling: set[str] = set()
        for oid, o in list(self.orders.items()):
            if o.slug != w.slug:
                continue
            if o.cancel_failed is not None and now - o.cancel_failed >= self.p.cancel_retry_s:
                o.cancel_failed = None
            # W4-4 (2026-12-08): a cancel ack does not age out while a terminal private frame says
            # the order is done. Re-cancelling a finished order was 19 to 23% of cancels.
            if (o.cancel_acked is not None and now - o.cancel_acked >= self.p.cancel_retry_s
                    and oid not in self._priv_final):
                o.cancel_acked = None
            if o.cancel_acked is not None or o.cancel_failed is not None:
                settling.add(o.side)
                continue
            if o.absent:   # W5-1: the listing does not show it; it is not cancelled blind
                settling.add(o.side)
                continue
            if o.exit:
                if now - o.t >= self.p.exit_cancel_after_s:
                    await self._cancel(oid, "exit remainder")
                    if o.cancel_acked is not None or o.cancel_failed is not None:
                        settling.add(o.side)
                continue
            want = wanted.get(o.side)
            if d.reduce_only and o.leaves > abs(self.q.get(w.slug, 0.0)) + 1e-9:
                # A resting quote larger than the position would cross flat (Codex audit #10).
                await self._cancel(oid, "reduce only: larger than the position")
                if o.cancel_acked is not None or o.cancel_failed is not None:
                    settling.add(o.side)
                continue
            if o.good_till is not None and o.good_till - now <= self.p.gtd_refresh_s:
                self.stats["refreshed"] += 1
                await self._cancel(oid, "refresh good-till")
                if o.cancel_acked is not None or o.cancel_failed is not None:
                    settling.add(o.side)
                continue
            others = None
            if book is not None:
                mine = {k: v - (o.leaves if abs(k - o.price) < 1e-9 else 0)
                        for k, v in own[o.side].items()}
                others = book.best_excluding(o.side, mine)
            if (want is not None and o.side not in keep and d.fair is not None
                    and keep_resting(o.side, o.price, want.price, p_fair=d.fair.p,
                                     p_at_quote=o.p_at_quote, r=d.r, h=d.h,
                                     theta=self.p.theta, others_best=others,
                                     throttled=d.throttle,
                                     chase_touch=self.p.chase_touch)):
                keep.add(o.side)
                if d.throttle and abs(o.price - want.price) > 1e-9:
                    self.stats["throttled"] += 1
            else:
                await self._cancel(oid, "requote" if want else (d.reason or "not wanted"))
                if o.cancel_acked is not None or o.cancel_failed is not None:
                    settling.add(o.side)
        if d.fair is None:
            return
        cooldown_s = self.p.min_requote_ms / 1000.0
        to_place: list[Want] = []
        for side, want in wanted.items():
            if side in keep or side in settling:
                continue
            if cooldown_s > 0.0:
                last_t = self._last_place_t.get((w.slug, side))
                if last_t is not None and now - last_t < cooldown_s:
                    self.stats["throttled"] += 1
                    self.stats["cooldown_skips"] += 1   # the cooldown's own count (W4-5)
                    continue
            to_place.append(want)
        if self.p.parallel_sides and len(to_place) > 1:
            # W4-6 (2026-12-08): both creates go out together. Each passes the guard before its
            # first await, so the guard sees them one at a time. Both finish (and are tracked)
            # before an error from either is raised.
            res = await asyncio.gather(*(self._place(w, x, d.fair.p, reduce_only=d.reduce_only)
                                         for x in to_place),
                                       return_exceptions=True)
            for r in res:
                if isinstance(r, BaseException):
                    raise r
            return
        for want in to_place:
            await self._place(w, want, d.fair.p, reduce_only=d.reduce_only)

    async def _wait_next(self) -> None:
        """Wait for the next tick. With `tick_floor_ms` (W4-2, 2026-12-08) a venue book frame
        wakes the loop, never sooner than the floor after this tick and never later than
        loop_interval_s; frames that came during the tick wake it at the floor. Otherwise a
        fixed loop_interval_s sleep."""
        floor = self.base_p.tick_floor_ms / 1000.0
        if floor <= 0.0 or not hasattr(self.books, "updated"):
            await asyncio.sleep(self.p.loop_interval_s)
            return
        ev = self.books.updated
        if ev is None:
            ev = self.books.updated = asyncio.Event()
        await asyncio.sleep(floor)
        if not ev.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ev.wait(), max(0.0, self.p.loop_interval_s - floor))
        ev.clear()

    def _is_postonly_reject(self, req: dict, e: ApiError) -> bool:
        """A post-only create refused for crossing the book: a 4xx with the venue's crossing
        text. Auth, rate-limit and server errors are genuine errors, never this."""
        return (bool(req.get("participateDontInitiate")) and 400 <= e.status < 500
                and e.status not in (401, 403, 429)
                and self._postonly_re.search(e.body or "") is not None)

    def _maker_fence(self, w: Window, want: Want, q: float) -> str | None:
        """Why a maker quote must not go out now, checked at send time, or None."""
        if self.stop_request:
            return "stop requested"
        if self.manual_pause:
            return "paused by operator"
        if halts := self.switches.halt_reasons():
            return "halted: " + "; ".join(halts)
        if self.p.require_gtd and (self.p.gtd_s <= 0 or not self.gtd_on):
            return "good-till-date not verified: no quote without a dead-man expiry"
        adds = abs(q) < 1e-9 or (want.side == "bid") == (q > 0)
        if adds and (self.wind_down or w.slug in self._locked):
            return "winding down" if self.wind_down else "window locked"
        if adds:
            # The window's worst-case loss counting this order too (Codex audit #20): K14 sees the
            # window only between ticks, so an order sent now could take it past l_w_usd.
            intent = intent_for(want.side, q)
            try:
                cost = worst_case_cost(intent, venue_price(intent, want.price, self.conv),
                                       want.qty, self.conv)
            except Exception:   # e.g. a short under an unverified convention: order_request
                return None     # refuses it with its own message
            used = self.window_loss(w.slug)
            if used + cost > self.p.l_w_usd + 1e-9:
                return (f"window loss limit: {used:.2f} used + {cost:.2f} this order > "
                        f"{self.p.l_w_usd:g}")
        return None

    async def _place(self, w: Window, want: Want, p_fair: float, exit: bool = False,
                     reduce_only: bool = False) -> None:
        if not w.rules_ok:                    # audit #33: the wire price needs the stated tick
            self.log("order_skipped", side=want.side, price=want.price,
                     why="market rules incomplete")
            return
        if self._unknown_state is not None:   # B3: never send past an unknown create unreconciled
            self.log("order_skipped", side=want.side, price=want.price,
                     why="a create's outcome is unknown: reconcile first")
            return
        q = self._q_now(w.slug)   # Gemini audit #23: with fills not yet booked
        if exit or reduce_only:
            # A reducing order is re-sized against the position now (council review of the Gemini
            # fix, Dec 10): a fill booked since the decision can leave it nothing to reduce, and
            # an ask on a flat book would go out as BUY_SHORT and open a position.
            reduces = q > 1e-9 if want.side == "ask" else q < -1e-9
            qty = min(want.qty, abs(q))
            if not reduces or qty < w.min_qty - 1e-9:
                self.log("order_skipped", side=want.side, price=want.price, exit=exit,
                         why=f"reducing order has nothing to reduce (q {q:g})" if not reduces
                         else f"reducing order below the minimum trade quantity {w.min_qty:g}")
                return
            if qty < want.qty - 1e-9:
                want = replace(want, qty=qty)
        now = time.time()
        # The maker cutoff is checked again at send time: the decision's clock is from the start
        # of the tick, and awaited reconciles and cancels can carry it past the cutoff (council
        # review, 2026-12-08). Risk exits are not makers and may still go.
        cutoff = max(self.p.stop_quoting_s, self.p.flatten_at_s)   # T-90 zone too (audit #9)
        if not exit and w.end - now < cutoff:
            self.stats["cutoff_skips"] = self.stats.get("cutoff_skips", 0) + 1
            self.log("order_skipped", side=want.side, price=want.price,
                     why=f"past the maker cutoff ({w.end - now:.2f} s left)")
            return
        if not exit and (why := self._maker_fence(w, want, q)):
            # The decision is from the start of the tick; awaited cancels and creates can carry it
            # past a halt, a pause or STOP, or a lost GTD (Codex audit #6, #7, Dec 9).
            self.stats["fence_skips"] = self.stats.get("fence_skips", 0) + 1
            self.log("order_skipped", side=want.side, price=want.price, why=why)
            return
        good_till = now + self.p.gtd_s if self.gtd_on else None
        try:
            req = order_request(Quote(w.slug, want.side, want.price, want.qty), q, self.conv,
                                post_only=not exit, good_till=good_till, tick=w.tick)
        except Exception as e:
            self.log("order_skipped", side=want.side, price=want.price, why=str(e))
            return
        if not exit:
            self._last_place_t[(w.slug, want.side)] = now
        self.attempts += 1
        self._last_send_t = now
        send_t = time.time()
        t0 = time.perf_counter()
        WIRE_MS.set(None)
        try:
            r = await self.c.create(req)
        except GuardError as e:
            self.stats["guard_blocked"] += 1
            self.log("guard_blocked", side=want.side, price=want.price, why=str(e))
            return
        except SendAborted as e:   # the kill file appeared while the create waited: not sent
            self.stats["guard_blocked"] += 1
            self.log("guard_blocked", side=want.side, price=want.price, why=str(e))
            return
        except ApiError as e:
            ack_ms = round((time.perf_counter() - t0) * 1000, 1)
            if 400 <= e.status < 500:   # refused outright: it rests nowhere (B2)
                self.g.release(req)
            if self._is_postonly_reject(req, e):
                self.stats["postonly_rejected"] += 1
                self.log("postonly_reject", side=want.side, price=want.price, status=e.status,
                         body=e.body[:2000], ack_ms=ack_ms, send_t=round(send_t, 6))
                if reason := self.risk.on_order(now, False, postonly=True):
                    self.log("breaker", why=reason)
                return
            self.stats["rejected"] += 1
            candidate = (bool(req.get("participateDontInitiate")) and 400 <= e.status < 500
                         and e.status not in (401, 403, 429))
            self.log("rejected", side=want.side, price=want.price, status=e.status,
                     body=e.body[:2000], post_only_candidate=candidate, ack_ms=ack_ms,
                     send_t=round(send_t, 6))
            if good_till is not None and e.status == 400 and "goodtill" in e.body.lower():
                self.gtd_on = False
                self.log("gtd_disabled", why=e.body[:200])
            if reason := self.risk.on_order(now, False):
                self.log("breaker", why=reason)
            return
        ack_t = time.time()
        ms, wait_ms = _wire_split((time.perf_counter() - t0) * 1000)
        self.ack_ms.append(ms)
        self.ack_t.append(ack_t)
        self.ack_all.append(ms)
        self.risk.on_order(now, True)
        oid = (r or {}).get("id")
        if not oid:
            self.log("placed_without_id", response=str(r)[:2000])
            return
        bk = self.books.get(w.slug)
        q0 = None if bk is None else size_at(bk.bids if want.side == "bid" else bk.asks,
                                             want.price)
        self.orders[oid] = Order(oid, w.slug, want.side, want.price, req["quantity"],
                                 req["quantity"], now, p_fair, exit, good_till,
                                 intent=req["intent"], queue0=q0)
        self.last_px[want.side] = want.price
        self.stats["placed"] += 1
        self.log("placed", id=oid, side=want.side, price=want.price, qty=req["quantity"],
                 exit=exit, ms=round(ms, 1), wait_ms=round(wait_ms, 1), intent=req["intent"],
                 good_till=req.get("goodTillTime"), send_t=round(send_t, 6),
                 ack_t=round(ack_t, 6), book_t=self.book_t, decision_t=self.decision_t,
                 queue_ahead=q0, venue_times=_venue_times(r))
        self._write("hot", {"kind": "order", "id": oid, "side": want.side, "exit": exit,
                            "book_to_decision_ms": _delta_ms(self.book_t, self.decision_t),
                            "book_age_at_send_ms": _delta_ms(self.book_t, send_t),
                            # send is stamped before the limiter wait; the wire is after it
                            "book_age_at_wire_ms": None if self.book_t is None else round(
                                (send_t - self.book_t) * 1000 + wait_ms, 3),
                            "decision_to_send_ms": _delta_ms(self.decision_t, send_t),
                            "sent_to_ack_ms": round(ms, 3),
                            "limiter_wait_ms": round(wait_ms, 3)})
        self._replay_early(oid)

    async def _cancel(self, oid: str, why: str) -> None:
        o = self.orders.get(oid)
        if o is None:
            return
        send_t = time.time()
        self._cancel_sent[oid] = send_t
        t0 = time.perf_counter()
        WIRE_MS.set(None)
        try:
            await self.c.cancel(oid, o.slug)
        except (ApiError, httpx.TransportError) as e:   # filled, gone, or transport error
            o.cancel_failed = time.time()
            self._force_reconcile = self._urgent_reconcile = True
            self.log(
                "cancel_error", id=oid,
                status=e.status if isinstance(e, ApiError) else None,
                body=e.body[:2000] if isinstance(e, ApiError) else repr(e)[:2000],
                why=why, send_t=round(send_t, 6),
                cancel_ms=round((time.perf_counter() - t0) * 1000, 1),
            )
            return
        ack_t = time.time()
        ms, wait_ms = _wire_split((time.perf_counter() - t0) * 1000)
        o.cancel_acked = ack_t
        if not self._settle_acked(o, ack_t):   # a terminal frame already known settles it here
            self._force_reconcile = True
        self.cancel_ms.append(ms)
        self.ack_ms.append(ms)
        self.ack_t.append(ack_t)
        self.stats["canceled"] += 1
        self.log("canceled", id=oid, side=o.side, price=o.price, why=why,
                 send_t=round(send_t, 6), cancel_ms=round(ms, 1), wait_ms=round(wait_ms, 1))

    async def _cancel_all(self, slug: str | None, why: str) -> None:
        if slug is None:
            if not self.orders:
                return
            slugs = sorted({o.slug for o in self.orders.values()})
        else:
            if not any(o.slug == slug for o in self.orders.values()):
                return
            slugs = [slug]
        slug_set = set(slugs)
        send_t = time.time()
        try:
            ids = await self.c.cancel_all(slugs)
        except (ApiError, httpx.TransportError) as e:
            fail_t = time.time()
            self.log("cancel_all_error", slug=slug or "*", why=why, error=repr(e)[:500])
            for oid, o in self.orders.items():
                if o.slug in slug_set:
                    o.cancel_failed = fail_t
                    self._cancel_sent[oid] = send_t
            self._force_reconcile = self._urgent_reconcile = True
            return
        # The reply lists orders that filled just before the cancel landed (Dec 7 live run 3), so
        # a listed order is cancel-acked, not dropped: the next reconcile reads its cumQuantity.
        cancelled_ids = set(ids)
        ack_t = time.time()
        need_read = False
        for i in ids:
            if (o := self.orders.get(i)) is not None:
                o.cancel_acked = ack_t
                self._cancel_sent[i] = send_t
                if not self._settle_acked(o, ack_t):
                    need_read = True
            else:
                self.cancelled.add(i)
                need_read = True
        if need_read:
            self._force_reconcile = True
        fail_t = time.time()
        for oid, o in self.orders.items():
            if o.slug in slug_set and oid not in cancelled_ids:
                o.cancel_failed = fail_t
                self._cancel_sent[oid] = send_t
                self._force_reconcile = self._urgent_reconcile = True
        self.stats["canceled"] += len(ids)
        self.log("cancel_all", slug=slug or "*", why=why, n=len(ids))

    async def _halt_cancel(self, w: Window, why: str) -> None:
        """Cancel everything for the window; after an orphan or a freeze, also the venue
        orders this run does not track (kill switch 9's sweep)."""
        if self._sweep:
            try:
                ids = await self.c.cancel_all([w.slug])
            except (ApiError, httpx.TransportError) as e:
                self.log("cancel_all_error", slug=w.slug,
                         why=f"{why}; sweep of untracked orders", error=repr(e)[:500])
            else:
                self._sweep = False
                ack_t = time.time()
                need_read = False
                for i in ids:   # tracked ones stay until a reconcile reads their cumQuantity
                    if (o := self.orders.get(i)) is not None:
                        o.cancel_acked = ack_t
                        if not self._settle_acked(o, ack_t):
                            need_read = True
                    else:
                        self.cancelled.add(i)
                        need_read = True
                if need_read:
                    self._force_reconcile = True
                self.stats["canceled"] += len(ids)
                self.log("cancel_all", slug=w.slug, why=f"{why}; sweep of untracked orders",
                         n=len(ids))
        await self._cancel_all(w.slug, why)

    # ---- operator flatten -------------------------------------------------------------------
    def _retry_refused_flatten(self, w: Window, now: float) -> None:
        """An automatic flatten that did not leave an exit resting may try again (Codex audit #17,
        Gemini audit #1). Before, only a "refused" result retried; a stage timeout or exception,
        a `_place` failure (guard block, SendAborted, ApiError) or an exit whose remainder was
        cancelled after exit_cancel_after_s left the window open to settle. It retries whenever
        the window still holds a position, no exit order for it rests, the window is not past the
        flatten's own "window closing" cut and no create's outcome is unknown (that path
        reconciles first, which `_flatten` does). Spaced 1 s so the fresh reconcile each try does
        stays inside the rate budget, at most FLATTEN_AUTO_RETRIES per window."""
        slug = w.slug
        if slug not in self._wd_flattened:
            return
        last = self._flatten_last_t.get(slug, -math.inf)
        if (abs(self.q.get(slug, 0.0)) <= 1e-9 or self._unknown_state is not None
                or w.end - now < 1.0
                or any(o.exit and o.slug == slug for o in self.orders.values())
                or now - last < 1.0):
            return
        n = self._flatten_retries.get(slug, 0)
        if n >= FLATTEN_AUTO_RETRIES:
            return
        self._flatten_retries[slug] = n + 1
        self._flatten_last_t[slug] = now
        self.log("flatten_retry", slug=slug, n=n + 1, of=FLATTEN_AUTO_RETRIES,
                 q=self.q.get(slug, 0.0), last=(self.flatten_result or {}).get("refused")
                 or (self.flatten_result or {}).get("result"))
        self._wd_flattened.discard(slug)

    def _auto_flatten_halts(self) -> list[str]:
        """Halts an automatic flatten waits on (Codex audit #1, Gemini audit #2): all but "next
        window not listed", K3 and K14_WINDOW. Read again before every piece (council review of
        the Gemini fix, Dec 10): the flatten's own reconcile can latch K9 or K11."""
        return [h for h in self.switches.halt_reasons()
                if not h.startswith("calendar_next_window")
                and h.split(":", 1)[0] not in (K3, K14_WINDOW)]

    def _restore_pause_after_flatten(self, slug: str, was_paused: bool) -> None:
        """The pause an automatic flatten set is undone; the operator's latest press during it wins
        (Gemini audit #17; council review Dec 10: PAUSE then RESUME must end resumed)."""
        st = self._flatten_started_t
        pt, rt = self._operator_pause_t, self._operator_resume_t
        p_in = pt is not None and pt >= st
        r_in = rt is not None and rt >= st
        if r_in and (not p_in or rt >= pt):
            self.manual_pause = False
            self._flatten_was_paused[slug] = False
        elif p_in:
            self.manual_pause = True
            self._flatten_was_paused[slug] = True
        else:
            self.manual_pause = was_paused

    def manual_pause_set_during_flatten(self) -> bool:
        """True if the operator pressed PAUSE while an automatic flatten was awaited, so
        restoring the earlier pause state doesn't overwrite it (Codex audit #7)."""
        t = self._operator_pause_t
        return t is not None and t >= self._flatten_started_t

    async def _flatten(self, w: Window, why: str, auto: bool = False) -> dict:
        """Close this window's position with one taker order at the touch, on the operator's word
        (dashboard FLATTEN, or `--flatten-on-stop` at an orderly stop). Quoting is paused first
        and stays paused. Refuses, and says why, unless the position is freshly reconciled
        (no K9 freeze, no unknown create, every order settled) and the book is live and open:
        a halt is exactly when the position or the book may be wrong, so halts never flatten
        by themselves. The order goes through the guard like any other; its limit is the touch
        seen now, so it fills at that price or better, or not at all (the remainder is
        cancelled within exit_cancel_after_s by the loop, or by the shutdown's cancel-all)."""
        now = time.time()
        res: dict = {"t": round(now, 3), "why": why, "slug": w.slug, "ok": False}
        self.flatten_result = res
        self._flatten_started_t = now
        self.manual_pause = True
        try:
            await self._cancel_all(w.slug, f"flatten: {why}")
            await asyncio.wait_for(self._reconcile(w, time.time(), force_positions=True),
                                   timeout=self.p.reconcile_deadline_s)
        except Exception as e:
            res["refused"] = f"reconcile failed: {type(e).__name__}"
            self.log("flatten", **res)
            return res
        now = time.time()
        q = self.q.get(w.slug, 0.0)
        res["q"] = q
        refused = None
        if self.recon_mismatch is not None or self.switches.active(K9):
            refused = "reconciliation freeze (K9): position not trusted"
        elif self._unknown_state is not None:
            refused = "a create's outcome is unknown"
        elif auto and (hb := self._auto_flatten_halts()):
            refused = f"halt: {hb[0]}"
        elif any(o.slug == w.slug for o in self.orders.values()):
            refused = "orders still settling after the cancel; try again"
        elif abs(q) < 1e-9:
            res["ok"], res["result"] = True, "already flat"
        elif w.end - now < 1.0:
            refused = "window closing"
        elif bad := self.books.staleness(w.slug, now, self.p.book_stale_s,
                                         self.p.print_without_book_s):
            refused = f"book not usable: {bad}"
        if refused is not None or res["ok"]:
            if refused is not None:
                res["refused"] = refused
            self.log("flatten", **res)
            return res
        book = self.books.get(w.slug)
        side = "ask" if q > 0 else "bid"   # sell Up to close a long, buy Up to close a short
        px = book.bid if q > 0 else book.ask
        if px is None:
            res["refused"] = "no touch to trade against"
            self.log("flatten", **res)
            return res
        res.update(side=side, price=px, qty=abs(q))
        mid = book.mid if book.mid is not None else px
        # One order at most `max_order_contracts` (the guard refuses more, audit #17): the close
        # goes out in pieces. Each piece is sized from a fresh read less what already rests, so
        # a piece that fills at once cannot be followed by one that overshoots the position.
        cap = self.g.caps.max_order_contracts
        sent = False
        for _ in range(MAX_FLATTEN_PIECES):
            if sent:
                try:
                    await asyncio.wait_for(self._reconcile(w, time.time(), force_positions=True),
                                           timeout=self.p.reconcile_deadline_s)
                except Exception:
                    break
                # The reconcile between pieces can latch K9 or K11 (council review, Dec 10).
                if self.recon_mismatch is not None or self.switches.active(K9):
                    res["partial"] = "reconciliation freeze (K9)"
                    break
                if self._unknown_state is not None:
                    res["partial"] = "a create's outcome is unknown"
                    break
                if auto and (hb := self._auto_flatten_halts()):
                    res["partial"] = f"halt: {hb[0]}"
                    break
            q_now = self.q.get(w.slug, 0.0)
            resting_q = sum(o.leaves for o in self.orders.values() if o.exit and o.slug == w.slug)
            remaining = abs(q_now) - resting_q
            if remaining <= 1e-9 or (sent and math.copysign(1.0, q_now) != math.copysign(1.0, q)):
                break
            if sent:
                # Gemini audit #10: the touch read before the first piece is old by now; read the
                # book again for each later piece and stop when it is not usable.
                now = time.time()
                book = self.books.get(w.slug)
                bad = self.books.staleness(w.slug, now, self.p.book_stale_s,
                                           self.p.print_without_book_s)
                px_new = None if book is None or bad else (book.bid if q > 0 else book.ask)
                if px_new is None or w.end - now < 1.0:
                    res["partial"] = (f"book not usable: {bad}" if bad
                                      else "no touch" if px_new is None else "window closing")
                    break
                px = px_new
                mid = book.mid if book.mid is not None else px
                res["price"] = px
            piece = min(cap, remaining)
            n0 = self.attempts
            n_exit0 = sum(1 for o in self.orders.values() if o.exit and o.slug == w.slug)
            q0 = self._q_now(w.slug)
            await self._place(w, Want(side, px, piece), mid, exit=True)
            if self.attempts == n0:
                break
            sent = True
            if (sum(1 for o in self.orders.values() if o.exit and o.slug == w.slug) == n_exit0
                    and abs(self._q_now(w.slug) - q0) < 1e-9):
                # The send left nothing resting and filled nothing (a reject): do not fire the
                # next piece into the same refusal; the automatic retry comes back after 1 s.
                res["partial"] = "exit neither rests nor filled"
                break
        resting = any(o.exit and o.slug == w.slug for o in self.orders.values())
        flat = abs(self.q.get(w.slug, 0.0)) < 1e-9
        res["ok"] = sent and (resting or flat)
        res["result"] = ("sent" if res["ok"]
                         else "not sent (see guard_blocked, rejected or order_skipped)")
        self.stats["flattens"] = self.stats.get("flattens", 0) + 1
        self.log("flatten", **res)
        return res

    async def _await_flatten_exit(self, w: Window) -> None:
        """A flatten-on-stop exit gets `exit_cancel_after_s` to fill before the shutdown's
        cancel-all takes what still rests (audit #31). The venue is read as it goes, and the
        flatten result records the remainder. The kill file and the other emergency stops never
        get here: they do not flatten."""
        res = self.flatten_result
        if not res or res.get("result") != "sent":
            return
        deadline = time.time() + self.p.exit_cancel_after_s
        while (any(o.exit and o.slug == w.slug for o in self.orders.values())
               and time.time() < deadline):
            await self._sleep(0.2)
            try:
                await asyncio.wait_for(self._reconcile(w, time.time(), force_positions=True),
                                       timeout=self.p.reconcile_deadline_s)
            except Exception as e:
                self._log_safely("flatten_wait_failed", error=repr(e)[:300])
                break
        res["remainder"] = abs(self.q.get(w.slug, 0.0))
        res["resting"] = sum(o.leaves for o in self.orders.values()
                             if o.exit and o.slug == w.slug)
        self._log_safely("flatten_settled", slug=w.slug, remainder=res["remainder"],
                         resting=res["resting"])

    # ---- wind-down --------------------------------------------------------------------------
    def _wind_down_wait(self) -> str | None:
        """What a wind-down still waits for, or None when it may stop. Winding down stops quoting
        (`_decide`), lets fills on orders in flight book, and holds a position to settlement. It
        stops once nothing is tracked open, the current window is flat, no window awaits its
        settlement, and no create's outcome is unknown or frozen (kill switch 9)."""
        if self.orders:
            return f"waiting: {len(self.orders)} open orders"
        w = self.window
        q = 0.0 if w is None else self.q.get(w.slug, 0.0)
        if abs(q) > 1e-9:
            return f"waiting: position {q:g} in {w.slug} to settle"
        if self.settle_due:
            return f"waiting: settlement of {next(iter(self.settle_due))}"
        if self._unknown_state is not None:
            return "waiting: a create's outcome is unknown"
        if self.switches.active(K9):
            return "waiting: reconciliation freeze (K9)"
        return None

    # ---- venue checks ----------------------------------------------------------------------
    async def _venue_checks(self, w: Window, now: float) -> str | None:
        """Run the pending checks when the book allows; a reason to wait, or None."""
        if self.manual_pause:
            return "paused by operator"
        if self.wind_down:   # the checks place orders; a wind-down places none
            return "winding down"
        if self.rule_monitor.is_paused(self._product):
            return "rule change paused"
        if bad := self.books.staleness(w.slug, now, self.p.book_stale_s,
                                       self.p.print_without_book_s):
            return f"venue checks wait: {bad}"
        if w.end - now < 30:
            return "venue checks wait: under 30 s left in the window"
        if any(o.slug == w.slug for o in self.orders.values()):
            return "venue checks wait: own orders resting"
        b = self.books.get(w.slug)
        if b is None or b.bid is None or b.ask is None or b.bid < 0.05 or b.ask > 0.95:
            return (f"venue checks wait: book unsuitable (bid {b.bid if b else None}, "
                    f"ask {b.ask if b else None})")
        self.decision = Decision(reason="venue checks running")
        if not self.gtd_checked:
            r = await check_good_till(self.c, w.slug, ahead_s=self.p.gtd_check_ahead_s,
                                      sleep=self._sleep)
            self.gtd_checked, self.gtd_on = True, bool(r["ok"])
            self._check_done(r, ok=r["ok"], why=r.get("why"), gtd_on=self.gtd_on)
            if r.get("filled"):
                return await self._checks_failed(w, "post-only far bid filled")
            b = self.books.get(w.slug)
            if self.books.staleness(w.slug, time.time(), self.p.book_stale_s,
                                    self.p.print_without_book_s) or b is None:
                await self._checks_cleanup(w)
                return "venue checks wait: book went stale"
        if not self.conv_checked:
            q = self.q.get(w.slug, 0.0)
            if abs(q) > 1e-9:   # a short check while holding a position could trade it
                self.conv_checked = True
                self._check_done({"check": "short_price_convention", "skipped": True},
                                 why=f"position {q:+g} held; shorts stay off this run")
            else:
                r = await check_short_convention(self.c, w.slug, b.bid, b.ask)
                conv = r["convention"]
                if conv == "post_only_failed":
                    self.conv_checked = True
                    self._check_done(r, convention=conv, why=r.get("why"))
                    return await self._checks_failed(w, "post-only short filled")
                if conv in ("yes", "no"):
                    self.conv = self.g.convention = conv
                    self.conv_checked = True
                elif "book unsuitable" not in str(r.get("why")):
                    self.conv_checked = True   # inconclusive: shorts stay off this run
                self._check_done(r, convention=conv, why=r.get("why"))
        await self._checks_cleanup(w)
        return None if self.gtd_checked and self.conv_checked else "venue checks pending"

    def _check_done(self, r: dict, **summary) -> None:
        self.checks.append({"t": time.time(), **summary, "check": r.get("check")})
        self.ev("venue_check", result=r)
        self.log("venue_check_summary", check=str(r.get("check")),
                 **{k: v for k, v in summary.items() if v is not None})

    async def _checks_cleanup(self, w: Window) -> None:
        """Nothing a check placed may stay; then refresh state (a check could have filled)."""
        if await self.c.open_orders([w.slug]):
            ids = await self.c.cancel_all([w.slug])
            # the venue may list them briefly after the cancel: not orphans (kill switch 9)
            self.cancelled.update(str(i) for i in ids or [])
            self.log("cancel_all", slug=w.slug, why="venue check cleanup", n=len(ids))
        await self._reconcile(w, time.time(), force_positions=True)

    async def _checks_failed(self, w: Window, why: str) -> str:
        await self._checks_cleanup(w)
        self.exit_reason = self.exit_reason or f"venue check failed: {why}"
        self.stop_request = True
        self.log("stop_requested", why=f"venue check: {why}")
        return f"stopped: {why}"

    # ---- loop ------------------------------------------------------------------------------
    async def tick(self, now: float) -> None:
        """One loop. A create whose outcome is unknown sets the unknown-create hold (B3): until a
        reconcile completes, the next loop reconciles before it sends anything."""
        self._log_seed()
        try:
            await self._tick(now)
        except OrderStateUnknown:
            self._unknown_state = "a create's outcome is unknown"
            raise

    def _log_seed(self) -> None:
        """`vol_seeded`, once, when the feed has decided its warm start (W2-8). Logged either way,
        with the coverage."""
        rep = getattr(self.feed, "seed_report", None)
        if rep is None or self._seed_logged:
            return
        self._seed_logged = True
        self.log("vol_seeded", **rep)

    async def _tick(self, now: float) -> None:
        self._exit_hold = None
        if now - self._tox_t >= 1.0:
            self._tox_t = now
            self.tox.observe(now, self._spot_move(now, 1.0))
        await self._stage("windows", self._windows, now)
        w = self.window
        if w is None or not w.start <= now < w.end:
            self.decision = Decision(reason="no live window (venue halted or between windows)")
            await self._between_windows(w, now)
            return
        # Every stage is isolated (B7): a failed read or research step is logged, and the kill
        # switches and cancels below still run.
        recon_s = (
            self.p.private_down_reconcile_s
            if self.private is not None and not self.private.live
            else self.p.reconcile_orders_s
        )
        # A failed reconcile holds quotes until a complete one succeeds, not for one tick (Codex
        # audit #18): its timestamps had already advanced, so the next tick wouldn't retry.
        recon_ok = not self._recon_failed
        if self._recon_failed:
            self._force_reconcile = True
        # Nothing tracked and nothing sent since the last read: the periodic open-order read finds
        # nothing new, so it is a backstop for orphans only (kill switch 9). 61% of the listing
        # reads in Dec 8 run 85164 came back empty (W4-3, 2026-12-08).
        idle = not self.orders and self._last_send_t < self._last_reconcile
        read_s = max(recon_s, ORPHAN_READ_S) if idle else recon_s
        # Forced reconciles (cancel acks, private frames about our orders) are spaced at least
        # force_reconcile_min_s apart: on Dec 7 live run 2 they ran almost every tick and each
        # quote cycle cost 7 to 9 requests, into Cloudflare 429s. Unknown creates, failed
        # cancels and private frames showing a fill do not wait, and read positions.
        urgent = self._unknown_state is not None or self._urgent_reconcile
        if urgent or (self._force_reconcile
                      and now - self._last_reconcile >= self.p.force_reconcile_min_s):
            recon_ok = await self._stage(
                "reconcile", self._reconcile, w, now,
                force_positions=urgent or self.p.force_reconcile_min_s <= 0.0,
                deadline=self.p.reconcile_deadline_s,
            )
        elif (now - self._last_reconcile >= read_s
              or now - self._last_pos_reconcile >= self.p.reconcile_positions_s):
            recon_ok = await self._stage(
                "reconcile", self._reconcile, w, now,
                deadline=self.p.reconcile_deadline_s,
            )
        self._recon_failed = not recon_ok
        await self._stage("index_lookup", self._k, w, now, deadline=self.p.read_deadline_s)
        self._research(self._markouts, now)
        await self._stage("settlements", self._settlements, now, deadline=self.p.read_deadline_s)
        self._clock_schedule(now)
        self._kill_switches(w, now)
        if self.cancel_request:
            self.cancel_request = False
            await self._stage("cancel", self._cancel_all, w.slug, "operator cancel-all")
        if self.flatten_request:
            self.flatten_request = False
            await self._stage("flatten", self._flatten, w, "operator (dashboard)")
        # Halts never trade on their own (Codex audit #1): an automatic flatten waits while any halt
        # that casts doubt on the position, cash, feeds, clock or rules is up. "Next window not
        # listed" is about the next window, not this position, so it doesn't stop a close.
        # Gemini audit #2: K3 (nowcast residual) and K14_WINDOW (window loss) say nothing about the
        # position, cash or the book (90 k3_nowcast trips fell inside the last 90 s on Dec 9-10,
        # each leaving a position to settle); `_flatten` re-checks the book and reconciles itself.
        auto_ok = not self._auto_flatten_halts()
        if auto_ok:
            self._retry_refused_flatten(w, now)
        if (auto_ok and self.p.flatten_at_s > 0 and abs(self.q.get(w.slug, 0.0)) > 1e-9
                and w.end - now <= self.p.flatten_at_s and w.slug not in self._wd_flattened):
            # Flatten at T-x (user-approved Dec 9): close what's open, then keep running. `_flatten`
            # pauses quoting; the operator's own pause state is restored afterwards.
            self._wd_flattened.add(w.slug)
            # a retry must not read our own pause from the first try as the operator's
            was_paused = self._flatten_was_paused.setdefault(w.slug, self.manual_pause)
            await self._stage("flatten", self._flatten, w, f"flatten at T-{self.p.flatten_at_s:g}",
                              auto=True)
            self._restore_pause_after_flatten(w.slug, was_paused)
            self._flatten_last_t[w.slug] = time.time()
        if (auto_ok and self.wind_down and abs(self.q.get(w.slug, 0.0)) > 1e-9
                and w.end - now <= self.p.stop_quoting_s and w.slug not in self._wd_flattened):
            # Wind-down never holds to settlement by choice (user, 2026-12-09): reducing quotes had
            # until the stop; what is still open is closed like FLATTEN (one taker order at the
            # touch, after a fresh reconcile). If the flatten does not leave an exit resting it is
            # retried (Gemini audit #1); past the retries the position settles and the wind-down
            # waits for it, as before.
            self._wd_flattened.add(w.slug)
            await self._stage("flatten", self._flatten, w, "wind-down: still open at the stop",
                              auto=True)
            self._flatten_last_t[w.slug] = time.time()
        if self.wind_down and recon_ok and self._wind_down_wait() is None:
            # Nothing open, nothing held in this window, nothing awaiting settlement: stop the way
            # STOP does (the loop breaks on stop_request). Nothing is left to flatten, and
            # `_shutdown` does not flatten on this exit (WIND_DOWN_DONE).
            self.exit_reason = self.exit_reason or WIND_DOWN_DONE
            self.stop_request = True
            self.decision = Decision(reason="wind-down complete")
            return
        if halts := self.switches.halt_reasons():
            d = Decision(reason="halted: " + "; ".join(halts), halt="; ".join(halts))
            self.decision = d
            if any(o.exit and o.slug == w.slug and now - o.t < self.p.exit_cancel_after_s
                   for o in self.orders.values()):
                # A risk-reducing exit (an operator flatten under a halt, Dec 7 live run 4) gets
                # its exit_cancel_after_s before the halt's cancel-all; nothing else rests.
                self._research(self._record, w, now, d)
                return
            await self._act(w, now, d)
            self._research(self._record, w, now, d)
            return
        if not recon_ok:   # no reconciled position or cash to decide on: quotes wait
            _, raw_bad = self._feed_staleness(w, now)
            bad = self._feed_gate(now, raw_bad)
            d = Decision(reason=bad or "reconcile failed: quotes held until one completes")
            self.decision = d
            await self._act(w, now, d)
            return
        if not (self.gtd_checked and self.conv_checked):
            if wait := await self._venue_checks(w, now):
                self.decision = Decision(reason=wait)
                return
            now = time.time()
        bk = self.books.get(w.slug)
        self.book_t = bk.recv if bk is not None else None
        self.decision_t = time.time()
        d = self._decide(w, now)
        self.decision = d
        await self._act(w, now, d)
        self._research(self._record, w, now, d)

    async def _between_windows(self, w: Window | None, now: float) -> None:
        """Work that goes on with no live window (W5-6, 2026-12-08): the settlements of ended
        windows, a reconcile of the tracked orders (their fills book and the position is read),
        and the wind-down's stop check. Before this, the tick returned early, so an ended window's
        settlement and a pending wind-down waited for the next window, which may never be listed.
        Quoting and the other kill switches stay off here."""
        # An expired window still current means its final reconcile failed in _windows.
        # That window must finish retiring before wind-down can declare itself complete.
        if w is None:
            w = next(reversed(self._past_windows.values()), None)
        urgent = self._unknown_state is not None or self._urgent_reconcile
        due = now - self._last_reconcile >= self.p.reconcile_orders_s
        recon_ok = self.window is None
        if w is not None and recon_ok and (
                urgent or ((self.orders or self._force_reconcile) and due)):
            recon_ok = await self._stage("reconcile", self._reconcile, w, now,
                                         force_positions=urgent,
                                         deadline=self.p.reconcile_deadline_s)
        self._research(self._markouts, now)
        if w is not None and self._sweep:
            await self._stage("cancel", self._halt_cancel, w, "between windows: reconciliation")
        if recon_ok:
            await self._stage("settlements", self._settlements, now,
                              deadline=self.p.read_deadline_s)
        if self.wind_down and recon_ok and self._wind_down_wait() is None:
            self.exit_reason = self.exit_reason or WIND_DOWN_DONE
            self.stop_request = True
            self.decision = Decision(reason="wind-down complete")

    async def _stage(self, name: str, fn, *args, deadline: float | None = None, **kwargs) -> bool:
        """Run one async tick stage. A failure is logged and the tick goes on (B7). An unknown
        create or anchor error still propagates: the caller must see it."""
        try:
            coro = fn(*args, **kwargs)
            if deadline is not None:
                await asyncio.wait_for(coro, deadline)
            else:
                await coro
        except (OrderStateUnknown, AnchorError):
            raise
        except Exception as e:
            self._stage_failed(name, e)
            return False
        return True

    def _research(self, fn, *args) -> None:
        """A sync research or bookkeeping step (markouts, history, KPIs, capture): a failure is
        logged and the tick goes on (B7)."""
        try:
            fn(*args)
        except Exception as e:
            self._stage_failed(getattr(fn, "__name__", "research"), e)

    def _stage_failed(self, name: str, e: Exception) -> None:
        self.stats["stage_errors"] += 1
        log.exception("stage %s failed; the loop goes on", name)
        self._log_safely("stage_error", stage=name, error=type(e).__name__,
                         detail=str(e)[:300])

    def _record(self, w: Window, now: float, d: Decision) -> None:
        if now - self._last_hist < 0.25:
            return
        self._last_hist = now
        b = self.books.get(w.slug)
        own = {
            o.side: o.price for o in self.orders.values()
            if o.slug == w.slug and not o.exit
            and o.cancel_acked is None and o.cancel_failed is None
        }
        self.hist.append({"t": round(now, 2), "fair": d.fair.p if d.fair else None,
                          "model": d.fair.p_model if d.fair else None,
                          "bid": b.bid if b else None, "ask": b.ask if b else None,
                          "our_bid": own.get("bid"), "our_ask": own.get("ask")})

    async def run(self, duration_s: float | None = None) -> dict:
        self.cash0 = self.cash = usd_cash(await self.c.balances())
        self._ensure_anchor(time.time(), self.cash0)
        self._ledger_record_balance(time.time(), self.cash0)
        await self._start_reconcile_activities()
        self.log("start", cash=self.cash0, convention=self.conv, params=asdict(self.p))
        await self.clock_check()          # kill switch 12 needs a reading before the first quote
        self._write_manifest(None)

        def _watch(task: asyncio.Task, name: str, *, stop_on_error: bool) -> asyncio.Task:
            def done(t: asyncio.Task) -> None:
                if t.cancelled():
                    return
                exc = t.exception()
                if exc is None:
                    return
                log.error("background task %s died: %r", name, exc, exc_info=exc)
                self._log_safely("task_died", task=name, error=repr(exc)[:500],
                                 stop=stop_on_error)
                if stop_on_error:
                    self.exit_reason = (
                        self.exit_reason or f"task died ({name}): {type(exc).__name__}"
                    )
                    self.stop_request = True
            task.add_done_callback(done)
            return task

        tasks = [
            _watch(asyncio.create_task(self.stream.run()), "stream", stop_on_error=True),
            _watch(asyncio.create_task(self.feed.run()), "feed", stop_on_error=True),
            _watch(asyncio.create_task(self._loop_probe()), "loop_probe", stop_on_error=True),
        ]
        if self.private is not None:
            tasks.append(
                _watch(asyncio.create_task(self.private.run()), "private", stop_on_error=False)
            )
        start = time.time()
        last = time.monotonic()
        error: str | None = None
        try:
            while duration_s is None or time.time() - start < duration_s:
                if self.stop_request:
                    self.exit_reason = self.exit_reason or "stop requested (dashboard)"
                    why = ("dashboard STOP" if self.exit_reason == "stop requested (dashboard)"
                           else self.exit_reason)
                    self.log("stop_requested", why=why)
                    break
                if reason := self.g.killed():
                    self.exit_reason = f"kill file: {reason}"
                    self.log("killed", why=reason)
                    break
                if self.capture is not None and self.capture.failed:
                    self.exit_reason = f"capture failed: {self.capture.failed}"
                    break
                t0 = time.monotonic()
                lag = (t0 - last - self.p.loop_interval_s) * 1000
                last = t0
                self.lag_ms.append(max(lag, 0.0))
                if lag > self.p.loop_stall_s * 1000 and self.window is not None:
                    self.stats["watchdog"] += 1
                    self.log("watchdog", lag_ms=round(lag, 1))
                    await self._cancel_all(self.window.slug, "watchdog: loop stall")
                try:
                    await self.tick(time.time())
                except ApiError as e:   # transient venue error: log and go on
                    self.log("api_error", status=e.status, path=e.path, body=e.body[:2000])
                except httpx.TransportError as e:
                    self.log("transport_error", error=repr(e)[:500])
                tick_s = time.monotonic() - t0
                if tick_s > self.p.tick_stall_s and self.window is not None:
                    self.stats["watchdog"] += 1
                    self.log("watchdog", tick_ms=round(tick_s * 1000, 1))
                    await self._cancel_all(self.window.slug, "watchdog: tick stall")
                self._research(self._after_tick, time.time())   # KPIs and capture never stop it
                self.stats["loops"] += 1
                last = time.monotonic()
                await self._wait_next()
            self.exit_reason = self.exit_reason or "duration reached"
        except OrderStateUnknown as e:
            self.exit_reason = f"unknown order state: {e}"
            error = repr(e)[:500]
            self._log_safely("unknown_state", error=str(e))
            raise
        except BaseException as e:   # Ctrl-C (CancelledError under asyncio.run), or a crash
            interrupted = isinstance(e, asyncio.CancelledError | KeyboardInterrupt)
            if self.capture is not None and self.capture.failed:
                self.exit_reason = f"capture failed: {self.capture.failed}"
            else:
                self.exit_reason = self.exit_reason or (
                    "interrupted (Ctrl-C)" if interrupted else f"crash: {type(e).__name__}")
            error = repr(e)[:500]
            if not interrupted:
                self._log_safely("crash", error=repr(e)[:500],
                                 traceback=traceback.format_exc()[-4000:])
            raise
        finally:
            await self._shutdown(tasks, error)
        return {"cash_start": self.cash0, "cash_end": self.cash, **self.stats}

    # ---- capture and research (pilot; docs/pilot_runbook.md) ---------------------------------
    def _write(self, stream: str, record: dict, *, sync: bool = False) -> None:
        if self.capture is not None:
            self.capture.write(stream, record, sync=sync)

    def _log_safely(self, kind: str, **data) -> None:
        """For exit paths: a failed event write must not mask the exit or skip the summary."""
        try:
            self.log(kind, **data)
        except Exception as e:
            print(f"capture: could not write {kind!r}: {e!r}", file=sys.stderr, flush=True)

    def _write_mark(self, stream: str, ident: str, horizon: str, cents: float | None,
                    mid: float | None, lag_s: float, *, at_h: bool | None = None,
                    mid_age_s: float | None = None, reason: str | None = None) -> None:
        """A markout row. `cents` and `mid` are None with `reason` set when the mark is missing
        (`no_mid`): the row says so rather than dropping the horizon."""
        rec: dict = {"kind": "mark", "id": ident, "h": horizon, "cents": cents,
                     "mid": mid, "lag_s": round(lag_s, 3)}
        if at_h is not None:
            rec["at_h"] = at_h
        if mid_age_s is not None:
            rec["mid_age_s"] = mid_age_s
        if reason is not None:
            rec["reason"] = reason
        self._write(stream, rec)

    def _spot_mid(self) -> float | None:
        """Coinbase spot from the index feed; None for a feed without the research hooks."""
        fn = getattr(self.feed, "spot_mid", None)
        return fn() if callable(fn) else None

    def _spot_move(self, t: float, win: float) -> float | None:
        fn = getattr(self.feed, "spot_move_bp", None)
        return fn(t, win) if callable(fn) else None

    def _regime(self, slug: str) -> research.Regime:
        r = self._win_regime.get(slug)
        if r is None:
            r = self._win_regime[slug] = research.Regime()
        return r

    def _flow(self, slug: str, t: float, win: float) -> float:
        """Signed venue volume over the last `win` s (buyers of Up positive), from prints."""
        tot = 0.0
        for pt, ps, _, qty, buys in reversed(self._prints):
            if pt < t - win:
                break
            if ps == slug and buys is not None:
                tot += qty if buys else -qty
        return round(tot, 4)

    def _features(self, t: float, w: Window | None, slug: str, b, p_fair: float | None,
                  quote_t: float | None) -> dict:
        """Fill-time features (the same for a real fill and a shadow fill). Spot is Coinbase
        spot from the index feed; perp basis and E7 signals are joined from `pl record-signals`
        by time, since no perp feed runs in-process."""
        k, _, _ = self._fair_k(slug)
        spot = self.feed.i_hat()
        return {
            "spot_cb": self._spot_mid(), "index": spot,
            "spot_move_1s_bp": self._spot_move(t, 1.0),
            "spot_move_5s_bp": self._spot_move(t, 5.0),
            "imbalance": _imbalance(b), "flow_1s": self._flow(slug, t, 1.0),
            "flow_5s": self._flow(slug, t, 5.0),
            "t_to_close": None if w is None else round(w.end - t, 3),
            "spot_to_k_bp": None if k is None or spot is None else round((spot - k) / k * 1e4, 3),
            "abs_p_minus_half": None if p_fair is None else round(abs(p_fair - 0.5), 4),
            "our_time_s": None if quote_t is None else round(t - quote_t, 3),
        }

    def _fill_time(self, o: Order, now: float, cum: float) -> tuple[float, str]:
        """When the fill happened: the first private frame showing cumQuantity at or above the
        booked total (exact to the frame), else the midpoint of the reconcile interval."""
        for t, c in self._priv_seen.get(o.id, []):
            if c is not None and c >= cum - 1e-6:
                return t, "private"
        lo = self._prev_reconcile_t if self._prev_reconcile_t is not None else now - 5.0
        return (lo + now) / 2, "estimated"

    def _fill_record(self, f: Fill, o: Order, qty: float, now: float, w: Window | None, b,
                     fv: Fair | None) -> dict:
        p_fair = None if fv is None else round(fv.p, 6)
        fee = f.fee_gross
        rec = {"kind": "fill", "fid": f.fid, "order": o.id, "slug": o.slug, "side": o.side,
               "price": o.price, "qty": qty, "exit": o.exit, "ghost": o.ghost,
               "liquidity": "taker" if o.exit and f.fee_gross > 0 else "maker",
               "t": round(f.t, 6), "t_src": f.t_src,
               "t_detect": round(now, 6), "t_quote": round(o.t, 6), "p_quote": o.p_at_quote,
               "p_fair": p_fair, "window_start": None if w is None else w.start,
               "window_end": None if w is None else w.end, "k": self.k.get(o.slug),
               "bid": b.bid if b else None, "ask": b.ask if b else None, "mid": f.mid,
               "bid_sz": b.bids[0][1] if b and b.bids else None,
               "ask_sz": b.asks[0][1] if b and b.asks else None,
               "book_t": self.book_t, "cancel_race": o.id in self._cancel_sent,
               "queue_at_quote": o.queue0, "time_to_fill_s": round(f.t - o.t, 4),
               "queue_at_fill": None if b is None else size_at(
                   b.bids if o.side == "bid" else b.asks, o.price),
               "fee_gross_est": round(fee, 6), "rebate_est": round(fee * self.p.taker_rebate, 6),
               "marks": {}}
        rec.update(self._features(f.t, w, o.slug, b, p_fair, o.t))
        return rec

    def _fill_dict(self, f: Fill) -> dict:
        return {"slug": f.slug, "qty": f.qty, "side": f.side, "price": f.price, "exit": f.exit,
                "marks": f.marks, "t_src": f.t_src, "ghost": f.t_src == "ghost",
                "t_to_close": None if f.rec is None else f.rec.get("t_to_close")}

    def on_private_frame(self, t: float, raw: str) -> None:
        """Records the cumulative fill each private frame shows for our open orders, and asks
        the next tick to reconcile immediately (B3, M8). A frame for an order this run does not
        track yet is held (`_hold_early`) and replayed once the order is stored. A post-only
        cross shown as a rejection is counted (`_async_postonly`)."""
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        self._note_executions(t, msg)
        ps = msg.get("positionSubscription") if isinstance(msg, dict) else None
        if isinstance(ps, dict):
            after = ps.get("afterPosition") or {}
            before = ps.get("beforePosition") or {}
            slug = ((after.get("marketMetadata") or {}).get("slug")
                    or (before.get("marketMetadata") or {}).get("slug"))
            v = after.get("netPositionDecimal", after.get("netPosition")) if after else 0.0
            if slug and v not in (None, ""):
                with contextlib.suppress(TypeError, ValueError):
                    self._priv_pos[slug] = (t, float(v))
        seen, unknown, rejects, terminal = self._priv_scan(msg)
        for oid in unknown:
            self._hold_early(t, oid, msg)
        if not seen:
            return
        need = self._priv_apply(t, seen, rejects)
        # A terminal frame on a cancel-acked order settles it at once; any other terminal frame,
        # or a fill or reject, asks for a read. A NEW ack asks for nothing (W4-3, 2026-12-08).
        settled = self._settle_terminal(terminal)
        if need or terminal - settled:
            self._force_reconcile = True

    def _settle_terminal(self, terminal: set[str]) -> set[str]:
        """Settle each cancel-acked order whose terminal frame just arrived (`_settle_acked`).
        Returns the ids settled."""
        done: set[str] = set()
        for oid in terminal:
            o = self.orders.get(oid)
            if o is not None and self._settle_acked(o, time.time()):
                done.add(oid)
        return done

    def _priv_scan(self, msg, only: str | None = None):
        """One parsed private frame: (the cumulative quantity it shows per order id this run
        tracks, the order ids it shows that this run does not track yet, the tracked ids it
        shows rejected, with the venue's text, and the tracked ids whose state it shows terminal).
        A terminal state with a cumQuantity is recorded in `_priv_final`. `only` limits the scan
        to one tracked order id (a replay). Order records are found by their `id`, or by the
        `order` inside an execution, whose text sits beside it."""
        seen: dict[str, float | None] = {}
        unknown: set[str] = set()
        rejects: dict[str, str] = {}
        terminal: set[str] = set()

        def walk(obj, parent) -> None:
            if isinstance(obj, dict):
                oid = None
                for k in ("id", "orderId", "order_id"):
                    v = obj.get(k)
                    if isinstance(v, str) and (v in self.orders or v in self._dropped):
                        oid = v
                        break
                if oid is None:
                    rec = obj.get("order") if isinstance(obj.get("order"), dict) else obj
                    uid = rec.get("id")
                    if (isinstance(uid, str) and "state" in rec
                            and uid not in self.orders and uid not in self._dropped):
                        unknown.add(uid)
                elif only is None or oid == only:
                    cum = None
                    for k in ("cumQuantity", "cum_quantity"):
                        if k in obj:
                            cum = _num(obj[k])
                            break
                    prev = seen.get(oid)
                    if oid not in seen or (cum is not None and (prev is None or cum > prev)):
                        seen[oid] = cum
                    state = obj.get("state")
                    if _is_terminal(state):
                        terminal.add(oid)
                    if cum is not None and _is_terminal(state):
                        old = self._priv_final.get(oid)
                        if old is None or cum > old[1]:
                            self._priv_final[oid] = (state, cum)
                    if (isinstance(state, str) and state.endswith("REJECTED")
                            and (text := self._postonly_text(obj, parent)) is not None):
                        rejects[oid] = text
                for v in obj.values():
                    if isinstance(v, dict | list):
                        walk(v, obj)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict | list):
                        walk(item, parent)

        walk(msg, None)
        return seen, unknown, rejects, terminal

    def _postonly_text(self, *holders) -> str | None:
        """The venue's text when a rejected order record, or the execution that carries it, says
        it crossed a post-only quote (the text matches `postonly_reject_re`, or the reason is
        ORD_REJECT_REASON_EXCHANGE_OPTION). None otherwise. Dec 8 live: "Order may participate
        but not initiate in the market", on the execution beside the order record."""
        for h in holders:
            if not isinstance(h, dict):
                continue
            text = str(h.get("text") or "")
            reason = str(h.get("orderRejectReason") or "")
            if reason == "ORD_REJECT_REASON_EXCHANGE_OPTION" or self._postonly_re.search(text):
                return text or reason
        return None

    def _priv_apply(self, t: float, seen: dict, rejects: dict) -> bool:
        """Record what a frame shows per order and flag a fill for an urgent read. Returns whether
        the frame asks for a read: a cumQuantity above what is booked, or a reject (W4-3)."""
        need = False
        for oid, cum in seen.items():
            lst = self._priv_seen.setdefault(oid, [])
            if len(lst) < 500:
                lst.append((t, cum))
            o = self.orders.get(oid) or self._dropped.get(oid, (None, 0.0))[0]
            if cum is not None and o is not None and cum > o.qty - o.leaves + 1e-9:
                self._urgent_reconcile = True   # a fill: book it now, not at the next slot
                need = True
        for oid, text in rejects.items():
            self._async_postonly(oid, text)
            need = True
        return need

    def _async_postonly(self, oid: str, text: str) -> None:
        """A post-only quote the venue rejected for crossing, shown on a private frame. Its create
        answered 200, so Risk holds an "ok" for it: `on_async_postonly` turns that entry into
        "postonly". Counted once per order, as an HTTP 4xx cross is (`_place`). The order itself
        is dropped by the usual terminal path (`_priv_final`, then `_gone` at the next reconcile),
        not here, and no guard capacity is released here."""
        o = self.orders.get(oid) or self._dropped.get(oid, (None, 0.0))[0]
        if o is None or o.exit or oid in self._postonly_counted:   # exits are never post-only
            return
        self._postonly_counted.add(oid)
        self.stats["postonly_rejected"] += 1
        self.log("postonly_reject", side=o.side, price=o.price, source="private_ws", id=oid,
                 body=text[:2000])
        if reason := self.risk.on_async_postonly(time.time()):
            self.log("breaker", why=reason)

    def _hold_early(self, t: float, oid: str, msg: dict) -> None:
        """Hold a private frame for an order id this run has not stored yet (the frame can beat
        the create response). Frames older than EARLY_PRIVATE_S are dropped as new ones come."""
        q = self._early_private
        horizon = time.time() - EARLY_PRIVATE_S
        while q and q[0][0] < horizon:
            q.popleft()
        q.append((t, oid, msg))

    def _replay_early(self, oid: str) -> None:
        """Apply the frames held for `oid` now that `_place` has stored it. Frames held longer
        than EARLY_PRIVATE_S are dropped, not applied."""
        horizon = time.time() - EARLY_PRIVATE_S
        keep: deque[tuple[float, str, dict]] = deque(maxlen=EARLY_PRIVATE_MAX)
        mine: list[tuple[float, dict]] = []
        for t0, k, msg in self._early_private:
            if k != oid:
                keep.append((t0, k, msg))
            elif t0 >= horizon:
                mine.append((t0, msg))
        self._early_private = keep
        for t0, msg in mine:
            self._note_executions(t0, msg)           # the execution economics (audit #13)
            seen, _, rejects, terminal = self._priv_scan(msg, only=oid)
            if seen:
                need = self._priv_apply(t0, seen, rejects)
                if need or terminal:   # a just-stored order is never cancel-acked: read
                    self._force_reconcile = True

    def on_market_frame(self, recv_ms: int, msg: dict) -> None:
        """Passive: book transaction-to-receipt lag, and prints for the shadow book and regime."""
        t = recv_ms / 1000
        md = msg.get("marketData")
        if isinstance(md, dict):
            ts = _ts_ns(md.get("transactTime"))
            if ts is not None:
                self.lag.ws_ms.append(recv_ms - ts / 1e6)
            return
        if "trade" not in msg:
            return
        pr = parse_trade(msg, recv_ms)
        if pr is None or pr["price"] is None or pr["qty"] is None:
            return
        slug, price, qty = pr["slug"], pr["price"], pr["qty"]
        self._prints.append((t, slug, price, qty, pr["taker_buys_up"]))
        if self.window is not None and slug == self.window.slug:
            self.shadow.on_print(slug, price, qty, pr["taker_buys_up"], t)
            self._regime(slug).on_print(price, qty)

    def _decision_row(self, w: Window, now: float, d: Decision) -> None:
        """Per-tick decision state, rate-limited to a second unless the decision changed. Also
        accumulates the time quoting and paused (by reason) and the inventory."""
        dt = 0.05 if self._dec_last_t is None else min(now - self._dec_last_t, 5.0)
        self._dec_last_t = now
        quoting = any(
            not o.exit and o.cancel_acked is None and o.cancel_failed is None and o.slug == w.slug
            for o in self.orders.values()
        )
        if d.halt:
            key = "halt:" + d.halt.split(":")[0]
        elif d.reason:
            key = _coarse(d.reason)
        else:
            key = "quoting" if quoting else "no quote"
        key = "quoting" if quoting else key
        q = self.q.get(w.slug, 0.0)
        self._live_s += dt
        self._time_by_reason[key] += dt
        self._win_time[w.slug][key] += dt
        if quoting:
            self._quote_s += dt
        # Two-sided: a live bid and a live ask in this window. "Quoting" above counts one side
        # (W7-6, 2026-12-08: 23% one-sided-inclusive against 7% two-sided on run 85164).
        live = [o.side for o in self.orders.values() if o.slug == w.slug and not o.exit
                and o.cancel_acked is None and o.cancel_failed is None]
        if "bid" in live and "ask" in live:
            self._two_s += dt
            self._win_two[w.slug] += dt
        self._inv_samples.append((dt, abs(q)))
        self._inv_max = max(self._inv_max, abs(q))
        bk = self.books.get(w.slug)
        own = sorted(
            (o.side, o.price, o.leaves) for o in self.orders.values()
            if o.slug == w.slug and not o.exit
            and o.cancel_acked is None and o.cancel_failed is None
        )
        halt_key = d.halt.split(":")[0] if d.halt else None
        sig = (key, halt_key, tuple(x.side for x in d.wants),
               tuple(round(x.price, 2) for x in d.wants), tuple(own))
        if sig == self._dec_key and now - self._dec_t < 1.0:
            return
        self._dec_key, self._dec_t = sig, now
        fair_k, k_src, k_offset = self._fair_k(w.slug)
        self._write("decisions", {
            "kind": "decision", "slug": w.slug, "left_s": round(w.end - now, 2),
            "reason": d.reason, "key": key, "quoting": quoting, "halt": d.halt,
            "ab_arm": self._arm, "interpolated": d.fair.interpolated if d.fair else 0,
            "halts": [n for n, v in self.switches.as_dict().items() if v["state"] != "armed"],
            "blackouts": [n for n, v in self.switches.as_dict(lambda n: n.startswith(
                "calendar_")).items() if v["state"] != "armed"],
            "throttle": self.switches.active(K8_THROTTLE), "headroom": self._headroom,
            "k": self.k.get(w.slug), "k_ours": self.k_ours.get(w.slug),
            "fair_k": fair_k, "k_src": k_src, "k_offset": k_offset,
            "index": self.feed.i_hat(), "spot_cb": self._spot_mid(),
            "nowcast_resid_bp": self.feed.last_resid_bp(1)[-1:] or None,
            # Shadow composite nowcast (round 8 replays Q2): logged only, never quoted on.
            "s_e_comp_bp": getattr(self.feed, "shadow_s_e_bp", lambda: None)(),
            # A one-item list or None, the shape of nowcast_resid_bp above.
            "nowcast_resid_comp_bp": (lambda r: None if r is None else [r])(
                getattr(self.feed, "shadow_resid_bp", lambda: None)()),
            "p_fair": d.fair.p if d.fair else None, "p_model": d.fair.p_model if d.fair else None,
            "sigma_bp": None if d.fair is None else self.feed.sigma(
                self.p.sigma_floor_bp, self.p.sigma_cap_bp) * 1e4,
            "s_e_bp": self.feed.s_e_bp(), "r": d.r, "h": d.h, "q": q,
            "wants": [[x.side, x.price, x.qty] for x in d.wants], "own": own,
            "venue": None if bk is None else {"bid": bk.bid, "ask": bk.ask,
                                              "bid_sz": bk.bids[0][1] if bk.bids else None,
                                              "ask_sz": bk.asks[0][1] if bk.asks else None,
                                              "age_ms": round((now - bk.recv) * 1000, 1),
                                              "state": self.books.state.get(w.slug)},
            "loss_used": self._loss_used(),
            "clock_offset_ms": self.clock_offset_ms,
        })

    def _loss_used(self) -> float | None:
        try:
            return self.g.loss_used()
        except GuardError:
            return None

    def _observe(self, w: Window, now: float, d: Decision) -> None:
        """Shadow ladder, competitors, model-vs-market series and regime: never an order."""
        book = self.books.get(w.slug)
        fv = d.fair
        quoting = any(
            not o.exit and o.cancel_acked is None and o.cancel_failed is None and o.slug == w.slug
            for o in self.orders.values()
        )
        tag = ("halt:" + d.halt.split(":")[0]) if d.halt else (
            _coarse(d.reason) if d.reason else ("quoting" if quoting else "none"))
        anchors: dict[str, float | None] = (
            {} if fv is None else {"fair": fv.p, "reservation": d.r}
        )
        self.shadow.step(now, w.slug, w.end, anchors, book, tag)
        for f, h in self.shadow.mark(now, book, mid_at=self.books.mid_at):
            if f["marks"][h] is None:
                # No mid at t + h (one-sided book): a row with no value, counted by pilot_report
                # as no_mid (2026-12-08, W7-4). Never a made-up mid.
                self._write_mark("shadow", f["sid"], h, None, None, now - f["t"] - int(h),
                                 at_h=True, reason="no_mid")
                continue
            hit = self.books.mid_at(f["slug"], f["t"] + int(h))
            if hit is not None:
                mid_h, frame_t = hit
                mid_age_s = round(max(0.0, f["t"] + int(h) - frame_t), 3)
                self._write_mark("shadow", f["sid"], h, f["marks"][h], mid_h,
                                 now - f["t"] - int(h), at_h=True, mid_age_s=mid_age_s)
            else:
                self._write_mark("shadow", f["sid"], h, f["marks"][h],
                                 book.mid if book else 0.0, now - f["t"] - int(h))
        for rec in self.shadow.fills[self._shadow_n:]:
            self._shadow_n += 1
            self._write("shadow", {**{k: v for k, v in rec.items() if k != "marks"},
                                   **self._features(rec["t"], w, w.slug, book,
                                                    fv.p if fv else None, None)})
        own = [
            (o.id, o.side, o.price, o.leaves, o.t) for o in self.orders.values()
            if o.slug == w.slug and not o.exit
            and o.cancel_acked is None and o.cancel_failed is None
        ]
        for ev in self.comp.observe(now, book, own):
            self._write("competition", {"kind": "penny", **ev})
        mv = self._spot_move(now, 1.0)
        if mv is not None and abs(mv) >= SPOT_MOVE_BP:
            self.comp.spot_move(now)
        if book is not None:
            self._regime(w.slug).on_book(book)
        lu = self._loss_used()
        if lu is not None:
            self._max_loss_used = max(self._max_loss_used, lu)
            self._win_loss_max[w.slug] = max(self._win_loss_max.get(w.slug, 0.0), lu)
            self._win_cap.setdefault(w.slug, []).append((0.05, lu))
        series = self._win_series.setdefault(w.slug, [])
        if not series or now - series[-1][0] >= 1.0:
            spot = self.feed.i_hat()
            mid = book.mid if book is not None else None
            p = fv.p if fv is not None else None
            series.append((now, p, mid, spot))
            self._write("model", {"kind": "series", "slug": w.slug, "left_s": round(w.end - now, 2),
                                  "p_fair": p, "p_model": fv.p_model if fv else None,
                                  "mid": mid, "index": spot, "spot_cb": self._spot_mid(),
                                  "k": self.k.get(w.slug)})

    def _after_tick(self, now: float) -> None:
        """Bookkeeping after each tick (decision rows, research, KPIs, lag). Never orders."""
        w = self.window
        if w is not None and w.start <= now < w.end:
            self._decision_row(w, now, self.decision)
            self._observe(w, now, self.decision)
        if now - self._kpi_t >= 60.0:
            self._rolling_kpi(now, "minute")
        if now - self._ws_lag_t >= 60.0:
            self._ws_lag_t = now
            self._write("hot", {"kind": "lag", **self.lag.drain()})

    async def _loop_probe(self) -> None:
        """Event-loop sleep drift, sampled every 100 ms (plan 8)."""
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(0.1)
            self.lag.loop_ms.append(max(0.0, (time.perf_counter() - t0 - 0.1) * 1000))

    def _rolling_kpi(self, now: float, why: str) -> None:
        """Run KPIs plus the rate-limit and socket state (one row a minute, and at each close)."""
        self._kpi_t = now
        ws = getattr(self.stream, "stats", None)
        priv = self.private
        self._kpi_last = {
            "t": round(now, 3), "why": why, **self._kpis(now), "rate": self._rate_stats(),
            "ws_market": None if ws is None else asdict(ws),
            "ws_private": None if priv is None else {
                "frames": priv.frames, "pongs": getattr(priv, "pongs", None),
                "connects": priv.connects, "disconnects": priv.disconnects,
                "live": priv.live, "last_error": priv.last_error}}
        self._write("kpi", {"kind": "rolling", **self._kpi_last}, sync=why != "minute")

    def _kpis(self, now: float) -> dict:
        """Run KPIs from the records this run holds (point estimates; pilot_report adds the
        window-clustered intervals from the files)."""
        fills = [self._fill_dict(f) for f in self._all_fills]
        real_fills = [f for f in fills if not kpi.is_ghost(f)]
        wins = self._windows_out
        quoted = [w for w in wins if w.get("quote_s", 0.0) > 0]
        with_fill = [w for w in wins if w.get("fills", 0) > 0]
        contracts = sum(f["qty"] for f in real_fills)
        acks = self.ack_all
        attempts = max(self.attempts, 1)
        pairs = [(w["slug"], w["p_close"], 1 if w["up_won"] else 0) for w in wins
                 if w.get("p_close") is not None]
        mpairs = [(w["slug"], w["mid_close"], 1 if w["up_won"] else 0) for w in wins
                  if w.get("mid_close") is not None]
        kerr = [w["k_err_bp"] for w in wins if w.get("k_err_bp") is not None]
        fee = sum(w.get("fee_usd", 0.0) for w in wins)
        rebate = sum(w.get("rebate_usd", 0.0) for w in wins)
        net = sum(w.get("net_usd", 0.0) for w in wins)
        cap = self.g.caps.max_loss_usd
        cap_share = kpi.time_weighted([(dt, lu / cap) for dt, lu in self._cap_all()])
        live_h = self._live_s / 3600.0
        mean_cap_usd = None if cap_share["mean"] is None else cap_share["mean"] * cap
        shadow = [{"slug": f["slug"], "qty": f["qty"], "marks": f["marks"], "anchor": f["anchor"],
                   "side": f["side"], "offset": f["offset"], "blocked": f["blocked"]}
                  for f in self.shadow.fills]
        return {
            "n_windows": len(wins), "n_windows_quoted": len(quoted),
            "n_windows_with_fill": len(with_fill), "n_fills": len(real_fills),
            "contracts": round(contracts, 4), "attempts": self.attempts,
            "net_c_per_contract": kpi.per_contract_cents(
                kpi.windows_ex_ghosts(wins, fills), boot=0
            )["value"],
            "net_usd": round(net, 4),
            "markout_c": kpi.markout_table(fills, boot=0),
            "markout_c_by_side": kpi.markout_table(fills, by=lambda f: f["side"], boot=0),
            "markout_c_by_ttc": kpi.markout_table(fills, by=lambda f: kpi.ttc_bucket(
                f["t_to_close"]), boot=0),
            "f_exit": kpi.exit_share(fills, boot=0)["value"],
            "fill_rate": kpi.fill_rate(len(real_fills), self._quote_s, len(quoted), len(with_fill)),
            "quoting_uptime": None if self._live_s <= 0 else round(self._quote_s / self._live_s, 4),
            "two_sided_s": round(self._two_s, 1),
            "two_sided_uptime": None if self._live_s <= 0 else round(
                self._two_s / self._live_s, 4),
            "no_quote_s_by_reason": {k: round(v, 1) for k, v in self._time_by_reason.items()
                                     if k != "quoting"},
            "inventory_abs_q": {**kpi.time_weighted(self._inv_samples), "max_seen": self._inv_max},
            "ack_ms": {"n": len(acks), "p50": kpi.pctl(acks, 0.5), "p95": kpi.pctl(acks, 0.95),
                       "p99": kpi.pctl(acks, 0.99)},
            "postonly_reject_rate": round(self.stats["postonly_rejected"] / attempts, 4),
            "genuine_error_rate": round(self.stats["rejected"] / attempts, 4),
            "index_k_err_bp": {"n": len(kerr), "mean": _mean(kerr),
                               "sd": statistics.pstdev(kerr) if len(kerr) >= 2 else None},
            "calibration": {"n": len(pairs), "fair": kpi.score_prob(pairs, boot=0),
                            "mid": kpi.score_prob(mpairs, boot=0)},
            "fees": {"fee_usd": round(fee, 4), "rebate_usd": round(rebate, 4),
                     "fee_c_per_contract": None if not contracts
                     else round(100 * fee / contracts, 4),
                     "rebate_c_per_contract": None if not contracts else round(
                         100 * rebate / contracts, 4)},
            "capital": {"cap_usd": cap, "share_mean": cap_share["mean"],
                        "share_max": cap_share["max"], "max_loss_used_usd": self._max_loss_used,
                        "pnl_per_dollar_hour": None if not mean_cap_usd or live_h <= 0
                        else round(net / (mean_cap_usd * live_h), 6)},
            "competition": self.comp.summary(),
            "shadow_markout_c": kpi.markout_table(
                shadow, by=lambda f: f"{f['anchor']}|k{f['offset']}", boot=0),
            "shadow_markout_c_by_blocked": kpi.markout_table(
                shadow, by=lambda f: f["blocked"], boot=0),
            "kill_trips": self.stats["kill_trips"], "stats": dict(self.stats),
        }

    def _cap_all(self) -> list[tuple[float, float]]:
        return [s for v in self._win_cap.values() for s in v] + list(self._cap_closed)

    def _window_row(self, slug: str, now: float, up_won: bool, fills: list[Fill],
                    pos: float) -> dict:
        w = self._window_of(slug)
        up = 1.0 if up_won else 0.0
        series = self._win_series.pop(slug, [])
        p_close = next((p for _, p, _, _ in reversed(series) if p is not None), None)
        mid_close = next((m for _, _, m, _ in reversed(series) if m is not None), None)
        contracts = sum(f.qty for f in fills)
        gross = sum(f.qty * ((up - f.price) if f.side == "bid" else (f.price - up))
                    for f in fills)
        fee = sum(f.fee_gross for f in fills if f.exit)
        rebate = fee * self.p.taker_rebate
        capture = [f.qty * ((f.rec or {}).get("p_fair") - f.price) if f.side == "bid"
                   else f.qty * (f.price - (f.rec or {}).get("p_fair", f.price))
                   for f in fills if (f.rec or {}).get("p_fair") is not None]
        cap_c = None if not contracts or not capture else 100 * sum(capture) / contracts
        marks = {}
        picked = [(f, kpi.valid_marks(self._fill_dict(f))) for f in fills]
        for h in [str(x) for x in kpi.HORIZONS] + ["settle"]:
            pr = [(f.qty, m[h]) for f, m in picked if h in m]
            tot = sum(q for q, _ in pr)
            marks[h] = None if not tot else round(sum(q * m for q, m in pr) / tot, 4)
        k = self.k.get(slug)
        ko = self.k_ours.get(slug)
        end = None if w is None else w.end
        # The last 60 prints inside the window, as K is the 60 before it: `end - 1`, not `end`
        # (2026-12-08, W3-9). A KPI only: nothing trades on it.
        close_ours = self.feed.mean_prints(end - 1) if end is not None else None
        t = self._win_time.pop(slug, {})
        regime = self._win_regime.pop(slug, None)
        vol = self._window_vol(w)
        net = gross - fee + rebate
        row = {
            "slug": slug, "start": None if w is None else w.start, "end": end,
            "up_won": bool(up_won), "k": k, "k_ours": ko,
            "ab_arm": self._win_arm.pop(slug, self._arm),   # stamped at the roll (W7-1)
            "fee_coefficient": None if w is None else w.fee_coefficient,
            "k_err_bp": None if k is None or ko is None else round((ko - k) / k * 1e4, 4),
            "close_ours": close_ours,
            "close_err_bp": None,   # compared with the next window's K by pilot_report
            "p_open": next((p for _, p, _, _ in series if p is not None), None),
            "p_close": p_close, "mid_close": mid_close,
            "contracts": round(contracts, 4),
            "bought": round(sum(f.qty for f in fills if f.side == "bid"), 4),
            "sold": round(sum(f.qty for f in fills if f.side == "ask"), 4),
            "fills": len(fills), "maker_fills": sum(1 for f in fills if not f.exit),
            "taker_fills": sum(1 for f in fills if f.exit),
            "spread_capture_c": None if cap_c is None else round(cap_c, 4),
            "markout_c": marks, "inventory_close": pos,
            "gross_usd": round(gross, 6), "fee_usd": round(fee, 6), "rebate_usd": round(rebate, 6),
            "net_usd": round(net, 6),
            "quote_s": round(t.get("quoting", 0.0), 2),
            "two_sided_s": round(self._win_two.pop(slug, 0.0), 2),
            "paused_s": {k_: round(v, 2) for k_, v in t.items() if k_ != "quoting"},
            "kill_trips": self._win_trips.pop(slug, 0),
            "loss_max_usd": self._win_loss_max.pop(slug, None),
            "loss_cap_share_max": None,
            "regime": None if regime is None else regime.row(vol),
            "stamped": now,
        }
        if row["loss_max_usd"] is not None:
            row["loss_cap_share_max"] = round(row["loss_max_usd"] / self.g.caps.max_loss_usd, 4)
        self._cap_closed.extend(self._win_cap.pop(slug, []))
        return row

    def _window_vol(self, w: Window | None) -> float | None:
        """Realized volatility of the index prints inside the window, bp per root-second."""
        if w is None:
            return None
        prints = getattr(self.feed, "prints", {})
        ps = [prints[s] for s in range(int(w.start), int(w.end) + 1) if s in prints]
        rets = [math.log(b / a) for a, b in zip(ps, ps[1:], strict=False) if a > 0 and b > 0]
        if len(rets) < 10:
            return None
        return round(1e4 * math.sqrt(sum(r * r for r in rets) / len(rets)), 4)

    async def _start_reconcile_activities(self) -> None:
        """Compare the ledger's open positions and last timestamp against the venue's positions
        and recent activities at startup (audit 3.4)."""
        if self.ledger is None:
            return
        check: dict = {"checked": True, "position_mismatches": {}, "unbooked_activities": 0}
        try:
            venue_pos = net_up(await self.c.positions())
        except Exception as e:
            check["positions_error"] = repr(e)[:200]
            venue_pos = None
        if venue_pos is not None:
            ledger_pos = {k: float(v) for k, v in self.ledger.positions().items()}
            diffs = {
                s: {"venue": venue_pos.get(s, 0.0), "ledger": ledger_pos.get(s, 0.0)}
                for s in sorted(set(venue_pos) | set(ledger_pos))
                if abs(venue_pos.get(s, 0.0) - ledger_pos.get(s, 0.0)) > 1e-6
            }
            if diffs:
                check["position_mismatches"] = diffs
                self.log("start_position_mismatch", diffs=diffs)
        rows = self.ledger.rows()
        last_ts = max(
            (float(r["local_ts"]) for r in rows if r.get("local_ts") is not None),
            default=None,
        )
        if callable(getattr(self.c, "activities", None)):
            try:
                acts = await self.c.activities(limit=100)
            except NotImplementedError:
                check["activities_supported"] = False
            except (ApiError, httpx.TransportError, Exception) as e:
                check["activities_error"] = repr(e)[:200]
            else:
                check["activities_supported"] = True
                after = [
                    a for a in (acts or [])
                    if isinstance(a, dict)
                    and (t := _activity_time(a)) is not None
                    and (last_ts is None or t > last_ts)
                ]
                if last_ts is not None and after:
                    check["unbooked_activities"] = len(after)
                    check["sample_activities"] = after[:10]
                    self.log("start_unbooked_activities", n=len(after),
                             last_ledger_ts=last_ts, sample=after[:5])
        self._start_activity_check = check

    def _start_capture(self, pos: dict, oo: list) -> None:
        """The first reconciliation of the run reads positions and open orders; they go into the
        manifest and an event, with no extra venue call (the run's call pattern is unchanged)."""
        self._start_pending = False
        self._start_state = {
            "positions_net_up": pos,
            "open_orders": [{"id": o.get("id"), "slug": o.get("marketSlug")} for o in oo],
            "ledger_expected_cash": None if self.ledger is None else float(
                self.ledger.expected_cash()),
            "activity_check": self._start_activity_check,
        }
        self.log("start_state", positions=pos, open_orders=len(oo),
                 open_order_ids=[o.get("id") for o in oo][:20])
        self._write_manifest(self._start_state)
        self._carryover_settlements(pos)

    def _carryover_settlements(self, pos: dict) -> None:
        """Windows an earlier run left open (Dec 8: a run stopped holding 3 contracts; their
        settlement never reached the ledger, so the dashboard marked them at a stale price).
        A position the venue still holds in a window other than the current one is settled the
        normal way (its payout is still to come, so the cash model expects it). A position only
        the ledger still shows was settled by the venue before this run: the ledger gets the
        settlement, the cash model nothing."""
        cur = self.window.slug if self.window is not None else None
        now = time.time()
        for slug, q in pos.items():
            if slug != cur and abs(q) > 1e-9 and slug not in self.settle_due:
                self.settle_pos[slug] = q
                self.settle_due[slug] = now
                self.log("carryover_position", slug=slug, position=q, source="venue")
        if self.ledger is None:
            return
        for slug, q in self.ledger.positions().items():
            if slug == cur or slug in pos or slug in self.settle_due:
                continue
            self.settle_pos[slug] = float(q)
            self.settle_due[slug] = now
            self._ledger_only_settle.add(slug)
            self.log("carryover_position", slug=slug, position=float(q), source="ledger")

    def _write_manifest(self, start: dict | None) -> None:
        if self.capture is None:
            return
        info = self.run_info
        self.capture.write_json(f"manifest_{self.run_id}.json", {
            "run_id": self.run_id, "started": self.started,
            "started_utc": datetime.fromtimestamp(self.started, UTC).isoformat(),
            "identity": info.get("identity"), "config": info.get("config"),
            "doc_check_skipped": info.get("doc_check_skipped"),
            "data_root": info.get("data_root"), "environment": self.environment,
            "convention": self.conv, "guard_caps": info.get("guard"),
            "params": asdict(self.p),
            "start": {"cash": self.cash0, "clock_offset_ms": self.clock_offset_ms,
                      "clock_err_ms": self.clock_err_ms,
                      "activity_check": self._start_activity_check, **(start or {}),
                      "positions_read": start is not None},
            "venue_checks_pending": not (self.gtd_checked and self.conv_checked),
            "capture_streams": "events, raw/venue, raw/private, fills, shadow, decisions, "
                               "kpi, model, competition, regime, hot, features in fills/shadow",
        })

    def _summary(self, error: str | None) -> dict:
        wins = self._windows_out
        return {
            "run_id": self.run_id, "started": self.started, "ended": time.time(),
            "exit_reason": self.exit_reason, "error": error, "stats": dict(self.stats),
            "attempts": self.attempts, "cash_start": self.cash0, "cash_end": self.cash,
            "venue_delta_usd": None if self.cash is None or self.cash0 is None
            else round(self.cash - self.cash0, 6),
            "app_window_net_usd": round(sum(w["net_usd"] for w in wins), 6),
            "ledger_cash_status": self._ledger_status,
            "ledger_cash_diff": self._ledger_diff,
            "windows_settled": len(wins), "fills": len(self._all_fills),
            "contracts": round(sum(f.qty for f in self._all_fills), 4),
            "checks": self.checks, "shutdown_open_orders": self.shutdown_open,
            "shadow_fills": len(self.shadow.fills), "kpis": self._kpi_last,
            "capture": self._capture_status(),
        }

    def _capture_status(self) -> dict | None:
        if self.capture is None:
            return None
        return {"failed": self.capture.failed, "dropped": self.capture.dropped,
                "records": dict(self.capture.records)}

    async def _shutdown(self, tasks: list, error: str | None) -> None:
        """Every exit path: cancel all, reconcile final fills, check that nothing is left,
        stop the streams, and write the summary. Nothing here may raise past the caller's exit.
        The summary is written in a finally: a CancelledError (Ctrl-C) raised by any await in
        the steps skips their `except Exception`, and run 66676 lost its summary that way. The
        cancellation still propagates after the summary is written."""
        try:
            await self._shutdown_steps(tasks, error)
        finally:
            self._write_summary(error)

    def _write_summary(self, error: str | None) -> None:
        if self.capture is not None:
            try:
                self.capture.flush()
                self.capture.write_json(f"summary_{self.run_id}.json", self._summary(error))
            except Exception as e:
                print(f"SUMMARY NOT WRITTEN: {e!r} (the event log is in {self.capture.root})",
                      file=sys.stderr, flush=True)

    async def _shutdown_steps(self, tasks: list, error: str | None) -> None:
        orderly = str(self.exit_reason or "").startswith(ORDERLY_STOPS)
        # A wind-down that completed has nothing to flatten, and never flattens (explicit: it
        # counts as orderly, so the flag alone would say yes). Neither does a wind-down stopped
        # early by STOP, Ctrl-C or the duration (2026-12-08, W5-3): the operator chose to hold
        # the position to settlement. The FLATTEN button still works (`_tick`).
        if (self.flatten_on_stop and orderly and self.exit_reason != WIND_DOWN_DONE
                and not self.wind_down and self.window is not None):
            try:
                await asyncio.wait_for(self._flatten(self.window, f"on stop: {self.exit_reason}"),
                                       timeout=2 * self.p.reconcile_deadline_s)
            except Exception as e:
                self._log_safely("flatten", why="on stop", ok=False,
                                 refused=f"failed: {type(e).__name__}")
            else:
                await self._await_flatten_exit(self.window)
        for slug in {o.slug for o in self.orders.values()} | (
                {self.window.slug} if self.window else set()):
            try:
                ids = await self.c.cancel_all([slug])
                ack_t = time.time()
                for oid in ids or []:
                    if (o := self.orders.get(oid)) is not None:
                        o.cancel_acked = ack_t
                self._log_safely("cancel_all", slug=slug, why="shutdown", n=len(ids))
            except Exception as e:
                log.error("CANCEL-ALL FAILED on shutdown for %s: %r; cancel manually", slug, e)
                print(f"CANCEL-ALL FAILED on shutdown for {slug}: {e!r}; cancel manually",
                      file=sys.stderr, flush=True)
                self._log_safely("cancel_all_failed", slug=slug, error=repr(e))
        if self.window is not None:
            try:
                await asyncio.wait_for(
                    self._reconcile(self.window, time.time(), force_positions=True),
                    timeout=self.p.reconcile_deadline_s,
                )
            except Exception as e:
                self._log_safely("shutdown_reconcile_failed", error=repr(e)[:300])
        try:
            left = await self.c.open_orders(None)
            if left:
                ids = await self.c.cancel_all([])
                self._log_safely("cancel_all", slug="*", why="shutdown retry", n=len(ids))
                left = await self.c.open_orders(None)
            self.shutdown_open = len(left)
            if left:
                left_ids = [o.get("id") for o in left][:20]
                print(f"WARNING: {len(left)} venue order(s) still open after shutdown: {left_ids}",
                      file=sys.stderr, flush=True)
                self._log_safely("open_after_shutdown", n=len(left), order_ids=left_ids)
        except Exception as e:
            self.shutdown_open = None
            print(f"could not list open orders after shutdown: {e!r}", file=sys.stderr, flush=True)
        if self._clock_task is not None:
            self._clock_task.cancel()
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        with contextlib.suppress(Exception):
            self.cash = usd_cash(await self.c.balances())
            self._ledger_record_balance(time.time(), self.cash)
        with contextlib.suppress(Exception):
            self._rolling_kpi(time.time(), "stop")
        self._log_safely("stop", cash=self.cash, stats=dict(self.stats),
                         exit_reason=self.exit_reason)

    # ---- dashboard -------------------------------------------------------------------------
    def _rule_change_view(self) -> dict | None:
        """The latched rule pause (kill switch 4) as JSON data, or None if nothing is latched.
        `baseline_regime_id` is the approved rules; `live_regime_id` (= `latest_regime_id`) is
        the rules of the latest window, the ones an approval would adopt."""
        mon = self.rule_monitor
        prods = mon.paused_products()
        if not prods:
            return None
        prod = self._product if self._product in prods else prods[0]
        st = mon.state(prod)
        ev = st.pending_event if st is not None else None
        latest = self._last_rule_market
        live = None
        if latest:
            live = snapshot_regime_id(extract_rule_snapshot(latest, venue=mon.venue))
        return {
            "product": prod,
            "venue": mon.venue,
            "slug": ev.slug if ev is not None else None,
            "window_start": ev.window_start if ev is not None else None,
            "diff": {k: list(v) for k, v in ev.diff.items()} if ev is not None else {},
            "old_regime_id": ev.old_regime_id if ev is not None else None,
            "new_regime_id": ev.new_regime_id if ev is not None else None,
            "detected_at": ev.detected_at if ev is not None else None,
            "baseline_regime_id": st.regime_id if st is not None else None,
            "latest_slug": latest.get("slug") if latest else None,
            "latest_regime_id": live,
            "live_regime_id": live,
        }

    def _recon_frozen_view(self) -> dict | bool:
        """False when quoting is not frozen by kill switch 9, else the reason and mismatch."""
        sw = self.switches.get(K9)
        if sw.state != "latched":
            return False
        return {"reason": sw.reason, "since": sw.since, **(self.recon_mismatch or {})}

    def snapshot(self) -> dict:
        now = time.time()
        w = self.window
        d = self.decision
        b = self.books.get(w.slug) if w else None
        k = self.k.get(w.slug) if w else None
        i_hat = self.feed.i_hat()
        q = self.q.get(w.slug, 0.0) if w else 0.0
        mark = b.mid if b and b.mid is not None else None
        pos_val = 0.0 if mark is None else (q * mark if q > 0 else -q * (1 - mark))
        pnl = None if self.cash is None or self.cash0 is None else self.cash - self.cash0 + pos_val
        marks = [f.markout_c for f in self.fills if f.markout_c is not None]
        try:
            loss_used = self.g.loss_used()
        except GuardError:
            loss_used = None
        exch = {n: {"ok": bool(lb.synced and lb.connected), "updates": lb.updates}
                for n, lb in self.feed.books.items()}
        halts = self.switches.halt_reasons()
        kill = self.switches.as_dict(lambda n: not n.startswith("calendar_"))
        blackouts = self.switches.as_dict(lambda n: n.startswith("calendar_"))
        paused = self.risk.paused(now)
        ratio, cur, base = self._ack_view
        c = self.cashm.last
        try:   # the Portfolio panel: balance, marks and ledger P&L; a failure must not break this
            open_q = open_positions(self.q, self._past_windows, self.settle_due)
            hist = getattr(self.books, "mids", {})
            pf_mids = {s: (bk.mid if (bk := self.books.get(s)) is not None else None)
                       for s in open_q}
            pf_last = {s: m for s in open_q
                       if (m := last_known_mid(hist.get(s, ()))) is not None}
            pf_pnl = None
            if self.ledger is not None:
                pf_cache = getattr(self, "_pnl_cache", None)
                if pf_cache is None:
                    pf_cache = self._pnl_cache = PnlCache()
                key = (str(self.ledger.path), self.ledger.path.stat().st_size)
                pf_pnl = pf_cache.get(key, lambda: ledger_pnl(self.ledger.rows()))
            pf = portfolio(self.cash, open_q, pf_mids, pf_last, ledger=pf_pnl)
            # Session P&L marks every open position, not just the current window's: a window that
            # ended but has not settled still holds a position (and, for a short, $1 margin per
            # contract out of cash); leaving it out showed a short's margin as a loss (Dec 8).
            if self.cash is not None and self.cash0 is not None:
                val = 0.0
                for s_, q_ in open_q.items():
                    m_ = pf_mids.get(s_)
                    m_ = pf_last.get(s_) if m_ is None else m_
                    if m_ is not None:
                        val += mark_value(q_, m_)
                pnl = self.cash - self.cash0 + val
        except Exception as e:
            pf = {"error": f"{type(e).__name__}: {e}"}
        return {
            "now": now, "uptime_s": round(now - self.started),
            "window": None if w is None else {"slug": w.slug, "start": w.start, "end": w.end,
                                              "left_s": round(w.end - now, 1),
                                              "state": self.books.state.get(w.slug)},
            "k": k, "k_ours": self.k_ours.get(w.slug) if w else None, "index": i_hat,
            "dist_bp": None if k is None or i_hat is None else (i_hat - k) / k * 1e4,
            "sigma_bp": self.feed.sigma(self.p.sigma_floor_bp, self.p.sigma_cap_bp) * 1e4
            if self.feed.var_ewma else None,
            "s_e_bp": self.feed.s_e_bp(),
            "fair": d.fair.p if d.fair else None, "model": d.fair.p_model if d.fair else None,
            "delta_c_per_bp": d.fair.delta_c_per_bp if d.fair else None,
            "h": d.h, "r": d.r, "reason": d.reason,
            "halt": "; ".join(halts) if halts else None,
            "bid": b.bid if b else None, "ask": b.ask if b else None,
            "quotes": [{"side": o.side, "price": o.price, "qty": o.leaves, "exit": o.exit,
                        "age_s": round(now - o.t, 1),
                        "cancelling": o.cancel_acked is not None or o.cancel_failed is not None}
                       for o in self.orders.values()],
            "position": q, "cash": self.cash, "cash0": self.cash0, "pnl": pnl,
            "portfolio": pf,
            "flatten": self.flatten_result, "flatten_on_stop": self.flatten_on_stop,
            "loss_used": loss_used, "loss_cap": self.g.caps.max_loss_usd,
            "window_loss": None if w is None else round(self.window_loss(w.slug), 4),
            "loss_limits": {"window": self.p.l_w_usd, "day": self.p.l_d_usd},
            "paused": paused, "manual_pause": self.manual_pause,
            "wind_down": self.wind_down,
            "wind_down_status": (None if not self.wind_down else
                                 self._wind_down_wait() or "stopping: nothing open"),
            "rule_paused": self.rule_monitor.is_paused(self._product),
            "rule_change": self._rule_change_view(),
            "markout_avg_c": sum(marks[-20:]) / len(marks[-20:]) if marks else None,
            # the run's last 300, scrollable; slim rows (no fill record) to keep the poll small
            "fills": [{"t": f.t, "slug": f.slug, "side": f.side, "price": f.price, "qty": f.qty,
                       "exit": f.exit, "markout_c": f.markout_c}
                      for f in list(self.fills)[-300:]],
            "results": list(self.results),   # every settled window this run (deque keeps 300)
            "events": list(self.recent)[-40:],
            "stats": dict(self.stats),
            "kill_switches": [
                {"name": n, "state": v["state"], "detail": v["reason"],
                 "tripped": v["state"] != "armed", "halts": v["halts"], "since": v["since"]}
                for n, v in kill.items()],
            "breakers": [{"name": "risk_pause", "state": "paused" if paused else "armed",
                          "detail": paused or "", "tripped": paused is not None}],
            "blackouts": blackouts,
            "recon_frozen": self._recon_frozen_view(),
            "cash_expected": None if c is None else round(c.expected, 4),
            "cash_diff": None if c is None else round(c.diff, 4),
            "cash_status": None if c is None else c.status,
            "ledger_cash_diff": None if self._ledger_diff is None else round(self._ledger_diff, 4),
            "ledger_cash_status": self._ledger_status,
            "clock_offset_ms": self.clock_offset_ms, "clock_err_ms": self.clock_err_ms,
            "ack_ratio": None if ratio is None else round(ratio, 3),
            "ack_median_ms": None if cur is None else round(cur, 1),
            "ack_baseline_ms": None if base is None else round(base, 1),
            "rate_headroom": self._headroom,
            "rate_stats": self._rate_stats(),
            "throttle": self.switches.active(K8_THROTTLE),
            "widen": self.p.ack_widen_factor if self.switches.active(K7_WIDEN) else 1.0,
            "exit_hold": self._exit_hold,
            "order_window": self.risk.order_counts(now),
            "ack_ms_p50": _q(self.ack_ms, 0.5), "lag_ms_p95": _q(self.lag_ms, 0.95),
            "exchanges": exch, "convention": self.conv, "gtd": self.gtd_on,
            "checks": self.checks[-4:],
            "hist": list(self.hist)[-1200:],
            "kpis": self._kpi_last, "capture": self._capture_status(),
        }


SPOT_MOVE_BP = 0.5    # a Coinbase spot move this large within 1 s starts a requote clock


def _activity_time(a: dict) -> float | None:
    for k in ("createTime", "transactTime", "updatedAt", "createdAt", "timestamp",
              "time", "ts", "local_ts", "tradeTime"):
        if k in a and (t := parse_time(a[k])) is not None:
            return t
    return None


def _coarse(reason: str) -> str:
    """A decision reason without its numbers, for time-by-reason grouping."""
    return reason.split(":")[0].split(" (")[0].strip() or "other"


def _imbalance(b) -> float | None:
    """Top-five bid share of displayed size: +1 all bids, -1 all asks."""
    if b is None:
        return None
    sb = sum(q for _, q in b.bids)
    sa = sum(q for _, q in b.asks)
    return None if sb + sa <= 0 else round((sb - sa) / (sb + sa), 4)


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _venue_times(r) -> dict:
    """Timestamp fields of a venue response (names are VERIFY; the raw log has all of it)."""
    if not isinstance(r, dict):
        return {}
    return {k: v for k, v in r.items() if isinstance(k, str)
            and ("time" in k.lower() or "date" in k.lower())}


def _delta_ms(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else round((b - a) * 1000, 3)


def _wire_split(total_ms: float) -> tuple[float, float]:
    """(venue wire ms, our own wait ms) for a call timed at `total_ms`. Kill switch 7 and the
    ack stats judge the venue, so they use the wire time the client recorded for its last
    request (`WIRE_MS`), not the rate limiter's queueing (Dec 7 live: 253 ms p95 timed, ~68 ms
    on the wire). A client that records none (paper) counts the whole call as wire time."""
    wire = WIRE_MS.get()
    if wire is None or wire > total_ms:
        return total_ms, 0.0
    return wire, total_ms - wire


def _num(v) -> float | None:
    """A number, a numeric string, or a venue money object {"value": "46616.35", ...}."""
    if isinstance(v, dict):
        v = v.get("value")
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _qty_key(x: float) -> str:
    """Contracts or a cumulative quantity as a deterministic decimal string (normalized, no
    exponent), for replay-safe ledger ids."""
    return format(Decimal(repr(round(float(x), 6) + 0.0)).normalize(), "f")


def _q(xs, p: float) -> float | None:
    v = sorted(xs)
    return round(v[min(len(v) - 1, math.floor(p * len(v)))], 1) if v else None
