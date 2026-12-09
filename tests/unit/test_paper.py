"""Paper trading (venues/pm_us/paper.py): queue and fills, rejects, expiry, cancels, settlement,
the no-keyed-request guarantee, and the live app running on the paper venue. No network: the
public client talks to an httpx MockTransport."""
from __future__ import annotations

import argparse
import ast
import asyncio
import base64
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ledger.fees import us_taker_fee
from risk.guard import Caps, Guard
from strategy.live import cash
from strategy.live.app import LiveApp
from strategy.live.params import LiveParams
from strategy.mvp_maker import EventLog
from venues.pm_us import paper as paper_mod
from venues.pm_us.account import net_up
from venues.pm_us.auth import Signer
from venues.pm_us.client import ApiError, UsClient, UsSettings
from venues.pm_us.paper import PaperBooks, PaperClient
from venues.pm_us.venue_checks import GTD, good_till_iso

T0 = 1796000000.0
SLUG = "cpc-btc-updown-5m-2026-11-29-1013z"
K = 90000.0
_K_MONEY = {"value": str(K), "currency": "USD"}  # the wire shape of priceToBeat (Dec 7)
OPEN = "MARKET_STATE_OPEN"
BUY, SELL_LONG, SELL_SHORT, BUY_SHORT = ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_LONG",
                                         "ORDER_INTENT_SELL_SHORT", "ORDER_INTENT_BUY_SHORT")


class Clock:
    def __init__(self, t: float = T0 + 100) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def ms(clock: Clock) -> int:
    return int(clock.t * 1000)


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


def market(resolved_up=None, *, slug=SLUG, start=T0, end=T0 + 300) -> dict:
    m = {"slug": slug, "status": "MARKET_STATUS_OPEN", "orderPriceMinTickSize": 0.01,
         "minimumTradeQty": 0.01, "feeCoefficient": 0.11, "outcomes": ["Yes", "No"],
         "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                             "asset": {"symbol": "btc"}, "horizon": "5m", "priceToBeat": _K_MONEY,
                             "windowStart": iso(start), "windowEnd": iso(end)}}
    if resolved_up is not None:
        m["status"] = "MARKET_STATUS_RESOLVED"
        m["outcomePrices"] = ["1", "0"] if resolved_up else ["0", "1"]
    return m


