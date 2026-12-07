"""The live maker's event loop (plan sections 5 and 7.7), under the $10 guard.

Every `loop_interval_s`: find the live window (by slug: the open listing is cached),
reconcile orders and positions with the venue (fills are inferred from our own orders
leaving the book, checked against the position), poll the stamped K, score markouts,
settle finished windows, run the kill switches and calendar blackouts, then decide and act:
cancel first, then place, post-only, one level a side. Taker orders are only exits from the
exit manager (7.5).

Quoting needs every input fresh and every rule passed; anything else cancels the window's
quotes. A halt (a tripped kill switch or a blackout) cancels everything and stops quoting
until it clears; a latched one (kill switches 9 and 11) stops until `reset_recon_freeze()` or
`reset_balance_halt()`. The guard checks every order. Ctrl-C, the kill file, the dashboard's
STOP button or an unknown order state end the run, and every exit path cancels all.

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
    open_positions,
    portfolio,
)
from strategy.live.quoter import (
    Want,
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
from venues.pm_us.client import WIRE_MS, ApiError, OrderStateUnknown
from venues.pm_us.markets import Window, window_at
from venues.pm_us.orders import Quote, intent_for, order_request, venue_price, worst_case_cost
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
K11 = "k11_balance"                # latched until reset_balance_halt()
K12 = "k12_clock"                  # NTP offset above clock_max_ms, or reading older than max age
K14_WINDOW = "k14_window_loss"     # window worst-case loss at l_w_usd: stops the window

K14_DAY = "k14_day_loss"           # daily loss at l_d_usd: stops the trading day (17:00 ET)
K_LEDGER = "ledger_write"          # a ledger write failed: latched until reset_ledger_halt()
CALENDAR = ("calendar_maintenance", "calendar_macro", "calendar_next_window")
TERMINAL_STATES = ("FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED")
# Orders taken off tracking stay known this long, so a fill reported after the drop (a private
# frame that trails a cancel, as on Dec 7 live run 3) is still booked.
DROPPED_KEEP_S = 30.0
# Exit reasons after which `--flatten-on-stop` may flatten: the operator's or the clock's, never
# a crash, a capture failure, an unknown order state, a failed venue check or the kill file.
# The kill file is the emergency stop: it never trades.
ORDERLY_STOPS = ("interrupted (Ctrl-C)", "stop requested (dashboard)", "duration reached")
RECON_READS = 3      # reads per reconcile before a gap or balance change is acted on (B4, B6)
SETTLE_RETRY_MAX_S = 240.0   # a failing settlement lookup backs off up to this (B7)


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
        self.cashm = CashModel(p.balance_tol_usd, p.balance_lag_s, p.balance_reserves_resting)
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
        # fill id -> (cash flow booked, quantity): a bust reverses exactly what its fill booked
        self._fill_flows: dict[str, tuple[float, float]] = {}
        self._last_fill_t: dict[tuple[str, str], float] = {}   # (slug, side) -> last maker fill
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
        self.subscribed: set[str] = set()
        self.k: dict[str, float] = {}
        self.k_ours: dict[str, float] = {}
        self._k_poll: dict[str, tuple[float, int]] = {}
        self.orders: dict[str, Order] = {}
        self.cancelled: set[str] = set()
        self.last_px: dict[str, float] = {}
        self.q: dict[str, float] = {}
        self.settle_pos: dict[str, float] = {}
        self.cash: float | None = None
        self.cash0: float | None = None
        self.fills: deque[Fill] = deque(maxlen=500)
        self.window_fills: dict[str, list[Fill]] = defaultdict(list)
        self.settle_due: dict[str, float] = {}
        self.results: deque[dict] = deque(maxlen=50)
        self.decision = Decision(reason="starting")
        self.hist: deque[dict] = deque(maxlen=3000)
        self.recent: deque[dict] = deque(maxlen=60)
        self.ack_ms: deque[float] = deque(maxlen=200)
        self.ack_t: deque[float] = deque(maxlen=200)
        self.lag_ms: deque[float] = deque(maxlen=200)
        self.manual_pause = False
        self.cancel_request = False
        self.stop_request = False
        # Operator flatten (dashboard FLATTEN; `--flatten-on-stop` at an orderly stop): one
        # taker order at the touch closes the window's position, then quoting stays paused.
        self.flatten_request = False
        self.flatten_on_stop = False
        self.flatten_result: dict | None = None
        self._last_reconcile = -math.inf
        self._last_pos_reconcile = -math.inf
        self._last_balance = -math.inf
        self._last_place_t: dict[tuple[str, str], float] = {}
        self._last_hist = 0.0
        self.started = time.time()
        self.stats = {"loops": 0, "placed": 0, "canceled": 0, "rejected": 0, "guard_blocked": 0,
                      "fills": 0, "exits": 0, "watchdog": 0, "mismatches": 0,
                      "refreshed": 0, "expired": 0, "venue_canceled": 0,
                      "throttled": 0, "rule_changes": 0, "postonly_rejected": 0,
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
        self._dropped: dict[str, tuple[Order, float]] = {}   # see DROPPED_KEEP_S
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
        if w is None or now >= w.end:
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
            if nw is not None and nw.start <= now < nw.end and (w is None or nw.slug != w.slug):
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
                if w is not None:
                    # the old window's fills before the roll: settlement and cash depend on them
                    await self._reconcile(w, now, force_positions=True)
                    await self._cancel_all(w.slug, "window rolled")
                    self._book_p_model.pop(w.slug, None)
                    self.settle_due[w.slug] = w.end + 20
                    self.settle_pos[w.slug] = self.q.get(w.slug, 0.0)
                    self._unsub_at[w.slug] = w.end + 120.0   # after the 60 s markouts
                    self._past_windows[w.slug] = w
                    self._rolling_kpi(now, f"window rolled ({w.slug})")
                self.window = nw
                if self.base_p.ab:
                    self._arm, self.p = self.base_p.arm(nw.start)
                    tox = ToxicityPull(self.p)
                    tox._moves = self.tox._moves
                    self.tox = tox
                    self.risk.p = self.p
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

    async def _k(self, w: Window, now: float) -> None:
        if w.slug not in self.k_ours:
            ko = self.feed.mean_prints(w.start - 1)
            if ko is not None:
                self.k_ours[w.slug] = ko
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
        priv_n = sum(len(v) for v in self._priv_seen.values())
        urgent, self._urgent_reconcile = self._urgent_reconcile, False
        settled = False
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
            if not settled:
                self._urgent_reconcile = self._urgent_reconcile or urgent
                if abs(rc.inferred) > 1e-9:
                    self.q[w.slug] = rc.q_old + rc.inferred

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
        oo = await self.c.open_orders([w.slug])
        rc.oo, rc.orphans, rc.pos, rc.gap, rc.bal, rc.check = oo, [], None, 0.0, None, None
        open_by_id = {o["id"]: o for o in oo}
        self._late_fills(w.slug, now, rc)
        for oid, o in list(self.orders.items()):
            if o.slug != w.slug:
                continue
            v = open_by_id.get(oid)
            if v is None:   # left the book, cancel-acked, or open listing lagged
                if oid in self.cancelled:
                    self._drop(o, now)
                    rc.changed = True
                    continue
                got = await self._gone(o, now)
                if oid not in self.orders or abs(got) > 1e-9:
                    rc.changed = True
                rc.inferred += got
                continue
            leaves = float(v.get("leavesQuantity", v.get("quantity", o.leaves)))
            if abs(leaves - o.leaves) > 1e-9:
                rc.changed = True
                if leaves < o.leaves:
                    rc.inferred += self._on_fill(o, o.leaves - leaves, now)
                else:   # kill switch 10: the venue took fill quantity back
                    rc.inferred += self._on_bust(o, leaves - o.leaves, now)
                o.leaves = leaves
            if fresh:
                got = await self._lookup_open(o, now)
                rc.inferred += got
                rc.changed = rc.changed or abs(got) > 1e-9
        # kill switch 9: an open order this run did not place (a crash leftover, a manual order)
        rc.orphans = [i for i in open_by_id if i not in self.orders and i not in self.cancelled]
        if (force_positions or rc.changed or self.cash is None
                or now - self._last_pos_reconcile >= self.p.reconcile_positions_s):
            rc.pos = net_up(await self.c.positions())
            self._last_pos_reconcile = now
            rc.gap = rc.pos.get(w.slug, 0.0) - (rc.q_old + rc.inferred)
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
        if rc.pos is not None:
            if self._start_pending:
                self._start_capture(rc.pos, rc.oo)
            if abs(rc.gap) > 1e-6:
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
                # The ghost stands for every unseen fill in this window: a late private report
                # on a dropped order must not book the same contracts a second time.
                self._dropped = {k: v for k, v in self._dropped.items() if v[0].slug != w.slug}
            self.q = rc.pos
        if rc.orphans:
            self._freeze(now, f"{len(rc.orphans)} open order(s) this run did not place",
                         {"slug": w.slug, "order_ids": rc.orphans[:10]})
        if rc.bal is not None:
            self.cash = rc.bal
            if self.cash0 is None:
                self.cash0 = rc.bal
            self._ensure_anchor(now, rc.bal)
            self._balance_check(now, rc.bal, rc.reserved)
            self._ledger_balance(now, rc.bal, rc.reserved)
        self.g.sync(self.cash if self.cash is not None else 0.0, rc.oo, self.q)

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
        can list an order that filled just before the cancel landed: Dec 7 live run 3)."""
        for oid, (o, t0) in list(self._dropped.items()):
            if now - t0 > DROPPED_KEEP_S:
                del self._dropped[oid]
                continue
            if o.slug != slug:
                continue
            pcum = self._priv_cum(oid)
            if pcum is None or pcum <= o.qty - o.leaves + 1e-9:
                continue
            self.log("late_fill", id=oid, side=o.side, price=o.price, cum=pcum,
                     booked=round(o.qty - o.leaves, 6))
            got = self._book_delta(o, pcum - (o.qty - o.leaves), now)
            o.leaves = max(0.0, o.qty - pcum)
            rc.inferred += got
            rc.changed = True

    async def _gone(self, o: Order, now: float) -> float:
        """An order left the book without our cancel (or after our cancel ack), or the listing
        lagged. Only cumQuantity counts: non-terminal orders stay tracked; terminal orders move
        to `cancelled` and book any cumulative fill delta."""
        try:
            v = await self.c.order(o.id)
        except (ApiError, httpx.TransportError) as e:
            v = {}
            self.log("order_lookup_failed", id=o.id,
                     status=e.status if isinstance(e, ApiError) else None)
        cum = _num(v.get("cumQuantity"))
        if cum is None:
            # The lookup 404s right after a cancel (Dec 7). A private frame's cumQuantity is the
            # venue's own execution report: use it before assuming anything.
            cum = self._priv_cum(o.id)
        if cum is None:
            self._drop(o, now)
            if o.cancel_acked is not None:
                return 0.0
            got = self._on_fill(o, o.leaves, now) if o.leaves > 1e-9 else 0.0
            o.leaves = 0.0   # the kept record must show what is booked (_late_fills)
            return got
        state = str(v.get("state") or "")
        new = cum - (o.qty - o.leaves)
        if state and not state.endswith(TERMINAL_STATES):
            booked = self._book_delta(o, new, now)
            o.leaves = max(0.0, o.qty - cum)
            if o.leaves > 1e-9:
                return booked
            self._drop(o, now)
            return booked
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
        if str(v.get("state") or "").endswith(TERMINAL_STATES):
            self._drop(o, now)
        return booked

    def _taker_fee_delta(self, o: Order, q0: float, q1: float) -> Decimal:
        """Cumulative per-order taker fee share between filled quantities q0 and q1 (M12)."""
        theta = f"{self.p.api_taker_theta}"
        px = f"{o.price}"
        return us_taker_fee(theta, _qty_key(q1), px) - us_taker_fee(theta, _qty_key(q0), px)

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
        intent = o.intent or intent_for(o.side, self.q.get(o.slug, 0.0))
        # by position, not intent: the venue nets opposite positions (position_flow)
        cash = position_flow(self.q.get(o.slug, 0.0), o.side, o.price, qty)
        flow = cash
        self._fill_flows[fid] = (flow, qty)
        if not o.exit and not o.ghost:
            self._last_fill_t[(o.slug, o.side)] = now
        fee_gross = float(self._taker_fee_delta(o, before, cum)) if o.exit else 0.0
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
        self._ledger_fill(o, qty, now, intent, cum)
        self._write("fills", f.rec, sync=True)
        return qty if o.side == "bid" else -qty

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
        gross_d = self._taker_fee_delta(o, after, before) if o.exit else Decimal(0)
        fee_gross = float(gross_d)
        net_fee = fee_gross * (1.0 - self.p.taker_rebate) if o.exit else 0.0
        booked = self._fill_flows.get(f"{o.id}:{_qty_key(before)}")
        if booked is not None and booked[1] > 1e-12:
            fill_cash = booked[0] * min(qty, booked[1]) / booked[1]
        else:   # not booked in this run: assume it opened a position
            fill_cash = position_flow(0.0, o.side, o.price, qty)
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
        return -qty if o.side == "bid" else qty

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

    def _balance_check(self, now: float, bal: float, reserved: float) -> None:
        c = self.cashm.check(now, bal, reserved, self._awaiting_settlement())
        if c.status != self._bal_status:
            self._bal_status = c.status
            if c.status == "pending":
                self.log("balance_pending", diff=round(c.diff, 4), tol=round(c.tol, 4))
        if c.status == "unexplained":     # kill switch 11
            self._latch(K11, now, f"unexplained balance change {c.diff:+.2f} USD "
                                  f"(tolerance {c.tol:.2f})")

    # ---- ledger (plan 7.8) -----------------------------------------------------------------
    def _window_of(self, slug: str) -> Window | None:
        for w in (self.window, self.next_window):
            if w is not None and w.slug == slug:
                return w
        return self._past_windows.get(slug)

    def _ledger_fill(self, o: Order, qty: float, now: float, intent: str, cum: float) -> None:
        """Record one booked fill. The venue fill id is the order id and the cumulative filled
        quantity after this fill, so a replayed reconcile is a no-op. A ghost (kill switch 9)
        gets `ghost:<slug>:<ns>` and is booked as a maker fill, since it sits at our last quote
        price; its state says the liquidity was assumed."""
        if self.ledger is None:
            return
        theta = self.p.api_taker_theta
        w = self._window_of(o.slug)
        fv = self.decision.fair
        state = {
            "q_before": self.q.get(o.slug, 0.0), "p_quote": o.p_at_quote,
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
            liquidity = "taker" if o.exit else "maker"
            if o.exit:
                # the ledger rounds the fee per order; this fill's share, then the rebate on it
                gross = self._taker_fee_delta(o, cum - qty, cum)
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
                    if f.t_src not in ("estimated", "ghost") and (
                        reason := self.risk.on_markout(now, c)
                    ):
                        self.log("breaker", why=reason)

    def _awaiting_settlement(self) -> list[float]:
        """Net positions of ended windows whose settlement is not booked yet (kill switch 11
        accepts their payout as a posting lag)."""
        return [self.settle_pos.get(s, self.q.get(s, 0.0)) for s in self.settle_due]

    async def _settlements(self, now: float) -> None:
        await self._retire_subscriptions(now)
        mids = getattr(self.books, "mids", None)
        if mids is not None:
            for slug, retire_t in list(self._retire_mids.items()):
                if now >= retire_t:
                    mids.pop(slug, None)
                    self._book_p_model.pop(slug, None)
                    self._retire_mids.pop(slug, None)
        for slug, due in list(self.settle_due.items()):
            if now < due:
                continue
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
            res = {"slug": slug, "up_won": row["up_won"], "fills": n, "pnl": round(pnl, 4)}
            self.results.append(res)
            self.log("window_result", **res)
            for sf in self.shadow.settle(slug, row["up_won"]):
                self._write_mark("shadow", sf["sid"], "settle", sf["marks"]["settle"], up,
                                 now - sf["t"])
            wrow = self._window_row(slug, now, row["up_won"], fills, pos)
            self._windows_out.append(wrow)
            self._write("kpi", {"kind": "window", **wrow}, sync=True)
            self._rolling_kpi(now, f"window settled {slug}")
            w = self._window_of(slug)
            self._retire_mids[slug] = (w.end if w is not None else now) + 120.0
            if reason := self.risk.on_window(now, pnl if n else None):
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
        realized = sum(f.cash for f in self.window_fills.get(slug, []))
        resting = sum(worst_case_cost(o.intent, venue_price(o.intent, o.price, self.conv),
                                      o.leaves, self.conv)
                      for o in self.orders.values()
                      if o.slug == slug and not o.exit and o.intent)
        return max(0.0, -realized) + resting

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
        k = self.k.get(w.slug)
        if k is None:
            return Decision(reason="K not stamped yet")
        ko = self.k_ours.get(w.slug)
        if ko is not None and abs(ko - k) / k * 1e4 > p.k_match_bp:
            return Decision(reason=f"K mismatch ({(ko - k) / k * 1e4:+.2f} bp)")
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
        ext = self._exit(q, fv_base.p, h, book, own, now)
        reason = no_quote_reason(p, now=now, start=w.start, end=w.end, p_fair=fv.p, mid=book.mid,
                                 delta_c_per_bp=fv.delta_c_per_bp, sigma_bp=sigma_bp, h=h,
                                 nowcast_ok=nowcast_ok,
                                 resting=any(o.slug == w.slug and not o.exit and not o.ghost
                                             and o.cancel_acked is None
                                             for o in self.orders.values()))
        if reason:
            return Decision(reason=reason, fair=fv, h=h, r=reservation(fv.p, q, h, p.q_max),
                            exit=ext)
        if tox_why := self.tox.reason(now, self._spot_move(now, 1.0)):
            return Decision(reason=tox_why, fair=fv, h=h, r=reservation(fv.p, q, h, p.q_max),
                            exit=ext)
        wants, r = target_quotes(p, fv.p, h, q, book, own, w.tick)
        if self.conv not in ("yes", "no"):   # short intents need the verified convention
            wants = [x for x in wants if not ((x.side == "ask" and q <= 0)
                                              or (x.side == "bid" and q < 0))]
        rb = sum(own["bid"].values())
        ra = sum(own["ask"].values())
        blocked = self.risk.blocked_sides(q, fv.p, fv.delta_c_per_bp, resting_bid=rb,
                                          resting_ask=ra, size=p.size)
        wants = [x for x in wants if x.side not in blocked]
        if p.fill_pause_s > 0:
            for side in ("bid", "ask"):
                t_f = self._last_fill_t.get((w.slug, side))
                if t_f is not None and now - t_f < p.fill_pause_s:
                    blocked[side] = f"filled {now - t_f:.1f} s ago"
            wants = [x for x in wants if x.side not in blocked]
        why = "; ".join(f"{s} blocked: {r_}" for s, r_ in blocked.items()) or None
        return Decision(wants=wants, exit=ext, reason=why, fair=fv, h=h, r=r,
                        throttle=self.switches.active(K8_THROTTLE))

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

    def _exit(self, q: float, p_fair: float, h: float, book, own: dict, now: float) -> Exit | None:
        """Exit decision with the stale-book guard: the book's age is measured against the
        time of the spot nowcast the fair value uses."""
        p = self.p
        fair_t = self.feed.now_t if self.feed.now_t is not None else now
        age = max(0.0, fair_t - book.recv)
        if abs(q) > 1e-9 and age > p.exit_book_max_age_s:
            self._exit_hold = f"venue book {age:.2f} s behind the fair input"
        return exit_decision(
            q, p_fair, h, p.q_max, book.best_excluding("bid", own["bid"]),
            book.best_excluding("ask", own["ask"]), p.api_taker_theta, p.taker_rebate,
            buffer=p.exit_buffer, min_qty=p.exit_min_qty, fee_unrebated=p.exit_fee_unrebated,
            book_age_s=age, max_book_age_s=p.exit_book_max_age_s)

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
            if o.cancel_acked is not None and now - o.cancel_acked >= self.p.cancel_retry_s:
                o.cancel_acked = None
            if o.cancel_acked is not None or o.cancel_failed is not None:
                settling.add(o.side)
                continue
            if o.exit:
                if now - o.t >= self.p.exit_cancel_after_s:
                    await self._cancel(oid, "exit remainder")
                    if o.cancel_acked is not None or o.cancel_failed is not None:
                        settling.add(o.side)
                continue
            want = wanted.get(o.side)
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
        for side, want in wanted.items():
            if side in keep or side in settling:
                continue
            if cooldown_s > 0.0:
                last_t = self._last_place_t.get((w.slug, side))
                if last_t is not None and now - last_t < cooldown_s:
                    self.stats["throttled"] += 1
                    continue
            await self._place(w, want, d.fair.p)

    def _is_postonly_reject(self, req: dict, e: ApiError) -> bool:
        """A post-only create refused for crossing the book: a 4xx with the venue's crossing
        text. Auth, rate-limit and server errors are genuine errors, never this."""
        return (bool(req.get("participateDontInitiate")) and 400 <= e.status < 500
                and e.status not in (401, 403, 429)
                and self._postonly_re.search(e.body or "") is not None)

    async def _place(self, w: Window, want: Want, p_fair: float, exit: bool = False) -> None:
        if self._unknown_state is not None:   # B3: never send past an unknown create unreconciled
            self.log("order_skipped", side=want.side, price=want.price,
                     why="a create's outcome is unknown: reconcile first")
            return
        q = self.q.get(w.slug, 0.0)
        now = time.time()
        good_till = now + self.p.gtd_s if self.gtd_on else None
        try:
            req = order_request(Quote(w.slug, want.side, want.price, want.qty), q, self.conv,
                                post_only=not exit, good_till=good_till)
        except Exception as e:
            self.log("order_skipped", side=want.side, price=want.price, why=str(e))
            return
        if not exit:
            self._last_place_t[(w.slug, want.side)] = now
        self.attempts += 1
        send_t = time.time()
        t0 = time.perf_counter()
        WIRE_MS.set(None)
        try:
            r = await self.c.create(req)
        except GuardError as e:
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
                            "decision_to_send_ms": _delta_ms(self.decision_t, send_t),
                            "sent_to_ack_ms": round(ms, 3),
                            "limiter_wait_ms": round(wait_ms, 3)})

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
        for i in ids:
            if (o := self.orders.get(i)) is not None:
                o.cancel_acked = ack_t
                self._cancel_sent[i] = send_t
            else:
                self.cancelled.add(i)
        if ids:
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
                for i in ids:   # tracked ones stay until a reconcile reads their cumQuantity
                    if (o := self.orders.get(i)) is not None:
                        o.cancel_acked = ack_t
                    else:
                        self.cancelled.add(i)
                if ids:
                    self._force_reconcile = True
                self.stats["canceled"] += len(ids)
                self.log("cancel_all", slug=w.slug, why=f"{why}; sweep of untracked orders",
                         n=len(ids))
        await self._cancel_all(w.slug, why)

    # ---- operator flatten -------------------------------------------------------------------
    async def _flatten(self, w: Window, why: str) -> dict:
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
        n0 = self.attempts
        await self._place(w, Want(side, px, abs(q)), book.mid if book.mid is not None else px,
                          exit=True)
        sent = self.attempts > n0
        resting = any(o.exit and o.slug == w.slug for o in self.orders.values())
        flat = abs(self.q.get(w.slug, 0.0)) < 1e-9
        res["ok"] = sent and (resting or flat)
        res["result"] = ("sent" if res["ok"]
                         else "not sent (see guard_blocked, rejected or order_skipped)")
        self.stats["flattens"] = self.stats.get("flattens", 0) + 1
        self.log("flatten", **res)
        return res

    # ---- venue checks ----------------------------------------------------------------------
    async def _venue_checks(self, w: Window, now: float) -> str | None:
        """Run the pending checks when the book allows; a reason to wait, or None."""
        if self.manual_pause:
            return "paused by operator"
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
        try:
            await self._tick(now)
        except OrderStateUnknown:
            self._unknown_state = "a create's outcome is unknown"
            raise

    async def _tick(self, now: float) -> None:
        self._exit_hold = None
        if now - self._tox_t >= 1.0:
            self._tox_t = now
            self.tox.observe(now, self._spot_move(now, 1.0))
        await self._stage("windows", self._windows, now)
        w = self.window
        if w is None or not w.start <= now < w.end:
            self.decision = Decision(reason="no live window (venue halted or between windows)")
            return
        # Every stage is isolated (B7): a failed read or research step is logged, and the kill
        # switches and cancels below still run.
        recon_s = (
            self.p.private_down_reconcile_s
            if self.private is not None and not self.private.live
            else self.p.reconcile_orders_s
        )
        recon_ok = True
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
        elif (now - self._last_reconcile >= recon_s
              or now - self._last_pos_reconcile >= self.p.reconcile_positions_s):
            recon_ok = await self._stage(
                "reconcile", self._reconcile, w, now,
                deadline=self.p.reconcile_deadline_s,
            )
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
                await asyncio.sleep(self.p.loop_interval_s)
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

    def _write_mark(self, stream: str, ident: str, horizon: str, cents: float, mid: float,
                    lag_s: float, *, at_h: bool | None = None,
                    mid_age_s: float | None = None) -> None:
        rec: dict = {"kind": "mark", "id": ident, "h": horizon, "cents": cents,
                     "mid": mid, "lag_s": round(lag_s, 3)}
        if at_h is not None:
            rec["at_h"] = at_h
        if mid_age_s is not None:
            rec["mid_age_s"] = mid_age_s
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
        k = self.k.get(slug)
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
               "liquidity": "taker" if o.exit else "maker", "t": round(f.t, 6), "t_src": f.t_src,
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
        the next tick to reconcile immediately (B3, M8)."""
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        seen: dict[str, float | None] = {}

        def walk(obj) -> None:
            if isinstance(obj, dict):
                oid = None
                for k in ("id", "orderId", "order_id"):
                    v = obj.get(k)
                    if isinstance(v, str) and (v in self.orders or v in self._dropped):
                        oid = v
                        break
                if oid is not None:
                    cum = None
                    for k in ("cumQuantity", "cum_quantity"):
                        if k in obj:
                            cum = _num(obj[k])
                            break
                    prev = seen.get(oid)
                    if oid not in seen or (cum is not None and (prev is None or cum > prev)):
                        seen[oid] = cum
                for v in obj.values():
                    if isinstance(v, dict | list):
                        walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict | list):
                        walk(item)

        walk(msg)
        if not seen:
            return
        for oid, cum in seen.items():
            lst = self._priv_seen.setdefault(oid, [])
            if len(lst) < 500:
                lst.append((t, cum))
            o = self.orders.get(oid) or self._dropped.get(oid, (None, 0.0))[0]
            if cum is not None and o is not None and cum > o.qty - o.leaves + 1e-9:
                self._urgent_reconcile = True   # a fill: book it now, not at the next slot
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
        self._write("decisions", {
            "kind": "decision", "slug": w.slug, "left_s": round(w.end - now, 2),
            "reason": d.reason, "key": key, "quoting": quoting, "halt": d.halt,
            "ab_arm": self._arm, "interpolated": d.fair.interpolated if d.fair else 0,
            "halts": [n for n, v in self.switches.as_dict().items() if v["state"] != "armed"],
            "blackouts": [n for n, v in self.switches.as_dict(lambda n: n.startswith(
                "calendar_")).items() if v["state"] != "armed"],
            "throttle": self.switches.active(K8_THROTTLE), "headroom": self._headroom,
            "k": self.k.get(w.slug), "k_ours": self.k_ours.get(w.slug),
            "index": self.feed.i_hat(), "spot_cb": self._spot_mid(),
            "nowcast_resid_bp": self.feed.last_resid_bp(1)[-1:] or None,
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
        close_ours = self.feed.mean_prints(end) if end is not None else None
        t = self._win_time.pop(slug, {})
        regime = self._win_regime.pop(slug, None)
        vol = self._window_vol(w)
        net = gross - fee + rebate
        row = {
            "slug": slug, "start": None if w is None else w.start, "end": end,
            "up_won": bool(up_won), "k": k, "k_ours": ko,
            "ab_arm": self._arm, "fee_coefficient": None if w is None else w.fee_coefficient,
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

    def _write_manifest(self, start: dict | None) -> None:
        if self.capture is None:
            return
        info = self.run_info
        self.capture.write_json(f"manifest_{self.run_id}.json", {
            "run_id": self.run_id, "started": self.started,
            "started_utc": datetime.fromtimestamp(self.started, UTC).isoformat(),
            "identity": info.get("identity"), "config": info.get("config"),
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
        stop the streams, and write the summary. Nothing here may raise past the caller's exit."""
        orderly = str(self.exit_reason or "").startswith(ORDERLY_STOPS)
        if self.flatten_on_stop and orderly and self.window is not None:
            try:
                await asyncio.wait_for(self._flatten(self.window, f"on stop: {self.exit_reason}"),
                                       timeout=2 * self.p.reconcile_deadline_s)
            except Exception as e:
                self._log_safely("flatten", why="on stop", ok=False,
                                 refused=f"failed: {type(e).__name__}")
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
        if self.capture is not None:
            try:
                self.capture.flush()
                self.capture.write_json(f"summary_{self.run_id}.json", self._summary(error))
            except Exception as e:
                print(f"SUMMARY NOT WRITTEN: {e!r} (the event log is in {self.capture.root})",
                      file=sys.stderr, flush=True)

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
            "rule_paused": self.rule_monitor.is_paused(self._product),
            "rule_change": self._rule_change_view(),
            "markout_avg_c": sum(marks[-20:]) / len(marks[-20:]) if marks else None,
            "fills": [asdict(f) for f in list(self.fills)[-25:]],
            "results": list(self.results)[-12:],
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
