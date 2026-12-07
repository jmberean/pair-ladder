import asyncio
import base64
import gzip
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import polars as pl
import pytest
from websockets.asyncio.server import serve

from recorder.store import Store
from recorder.us_stream import (
    RecordParams,
    UsRecorder,
    frame_kind,
    iso_ms,
    num,
    parse_book,
    parse_trade,
    settlement_row,
)
from venues.pm_us.auth import Signer
from venues.pm_us.client import UsClient, UsSettings
from venues.pm_us.ws import MARKET_DATA, MARKETS_PATH, TRADE, MarketStream, subscribe_msg

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pm_us_market_btc5m_resolved.json"
SIGNER = Signer.from_secret("kid", base64.b64encode(bytes(range(32))).decode())

TRADE_MSG = {"requestId": "pl-t-1", "subscriptionType": TRADE, "trade": {
    "marketSlug": "s5", "price": {"value": "0.555", "currency": "USD"},
    "quantity": {"value": "0.50", "currency": "USD"}, "tradeTime": "2024-01-15T10:30:00Z",
    "maker": {"side": "ORDER_SIDE_BUY", "intent": "ORDER_INTENT_BUY_LONG"},
    "taker": {"side": "ORDER_SIDE_SELL", "intent": "ORDER_INTENT_SELL_LONG"}}}

# A real print from the first live run (2026-12-06): a taker buying Down (BUY_SHORT) is an
# Up-book SELL at the Up price, and the maker's intent is undefined.
LIVE_TRADE = {"requestId": "pl-t-1", "subscriptionType": TRADE, "trade": {
    "marketSlug": "cpc-btc-updown-5m-2026-12-06-1725z",
    "price": {"value": "0.7500", "currency": "USD"},
    "quantity": {"value": "6.7200", "currency": "USD"},
    "tradeTime": "2026-12-06T17:26:14.223165905Z",
    "maker": {"side": "ORDER_SIDE_BUY", "intent": "ORDER_INTENT_UNDEFINED",
              "outcomeSide": "OUTCOME_SIDE_UNSPECIFIED", "action": "ORDER_ACTION_UNSPECIFIED"},
    "taker": {"side": "ORDER_SIDE_SELL", "intent": "ORDER_INTENT_BUY_SHORT",
              "outcomeSide": "OUTCOME_SIDE_NO", "action": "ORDER_ACTION_BUY"},
    "id": "E5MXDPVGD68A", "state": "TRADE_STATE_NEW"}}

BOOK_MSG = {"requestId": "pl-b-2", "subscriptionType": MARKET_DATA, "marketData": {
    "marketSlug": "s5",
    "bids": [{"px": {"value": "0.54", "currency": "USD"}, "qty": "120"},
             {"px": {"value": "0.53", "currency": "USD"}, "qty": "40.5"}],
    "offers": [{"px": {"value": "0.56", "currency": "USD"}, "qty": "80"}],
    "state": "MARKET_STATE_OPEN",
    "stats": {"lastTradePx": {"value": "0.555", "currency": "USD"}, "sharesTraded": "1000"},
    "transactTime": "2024-01-15T10:30:00.123456789Z"}}


# ---- parsing -----------------------------------------------------------------------------