class Recorder:
    """The public side of the venue: every request the paper client makes reaches this."""

    def __init__(self, doc: dict | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.doc = doc or market()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.startswith("/v1/market/slug/"):
            return httpx.Response(200, json={"market": self.doc})
        if request.url.path.endswith("/book"):
            return httpx.Response(200, json={"marketData": {}})
        return httpx.Response(500, json={"message": "unexpected"})


def settings(rate: float = 10_000.0) -> UsSettings:
    return UsSettings(api_base="https://api.test", gateway_base="https://gw.test",
                      ws_base="wss://ws.test", requests_per_second=rate, max_concurrency=8,
                      timeout_s=5.0, max_retries=0, user_agent="test", cancel_reserve=0.4)


def fake_sleep(clock: Clock, hook=None):
    async def sleep(dt: float) -> None:
        clock.t += dt
        if hook is not None:
            hook(dt)
    return sleep


def make(clock: Clock, *, latency_ms: float = 0.0, convention: str = "yes",
         start_cash: float = 10.0, doc: dict | None = None, guard=None, hook=None,
         events=None, rebate: float = 0.70) -> tuple[PaperClient, Recorder]:
    rec = Recorder(doc)
    public = UsClient(settings(), transport=httpx.MockTransport(rec))
    paper = PaperClient(public, guard if guard is not None else (lambda req: None),
                        convention=convention, latency_ms=latency_ms, start_cash=start_cash,
                        clock=clock, sleep=fake_sleep(clock, hook), events=events,
                        rebate=rebate)
    return paper, rec


def book_msg(bids, asks, *, state: str = OPEN, slug: str = SLUG) -> dict:
    def levels(xs):
        return [{"px": {"value": f"{p:.2f}", "currency": "USD"}, "qty": str(q)} for p, q in xs]
    return {"marketData": {"marketSlug": slug, "state": state, "bids": levels(bids),
                           "offers": levels(asks)}}


def book(paper: PaperClient, clock: Clock, bids, asks, *, state: str = OPEN) -> None:
    paper.on_frame(ms(clock), book_msg(bids, asks, state=state))


def print_msg(px: float, qty: float, taker_buys_up: bool, *, slug: str = SLUG) -> dict:
    """A print as the markets stream sends it: Up price, contracts, the taker's side."""
    return {"trade": {"marketSlug": slug, "id": f"tr-{px}-{qty}-{taker_buys_up}",
                      "price": {"value": f"{px:.2f}", "currency": "USD"},
                      "quantity": {"value": f"{qty:g}", "currency": "USD"},
                      "taker": {"side": "ORDER_SIDE_BUY" if taker_buys_up else "ORDER_SIDE_SELL"},
                      "maker": {"side": "ORDER_SIDE_SELL" if taker_buys_up else "ORDER_SIDE_BUY"}}}


def print_at(paper: PaperClient, clock: Clock, px, qty, taker_buys_up, *, slug=SLUG) -> None:
    paper.on_frame(ms(clock), print_msg(px, qty, taker_buys_up, slug=slug))


def req(*, slug: str = SLUG, intent: str = BUY, px: float = 0.50, qty: float = 1.0,
        post_only: bool = True, gtt: float | None = None) -> dict:
    r = {"marketSlug": slug, "intent": intent, "type": "ORDER_TYPE_LIMIT",
         "price": {"value": f"{px:.2f}", "currency": "USD"}, "quantity": qty,
         "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL", "participateDontInitiate": post_only,
         "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC"}
    if gtt is not None:
        r["tif"] = GTD
        r["goodTillTime"] = good_till_iso(gtt)
    return r


def run(coro):
    return asyncio.run(coro)


def open_ids(paper: PaperClient) -> list[str]:
    return [o["id"] for o in run(paper.open_orders())]


def state_of(paper: PaperClient, oid: str) -> str:
    return run(paper.order(oid))["state"]


def test_order_ids_are_unique_across_sessions():
    """The paper ledger persists across runs; ids restarting at paper-1 collided with earlier
    runs' fills and left them unbooked (Dec 7)."""
    ids = []
    for _ in range(2):
        clock = Clock()
        paper, _ = make(clock)
        book(paper, clock, [(0.50, 300)], [(0.51, 100)])
        ids.append(run(paper.create(req(px=0.50, qty=1)))["id"])
    assert ids[0] != ids[1]


# ---- queue position and fills -------------------------------------------------------------

def test_resting_order_joins_behind_the_displayed_size():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=5)))["id"]
    assert paper._open[oid].queue_ahead == pytest.approx(300)
    assert state_of(paper, oid) == "ORDER_STATE_NEW"


def test_prints_consume_the_queue_ahead_then_fill():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=5)))["id"]
    print_at(paper, clock, 0.50, 200, taker_buys_up=False)        # a seller hits bids at 0.50
    assert paper._open[oid].queue_ahead == pytest.approx(100)
    assert state_of(paper, oid) == "ORDER_STATE_NEW"
    print_at(paper, clock, 0.50, 150, taker_buys_up=False)        # 50 past the queue
    assert state_of(paper, oid) == "ORDER_STATE_FILLED"           # all 5 contracts
    pos = run(paper.positions())
    assert pos[SLUG]["netPositionDecimal"] == "5"
    assert run(paper.balances())[0]["currentBalance"] == f"{10.0 - 5 * 0.50:.6f}"
    assert len(paper.fills) == 1 and paper.fills[0]["qty"] == pytest.approx(5)


def test_overflow_past_the_queue_fills_partially_then_completes():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 10)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=2)))["id"]
    print_at(paper, clock, 0.50, 11, taker_buys_up=False)          # queue 10, then 1 fills us
    assert state_of(paper, oid) == "ORDER_STATE_PARTIALLY_FILLED"
    assert run(paper.order(oid))["cumQuantity"] == "1"
    print_at(paper, clock, 0.50, 1, taker_buys_up=False)
    assert state_of(paper, oid) == "ORDER_STATE_FILLED"


