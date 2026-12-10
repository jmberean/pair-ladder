"""Live parameters (plan section 9 starting guesses, scaled to the $10 guard).

Every key lives in config/live_us.toml [live]; `from_config` rejects unknown keys.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, fields, replace
from datetime import datetime

from strategy.live.calendar import Schedule


@dataclass(frozen=True)
class LiveParams:
    asset: str = "btc"
    horizon: str = "5m"
    # quoter (7.4)
    h_min: float = 0.01                 # 1 tick
    c0: float = 0.005                   # base half-spread, price units
    c1: float = 1.5                     # latency-term multiplier
    c2: float = 0.0                     # toxicity weight: 0 until a signal passes E7
    tau_floor_s: float = 0.05
    our_reaction_p95_s: float = 0.15    # spot event to cancel ack (E4, New York)
    competitor_reaction_s: float = 0.01
    venue_taker_delay_s: float = 0.0
    theta: float = 0.5                  # requote when fair moves more than theta x h
    chase_touch: bool = True            # cancel a resting quote someone improved on (7.4)
    size: float = 1.0                   # contracts per quote
    q_max: float = 10.0                 # contracts per market
    min_seconds_after_open: float = 3.0
    # Shadowed: stop_quoting_s (60 s) stops quoting first, so this never acts in the live app
    # (quoter.py checks stop_quoting_s before it). Kept for backtest/sim.py. Gemini audit #21.
    late_zone_s: float = 15.0
    late_zone_lo: float = 0.2
    late_zone_hi: float = 0.8
    stop_quoting_s: float = 5.0         # no quotes at all in the last seconds
    min_abs_moneyness: float = 0.20     # census band (hypothesis under test)
    max_abs_moneyness: float = 0.40
    # A market already quoted leaves the band only beyond it by this much (hysteresis): Dec 7
    # live runs 3 and 4, 15 of 19 band exits were back to quoting within 10 s.
    band_hysteresis: float = 0.0
    # Whipsaw guards (Gemini review round 5; off at 0). After a fill, the filled side stays
    # flat for `fill_pause_s`. Both sides stay flat for `jump_pause_s` after the venue mid moves
    # `jump_pause_c` cents within `jump_window_ms`, or its range over `range_window_s` reaches
    # `range_pause_c` cents.
    fill_pause_s: float = 0.0
    # Close faster (consistency round, Dec 9): with a position, price the closing quote
    # `close_inside_c` cents more aggressively, plus a concession growing linearly from 0 when the
    # position opened to `close_ramp_c` cents at the T-x flatten (or the window end); never
    # crossing the other side's touch (post-only). Odd fill counts lose in the sim. 0 = off.
    close_inside_c: float = 0.0
    close_ramp_c: float = 0.0
    # Lock in a won window (consistency round, Dec 9): once flat with this run's fills in the
    # window netting at least `lock_win_c` cents (fees included), quote nothing more in it. And
    # once flat after a fill with under `lock_flat_after_s` seconds left, don't reopen. 0 = off.
    # Same rules as `backtest/sim.py` `lock_win_c` / `lock_flat_after_s`.
    lock_win_c: float = 0.0
    lock_flat_after_s: float = 0.0
    # 10 s move cap (outside review, Dec 9; sim `delta_cap_c`): no opening quote (one that adds to
    # |q|, or any quote when flat) while a 1-sd 10 s BTC move would move Up by more than this many
    # cents: 100 * phi(z) * sqrt(10 / max(20, T_left - 40)), z = inverse-normal of the model's
    # P(Up) for the averaged settlement. Blocks opens late and near K. 0 = off.
    delta_cap_c: float = 0.0
    # Where the cap takes z from: "model" (P(Up) of our model) or "mid" (z = inverse-normal of the
    # venue mid: no dependence on our vol or nowcast; outside review, Dec 9).
    delta_cap_src: str = "model"
    # Trend guard (Dec 8 win/loss analysis of 126 live fills: fills against the venue's 60 s
    # trend lose, fills with it win, AUC 0.82): no bid while the venue mid has fallen by
    # trend_guard_c cents or more over trend_window_s, no ask while it has risen as much.
    # 0 = off. Tested by A/B on window parity before it is trusted.
    trend_guard_c: float = 0.0
    trend_window_s: float = 60.0
    # K-side block (W1-1, 2026-12-08; A/B arm only): no bid while the index nowcast is below the
    # fair K, no ask while it is above. Our fills with the index on the wrong side of K lost
    # 1.9c more at 5 s (145 vs 170 fills, 36 windows). The K is the fair-value K (`_fair_k`).
    k_side_block: bool = False
    # Reduce outside the band (2026-12-09; A/B arm or paper first): outside the moneyness band,
    # with inventory held, keep quoting the side that reduces it (every other no-quote rule
    # still applies, band widened to 0..0.5). Sim, paired by window: per-window sd 0.55 to 0.37
    # (Dec 7) and 0.56 to 0.41 (Dec 8), mean unchanged; live trapped inventory caused all of run
    # 57641's loss. Same rule as `backtest/sim.py` `reduce_outside_band`.
    reduce_outside_band: bool = False
    # Flatten at T-x (2026-12-09, user-approved; breaks maker-only on purpose): at `flatten_at_s`
    # before the close, stop quoting the window and close any position with one taker order at
    # the touch (the FLATTEN path: fresh reconcile, guard). Sim with reduce_outside_band, Dec 6 to
    # 8: T-90 per-window sd $0.39 to $0.25, mean unchanged, fees ~0.5c a window. 0 = off.
    flatten_at_s: float = 0.0
    # Step inside a stale wide spread (2026-12-09, XRP 5m paper test): when the book's spread (our
    # own quotes excluded) has been >= step_inside_min_spread for step_inside_age_s and the mid has
    # moved <= step_inside_mid_c over the last 3 s, quote one tick inside on each side; pull when
    # that stops holding or a quote has rested step_inside_life_s. Replay (Dec 6 to 8, 308 XRP 5m
    # windows): 30 s markout +2.38c [+1.08, +3.67]. 0 = off (normal quoting).
    step_inside_min_spread: float = 0.0
    step_inside_age_s: float = 1.5
    step_inside_mid_c: float = 0.01
    step_inside_life_s: float = 10.0
    jump_pause_c: float = 0.0
    jump_window_ms: float = 300.0
    range_pause_c: float = 0.0
    range_window_s: float = 10.0
    jump_pause_s: float = 15.0
    # No quote while delta x sigma x sqrt(reaction) reaches this share of h (plan 7.4: 0.5).
    delta_latency_frac: float = 0.5
    # Inventory risk (plan 7.4 and 7.5): r = p - inv_gamma x q x p(1 - p), and the exit manager
    # values holding the same way. 0 keeps the older form, h x q / q_max, which ties inventory
    # risk to quoting latency (external review rounds 1 and 6).
    inv_gamma: float = 0.0
    # fair value (7.3)
    # Gemini audit #21: config/live_us.toml sets 0.0; this default is kept because tests build
    # LiveParams() directly against it. Live always reads the config.
    model_weight: float = 0.5           # logit blend: b1 on the model, 1 - b1 on mid
    vol_model: str = "ewma"             # "ewma" | "har5" (E6 5s HAR-RV on 1m/5m/30m/6h)
    use_kalman_nowcast: bool = False    # E5 section 7.3 Kalman nowcast filter
    # Shadow-only weighted composite spot (round 8 replays Q2, 2026-12-08): venue -> weight. A
    # second Kalman nowcaster runs on it and its s_e and residual go into decision rows; quoting
    # keeps the median. Empty: off.
    nowcast_shadow_weights: tuple[tuple[str, float], ...] = ()
    # Fast ticks (Coinbase Exchange, Binance.US; Dec 9): "off", "shadow" (logged in the shadow
    # columns, quoting keeps the median) or "main" (they drive the nowcast and Coinbase spot).
    fast_nowcast: str = "off"
    sigma_return_s: int = 5             # returns used for the EWMA variance
    sigma_halflife_s: float = 300.0
    sigma_floor_bp: float = 0.3         # per root-second
    sigma_cap_bp: float = 20.0
    sigma_min_obs: int = 30             # returns before sigma is trusted
    nowcast_resid_bp: float = 1.0       # |e| limit on the last 3 prints (quote rule)
    s_e_max_bp: float = 0.5
    k_match_bp: float = 1.0             # our recomputed K vs the stamped K
    # staleness (7.1)
    spot_stale_late_s: float = 0.2      # last 120 s with p in 0.2..0.8
    spot_stale_s: float = 0.5
    index_stale_s: float = 2.0
    book_stale_s: float = 1.0
    print_without_book_s: float = 1.0
    feed_reset_s: float = 5.0           # #1: quoting resumes after this long healthy (plan 7.6)
    # risk (7.6), scaled to $10
    d_max_usd_per_bp: float = 1.0
    v_max_usd: float = 5.0
    # Late-window inventory ramp (council 2026-12-08): from late_inv_start_s before close to
    # stop_quoting_s the terminal-sd budget falls linearly from late_v_start_usd (0 = v_max_usd)
    # to late_v_floor_usd, and the inventory skew rises to inv_gamma x late_gamma_mult. 0 = off.
    late_inv_start_s: float = 0.0
    late_v_floor_usd: float = 0.60
    late_v_start_usd: float = 0.0       # budget at the ramp start; 0 = v_max_usd
    late_gamma_mult: float = 1.0
    l_w_usd: float = 5.0                # worst-case loss per window (block, and kill switch 14)
    l_d_usd: float = 15.0               # daily loss: kill switch 14 stops the day ($75 scaled)
    markout_breaker_c: float = -1.0
    markout_n: int = 20
    markout_pause_s: float = 900.0
    streak_n: int = 5
    streak_window_s: float = 10.0
    streak_pause_s: float = 60.0
    losing_windows: int = 6
    losing_pause_s: float = 3600.0
    spot_shock_sigma: float = 4.0
    spot_shock_window_s: float = 5.0
    reject_rate_max: float = 0.05       # genuine order errors (not post-only crosses)
    reject_min_orders: int = 10
    reject_pause_s: float = 300.0
    # post-only crossing rejects: routine when the book moves, so their own, looser breaker.
    # The regex matches the venue's reject text, "Order may participate but not initiate in the
    # market" (102 events, Dec 7 to 10); only 4xx answers to post-only creates are considered.
    postonly_reject_re: str = "cross|participat|post.?only"
    postonly_reject_rate_max: float = 0.5
    postonly_reject_pause_s: float = 60.0
    loop_stall_s: float = 0.25
    # exits (7.5): a taker exit must clear the hold value by fee + buffer, on a position big
    # enough to be worth its fee, and only from a venue book that tracks the fair input
    exit_buffer: float = 0.0            # price units beyond the fee (0.01 = 1c)
    exit_min_qty: float = 0.0           # no aggressive exit below this many contracts
    exit_fee_unrebated: bool = False    # threshold on the full taker fee, not the rebated one
    exit_book_max_age_s: float = 0.5    # no exit when the book trails the fair input by more
    # kill switches (7.6 table); each one logs its trips and clears
    kill_nowcast_bp: float = 2.0        # #3: |e| above this on any of the last 3 prints
    ack_window_s: float = 60.0          # #7: current ack median over this window
    ack_baseline_s: float = 600.0       # #7: rolling baseline from the acks before that
    ack_min_n: int = 3                  # acks needed in each window before judging
    ack_widen_x: float = 3.0            # #7: widen at this multiple of the baseline
    ack_cancel_x: float = 5.0           # #7: cancel all at this multiple
    ack_widen_factor: float = 1.5       # half-spread multiplier while widened
    # #8: the client's rate_headroom() is the NON-reserved share of the request budget (0..1),
    # 0.0 right after a 429. Each level trips only after its headroom stays low for the
    # dwell, so one 429 does not cancel everything; it clears once headroom is above the
    # level plus the clear margin (hysteresis).
    headroom_throttle: float = 0.20     # below this for the dwell: skip non-essential requotes
    headroom_throttle_dwell_s: float = 30.0   # plan 7.6: "below 20% for 30 s"
    headroom_cancel: float = 0.05       # below this for the dwell: cancel all
    headroom_cancel_dwell_s: float = 5.0
    headroom_clear_margin: float = 0.05
    clock_check_s: float = 60.0         # #12: NTP offset cadence (off the loop)
    clock_max_ms: float = 5.0           # #12: halt while |offset| is above this
    clock_max_age_s: float = 180.0      # #12: older than this halts like no reading (3x check)
    clock_server: str = "time.apple.com"
    balance_tol_usd: float = 0.02       # #11: unexplained cash tolerance
    balance_lag_s: float = 180.0        # #11: venue posting lag allowed for our flows
    balance_reserves_resting: bool = False  # VERIFY whether currentBalance holds back resting bids
    # W2-11 (2026-12-08, user decision): kill switch 11 clears itself once the cash gap has stayed
    # within this many USD for `balance_lag_s`. K9 (position) stays latched. 0 disables it.
    k11_auto_release_usd: float = 0.10
    # Audit #12: gaps accepted inside the tolerance or by the auto-release add up; past this many
    # USD in total K11 latches and stays latched until an operator resync.
    k11_residual_usd: float = 0.25
    # Stop the run once its settled window P&L reaches minus this, USD (2026-12-08, user rule for
    # the pilot: stop at a $3 loss). Orders are cancelled; a position is left to settle, never
    # flattened. 0: off.
    session_stop_usd: float = 0.0
    # calendar (7.6, 7.7): maintenance, macro releases, missing next window
    calendar_tz: str = "America/New_York"
    maintenance_weekday: int = 3        # Thursday
    maintenance_start: str = "06:00"
    maintenance_end: str = "08:00"
    maintenance_lead_s: float = 600.0   # stop and cancel this long before maintenance
    macro_events: tuple[str, ...] = ()  # ISO datetimes (naive = calendar_tz), 8:30 ET and 2 PM ET
    macro_blackout_s: float = 120.0
    next_window_lead_s: float = 60.0    # pause if the next window is not listed this early
    # execution (7.7)
    loop_interval_s: float = 0.05
    # W4-2 (round 8 audit, 2026-12-08): wake the loop on a venue book frame, at least this far
    # apart, instead of sleeping loop_interval_s (still the longest wait). 0: off (fixed sleep).
    tick_floor_ms: float = 0.0
    # W4-6: send both sides' creates together instead of one after the other. Off by default;
    # an A/B key for the execution arm.
    parallel_sides: bool = False
    reconcile_orders_s: float = 5.0
    reconcile_positions_s: float = 60.0
    min_requote_ms: float = 0.0         # per-side placement cooldown; cancels/exits never delayed
    api_taker_theta: float = 0.0695
    # Off: the 70% rebate was never seen credited (Dec 8). Matches config/live_us.toml [live].
    taker_rebate: float = 0.70          # API taker rebate program, to Dec 31, 2026
    exit_cancel_after_s: float = 1.0    # a taker exit's unfilled rest is cancelled
    # dead-man quotes (7.7): good-till-date this far ahead, replaced this long before expiry.
    # 0 turns them off (GTC, cancelled on every exit path). Checked on the wire per run.
    gtd_s: float = 10.0
    gtd_refresh_s: float = 3.0
    gtd_check_ahead_s: float = 5.0      # expiry of the check's far bid
    # pre-pilot audit (docs/results/pre_pilot_audit.md) ------------------------------------
    # B6: no quote rests unless it is a dead-man order; in-loop reads have deadlines
    require_gtd: bool = True            # quote only after good-till-date passed its wire check
    reconcile_deadline_s: float = 3.0   # an in-loop reconcile past this is abandoned (quotes held)
    read_deadline_s: float = 1.5        # K lookup, settlements, cancel verification
    tick_stall_s: float = 4.0           # a tick longer than this logs a stall and cancels all;
                                        # above reconcile_deadline_s, which already caps a read
    # B1: a cancel is verified by an order lookup; a refused cancel is resent no sooner than this
    cancel_retry_s: float = 1.0
    # M7: order reconcile cadence while the private socket is down (B3 uses it as a trigger)
    private_down_reconcile_s: float = 1.0
    # Minimum gap between forced reconciles (cancel acks, private frames). 0 = every tick.
    # Unknown creates, failed cancels and private frames showing a fill never wait.
    force_reconcile_min_s: float = 0.0
    # B5: propagate spot moves between book frames into p_fair (the backtest's plan_mid)
    spot_cancel_first: bool = True
    # M3: the late zone for staleness and nowcast rules starts this long before the end
    late_window_s: float = 120.0
    # M5: kill switch 6 "manual on repeat": this many genuine-reject pauses within the window latch
    reject_latch_n: int = 3
    reject_latch_window_s: float = 3600.0
    # M6: kill switch 7 compares this quantile of create and cancel acks (plan: p99 vs baseline)
    ack_quantile: float = 0.95
    # 3.3: classify on the wire whether currentBalance holds back resting bids
    balance_reserves_classify: bool = True
    # P5 (E7): pull quotes while the 1 s Coinbase move is in its top decile. Off by default
    toxicity_pull: bool = False
    toxicity_pull_pctile: float = 0.9
    toxicity_window_s: float = 1800.0   # rolling sample of |1 s spot move| for the percentile
    toxicity_min_obs: int = 300         # samples before the rule may pull
    # M4: the API taker rebate ends here (UTC); `pl us-live` refuses to start after it unless
    # taker_rebate is set to 0 (or this date is moved after checking the fees page)
    taker_rebate_end: str = "2027-01-01T05:00:00Z"
    # A/B by window parity (audit section 4): odd windows (window start // horizon) use these
    # overrides, even windows the base values. Only keys in AB_KEYS are allowed.
    ab: tuple[tuple[str, object], ...] = ()

    def __post_init__(self) -> None:
        if self.vol_model not in ("ewma", "har5"):
            raise ValueError(f"unknown vol_model {self.vol_model!r}; expected 'ewma' or 'har5'")
        if self.force_reconcile_min_s < 0.0:
            raise ValueError(
                f"force_reconcile_min_s must be >= 0, got {self.force_reconcile_min_s}")
        if not math.isfinite(self.tick_floor_ms) or not (
                0.0 <= self.tick_floor_ms <= 1000 * self.loop_interval_s):
            raise ValueError(
                f"tick_floor_ms must be in [0, loop_interval_s], got {self.tick_floor_ms}")
        if self.min_requote_ms < 0.0:
            raise ValueError(f"min_requote_ms must be >= 0, got {self.min_requote_ms}")
        object.__setattr__(self, "macro_events", tuple(self.macro_events))
        try:
            re.compile(self.postonly_reject_re)
        except re.error as e:
            raise ValueError(f"postonly_reject_re does not compile: {e}") from e
        if self.ack_cancel_x < self.ack_widen_x:
            raise ValueError("ack_cancel_x must be at least ack_widen_x")
        if self.headroom_cancel > self.headroom_throttle:
            raise ValueError("headroom_cancel must not exceed headroom_throttle")
        if self.exit_buffer < 0 or self.exit_min_qty < 0 or self.exit_book_max_age_s < 0:
            raise ValueError("exit_buffer, exit_min_qty and exit_book_max_age_s must be >= 0")
        if self.clock_max_age_s <= self.clock_check_s:
            raise ValueError("clock_max_age_s must exceed clock_check_s, or every reading expires "
                             "between checks")
        if self.feed_reset_s < 0 or self.l_d_usd <= 0 or self.l_w_usd <= 0:
            raise ValueError("feed_reset_s must be >= 0; l_w_usd and l_d_usd must be > 0")
        Schedule.from_params(self)      # raises on a bad zone, time or macro event
        if min(self.reconcile_deadline_s, self.read_deadline_s, self.tick_stall_s,
               self.cancel_retry_s, self.private_down_reconcile_s, self.late_window_s) <= 0:
            raise ValueError("deadlines, stall, retry and window seconds must be > 0")
        if self.tick_stall_s <= self.reconcile_deadline_s:
            # a tick may legally spend reconcile_deadline_s reading the venue (B6); a stall
            # limit below it cancels every quote after each fill-triggered reconcile
            raise ValueError("tick_stall_s must exceed reconcile_deadline_s")
        if not 0.5 <= self.ack_quantile < 1.0 or not 0.5 <= self.toxicity_pull_pctile < 1.0:
            raise ValueError("ack_quantile and toxicity_pull_pctile must be in [0.5, 1)")
        if self.reject_latch_n < 1:
            raise ValueError("reject_latch_n must be >= 1")
        if not math.isfinite(self.session_stop_usd) or self.session_stop_usd < 0:
            raise ValueError(f"session_stop_usd must be >= 0, got {self.session_stop_usd}")
        if not math.isfinite(self.k11_auto_release_usd) or self.k11_auto_release_usd < 0:
            raise ValueError(f"k11_auto_release_usd must be >= 0, got {self.k11_auto_release_usd}")
        if not math.isfinite(self.late_inv_start_s) or self.late_inv_start_s < 0:
            raise ValueError(f"late_inv_start_s must be >= 0, got {self.late_inv_start_s}")
        if self.late_inv_start_s > 0 and self.late_inv_start_s <= self.stop_quoting_s:
            raise ValueError("late_inv_start_s must exceed stop_quoting_s (or be 0 for off)")
        if not self.late_v_floor_usd > 0:
            raise ValueError(f"late_v_floor_usd must be > 0, got {self.late_v_floor_usd}")
        if not (math.isfinite(self.late_v_start_usd) and self.late_v_start_usd >= 0):
            raise ValueError(f"late_v_start_usd must be >= 0, got {self.late_v_start_usd}")
        if not (math.isfinite(self.late_gamma_mult) and self.late_gamma_mult >= 1.0):
            raise ValueError(f"late_gamma_mult must be >= 1, got {self.late_gamma_mult}")
        datetime.fromisoformat(self.taker_rebate_end.replace("Z", "+00:00"))
        sw = (self.nowcast_shadow_weights.items() if isinstance(self.nowcast_shadow_weights, dict)
              else self.nowcast_shadow_weights)
        sw = tuple(sorted((str(k), float(v)) for k, v in sw))
        if any(not math.isfinite(v) or v < 0 for _, v in sw) or (sw and sum(v for _, v in sw) <= 0):
            raise ValueError(f"nowcast_shadow_weights must be >= 0 with a positive sum, got {sw}")
        object.__setattr__(self, "nowcast_shadow_weights", sw)
        if self.fast_nowcast not in ("off", "shadow", "main"):
            raise ValueError(f"fast_nowcast must be off, shadow or main, got {self.fast_nowcast!r}")
        ab = self.ab.items() if isinstance(self.ab, dict) else self.ab
        ab = tuple(sorted((str(k), v) for k, v in ab))
        bad = [k for k, _ in ab if k not in AB_KEYS]
        if bad:
            raise ValueError(f"[live.ab] keys not allowed: {bad}; allowed: {sorted(AB_KEYS)}")
        # A switch overridden on arm B must be a real bool: `k_side_block = 1` in TOML would
        # otherwise run as True without anyone reading it as a switch (2026-12-08).
        for k, v in ab:
            if isinstance(getattr(self, k), bool) and not isinstance(v, bool):
                raise ValueError(f"[live.ab] {k} is a switch: give true or false, not {v!r}")
        object.__setattr__(self, "ab", ab)
        if ab:
            replace(self, ab=(), **dict(ab))   # the B arm must validate too

    @classmethod
    def from_config(cls, cfg: dict) -> LiveParams:
        known = {f.name for f in fields(cls)}
        live = cfg.get("live", {})
        unknown = set(live) - known
        if unknown:
            raise ValueError(f"unknown [live] keys: {sorted(unknown)}")
        return cls(**live)

    @property
    def tau_gap_s(self) -> float:
        gap = self.our_reaction_p95_s - (self.competitor_reaction_s + self.venue_taker_delay_s)
        return max(0.0, gap) + self.tau_floor_s

    @property
    def horizon_s(self) -> int:
        """Window length in seconds from `horizon` ("5m" -> 300, "1h" -> 3600)."""
        n, unit = int(self.horizon[:-1]), self.horizon[-1]
        return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]

    def arm(self, window_start: float) -> tuple[str, LiveParams]:
        """The A/B arm of a window and its parameters: "B" (base plus `ab` overrides) on odd
        windows when `ab` is set, else "A" (this object)."""
        if self.ab and int(window_start) // self.horizon_s % 2 == 1:
            return "B", replace(self, **dict(self.ab))
        return "A", self

    def rebate_active(self, now: float) -> bool:
        """False once `taker_rebate_end` has passed (M4)."""
        end = datetime.fromisoformat(self.taker_rebate_end.replace("Z", "+00:00"))
        return now < end.timestamp()


# Parameters an A/B arm may override: quoting behaviour only, never a risk limit or kill switch.
AB_KEYS = frozenset({"gtd_s", "gtd_refresh_s", "toxicity_pull", "toxicity_pull_pctile",
                     "exit_min_qty", "exit_buffer", "c0", "theta", "spot_cancel_first",
                     "min_requote_ms", "trend_guard_c", "k_side_block",
                     "parallel_sides", "reduce_outside_band", "model_weight",
                     "close_inside_c", "close_ramp_c", "lock_win_c",
                     "lock_flat_after_s", "delta_cap_c", "delta_cap_src", "min_abs_moneyness",
                     "max_abs_moneyness"})
