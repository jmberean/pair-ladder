import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import polars as pl
import pytest

from census import us_census
from census.us_sides import calibrate, infer_sides, match_stream, party_test
from recorder import tns
from recorder.us_settle import load_markets, settle, settled_slugs
from recorder.us_stream import iso_ns
from venues.pm_us.client import UsClient, UsSettings

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pm_us_market_btc5m_resolved.json"
KNOWN, UNSPEC = "ORDER_ACTION_BUY", "ORDER_ACTION_UNSPECIFIED"


# ---- Time & Sales ------------------------------------------------------------------------

CSV = """Transaction Time,Symbol,Last Price,Last Quantity
2026-12-05T10:00:00.000000001-05:00,cpc-btc-updown-5m-2026-12-05-1500z,0.45,4.0000000000
2026-12-05T10:00:00.5-05:00,asc-cfb-ind-ucla-2026-12-05-neg-13pt5,0.530,0.28
2026-12-05T10:00:01-05:00,cpceth-eth-updown-15m-2026-12-05-1500z,0.61,2.5
2026-12-05T10:00:02.25-05:00,cpc-btc-updown-5m-2026-12-05-1500z,0.46,1.0
2026-12-05T10:00:03-05:00,cpc-btc-updown-1h-2026-12-05-1500z,0.50,9
"""


def test_symbols_and_days():
    assert tns.product_of_symbol("cpc-btc-updown-5m-2026-12-05-1500z") == "btc-5m"
    assert tns.product_of_symbol("cpcsol-sol-updown-15m-2026-12-05-1500z") == "sol-15m"
    assert tns.product_of_symbol("asc-cfb-ind-ucla-2026-12-05-neg-13pt5") is None
    assert tns.day_of("20261205-time-and-sales.csv") == "2026-12-05"
    # 16:59 ET belongs to that day, 17:00 ET to the next
    assert tns.trading_day_of(datetime(2026, 12, 5, 21, 59, tzinfo=UTC).timestamp()) \
        == "2026-12-05"
    assert tns.trading_day_of(datetime(2026, 12, 5, 22, 0, tzinfo=UTC).timestamp()) \
        == "2026-12-06"
    m = [{"filename": f"2026120{d}-time-and-sales.csv"} for d in (3, 4, 5)]
    assert [tns.day_of(f["filename"]) for f in tns.select_days(m, "2026-12-04", None, None)] \
        == ["2026-12-04", "2026-12-05"]
    assert tns.select_days(m, None, None, 2) == m[1:]


def test_download_day_filters_products_and_skips_when_current(tmp_path):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(200, content=CSV.encode())

    entry = {"filename": "20261205-time-and-sales.csv", "eTag": "e1"}
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        r = tns.download_day(c, entry, tmp_path, ["btc-5m", "eth-15m"])
        assert r.rows == {"btc-5m": 2, "eth-15m": 1} and r.lines == 5
        df = tns.load(tmp_path, "btc-5m")
        assert df["ts_ns"].to_list() == [iso_ns("2026-12-05T10:00:00.000000001-05:00"),
                                         iso_ns("2026-12-05T10:00:02.25-05:00")]
        assert df["seq"].to_list() == [1, 4] and df["qty"].to_list() == [4.0, 1.0]
        assert tns.download_day(c, entry, tmp_path, ["btc-5m", "eth-15m"]).skipped
        assert not tns.download_day(c, {**entry, "eTag": "e2"}, tmp_path,
                                    ["btc-5m"]).skipped  # corrected file is refetched
    assert len(calls) == 2


# ---- sides -------------------------------------------------------------------------------

T0 = iso_ns("2026-12-06T17:26:00Z")


def _tns(rows):
    return pl.DataFrame([{"ts_ns": t, "slug": s, "price": p, "qty": q, "seq": i}
                         for i, (t, s, p, q) in enumerate(rows)],
                        schema={"ts_ns": pl.Int64, "slug": pl.String, "price": pl.Float64,
                                "qty": pl.Float64, "seq": pl.Int64})