def test_trade_through_fills_in_full_and_prints_away_from_us_do_nothing():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.52, 300)])
    bid = run(paper.create(req(px=0.50, qty=2)))["id"]
    ask = run(paper.create(req(intent=SELL_LONG, px=0.52, qty=2)))["id"]
    print_at(paper, clock, 0.51, 5, taker_buys_up=False)           # above our bid: not ours
    assert state_of(paper, bid) == "ORDER_STATE_NEW"
    print_at(paper, clock, 0.49, 1, taker_buys_up=False)           # through our bid
    assert state_of(paper, bid) == "ORDER_STATE_FILLED"
    print_at(paper, clock, 0.51, 1, taker_buys_up=True)            # below our ask: not ours
    assert state_of(paper, ask) == "ORDER_STATE_NEW"
    print_at(paper, clock, 0.53, 1, taker_buys_up=True)            # through our ask
    assert state_of(paper, ask) == "ORDER_STATE_FILLED"


def test_size_decrease_at_our_level_is_split_pro_rata_and_increases_join_behind():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=1)))["id"]
    book(paper, clock, [(0.50, 150)], [(0.51, 100)])               # 150 cancelled
    assert paper._open[oid].queue_ahead == pytest.approx(150)      # 300 * (1 - 150 / 300)
    book(paper, clock, [(0.50, 250)], [(0.51, 100)])               # 100 added behind us
    assert paper._open[oid].queue_ahead == pytest.approx(150)
    book(paper, clock, [(0.50, 0)], [(0.51, 100)])                 # level gone
    assert paper._open[oid].queue_ahead == pytest.approx(0)


def test_prints_already_in_a_frame_are_not_counted_again_as_cancels():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=1)))["id"]
    print_at(paper, clock, 0.50, 50, taker_buys_up=False)          # queue 300 -> 250
    assert paper._open[oid].queue_ahead == pytest.approx(250)
    book(paper, clock, [(0.50, 250)], [(0.51, 100)])               # the frame shows the 50
    assert paper._open[oid].queue_ahead == pytest.approx(250)      # not a second 50


def test_a_print_between_frames_is_not_queue_ahead_of_an_order_joining_after_it():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    print_at(paper, clock, 0.50, 100, taker_buys_up=False)         # no frame yet for it
    oid = run(paper.create(req(px=0.50, qty=1)))["id"]
    assert paper._open[oid].queue_ahead == pytest.approx(200)
    book(paper, clock, [(0.50, 200)], [(0.51, 100)])               # the frame shows the 100
    assert paper._open[oid].queue_ahead == pytest.approx(200)


def test_resting_orders_show_in_the_book_the_app_reads():
    clock = Clock()
    paper, _ = make(clock)
    books = PaperBooks(paper)
    books.on_frame(ms(clock), book_msg([(0.50, 300)], [(0.51, 100)]))
    oid = run(paper.create(req(px=0.50, qty=2)))["id"]
    b = books.get(SLUG)
    assert b.bids[0] == pytest.approx((0.50, 302.0))               # our 2 on top of 300
    assert b.best_excluding("bid", {0.5: 2.0}) == pytest.approx(0.50)
    assert books.get(SLUG).asks[0] == pytest.approx((0.51, 100.0))
    assert paper._open[oid].queue_ahead == pytest.approx(300)      # the recorded book is untouched


# ---- rejects, taker orders, modify -------------------------------------------------------

def test_post_only_order_that_would_cross_is_rejected_with_the_app_s_reject_shape():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 100)], [(0.51, 100)])
    with pytest.raises(ApiError) as bid_cross:
        run(paper.create(req(px=0.51, qty=1)))
    with pytest.raises(ApiError) as ask_cross:
        run(paper.create(req(intent=SELL_LONG, px=0.50, qty=1)))
    rx = re.compile(LiveParams().postonly_reject_re, re.I)     # strategy/live/app.py uses this
    for e in (bid_cross.value, ask_cross.value):
        assert e.status == 400 and rx.search(e.body)
    assert open_ids(paper) == []


def test_taker_fee_is_the_markets_fee_coefficient_once_its_record_is_seen():
    # the default record has feeCoefficient 0.11, the value the venue charged on Dec 7
    clock = Clock()
    paper, _ = make(clock, start_cash=10.0, rebate=0.0)
    book(paper, clock, [(0.50, 100)], [(0.62, 10)])
    run(paper.market(SLUG))             # the app fetches each window's record (app.py)
    run(paper.create(req(px=0.62, qty=2, post_only=False)))
    fill = paper.fills[0]
    assert fill["theta_src"] == "market" and fill["fee"] == 0.05
    assert run(paper.balances())[0]["currentBalance"] == f"{10.0 - 2 * 0.62 - 0.05:.6f}"