def test_num_and_iso_ms():
    assert num({"value": "0.55", "currency": "USD"}) == 0.55
    assert num("3") == 3.0 and num(None) is None and num("x") is None
    base = int(datetime(2024, 1, 15, 10, 30, tzinfo=UTC).timestamp() * 1000)
    assert iso_ms("2024-01-15T10:30:00Z") == base
    assert iso_ms("2024-01-15T10:30:00.123456789Z") == base + 123
    assert iso_ms("2024-01-15T10:30:00.5+00:00") == base + 500
    assert iso_ms(base) == base and iso_ms(base // 1000) == base
    assert iso_ms(base * 1_000_000) == base and iso_ms("junk") is None


def test_parse_trade_keeps_both_sides_and_units():
    r = parse_trade(TRADE_MSG, 7)
    assert r["slug"] == "s5" and r["price"] == 0.555 and r["qty"] == 0.5
    assert r["qty_unit"] == "USD" and r["recv_ms"] == 7 and r["request_id"] == "pl-t-1"
    assert r["taker_intent"] == "ORDER_INTENT_SELL_LONG"
    assert r["maker_side"] == "ORDER_SIDE_BUY"
    assert r["trade_ms"] == iso_ms("2024-01-15T10:30:00Z")
    snake = {"request_id": "x", "trade": {"market_slug": "s5", "price": "0.4",
                                          "quantity": "2", "trade_time": 1700000000000}}
    r2 = parse_trade(snake, 1)
    assert r2["price"] == 0.4 and r2["qty"] == 2 and r2["trade_ms"] == 1700000000000
    assert parse_trade({"trade": {}}, 1) is None


def test_parse_live_short_print_in_up_terms():
    r = parse_trade(LIVE_TRADE, 1)
    assert r["price"] == 0.75 and r["qty"] == 6.72 and r["taker_buys_up"] is False
    assert r["taker_intent"] == "ORDER_INTENT_BUY_SHORT"
    assert r["taker_outcome_side"] == "OUTCOME_SIDE_NO" and r["taker_action"] == "ORDER_ACTION_BUY"
    assert r["maker_intent"] == "ORDER_INTENT_UNDEFINED" and r["maker_side"] == "ORDER_SIDE_BUY"
    assert r["trade_id"] == "E5MXDPVGD68A" and r["state"] == "TRADE_STATE_NEW"
    assert r["trade_ms"] % 1000 == 223
    assert parse_trade({"trade": {"marketSlug": "s", "taker": {}}}, 1)["taker_buys_up"] is None


def test_parse_book_top_levels_best_first():
    r = parse_book(BOOK_MSG, 9, levels=1)
    assert r["best_bid"] == 0.54 and r["best_ask"] == 0.56 and r["bid_size"] == 120
    assert r["bid_px"] == [0.54] and r["n_bid_levels"] == 2
    assert r["shares_traded"] == 1000 and r["last_trade"] == 0.555
    assert r["server_ms"] % 1000 == 123


def test_tenor_s():
    from recorder.us_stream import tenor_s
    assert [tenor_s(h) for h in ("5m", "15m", "1h", "1d")] == [300, 900, 3600, 86400]


def test_frame_kind():
    assert frame_kind(TRADE_MSG) == "trade" and frame_kind(BOOK_MSG) == "book"
    assert frame_kind({"market_data_lite": {}}) == "lite"
    assert frame_kind({"request_id": "x", "error": "bad"}) == "error"
    assert frame_kind({"foo": 1}) == "other"


def test_settlement_row_from_live_fixture():
    m = json.loads(FIX.read_text())["market"]
    r = settlement_row(m, 1)
    assert r["product"] == "btc-5m" and r["up_won"] is False
    assert r["window_start"] == int(datetime(2026, 12, 5, 12, tzinfo=UTC).timestamp())
    assert r["window_end"] - r["window_start"] == 300
    assert r["price_to_beat"] == 43338.18 and r["index_symbol"] == "BRTI"
    assert r["fee_coefficient"] == 0.11 and r["tick"] == 0.01
    assert settlement_row({**m, "status": "MARKET_STATUS_OPEN"}, 1) is None
    with pytest.raises(ValueError):
        settlement_row({**m, "outcomePrices": '["0.5","0.5"]'}, 1)
    with pytest.raises(ValueError):
        settlement_row({**m, "outcomes": '["No","Yes"]'}, 1)


# ---- stream and recorder against a local server -------------------------------------------

def _market(slug: str, start: float, end: float, horizon: str = "5m") -> dict:
    iso = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {"slug": slug, "status": "MARKET_STATUS_OPEN", "closed": False,
            "orderPriceMinTickSize": 0.01, "minimumTradeQty": 0.01, "feeCoefficient": 0.11,
            "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                                "asset": {"symbol": "btc"}, "horizon": horizon,
                                "windowStart": iso(start), "windowEnd": iso(end)}}


class FakeVenue:
    """Markets socket: checks the handshake, records subscriptions, drops connection 1."""

    def __init__(self) -> None:
        self.conns: list[dict] = []

    async def handler(self, ws) -> None:
        h = ws.request.headers
        conn = {"path": ws.request.path, "key": h.get("X-PM-Access-Key"),
                "sig": bool(h.get("X-PM-Signature")), "subs": []}
        self.conns.append(conn)
        n = len(self.conns)
        await ws.send(json.dumps({"heartbeat": {}}))
        async for raw in ws:
            msg = json.loads(raw)
            conn["subs"].append(msg)
            sub = msg.get("subscribe")
            if not sub:
                continue
            if sub["subscriptionType"] == TRADE:
                for slug in sub["marketSlugs"]:
                    t = {**TRADE_MSG["trade"], "marketSlug": slug,
                         "tradeTime": datetime.now(UTC).isoformat()}
                    await ws.send(json.dumps({"requestId": sub["requestId"], "trade": t}))
            else:
                b = {**BOOK_MSG["marketData"], "marketSlug": sub["marketSlugs"][0]}
                await ws.send(json.dumps({"requestId": sub["requestId"], "marketData": b}))
            await ws.send(json.dumps({"request_id": "zz", "error": "unknown"}))
            if n == 1 and len(conn["subs"]) == 2:
                await ws.close()
                return


