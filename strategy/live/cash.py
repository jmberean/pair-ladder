"""Expected USD cash for kill switch 11 (plan 7.6, 7.8).

Each cash movement we cause is a flow, in Up terms (venues/pm_us/orders.py intents):
  BUY_LONG   buys Up at p:            -qty x p
  SELL_LONG  sells Up at p:           +qty x p
  BUY_SHORT  opens or adds a short:   -qty x (1 - p)     (buys Down at 1 - p)
  SELL_SHORT closes a short:          +qty x (1 - p)
  taker exit fee, net of the API rebate (makers pay none, per the docs)
  settlement payout: a long pays 1 per contract if Up won, a short 1 per contract if it lost

The venue balance should equal the last balance this model agreed with plus the flows since.
A difference inside tolerance is explained and re-anchors the model. A difference that is
exactly the flows of the last `lag_s` seconds is a posting lag: the venue has not shown them
yet, so the status is "pending" and nothing is halted. A difference equal to the possible
settlement payout of windows that have ended but are not booked yet (`awaiting`, their net
positions) is also "pending": the venue credits a settlement before our settlement lookup books
it (Dec 7 live run 20261207T172759Z-18009: K11 latched on +1.00, the payout booked 280 ms later).
Any other difference is "unexplained".

Tolerance is `tol_usd` plus the rebate uncertainty: the taker fee is modelled net of the
rebate, and the venue may charge the gross until it is verified (docs/mvp_live_us.md).
With `reserve_resting`, the venue's balance is assumed to hold back the cost of resting
opening orders; the model then moves its expectation with the reserved amount.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import product

from ledger.fees import us_taker_fee


@dataclass(frozen=True)
class CashCheck:
    status: str       # "explained" | "pending" | "unexplained"
    diff: float       # venue balance minus expected, USD
    expected: float
    tol: float


def fill_flow(intent: str, price: float, qty: float) -> float:
    """Cash change of a fill, in USD (Up price `price`)."""
    if intent == "ORDER_INTENT_BUY_LONG":
        return -qty * price
    if intent == "ORDER_INTENT_SELL_LONG":
        return qty * price
    if intent == "ORDER_INTENT_BUY_SHORT":
        return -qty * (1.0 - price)
    if intent == "ORDER_INTENT_SELL_SHORT":
        return qty * (1.0 - price)
    raise ValueError(f"no cash flow for intent {intent!r}")


def position_flow(q_before: float, side: str, price: float, qty: float) -> float:
    """Cash change of a fill given the net Up position before it, in USD.

    The venue nets opposite positions in a market: a buy of Up while short releases the short's
    $1 margin per contract (cash +(1 - p), like selling Down at 1 - p), whatever intent the
    order carried; a sale of Up while long is +p. Only the part beyond flat opens a new
    position (-p for a long, -(1 - p) for a short). Dec 7 live run 20261207T174826Z-19848: a
    BUY_LONG bid filled at 0.10 while short 2; the venue showed balance -0.10 and margin -1,
    cash +0.90, and the intent-based flow (-0.10) latched kill switch 11 on +1.00."""
    if side == "bid":                              # buys Up
        close = min(qty, max(0.0, -q_before))
        return close * (1.0 - price) - (qty - close) * price
    if side == "ask":                              # sells Up
        close = min(qty, max(0.0, q_before))
        return close * price - (qty - close) * (1.0 - price)
    raise ValueError(f"side must be bid or ask, got {side!r}")


def payout(net_q: float, up: float) -> float:
    """Settlement credit for a net Up position `net_q` (negative = short) when up is 1 or 0."""
    if net_q > 0:
        return net_q * up
    if net_q < 0:
        return -net_q * (1.0 - up)
    return 0.0


def taker_fee_gross(theta: float, qty: float, price: float) -> float:
    """US taker fee before the API rebate: theta x C x p (1 - p), rounded to the cent."""
    return float(us_taker_fee(f"{theta}", f"{qty}", f"{price:.2f}"))


class CashModel:
    def __init__(self, tol_usd: float, lag_s: float, reserve_resting: bool,
                 residual_usd: float = 0.25) -> None:
        self.tol_usd, self.lag_s, self.reserve_resting = tol_usd, lag_s, reserve_resting
        # limit on the accumulated residual. Its own limit, not the per-read tolerance: cent-level
        # gaps inside the tolerance are routine (fee rounding, rebate uncertainty) and would sum
        # past 2c within a run; the guard's loss checks use the real balance either way.
        self.residual_usd = residual_usd
        self.base: float | None = None
        self.reserved0 = 0.0
        self.flows: deque[tuple[float, float]] = deque()
        self.fee_slack = 0.0
        # the sum of the small differences re-anchored inside the tolerance since the last
        # anchor or operator resync: drift that never trips the tolerance on its own (audit #12)
        self.residual = 0.0
        self.residual_over = False    # the residual is beyond the tolerance: held for review
        self._resync = False
        self.last: CashCheck | None = None

    @property
    def pending(self) -> bool:
        return self.last is not None and self.last.status == "pending"

    def flow(self, t: float, amount: float) -> None:
        if abs(amount) > 1e-12:
            self.flows.append((t, amount))

    def taker_fee(self, t: float, gross: float, rebate: float) -> None:
        net = gross * (1.0 - rebate)
        self.flow(t, -net)
        self.fee_slack += gross - net

    def unposted_debits(self, now: float) -> float:
        """Debits booked within the lag window that the balance does not show yet, while the
        balance is pending or unexplained. The guard reserves them until they post (audit #4;
        Gemini audit #8: an unexplained gap is no reason to lend that cash again). Credits are not
        counted: a credit the balance has not shown is speculative."""
        if self.last is None or self.last.status not in ("pending", "unexplained"):
            return 0.0
        return max(0.0, -sum(a for t, a in self.flows if now - t <= self.lag_s and a < 0))

    def request_resync(self) -> None:
        """Re-anchor on the next balance read (manual reset after an unexplained change)."""
        self._resync = True

    def expected(self, reserved: float) -> float:
        if self.base is None:
            raise RuntimeError("cash model has no anchor yet")
        out = self.base + sum(a for _, a in self.flows)
        if self.reserve_resting:
            out -= reserved - self.reserved0
        return out

    def check(self, now: float, balance: float, reserved: float,
              awaiting: Sequence[float] = ()) -> CashCheck:
        if self.base is None or self._resync:
            self._anchor(balance, reserved)
            self.residual, self.residual_over = 0.0, False
            self.last = CashCheck("explained", 0.0, balance, 0.0)
            return self.last
        exp = self.expected(reserved)
        diff = balance - exp
        tol = self.tol_usd + self.fee_slack
        if abs(diff) <= tol:
            if abs(diff) > 1e-6:
                self.residual += diff
            self._anchor(balance, reserved)
            status = "explained"
            self.residual_over = abs(self.residual) > self.residual_usd
            if self.residual_over:         # repeated small drifts that were never explained
                status = "unexplained"
                diff = self.residual
        else:
            recent = sum(a for t, a in self.flows if now - t <= self.lag_s)
            status = "pending" if recent and abs(diff + recent) <= tol else "unexplained"
            if status == "unexplained" and _matches_settlement(diff, awaiting, tol):
                status = "pending"
        self.last = CashCheck(status, diff, exp, tol)
        return self.last

    def _anchor(self, balance: float, reserved: float) -> None:
        self.base, self.reserved0 = balance, reserved
        self.flows.clear()
        self.fee_slack = 0.0
        self._resync = False


def _matches_settlement(diff: float, awaiting: Sequence[float], tol: float) -> bool:
    """True if `diff` equals the payouts of some of the ended, unbooked windows under some
    outcome (each window: not yet credited, Up won, or Down won). At most 6 windows are tried."""
    qs = [q for q in awaiting if abs(q) > 1e-9][:6]
    if not qs:
        return False
    options = [(0.0, payout(q, 1.0), payout(q, 0.0)) for q in qs]
    return any(abs(sum(c) - diff) <= tol and any(abs(x) > 1e-9 for x in c)
               for c in product(*options))