def test_taker_fee_falls_back_to_theta_for_a_market_whose_record_was_never_seen():
    clock = Clock()
    paper, _ = make(clock, start_cash=10.0, rebate=0.0)
    book(paper, clock, [(0.50, 100)], [(0.62, 10)])
    run(paper.create(req(px=0.62, qty=2, post_only=False)))
    fill = paper.fills[0]
    assert fill["theta_src"] == "fallback"
    assert fill["fee"] == float(us_taker_fee("0.0695", "2", "0.62"))   # 0.03


def test_a_negative_fee_coefficient_in_a_record_is_not_learned():
    clock = Clock()
    doc = market()
    doc["feeCoefficient"] = -0.5
    paper, _ = make(clock, doc=doc, start_cash=10.0, rebate=0.0)
    book(paper, clock, [(0.50, 100)], [(0.62, 10)])
    run(paper.market(SLUG))
    run(paper.create(req(px=0.62, qty=2, post_only=False)))
    assert paper.fills[0]["theta_src"] == "fallback"


def test_taker_order_takes_the_book_and_pays_the_net_fee():
    clock = Clock()
    paper, _ = make(clock, start_cash=10.0)
    book(paper, clock, [(0.50, 100)], [(0.51, 10)])
    out = run(paper.create(req(px=0.51, qty=2, post_only=False)))
    assert out["executions"][0]["price"]["value"] == "0.51"
    assert open_ids(paper) == []
    fee = float(us_taker_fee("0.0695", "2.0", "0.51")) * (1 - 0.70)
    assert run(paper.balances())[0]["currentBalance"] == \
        f"{10.0 - 2 * 0.51 - fee:.6f}"


def test_modify_is_cancel_replace_in_place_and_loses_queue_position():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300), (0.49, 40)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=2)))["id"]
    print_at(paper, clock, 0.50, 100, taker_buys_up=False)
    run(paper.modify(oid, req(px=0.49, qty=2), BUY))
    o = run(paper.open_orders())[0]
    assert o["id"] == oid and o["price"]["value"] == "0.49"
    assert paper._open[oid].queue_ahead == pytest.approx(40)


# ---- good-till-date, cancels, halts --------------------------------------------------------

def test_good_till_date_order_expires_on_time_and_cannot_fill_after_expiry():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 0.5)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=1, gtt=clock.t + 5)))["id"]
    clock.t += 4.9
    assert open_ids(paper) == [oid]
    clock.t += 0.2
    assert open_ids(paper) == []
    assert state_of(paper, oid) == "ORDER_STATE_EXPIRED"
    print_at(paper, clock, 0.49, 1, taker_buys_up=False)           # after expiry: no fill
    assert run(paper.order(oid))["cumQuantity"] == "0"


def test_cancel_cancel_all_and_a_cancel_that_lost_to_a_fill():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    a = run(paper.create(req(px=0.50, qty=1)))["id"]
    b = run(paper.create(req(px=0.50, qty=1)))["id"]
    run(paper.cancel(a, SLUG))
    assert state_of(paper, a) == "ORDER_STATE_CANCELED"
    with pytest.raises(ApiError) as e:
        run(paper.cancel(a, SLUG))
    assert e.value.status == 404
    assert run(paper.cancel_all([SLUG])) == [b]
    assert open_ids(paper) == []
    c = run(paper.create(req(px=0.50, qty=1)))["id"]
    print_at(paper, clock, 0.50, 400, taker_buys_up=False)         # c fills
    with pytest.raises(ApiError):
        run(paper.cancel(c, SLUG))
    assert state_of(paper, c) == "ORDER_STATE_FILLED"


def test_halted_market_cancels_resting_orders_and_refuses_new_ones():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=1)))["id"]
    book(paper, clock, [(0.50, 300)], [(0.51, 100)], state="MARKET_STATE_HALTED")
    assert state_of(paper, oid) == "ORDER_STATE_CANCELED"
    with pytest.raises(ApiError, match="not open"):
        run(paper.create(req(px=0.50, qty=1)))