async def test_stream_resubscribes_after_drop():
    venue, frames, events = FakeVenue(), [], []
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        s = MarketStream(f"ws://127.0.0.1:{port}", SIGNER, lambda t, m: frames.append(m),
                         lambda t, e: events.append(e), stall_s=5, max_backoff_s=0.2)
        task = asyncio.create_task(s.run())
        await s.add(TRADE, [f"x{i}" for i in range(150)])  # two subscriptions (100 + 50)
        for _ in range(100):
            if len(venue.conns) >= 2 and len(venue.conns[1]["subs"]) >= 2:
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert venue.conns[0]["path"] == MARKETS_PATH and venue.conns[0]["key"] == "kid"
    assert venue.conns[0]["sig"]
    assert [m["subscribe"]["requestId"] for m in venue.conns[1]["subs"]] == ["pl-t-1", "pl-t-2"]
    assert len(venue.conns[1]["subs"][0]["subscribe"]["marketSlugs"]) == 100
    assert s.stats.connects >= 2 and s.stats.disconnects >= 1 and s.stats.heartbeats >= 2
    assert {"subscribe", "connected", "disconnected"} <= {e["event"] for e in events}
    assert sum("trade" in f for f in frames) >= 150


def test_subscribe_msg_shape():
    assert subscribe_msg("r", TRADE, ["a"]) == {"subscribe": {
        "requestId": "r", "subscriptionType": TRADE, "marketSlugs": ["a"]}}


def _params(root: Path) -> RecordParams:
    return RecordParams(data_root=str(root), assets=("btc",), horizons=("5m", "15m"),
                        book_lead_s=120, lookahead_s=600,
                        slug_template="cpc-{asset}-updown-{horizon}-{t:%Y-%m-%d-%H%M}z",
                        levels=5, refresh_s=0.2, raw_flush_s=0.2,
                        flush_s=0.5, settle_delay_s=60, settle_retry_s=120,
                        settle_per_refresh=20, retire_grace_s=120, stall_s=5,
                        max_backoff_s=0.2, rescan_days=2, clock_check_s=3600,
                        clock_server="127.0.0.1")


