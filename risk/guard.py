"""Pre-trade guard for the $10 MVP (plan 7.6: worst case, every resting order filled).

Loss budget used = max(0, start cash - current cash)
                 + worst-case cost of every resting order
                 + worst-case cost of orders sent but not yet seen resting
                 + the new order's worst-case cost.

Cash in open positions counts as lost (any position's worst outcome pays 0), so the
budget bounds the session's loss without tracking cost basis. Settlement credits bring
the figure back down.

The budget is per trading day across restarts when an anchor is set: the app reads the
day's anchor cash from risk/anchor.py and calls `set_anchor`. Without an anchor the budget
counts from the first balance this process sees (the old behaviour).

A reducing order (SELL_LONG, SELL_SHORT) costs nothing while it closes the position held.
Contracts past the held position open the other side and are charged (audit M1). The
charge is the increment in the worst case over all reducing orders of that intent on the
market, resting and pending together, so the charges add up to that worst case.

The guard also caps order size, net position per market and the number of open orders,
restricts markets to allowed slug prefixes, and refuses everything once the kill file
exists or after it has tripped.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

from venues.pm_us.orders import reduce_excess_cost, worst_case_cost

REDUCE_INTENTS = ("ORDER_INTENT_SELL_LONG", "ORDER_INTENT_SELL_SHORT")


class GuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class Caps:
    max_loss_usd: float
    max_order_contracts: float
    max_position_contracts: float
    max_open_orders: int
    allowed_slug_prefixes: tuple[str, ...]
    kill_file: Path

    @classmethod
    def from_config(cls, cfg: dict) -> Caps:
        g = cfg["guard"]
        return cls(float(g["max_loss_usd"]), float(g["max_order_contracts"]),
                   float(g["max_position_contracts"]), int(g["max_open_orders"]),
                   tuple(g["allowed_slug_prefixes"]), Path(g["kill_file"]))


UP_INTENTS = ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT")   # orders that add to net Up


@dataclass
class Guard:
    caps: Caps
    convention: str
    start_cash: float | None = None
    anchor_cash: float | None = None
    cash: float | None = None
    resting_cost: float = 0.0
    open_orders: int = 0
    unposted: float = 0.0        # debits booked but not yet in `cash` (see `sync`)
    net_up: dict[str, float] = field(default_factory=dict)
    pending: list[float] = field(default_factory=list)
    tripped: str | None = None
    # (slug, intent) -> (price, qty) of each resting reducing order, from the last sync
    resting_legs: dict[tuple[str, str], list[tuple[float, float]]] = field(default_factory=dict)
    # slug -> (contracts resting that would add to net Up, contracts that would subtract), from
    # the last sync: the position cap counts them as filled (Codex audit #5, Dec 9)
    resting_dir: dict[str, list[float]] = field(default_factory=dict)
    # (slug, intent, price, qty) of each pending charge, parallel to `pending`
    _pending_keys: list[tuple] = field(default_factory=list, init=False, repr=False)

    def set_anchor(self, cash: float) -> None:
        """Start the budget from `cash`, the day's anchor (risk/anchor.py). It also replaces a
        start_cash taken by an earlier sync, so it may be called after the first sync."""
        if (not isinstance(cash, (int, float)) or isinstance(cash, bool)
                or not math.isfinite(cash) or cash < 0):
            raise ValueError(f"anchor cash {cash!r} must be a finite non-negative number")
        self.anchor_cash = float(cash)
        self.start_cash = float(cash)

    def sync(self, cash: float, open_orders: list[dict], net_up: dict[str, float],
             unposted: float = 0.0) -> None:
        """Replace state from a reconciliation: balance, open orders, positions.

        `open_orders` is the venue's listing plus every order the app still tracks that the
        listing omits (a new order can be hidden for a few seconds; its reservation must not be
        released by that, audit #3). `unposted` is the debit booked but not yet in `cash`: the
        spend is reserved until the balance shows it (audit #4)."""
        if self.start_cash is None:
            self.start_cash = self.anchor_cash if self.anchor_cash is not None else cash
        self.cash = cash
        self.unposted = max(0.0, float(unposted))
        self.net_up = dict(net_up)
        self.open_orders = len(open_orders)
        self.resting_cost = sum(
            worst_case_cost(o["intent"], float(o["price"]["value"]),
                            float(o.get("leavesQuantity", o.get("quantity", 0))),
                            self.convention)
            for o in open_orders)
        self.resting_legs = {}
        self.resting_dir = {}
        for o in open_orders:
            qty = float(o.get("leavesQuantity", o.get("quantity", 0)))
            d = self.resting_dir.setdefault(o.get("marketSlug") or "?", [0.0, 0.0])
            d[0 if o["intent"] in UP_INTENTS else 1] += qty
        for o in open_orders:
            intent = o["intent"]
            if intent not in REDUCE_INTENTS:
                continue
            px = float(o["price"]["value"])
            qty = float(o.get("leavesQuantity", o.get("quantity", 0)))
            slug = o.get("marketSlug")
            if slug is None:
                # Not attributable to a position: charge it as if it opened (fail closed).
                self.resting_cost += reduce_excess_cost(intent, px, qty, 0.0, self.convention)
                continue
            self.resting_legs.setdefault((slug, intent), []).append((px, qty))
        for (slug, intent), legs in self.resting_legs.items():
            self.resting_cost += _worst_excess(intent, legs, self._held(slug, intent),
                                               self.convention)
        self.pending.clear()
        self._pending_keys.clear()

    def loss_used(self) -> float:
        if self.start_cash is None or self.cash is None:
            raise GuardError("guard has not been synced")
        return (max(0.0, self.start_cash - (self.cash - self.unposted)) + self.resting_cost
                + sum(self.pending))

    def killed(self) -> str | None:
        if self.tripped:
            return self.tripped
        if self.caps.kill_file.exists():
            self.tripped = f"kill file {self.caps.kill_file} present"
        return self.tripped

    def trip(self, reason: str) -> None:
        self.tripped = self.tripped or reason

    def release(self, req: dict) -> None:
        """A create the venue refused outright (a definite 4xx: it rests nowhere). Its worst-case
        cost stops counting at once, rather than at the next reconcile (up to 5 s later). An
        unknown outcome (OrderStateUnknown) is never released: the order may be resting."""
        key = _order_key(req)
        if key not in self._pending_keys:
            return
        if len(self.pending) != len(self._pending_keys):
            return  # pending was edited outside the guard: keep the charge (fail closed)
        i = self._pending_keys.index(key)
        del self._pending_keys[i]
        del self.pending[i]
        if key[1] in REDUCE_INTENTS:
            self._recharge(key[0], key[1])

    def check(self, req: dict) -> None:
        if reason := self.killed():
            raise GuardError(f"killed: {reason}")
        slug = req["marketSlug"]
        if not slug.startswith(self.caps.allowed_slug_prefixes):
            raise GuardError(f"market {slug} not allowed")
        px, qty = _order_numbers(req)
        if not 0 < qty <= self.caps.max_order_contracts:
            raise GuardError(f"size {qty} outside (0, {self.caps.max_order_contracts}]")
        if self.open_orders + len(self.pending) + 1 > self.caps.max_open_orders:
            raise GuardError("open order cap reached")
        intent = req["intent"]
        q = self.net_up.get(slug, 0.0)
        up = intent in UP_INTENTS
        # Count every resting and pending order on the same side as filled (Codex audit #5): the
        # cap must hold in the worst case, not just against the synced position.
        rest_up, rest_dn = self.resting_dir.get(slug, [0.0, 0.0])
        pend_up = sum(k[3] for k in self._pending_keys if k[0] == slug and k[1] in UP_INTENTS)
        pend_dn = sum(k[3] for k in self._pending_keys if k[0] == slug and k[1] not in UP_INTENTS)
        after = (q + rest_up + pend_up + qty) if up else (q - rest_dn - pend_dn - qty)
        if abs(after) > self.caps.max_position_contracts and abs(after) > abs(q):
            raise GuardError(f"position could reach {after:+g} with resting orders, cap "
                             f"{self.caps.max_position_contracts:g}")
        cost = worst_case_cost(intent, px, qty, self.convention)
        if intent in REDUCE_INTENTS:
            cost += self._reduce_increment(slug, intent, px, qty)
        used = self.loss_used()
        if used + cost > self.caps.max_loss_usd + 1e-9:
            raise GuardError(f"loss budget: used {used:.2f} + order {cost:.2f} > "
                             f"{self.caps.max_loss_usd:.2f}")
        self.pending.append(cost)
        self._pending_keys.append(_order_key(req))

    def _held(self, slug: str, intent: str) -> float:
        """Contracts the synced position can close with this reducing intent."""
        q = self.net_up.get(slug, 0.0)
        return max(q, 0.0) if intent == "ORDER_INTENT_SELL_LONG" else max(-q, 0.0)

    def _group_legs(self, slug: str, intent: str) -> list[tuple[float, float]]:
        """Resting legs, then pending ones, of one reducing intent on one market."""
        legs = list(self.resting_legs.get((slug, intent), []))
        legs += [(k[2], k[3]) for k in self._pending_keys if k[0] == slug and k[1] == intent]
        return legs

    def _reduce_increment(self, slug: str, intent: str, px: float, qty: float) -> float:
        """What a new reducing order adds to the group's worst case (resting and pending)."""
        legs = self._group_legs(slug, intent)
        held = self._held(slug, intent)
        before = _worst_excess(intent, legs, held, self.convention)
        after = _worst_excess(intent, legs + [(px, qty)], held, self.convention)
        return max(0.0, after - before)

    def _recharge(self, slug: str, intent: str) -> None:
        """After a pending reducing leg left, re-derive the charges of the legs after it, so
        the group's charges still add up to its worst case (each pays its increment)."""
        legs = list(self.resting_legs.get((slug, intent), []))
        held = self._held(slug, intent)
        prev = _worst_excess(intent, legs, held, self.convention)
        for i, k in enumerate(self._pending_keys):
            if k[0] == slug and k[1] == intent:
                legs.append((k[2], k[3]))
                now = _worst_excess(intent, legs, held, self.convention)
                self.pending[i] = max(0.0, now - prev)
                prev = now


def _order_numbers(req: dict) -> tuple[float, float]:
    """The order's price and quantity, as numbers. A NaN or infinite value, a price outside
    [0.01, 0.99] or a quantity of zero or less is refused: NaN fails every comparison that
    would stop it and then poisons the loss budget (audit W6-5)."""
    try:
        px = float(req["price"]["value"])
        qty = float(req["quantity"])
    except (KeyError, TypeError, ValueError) as e:
        raise GuardError(f"malformed order: {e!r}") from e
    if not math.isfinite(px) or not 0.01 <= px <= 0.99:
        raise GuardError(f"price {px} outside [0.01, 0.99]")
    if not math.isfinite(qty) or qty <= 0:
        raise GuardError(f"quantity {qty} is not a positive finite number")
    return px, qty


def _order_key(req: dict) -> tuple:
    return (req["marketSlug"], req["intent"], float(req["price"]["value"]),
            float(req["quantity"]))


def _worst_excess(intent: str, legs: list[tuple[float, float]], held: float,
                  convention: str) -> float:
    """Worst case for reducing legs on one market and intent. Whatever fills beyond `held`
    is the most expensive contracts, so the excess lands on the costliest legs first."""
    excess = max(0.0, sum(qty for _, qty in legs) - held)
    total = 0.0
    by_unit = sorted(legs, key=lambda leg: reduce_excess_cost(intent, leg[0], 1.0, 0.0,
                                                              convention), reverse=True)
    for px, qty in by_unit:
        take = min(qty, excess)
        total += reduce_excess_cost(intent, px, take, 0.0, convention)
        excess -= take
    return total