def test_order_before_any_book_or_with_a_bad_price_is_refused():
    clock = Clock()
    paper, _ = make(clock)
    with pytest.raises(ApiError, match="no venue book"):
        run(paper.create(req(px=0.50, qty=1)))
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    off_tick = req(px=0.50, qty=1)
    off_tick["price"]["value"] = "0.505"
    with pytest.raises(ApiError, match="tick"):
        run(paper.create(off_tick))
    with pytest.raises(ApiError, match="minimum"):
        run(paper.create(req(px=0.50, qty=0.001)))


def test_in_flight_cancel_loses_to_a_fill_that_lands_before_the_venue_sees_it():
    clock = Clock()
    armed = [False]
    holder: dict[str, PaperClient] = {}

    def print_during_transit(dt: float) -> None:      # runs inside the cancel's transit
        if armed[0]:
            armed[0] = False
            print_at(holder["p"], clock, 0.50, 400, taker_buys_up=False)

    paper, _ = make(clock, latency_ms=200, hook=print_during_transit)   # 0.1 s each way
    holder["p"] = paper
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=1)))["id"]
    armed[0] = True
    with pytest.raises(ApiError):
        run(paper.cancel(oid, SLUG))
    assert state_of(paper, oid) == "ORDER_STATE_FILLED"


def test_latency_is_a_round_trip_split_around_the_venue_action():
    clock = Clock()
    paper, _ = make(clock, latency_ms=150)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    t0 = clock.t
    run(paper.create(req(px=0.50, qty=1)))
    assert clock.t - t0 == pytest.approx(0.15)
    assert paper.log.calls[-1][2] == 200


# ---- settlement ----------------------------------------------------------------------------

def test_long_pays_one_per_winning_contract_and_the_position_expires():
    clock = Clock()
    doc = market()
    paper, _ = make(clock, doc=doc)
    book(paper, clock, [(0.40, 300)], [(0.41, 100)])
    run(paper.create(req(px=0.40, qty=2)))
    print_at(paper, clock, 0.40, 400, taker_buys_up=False)
    assert run(paper.positions())[SLUG]["netPositionDecimal"] == "2"
    run(paper.create(req(px=0.40, qty=1)))         # still resting when the window resolves
    paper._pub = UsClient(settings(), transport=httpx.MockTransport(
        Recorder(market(resolved_up=True))))
    run(paper.market(SLUG))
    assert run(paper.balances())[0]["currentBalance"] == f"{10.0 - 0.8 + 2.0:.6f}"
    assert open_ids(paper) == []
    assert net_up(run(paper.positions())) == {}               # expired: the app ignores it


def test_short_pays_one_when_up_loses():
    clock = Clock()
    paper, _ = make(clock)
    book(paper, clock, [(0.59, 100)], [(0.60, 300)])
    run(paper.create(req(intent=BUY_SHORT, px=0.60, qty=1)))   # open a short: Up at 0.60
    print_at(paper, clock, 0.61, 400, taker_buys_up=True)
    assert run(paper.positions())[SLUG]["netPositionDecimal"] == "-1"
    assert run(paper.balances())[0]["currentBalance"] == f"{10.0 - 0.4:.6f}"
    paper._pub = UsClient(settings(), transport=httpx.MockTransport(
        Recorder(market(resolved_up=False))))
    run(paper.market(SLUG))
    assert run(paper.balances())[0]["currentBalance"] == f"{10.0 - 0.4 + 1.0:.6f}"


def test_fill_and_payout_cash_match_the_live_cash_model():
    for intent in (BUY, SELL_LONG, BUY_SHORT, SELL_SHORT):
        for px in (0.05, 0.37, 0.5, 0.93):
            for qty in (0.01, 1.0, 5.0):
                assert paper_mod._fill_flow(intent, px, qty) == \
                    pytest.approx(cash.fill_flow(intent, px, qty))
    for net in (-3.0, -0.5, 0.0, 0.5, 3.0):
        for up in (0.0, 1.0):
            assert paper_mod._payout(net, up) == pytest.approx(cash.payout(net, up))


# ---- the no-keyed-request guarantee --------------------------------------------------------