async def test_recorder_end_to_end(tmp_path):
    now = time.time()
    live5 = _market("live5", now - 60, now + 240)
    next5 = _market("next5", now + 240, now + 540)       # inside book lead? no (240 > 120)
    live15 = _market("live15", now - 100, now + 800, "15m")
    resolved = json.loads(FIX.read_text())["market"]
    # A print recorded earlier for a window that has since settled, with no markets file:
    # the start-up rescan must queue it and fetch the settlement.
    old = Store(tmp_path, "btc-5m", venue="us")
    ws_old = int(datetime(2026, 12, 5, 12, tzinfo=UTC).timestamp())
    old.write("trades", int(now) - 3600, pl.DataFrame(
        [{"slug": resolved["slug"], "window_start": ws_old}]), name="old")

    # The next aligned 5m window is not in the open listing; the lookahead finds it.
    t_next = (int(now) // 300 + 1) * 300
    ahead = f"cpc-btc-updown-5m-{datetime.fromtimestamp(t_next, UTC):%Y-%m-%d-%H%M}z"
    ahead_m = {**_market(ahead, t_next, t_next + 300), "status": "MARKET_STATUS_CLOSED",
               "closed": True}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == f"/v1/market/slug/{ahead}":
            return httpx.Response(200, json={"market": ahead_m})
        if req.url.path == "/v1/markets":
            return httpx.Response(200, json={"markets": [live5, next5, live15]})
        if req.url.path == f"/v1/market/slug/{resolved['slug']}":
            return httpx.Response(200, json={"market": resolved})
        return httpx.Response(404, json={})

    venue = FakeVenue()
    settings = UsSettings("https://api.test", "https://gw.test", "unused", 1000.0, 4, 5.0,
                          0, "test")
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(settings, transport=httpx.MockTransport(handler)) as c:
            rec = UsRecorder(c, SIGNER, _params(tmp_path), f"ws://127.0.0.1:{port}")
            summary = await rec.run(duration_s=2.0)

    assert summary["settled"] == 1 and summary["queued_from_rescan"] == 1
    assert old.path("markets", ws_old).exists()
    assert summary["subscribed_trade"] == 4
    # The upcoming window gets a book too when the test runs within book_lead_s of it.
    assert {"live5", "live15"} <= rec.book_slugs <= {"live5", "live15", ahead}
    assert summary["subscribed_book"] == len(rec.book_slugs)
    assert summary["lookahead_found"] == 1 and summary["lookahead_misses"] >= 1
    assert summary["server_errors"] >= 1 and summary["stream"]["connects"] >= 2
    trades = Store(tmp_path, "btc-5m", venue="us").load("trades")
    trades = trades.filter(pl.col("slug") != resolved["slug"])
    assert set(trades["slug"]) == {"live5", "next5", ahead}
    assert trades["taker_intent"].drop_nulls().unique().to_list() == ["ORDER_INTENT_SELL_LONG"]
    t15 = Store(tmp_path, "btc-15m", venue="us").load("trades")
    assert set(t15["slug"]) == {"live15"} and (t15["sec"] > 0).all()
    # The fake venue sends one book per subscription, for its first slug (live15).
    books = Store(tmp_path, "btc-15m", venue="us").load("books")
    assert set(books["slug"]) == {"live15"} and books["best_bid"][0] == 0.54
    assert books["bid_px"][0].to_list() == [0.54, 0.53]
    raw = []
    for f in sorted((tmp_path / "us" / "raw_ws").rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as fh:
            raw += [json.loads(line) for line in fh]
    kinds = {("event" in r and r["event"]["event"]) or frame_kind(r["msg"]) for r in raw}
    assert {"connected", "disconnected", "subscribe", "trade", "book", "error"} <= kinds
    assert list((tmp_path / "us" / "runs").glob("*.json"))


async def test_recorder_logs_a_sleep_gap_and_reconnects(tmp_path):
    """A wall-clock jump (machine asleep) is logged as a gap and the stream reopened."""
    now = time.time()
    live5 = _market("live5", now - 60, now + 240)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/markets":
            return httpx.Response(200, json={"markets": [live5]})
        return httpx.Response(404, json={})

    venue = FakeVenue()
    settings = UsSettings("https://api.test", "https://gw.test", "unused", 1000.0, 4, 5.0,
                          0, "test")
    t_start = time.time()
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(settings, transport=httpx.MockTransport(handler)) as c:
            rec = UsRecorder(c, SIGNER, _params(tmp_path), f"ws://127.0.0.1:{port}")
            # The wall clock jumps 10 s after 0.6 s of real time, as after a sleep.
            rec._clock = lambda: time.time() + (10.0 if time.time() - t_start > 0.6 else 0.0)
            summary = await rec.run(duration_s=11.5)
    assert summary["gaps"] == 1 and 9.5 < summary["gap_s"] < 11
    assert summary["seconds"] >= 11.5
    raw = []
    for f in sorted((tmp_path / "us" / "raw_ws").rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as fh:
            raw += [json.loads(line) for line in fh]
    events = [r["event"]["event"] for r in raw if "event" in r]
    assert "gap" in events
    assert events[events.index("gap"):].count("connected") >= 1  # reopened after the gap


def test_iso_ns_is_exact():
    from recorder.us_stream import iso_ns
    # Times from the live stream and the Time & Sales file name the same instant.
    a = iso_ns("2026-12-06T17:26:14.223165905Z")
    b = iso_ns("2026-12-06T12:26:14.223165905-05:00")
    assert a == b and a % 10**9 == 223165905
    assert iso_ns("2026-12-06T17:26:14Z") % 10**9 == 0
    assert iso_ns("2026-12-06T17:26:14.5Z") % 10**9 == 500000000
    # ms truncation never rounds up across a millisecond
    assert iso_ms("2026-12-06T17:26:14.999999999Z") % 1000 == 999


def test_parse_sntp():
    from recorder.clock import parse_sntp
    assert parse_sntp("+0.000818 +/- 0.008100 time.apple.com 2620:149::31") == pytest.approx(
        (0.818, 8.1))
    assert parse_sntp("-0.012000 +/- 0.004000 host 1.2.3.4\n") == pytest.approx((-12.0, 4.0))
    assert parse_sntp("sntp: no response") is None


def test_record_params_accept_old_single_asset_config():
    cfg = {"record": {**{k: 1 for k in RecordParams.__dataclass_fields__
                         if k not in ("assets", "horizons", "slug_template", "data_root",
                                      "clock_server")},
                      "asset": "btc", "horizons": ["5m"], "slug_template": "x", "data_root": "d"}}
    p = RecordParams.from_config(cfg)
    assert p.assets == ("btc",) and p.products() == [("btc", "5m")]


def test_slug_prefix():
    from recorder.us_stream import slug_prefix
    assert slug_prefix("cpceth-eth-updown-5m-2026-12-06-1850z") == "cpceth-eth-updown-5m-"
    assert slug_prefix("cpc-btc-updown-15m-2026-12-06-1845z") == "cpc-btc-updown-15m-"
    assert slug_prefix("no-time-here") is None
