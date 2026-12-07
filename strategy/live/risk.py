"""Breakers, limits and kill switches (plan 7.6), on top of the $10 guard (risk/guard.py).

Breakers pause quoting: markout (average 5 s markout over the last N fills below a
threshold), one-sided fill streaks, consecutive losing windows, the genuine order-error rate,
and the post-only crossing reject rate (its own, looser limit; see `on_order`). Limits block
the side that adds risk: delta dollars, terminal sd and the worst-case window loss, counted on
the worst case where every resting order fills.

Kill switches are named states (`Switches`): armed, tripped (clears by itself when its
condition clears) or latched (needs a manual reset). A switch with `halts` stops quoting and
cancels every order; a switch without it only changes how quotes are made.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from strategy.live.params import LiveParams


class Risk:
    def __init__(self, p: LiveParams) -> None:
        self.p = p
        self.pause_until = 0.0
        self.pause_reason = ""
        self.fills: deque[tuple[float, str]] = deque(maxlen=50)
        self.markouts: deque[float] = deque(maxlen=p.markout_n)
        self.losing = 0
        self.orders: deque[tuple[float, str]] = deque()   # (t, "ok" | "error" | "postonly")

    def paused(self, now: float) -> str | None:
        return self.pause_reason if now < self.pause_until else None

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
        as the denominator."""
        kind = "ok" if ok else ("postonly" if postonly else "error")
        self.orders.append((now, kind))
        self._prune(now)
        n = len(self.orders)
        if n < self.p.reject_min_orders:
            return None
        bad = sum(1 for _, k in self.orders if k == "error")
        if bad / n > self.p.reject_rate_max:
            self.pause(now, self.p.reject_pause_s, f"reject rate {bad}/{n}")
            return self.pause_reason
        pc = sum(1 for _, k in self.orders if k == "postonly")
        if (pc / n > self.p.postonly_reject_rate_max
                and self.pause(now, self.p.postonly_reject_pause_s, f"post-only rejects {pc}/{n}")):
            return self.pause_reason
        return None

    def blocked_sides(self, q: float, p_fair: float, delta_c_per_bp: float, *,
                      resting_bid: float = 0.0, resting_ask: float = 0.0,
                      size: float = 0.0) -> dict[str, str]:
        """Sides whose new quote would take the worst case past a limit, with the reason.

        Worst case counts every resting order as filled (plan 7.6): the long extreme is
        q + resting bids and the short extreme is q - resting asks. A side with nothing resting
        is checked at the size it would place (`size`), so a quote that rests is checked the
        same way it was when it was placed, and never churns at a limit's edge.
        A side is blocked only when its extreme is on the side the quote adds to (long for a
        bid, short for an ask); a reducing quote is never blocked.
        """
        out: dict[str, str] = {}
        long_x = q + (resting_bid if resting_bid > 0 else size)
        short_x = q - (resting_ask if resting_ask > 0 else size)
        if long_x > 1e-9 and (reasons := self._limit_reasons(long_x, p_fair, delta_c_per_bp)):
            out["bid"] = ", ".join(reasons)
        if short_x < -1e-9 and (reasons := self._limit_reasons(short_x, p_fair, delta_c_per_bp)):
            out["ask"] = ", ".join(reasons)
        return out

    def _limit_reasons(self, x: float, p_fair: float, delta_c_per_bp: float) -> list[str]:
        reasons = []
        if abs(x) * abs(delta_c_per_bp) / 100 >= self.p.d_max_usd_per_bp:
            reasons.append("delta dollars")
        if abs(x) * math.sqrt(max(p_fair * (1 - p_fair), 0.0)) >= self.p.v_max_usd:
            reasons.append("terminal sd")
        worst = x * p_fair if x > 0 else -x * (1 - p_fair)
        if worst >= self.p.l_w_usd:
            reasons.append("window worst case")
        return reasons

    def spot_shock(self, move_bp: float | None, sigma_bp: float) -> bool:
        if move_bp is None:
            return False
        limit = self.p.spot_shock_sigma * sigma_bp * math.sqrt(self.p.spot_shock_window_s)
        return abs(move_bp) > limit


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