def test_no_keyed_request_is_ever_sent_and_the_client_holds_no_credentials():
    clock = Clock()
    rec = Recorder()
    paper = PaperClient(UsClient(settings(), transport=httpx.MockTransport(rec)),
                        lambda r: None, clock=clock, sleep=fake_sleep(clock))
    assert not hasattr(paper, "signer")
    assert paper._pub.signer is None
    assert not any(isinstance(v, Signer) for v in vars(paper).values())
    assert not any(isinstance(v, Signer) for v in vars(paper._pub).values() if v is not None)

    run(paper.market(SLUG))                                   # public reads do reach the wire
    run(paper.book(SLUG))
    assert len(rec.requests) == 2
    assert all(r.method == "GET" for r in rec.requests)
    assert all("x-pm-access-key" not in {k.lower() for k in r.headers} for r in rec.requests)

    before = len(rec.requests)
    book(paper, clock, [(0.50, 300)], [(0.51, 100)])
    oid = run(paper.create(req(px=0.50, qty=1)))["id"]
    run(paper.modify(oid, req(px=0.49, qty=1), BUY))
    run(paper.balances())
    run(paper.positions())
    run(paper.open_orders([SLUG]))
    run(paper.order(oid))
    run(paper.cancel(oid, SLUG))
    run(paper.cancel_all([SLUG]))
    async def open_private_stream() -> None:
        async with paper.private_stream():
            pass

    run(open_private_stream())
    paper.rate_stats()
    assert len(rec.requests) == before, "a simulated call reached the transport"


def test_a_keyed_call_on_the_public_client_raises_and_sends_nothing():
    rec = Recorder()
    public = UsClient(settings(), transport=httpx.MockTransport(rec))
    with pytest.raises(RuntimeError, match="no signer"):
        run(public._call("GET", "/v1/account/balances"))
    assert rec.requests == []


def test_paper_refuses_a_public_client_that_holds_a_signer():
    signer = Signer.from_secret("kid-test", base64.b64encode(bytes(range(32))).decode())
    with pytest.raises(ValueError, match="no signer"):
        PaperClient(UsClient(settings(), signer=signer))


