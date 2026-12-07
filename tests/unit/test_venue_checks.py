"""check_good_till against the Dec 7 live wire: the order lookup lags the book."""

from __future__ import annotations

import asyncio

from venues.pm_us.venue_checks import check_good_till

SLUG = "cpc-btc-updown-5m-2026-12-07-1510z"
OID = "E67JF6G035P2"


class FakeClock:
    def __init__(self, t: float = 1_796_656_230.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.t += s


class LaggyClient:
    """Order leaves the open list at its good-till time; GET /v1/order reads NEW for `lag_reads`."""

    def __init__(self, clock: FakeClock, *, ahead_s: float, lag_reads: int) -> None:
        self.clock, self.gtt, self.lag_reads = clock, clock.t + ahead_s, lag_reads
        self.reads_after_gone = 0
        self.canceled: list[str] = []

    async def create(self, req: dict) -> dict:
        return {"id": OID, "executions": []}

    async def open_orders(self, slugs: list[str]) -> list[dict]:
        if self.clock.t < self.gtt + 0.002:
            return [{"id": OID, "state": "ORDER_STATE_NEW"}]
        return []

    async def order(self, oid: str) -> dict:
        doc = {"id": OID, "cumQuantity": 0, "leavesQuantity": 1, "state": "ORDER_STATE_NEW",
               "tif": "TIME_IN_FORCE_GOOD_TILL_DATE"}
        if self.clock.t < self.gtt:
            return doc
        self.reads_after_gone += 1
        if self.reads_after_gone <= self.lag_reads:
            return doc   # the stale read seen live on Dec 7
        return {**doc, "leavesQuantity": 0, "state": "ORDER_STATE_EXPIRED"}

    async def cancel(self, oid: str, slug: str) -> None:
        self.canceled.append(oid)


def run(lag_reads: int) -> tuple[dict, LaggyClient]:
    clock = FakeClock()
    client = LaggyClient(clock, ahead_s=5.0, lag_reads=lag_reads)
    r = asyncio.run(check_good_till(client, SLUG, ahead_s=5.0, clock=clock, sleep=clock.sleep))
    return r, client


def test_stale_new_read_after_expiry_is_reread_until_expired():
    r, _ = run(lag_reads=2)
    assert r["ok"] is True, r
    assert r["state"] == "ORDER_STATE_EXPIRED"
    assert r["state_reads"] == 3


def test_no_lag_passes_on_first_read():
    r, _ = run(lag_reads=0)
    assert r["ok"] is True
    assert r["state_reads"] == 1


def test_lookup_never_settles_fails_closed():
    r, _ = run(lag_reads=10_000)
    assert r["ok"] is False
    assert r["state"] == "ORDER_STATE_NEW"
    assert "ORDER_STATE_NEW" in r["why"]
