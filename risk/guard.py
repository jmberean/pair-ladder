"""Pre-trade guard for the $10 MVP (plan 7.6: worst case, every resting order filled).

Loss budget used = max(0, start cash - current cash)
                 + worst-case cost of every resting order
                 + worst-case cost of orders sent but not yet seen resting
                 + the new order's worst-case cost.

Cash in open positions counts as lost (any position's worst outcome pays 0), so the
budget bounds the session's loss without tracking cost basis. Settlement credits bring
the figure back down.

The guard also caps order size, net position per market and the number of open orders,
restricts markets to allowed slug prefixes, and refuses everything once the kill file
exists or after it has tripped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from venues.pm_us.orders import worst_case_cost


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


@dataclass
class Guard:
    caps: Caps
    convention: str
    start_cash: float | None = None
    cash: float | None = None
    resting_cost: float = 0.0
    open_orders: int = 0
    net_up: dict[str, float] = field(default_factory=dict)
    pending: list[float] = field(default_factory=list)
    tripped: str | None = None

    def sync(self, cash: float, open_orders: list[dict], net_up: dict[str, float]) -> None:
        """Replace state from a reconciliation: balance, open orders, positions."""
        if self.start_cash is None:
            self.start_cash = cash
        self.cash = cash
        self.net_up = dict(net_up)
        self.open_orders = len(open_orders)
        self.resting_cost = sum(
            worst_case_cost(o["intent"], float(o["price"]["value"]),
                            float(o.get("leavesQuantity", o.get("quantity", 0))),
                            self.convention)
            for o in open_orders)
        self.pending.clear()

    def loss_used(self) -> float:
        if self.start_cash is None or self.cash is None:
            raise GuardError("guard has not been synced")
        return (max(0.0, self.start_cash - self.cash) + self.resting_cost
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
        cost = worst_case_cost(req["intent"], float(req["price"]["value"]),
                               float(req["quantity"]), self.convention)
        if cost in self.pending:
            self.pending.remove(cost)

    def check(self, req: dict) -> None:
        if reason := self.killed():
            raise GuardError(f"killed: {reason}")
        slug = req["marketSlug"]
        if not slug.startswith(self.caps.allowed_slug_prefixes):
            raise GuardError(f"market {slug} not allowed")
        qty = float(req["quantity"])
        if not 0 < qty <= self.caps.max_order_contracts:
            raise GuardError(f"size {qty} outside (0, {self.caps.max_order_contracts}]")
        if self.open_orders + len(self.pending) + 1 > self.caps.max_open_orders:
            raise GuardError("open order cap reached")
        intent = req["intent"]
        px = float(req["price"]["value"])
        q = self.net_up.get(slug, 0.0)
        after = q + (qty if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT")
                     else -qty)
        if abs(after) > self.caps.max_position_contracts:
            raise GuardError(f"position would reach {after:+g}, cap "
                             f"{self.caps.max_position_contracts:g}")
        cost = worst_case_cost(intent, px, qty, self.convention)
        used = self.loss_used()
        if used + cost > self.caps.max_loss_usd + 1e-9:
            raise GuardError(f"loss budget: used {used:.2f} + order {cost:.2f} > "
                             f"{self.caps.max_loss_usd:.2f}")
        self.pending.append(cost)