def test_paper_module_does_not_import_the_signer_or_the_signed_stream():
    tree = ast.parse(Path(paper_mod.__file__).read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    assert "venues.pm_us.auth" not in mods and "venues.pm_us.ws" not in mods


def test_rate_stats_have_the_real_client_s_shape():
    clock = Clock()
    paper, _ = make(clock)
    real = UsClient(settings()).rate_stats()
    run(paper.balances())
    assert set(paper.rate_stats()) == set(real)
    assert 0.0 <= paper.rate_headroom() <= 1.0


# ---- the live app on the paper venue -------------------------------------------------------

class FakeFeed:
    """The index feed the app reads (same surface as tests/unit/test_live_app.py)."""

    def __init__(self, clock: Clock) -> None:
        self.clock, self.level = clock, K * (1 + 3e-4)
        self.n_ret, self.var_ewma, self.books = 100, (0.7e-4) ** 2, {}

    @property
    def now_t(self):
        return self.clock.t

    def staleness(self, now, a, b):
        return None

    def s_e_bp(self):
        return 0.2

    def sigma(self, lo, hi):
        return 0.7e-4

    def move_bp(self, now, w):
        return 0.0

    def i_hat(self):
        return self.level

    def print_at(self, t):
        return self.level if t <= self.clock.t else None

    def mean_prints(self, last):
        return K

    def last_resid_bp(self, n):
        return [0.1, -0.1, 0.1]


class FakeStream:
    async def add(self, kind, slugs):
        return None

    async def run(self):
        await asyncio.sleep(3600)


def _us_paper_args(**kw) -> argparse.Namespace:
    base = {"env": "live_us", "duration": None, "ui_port": 8766, "latency_ms": 150.0,
            "start_cash": 10.0, "venue_convention": "yes", "no_browser": True}
    return argparse.Namespace(**{**base, **kw})


def test_us_paper_fails_clearly_without_the_read_key(monkeypatch, capsys, tmp_path):
    import copy

    import cli
    from config import loader
    from venues.pm_us import auth

    def no_key(cfg):
        raise auth.CredentialError("no Keychain item for account 'pair-ladder'")

    monkeypatch.setattr(auth, "load_signer", no_key)
    cfg = copy.deepcopy(loader.load("live_us"))
    cfg["guard"]["kill_file"] = str(tmp_path / "KILL")
    cfg["data_root"] = str(tmp_path / "live")
    assert cli.cmd_us_paper(_us_paper_args(), cfg) == 2
    out = capsys.readouterr().out
    assert "read key" in out and "no Keychain item" in out


def test_us_paper_refuses_to_start_with_the_kill_file_present(monkeypatch, capsys, tmp_path):
    import copy

    import cli
    from config import loader
    from venues.pm_us import auth

    monkeypatch.setattr(auth, "load_signer", lambda cfg: pytest.fail("no key read on kill"))
    cfg = copy.deepcopy(loader.load("live_us"))
    cfg["data_root"] = str(tmp_path)
    cfg["guard"]["kill_file"] = str(tmp_path / "KILL")
    paper_kill = tmp_path / "paper" / "KILL"
    paper_kill.parent.mkdir(parents=True)
    paper_kill.write_text("")
    assert cli.cmd_us_paper(_us_paper_args(), cfg) == 2
    assert "kill file" in capsys.readouterr().out


def test_us_paper_ignores_live_kill_file(monkeypatch, capsys, tmp_path):
    import copy

    import cli
    from config import loader
    from venues.pm_us import auth

    called: list[bool] = []

    def no_key(cfg):
        called.append(True)
        raise auth.CredentialError("sentinel after kill check")

    monkeypatch.setattr(auth, "load_signer", no_key)
    cfg = copy.deepcopy(loader.load("live_us"))
    cfg["data_root"] = str(tmp_path)
    (tmp_path / "KILL").write_text("")
    cfg["guard"]["kill_file"] = str(tmp_path / "KILL")
    assert cli.cmd_us_paper(_us_paper_args(), cfg) == 2
    out = capsys.readouterr().out
    assert called and "kill file" not in out and "read key" in out


def test_live_app_runs_its_checks_quotes_and_books_a_fill_on_the_paper_venue(
        tmp_path: Path, monkeypatch):
    clock = Clock(T0 + 100)
    monkeypatch.setattr(time, "time", lambda: clock.t)
    guard = Guard(Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL"), "unverified")
    events = EventLog(tmp_path / "paper")
    paper, _ = make(clock, convention="yes", guard=guard.check, events=events,
                    doc=market(), latency_ms=0)
    books = PaperBooks(paper)
    app = LiveApp(paper, guard, LiveParams(), "unverified", EventLog(tmp_path / "ev"),
                  FakeFeed(clock), books, FakeStream(), clock_probe=lambda: (0.0, 0.1))
    app._sleep = fake_sleep(clock)
    run(app.clock_check(clock.t))

    def frame() -> None:                   # through PaperBooks, as the stream delivers it
        books.on_frame(ms(clock), book_msg([(0.74, 300)], [(0.75, 300)]))

    for _ in range(40):                    # checks first (they move the clock), then quotes
        frame()
        run(app.tick(clock.t))
        if app.gtd_checked and app.conv_checked and open_ids(paper):
            break
    assert app.gtd_checked and app.conv_checked
    assert app.gtd_on is True and app.conv == "yes"            # the paper venue's answers
    assert any(c.get("check") == "good_till_date" and c.get("ok") for c in app.checks)
    assert any(c.get("check") == "short_price_convention" and c.get("convention") == "yes"
               for c in app.checks)
    orders = run(paper.open_orders())
    assert orders, app.decision.reason
    bid = min((o for o in orders if o["intent"] == BUY), key=lambda o: float(o["price"]["value"]))
    px = float(bid["price"]["value"])
    books.on_frame(ms(clock), print_msg(round(px - 0.01, 2), 5, taker_buys_up=False))
    clock.t += app.p.reconcile_orders_s + 0.5
    frame()
    run(app.tick(clock.t))
    assert any(f.side == "bid" for f in app.fills)
    assert app.q.get(SLUG, 0.0) > 0
    text = "".join(p.read_text() for p in (tmp_path / "paper").glob("events_*.jsonl"))
    assert '"paper_queue"' in text and '"paper_fill"' in text


def test_fractional_quantities_keep_full_precision():
    """A fractional paper fill must reach the app exactly: `:g` cut the position to six
    significant digits and latched K9 on a 3e-6 gap (paper run 20261208T203005Z-46299)."""
    assert paper_mod._dec(2.0166233) == "2.0166233"
    assert paper_mod._dec(5.0) == "5" and paper_mod._dec(-1.0) == "-1"
    q = 1.99 + 0.0266233
    assert abs(float(paper_mod._dec(q)) - q) < 1e-12