def _prints(rows):
    return pl.DataFrame([{"slug": s, "trade_ms": t // 10**6, "trade_ns": tn, "price": p,
                          "qty": q, "taker_buys_up": b, "maker_action": ma,
                          "taker_action": ta}
                         for t, tn, s, p, q, b, ma, ta in rows],
                        schema={"slug": pl.String, "trade_ms": pl.Int64, "trade_ns": pl.Int64,
                                "price": pl.Float64, "qty": pl.Float64,
                                "taker_buys_up": pl.Boolean, "maker_action": pl.String,
                                "taker_action": pl.String})


S = 10**9
FILLS = _tns([
    (T0, "s", 0.50, 10.0),              # group A: a buy sweep; only its first fill printed
    (T0, "s", 0.51, 5.0),
    (T0 + 2 * S, "s", 0.49, 3.0),       # group B: not printed; book says it hit the bid
    (T0 + 4 * S, "s", 0.52, 2.0),       # group C: printed, old print time 1 ms early
    (T0 + 6 * S, "s", 0.50, 1.0),       # group D: no print, no fresh book: tick rule
])
PRINTS = _prints([
    (T0, T0, "s", 0.50, 10.0, True, KNOWN, UNSPEC),
    (T0 + 4 * S - 10**6, None, "s", 0.52, 2.0, True, KNOWN, KNOWN),
])
BOOKS = pl.DataFrame({"slug": ["s"], "server_ms": [(T0 + 1 * S) // 10**6],
                      "best_bid": [0.49], "best_ask": [0.50]})


def test_match_stream_exact_then_one_ms():
    m = match_stream(FILLS, PRINTS)
    assert m["side_stream"].to_list() == [True, None, None, True, None]
    assert m["taker_known"].to_list() == [False, None, None, True, None]


def test_infer_sides_and_calibration():
    df = infer_sides(FILLS, PRINTS, BOOKS)
    assert df["group"].n_unique() == 4
    assert df["taker_buys_up"].to_list() == [True, True, False, True, False]
    assert df["side_source"].to_list() == ["stream", "stream", "quote", "stream", "tick"]
    assert df["sweep"].to_list()[:2] == [True, True]
    cal = calibrate(df)
    assert cal.qty == 21.0 and cal.qty_stream_row == 12.0 and cal.qty_stream_group == 17.0
    assert cal.partial_groups == 1 and cal.partial_qty_unmatched == 5.0
    assert cal.accuracy["sweep"] == (1, 1.0)
    p = party_test(df)
    assert p.partial_groups == 1 and p.partial_taker_unknown_maker_known == 1.0
    assert p.printed_both_unknown == 0


# ---- settlement backfill -----------------------------------------------------------------

async def test_settle_fetches_once(tmp_path):
    resolved = json.loads(FIX.read_text())["market"]
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path.endswith(resolved["slug"]):
            return httpx.Response(200, json={"market": resolved})
        return httpx.Response(404, json={})

    s = UsSettings("https://api.test", "https://gw.test", "unused", 1000.0, 4, 5.0, 0, "t")
    async with UsClient(s, transport=httpx.MockTransport(handler)) as c:
        rep = await settle(c, tmp_path, {"btc-5m": {resolved["slug"], "missing-slug"}})
        assert rep.settled == 1 and rep.not_found == 1 and rep.errors == 0
        rep2 = await settle(c, tmp_path, {"btc-5m": {resolved["slug"]}})
        assert rep2.already == 1 and rep2.settled == 0
    assert settled_slugs(tmp_path, "btc-5m") == {resolved["slug"]}
    assert load_markets(tmp_path, "btc-5m")["up_won"].to_list() == [False]
    assert len(seen) == 2


# ---- census ------------------------------------------------------------------------------

def test_description_template_and_programs():
    a = us_census.description_template("settle to Up if the price at 7:05AM ET on Dec 5, 2026")
    b = us_census.description_template("settle to Up if the price at 9:10PM ET on Nov 30, 2026")
    assert a == b and "TIME" in a
    progs = [us_census.FeeProgram(100, "x"), us_census.FeeProgram(200, "y")]
    assert [us_census.program_at(t, progs) for t in (50, 150, 250)] == ["none", "x", "y"]
    assert us_census.trading_days(
        int(datetime(2026, 12, 5, 21, 0, tzinfo=UTC).timestamp()),
        int(datetime(2026, 12, 5, 23, 0, tzinfo=UTC).timestamp())) == ["2026-12-05",
                                                                      "2026-12-06"]


def _settled(ws: int, up_won: bool, slug: str) -> dict:
    raw = json.loads(FIX.read_text())["market"]
    return {"window_start": ws, "window_end": ws + 300, "slug": slug, "product": "btc-5m",
            "up_won": up_won, "price_to_beat": 1.0, "index_symbol": "BRTI",
            "fee_coefficient": 0.11, "tick": 0.01, "min_qty": 0.01,
            "status": "MARKET_STATUS_RESOLVED", "fetched_ms": 0, "raw": json.dumps(raw)}


def test_markouts_use_settlement_after_window_end():
    f = pl.DataFrame({"slug": ["w"] * 3, "ts_ns": [0, 2 * S, 9 * S], "price": [0.5, 0.6, 0.7],
                      "qty": [1.0, 1.0, 1.0], "taker_buys_up": [True, False, True],
                      "window_end": [10, 10, 10], "up_won": [True, True, True]})
    m = us_census.with_markouts(f, (5,)).sort("ts_ns")
    # fill 1: price at 5 s is 0.6, maker short at 0.5 -> -0.1
    # fill 2: price at 7 s is 0.6 -> 0; fill 3: 14 s is past the end -> settles 1 -> -0.3
    assert m["mo_5"].to_list() == pytest.approx([-0.1, 0.0, -0.3])


def test_us_census_end_to_end(btc5m, params):
    w1 = int(datetime(2026, 12, 6, 17, 25, tzinfo=UTC).timestamp())
    w2 = w1 + 300
    markets = pl.DataFrame([_settled(w1, True, "a"), _settled(w2, False, "b")])
    rows = []
    for ws, slug in ((w1, "a"), (w2, "b")):
        for k in range(20):
            rows.append((ws * S + (10 + 10 * k) * S, slug, 0.40 + 0.01 * (k % 5), 3.0))
    fills = _tns(rows)
    prints = _prints([(t, t, s, p, q, k % 2 == 0, KNOWN, UNSPEC)
                      for k, (t, s, p, q) in enumerate(rows) if k % 3 == 0])

    def load_day(day):
        if day == "2026-12-06":
            return fills, prints, pl.DataFrame()
        return fills.head(0), prints.head(0), pl.DataFrame()

    out = us_census.run(load_day, markets, btc5m, params,
                        [us_census.FeeProgram(0, "api-taker-rebate-70pct")], w1, w2 + 300,
                        (5, 30))
    r = out.result.regimes
    assert len(r) == 1 and r[0].n_windows == 2
    assert "program=api-taker-rebate-70pct" in r[0].rules["fee_type"]
    # window b's first fill has no print, no book and no earlier price: no side
    assert out.fills == 40 and out.unsided_qty == 3.0
    assert set(out.side_qty) <= {"stream", "quote", "tick"}
    assert out.split["stream"].shares > 0 and set(out.markouts) == {5, 30}
    assert "markout 5 s" in us_census.format_extras(out)


def test_us_census_drop_sources_unsides_tick_rule_fills(btc5m, params):
    w1 = int(datetime(2026, 12, 6, 17, 25, tzinfo=UTC).timestamp())
    markets = pl.DataFrame([_settled(w1, True, "a")])
    rows = [(w1 * S + (10 + 10 * k) * S, "a", 0.40 + 0.01 * (k % 5), 3.0) for k in range(20)]
    fills = _tns(rows)
    prints = _prints([(t, t, s, p, q, k % 2 == 0, KNOWN, UNSPEC)
                      for k, (t, s, p, q) in enumerate(rows) if k % 3 == 0])

    def load_day(day):
        if day == "2026-12-06":
            return fills, prints, pl.DataFrame()
        return fills.head(0), prints.head(0), pl.DataFrame()

    prog = [us_census.FeeProgram(0, "api-taker-rebate-70pct")]
    full = us_census.run(load_day, markets, btc5m, params, prog, w1, w1 + 300, (5,))
    exact = us_census.run(load_day, markets, btc5m, params, prog, w1, w1 + 300, (5,),
                          drop_sources=("tick",))
    tick_qty = full.side_qty.get("tick", 0.0)
    assert tick_qty > 0
    assert exact.unsided_qty == pytest.approx(full.unsided_qty + tick_qty)
