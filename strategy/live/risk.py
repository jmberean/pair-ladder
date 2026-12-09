"""Breakers, limits and kill switches (plan 7.6), on top of the $10 guard (risk/guard.py).

Breakers pause quoting: markout (average 5 s markout over the last N fills below a
threshold), one-sided fill streaks, consecutive losing windows, the genuine order-error rate,
and the post-only crossing reject rate (its own, looser limit; see `on_order`). Limits block
the side that adds risk: delta dollars, terminal sd and the worst-case window loss, counted on
the worst case where every resting order fills. Kill switch 6 latches: genuine reject-rate
pauses that repeat `reject_latch_n` times within the window need a manual reset. `ToxicityPull`
is the P5 no-quote rule on the 1 s spot move (off unless `toxicity_pull` is set).

Kill switches are named states (`Switches`): armed, tripped (clears by itself when its
condition clears) or latched (needs a manual reset). A switch with `halts` stops quoting and
cancels every order; a switch without it only changes how quotes are made.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from strategy.live.params import LiveParams
from strategy.live.quoter import v_max_eff


def _span(seconds: float) -> str:
    return f"{seconds / 3600:g} h" if seconds >= 3600 else f"{seconds / 60:g} min"


# A new quote must clear each risk limit by this share; a resting one only the limit (no churn).
LIMIT_PLACE_MARGIN = 0.03

class Risk:
    def __init__(self, p: LiveParams) -> None:
        self.p = p
        self.pause_until = 0.0
        self.pause_reason = ""
        self.fills: deque[tuple[float, str]] = deque(maxlen=50)
        self.markouts: deque[float] = deque(maxlen=p.markout_n)
        self.losing = 0
        self.orders: deque[tuple[float, str]] = deque()   # (t, "ok" | "error" | "postonly")
        self._reject_until = 0.0                          # end of the current reject-rate pause
        self._reject_times: deque[float] = deque()        # starts of recent reject-rate pauses
        self._latched = False
        self._latch_reason = ""

    @property
    def reject_latched(self) -> bool:
        return self._latched

    def paused(self, now: float) -> str | None:
        if self._latched:
            return self._latch_reason       # stays until release_reject_latch(), whatever the time
        return self.pause_reason if now < self.pause_until else None

    def release_reject_latch(self) -> None:
        """Manual reset of kill switch 6. The count starts afresh; a reject pause already
        running ends on its own clock (at most `reject_pause_s`), so quoting resumes after it."""
        self._latched = False
        self._latch_reason = ""
        self._reject_times.clear()

    def _reject_pause_started(self, now: float) -> None:
        """Count one reject-rate pause; latch when `reject_latch_n` fall within the window."""
        if self._latched:
            return
        horizon = now - self.p.reject_latch_window_s
        while self._reject_times and self._reject_times[0] < horizon:
            self._reject_times.popleft()
        self._reject_times.append(now)
        if len(self._reject_times) >= self.p.reject_latch_n:
            self._latched = True
            self._latch_reason = (f"reject latch: {len(self._reject_times)} reject-rate pauses "
                                  f"in {_span(self.p.reject_latch_window_s)}; manual reset")

    def pause(self, now: float, secs: float, reason: str) -> bool:
        """Extend the pause if this one ends later. True when it did."""
        if now + secs > self.pause_until:
            self.pause_until, self.pause_reason = now + secs, reason
            return True
        return False

    def on_fill(self, now: float, side: str) -> str | None:
        self.fills.append((now, side))
        recent = [s for t, s in self.fills if t >= now - self.p.streak_window_s]
        if len(recent) >= self.p.streak_n and len(set(recent[-self.p.streak_n:])) == 1:
            self.pause(now, self.p.streak_pause_s, f"one-sided streak ({side})")
            return self.pause_reason
        return None

    def on_markout(self, now: float, cents: float) -> str | None:
        self.markouts.append(cents)
        if len(self.markouts) == self.p.markout_n:
            avg = sum(self.markouts) / len(self.markouts)
            if avg < self.p.markout_breaker_c:
                self.pause(now, self.p.markout_pause_s, f"markout breaker ({avg:.2f}c)")
                self.markouts.clear()
                return self.pause_reason
        return None

    def on_window(self, now: float, pnl: float | None) -> str | None:
        """pnl None or 0 (no fills) leaves the losing streak as it is."""
        if pnl is None or abs(pnl) < 1e-9:
            return None
        self.losing = self.losing + 1 if pnl < 0 else 0
        if self.losing >= self.p.losing_windows:
            self.losing = 0
            self.pause(now, self.p.losing_pause_s, "losing windows")
            return self.pause_reason
        return None

    def _prune(self, now: float) -> None:
        while self.orders and self.orders[0][0] < now - 60:
            self.orders.popleft()

    def order_counts(self, now: float) -> dict[str, int]:
        """Orders in the last minute by outcome."""
        self._prune(now)
        out = {"ok": 0, "error": 0, "postonly": 0}
        for _, kind in self.orders:
            out[kind] += 1
        return out

    def on_order(self, now: float, ok: bool, *, postonly: bool = False) -> str | None:
        """Record one order attempt.

        `postonly=True` marks a post-only crossing reject: a routine event when the book moves,
        so it is counted on its own, against `postonly_reject_rate_max`, and never toward the
        genuine error rate (`reject_rate_max`). Both rates use every order sent in the minute
        as the denominator. Only genuine reject-rate pauses count toward the latch; a post-only
        pause never latches. Trips while a reject pause is still running are one pause."""
        kind = "ok" if ok else ("postonly" if postonly else "error")
        self.orders.append((now, kind))
        return self._check_rates(now)

    def on_async_postonly(self, now: float) -> str | None:
        """A post-only cross the venue reported after its create answered 200 (a private frame:
        Dec 8, 34 of them never reached the breaker). That 200 already recorded an "ok" entry, so
        the most recent "ok" becomes "postonly" rather than a second entry, and the same rate
        checks run. An "ok" pruned after a minute is not there to change: the cross is then
        recorded as its own entry."""
        for i in range(len(self.orders) - 1, -1, -1):
            if self.orders[i][1] == "ok":
                self.orders[i] = (self.orders[i][0], "postonly")
                break
        else:
            self.orders.append((now, "postonly"))
        return self._check_rates(now)

    def _check_rates(self, now: float) -> str | None:
        """The reject-rate and post-only checks over the orders of the last minute (`on_order`)."""
        self._prune(now)
        n = len(self.orders)
        if n < self.p.reject_min_orders:
            return None
        bad = sum(1 for _, k in self.orders if k == "error")
        if bad / n > self.p.reject_rate_max:
            if now >= self._reject_until:
                self._reject_pause_started(now)
            self._reject_until = max(self._reject_until, now + self.p.reject_pause_s)
            self.pause(now, self.p.reject_pause_s, f"reject rate {bad}/{n}")
            return self._latch_reason if self._latched else self.pause_reason
        pc = sum(1 for _, k in self.orders if k == "postonly")
        if (pc / n > self.p.postonly_reject_rate_max
                and self.pause(now, self.p.postonly_reject_pause_s, f"post-only rejects {pc}/{n}")):
            return self.pause_reason
        return None

    def blocked_sides(self, q: float, p_fair: float, delta_c_per_bp: float, *,
                      resting_bid: float = 0.0, resting_ask: float = 0.0,
                      size: float = 0.0, left_s: float | None = None) -> dict[str, str]:
        """Sides whose new quote would take the worst case past a limit, with the reason.

        Worst case counts every resting order as filled (plan 7.6): the long extreme is
        q + resting bids and the short extreme is q - resting asks. A side with nothing resting
        is checked at the size it would place (`size`), so a quote that rests is checked the
        same way it was when it was placed, and never churns at a limit's edge.
        A side is blocked only when its extreme is on the side the quote adds to (long for a
        bid, short for an ask); a reducing quote is never blocked.
        A new quote (nothing resting on its side) must clear each limit by LIMIT_PLACE_MARGIN; a
        resting one is held to the limit itself. Without the gap a fair value jittering across a
        limit placed and cancelled the same bid every few hundred ms (Dec 8 run
        20261208T045750Z-77893: q = 5, p_fair 0.825 to 0.835 against l_w_usd = $5).
        """
        out: dict[str, str] = {}
        long_x = q + (resting_bid if resting_bid > 0 else size)
        short_x = q - (resting_ask if resting_ask > 0 else size)
        m_bid = 1.0 if resting_bid > 0 else 1.0 - LIMIT_PLACE_MARGIN
        m_ask = 1.0 if resting_ask > 0 else 1.0 - LIMIT_PLACE_MARGIN
        if long_x > 1e-9 and (reasons := self._limit_reasons(long_x, p_fair, delta_c_per_bp,
                                                             m_bid, left_s)):
            out["bid"] = ", ".join(reasons)
        if short_x < -1e-9 and (reasons := self._limit_reasons(short_x, p_fair, delta_c_per_bp,
                                                               m_ask, left_s)):
            out["ask"] = ", ".join(reasons)
        return out

    def _limit_reasons(self, x: float, p_fair: float, delta_c_per_bp: float,
                       margin: float = 1.0, left_s: float | None = None) -> list[str]:
        reasons = []
        if abs(x) * abs(delta_c_per_bp) / 100 >= self.p.d_max_usd_per_bp * margin:
            reasons.append("delta dollars")
        sd = abs(x) * math.sqrt(max(p_fair * (1 - p_fair), 0.0))
        v_eff = v_max_eff(self.p, left_s)
        if sd >= v_eff * margin:
            # "late" only when the ramp is what binds: the plain budget would have passed.
            reasons.append("terminal sd" if sd >= self.p.v_max_usd * margin
                           else "late terminal sd")
        worst = x * p_fair if x > 0 else -x * (1 - p_fair)
        if worst >= self.p.l_w_usd * margin:
            reasons.append("window worst case")
        return reasons

    def spot_shock(self, move_bp: float | None, sigma_bp: float) -> bool:
        if move_bp is None:
            return False
        limit = self.p.spot_shock_sigma * sigma_bp * math.sqrt(self.p.spot_shock_window_s)
        return abs(move_bp) > limit


class ToxicityPull:
    """No-quote rule on the 1 s Coinbase spot move (plan E7, audit P5).

    `observe` is called once a second with the move (bp, None if unknown) and keeps |move|
    for `toxicity_window_s`. `reason` pulls when the current |move| is strictly above the
    nearest-rank `toxicity_pull_pctile` quantile of the held sample, and only once
    `toxicity_min_obs` samples are held. The quantile is cached per whole second, so the sort
    runs at most once a second and a decision costs O(1) otherwise."""

    def __init__(self, p: LiveParams) -> None:
        self.p = p
        self._moves: deque[tuple[float, float]] = deque()   # (t, |move_bp|), oldest first
        self._cut_key: int | None = None
        self._cut = 0.0

    def observe(self, now: float, move_bp: float | None) -> None:
        if move_bp is None:
            return
        self._moves.append((now, abs(move_bp)))
        self._prune(now)

    def _prune(self, now: float) -> None:
        horizon = now - self.p.toxicity_window_s
        while self._moves and self._moves[0][0] < horizon:
            self._moves.popleft()

    def _quantile(self, now: float) -> float:
        if self._cut_key != int(now):
            vals = sorted(v for _, v in self._moves)
            k = max(0, math.ceil(self.p.toxicity_pull_pctile * len(vals) - 1e-9) - 1)
            self._cut, self._cut_key = vals[k], int(now)
        return self._cut

    def reason(self, now: float, move_bp: float | None) -> str | None:
        if not self.p.toxicity_pull or move_bp is None:
            return None
        self._prune(now)
        if len(self._moves) < max(1, self.p.toxicity_min_obs):
            return None
        cut = self._quantile(now)
        size = abs(move_bp)
        if size <= cut:
            return None
        return (f"toxicity pull: 1 s spot move {size:.2f} bp above "
                f"p{self.p.toxicity_pull_pctile * 100:g} {cut:.2f} bp")


@dataclass
class Switch:
    name: str
    halts: bool = True        # while tripped or latched, quoting stops and everything is cancelled
    latch: bool = False       # stays tripped until a manual reset
    state: str = "armed"      # armed | tripped | latched
    reason: str = ""
    since: float | None = None


class Switches:
    """Named kill switches and blackouts. `update` returns the transition, if any, so the
    caller logs each change once."""

    def __init__(self, *specs: Switch) -> None:
        self._sw = {s.name: s for s in specs}

    def get(self, name: str) -> Switch:
        return self._sw[name]

    def active(self, name: str) -> bool:
        return self._sw[name].state != "armed"

    def update(self, name: str, now: float, tripped: bool, reason: str = "") -> str | None:
        sw = self._sw[name]
        if sw.state == "latched":
            if tripped:
                sw.reason = reason
            return None
        if tripped:
            if sw.state == "armed":
                sw.state = "latched" if sw.latch else "tripped"
                sw.reason, sw.since = reason, now
                return sw.state
            sw.reason = reason
            return None
        if sw.state == "tripped":
            sw.state, sw.reason, sw.since = "armed", "", now
            return "cleared"
        return None

    def latch(self, name: str, now: float, reason: str) -> str | None:
        sw = self._sw[name]
        if sw.state == "latched":
            sw.reason = reason
            return None
        sw.state, sw.reason, sw.since = "latched", reason, now
        return "latched"

    def release(self, name: str, now: float) -> bool:
        sw = self._sw[name]
        if sw.state != "latched":
            return False
        sw.state, sw.reason, sw.since = "armed", "", now
        return True

    def halt_reasons(self) -> list[str]:
        return [f"{sw.name}: {sw.reason}" for sw in self._sw.values()
                if sw.halts and sw.state != "armed"]

    def as_dict(self, prefix_filter=None) -> dict[str, dict]:
        return {n: {"state": sw.state, "reason": sw.reason, "since": sw.since,
                    "halts": sw.halts, "latch": sw.latch}
                for n, sw in self._sw.items() if prefix_filter is None or prefix_filter(n)}
