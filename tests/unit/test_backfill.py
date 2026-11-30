"""Backfill and Parquet store against a mock HTTP transport (no network)."""

import copy
import json
from pathlib import Path

import httpx
import polars as pl
import pytest

from config import loader
from recorder.backfill import backfill
from recorder.store import Store
from venues.pm_intl_ro.client import HttpSettings, IntlReadOnlyClient

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "gamma_event_btc5m_1796060400.json"
WS = 1796060400
EVENT = json.loads(FIX.read_text())[0]
COND = EVENT["markets"][0]["conditionId"]
UP, DOWN = json.loads(EVENT["markets"][0]["clobTokenIds"])


def trade(tx, wallet, token, outcome, side, price, size):
    return {"transaction_hash": tx, "proxy_wallet": wallet, "token_id": token,
            "condition_id": COND, "outcome": outcome, "outcome_index": 0 if outcome == "Up"
            else 1, "side": side, "price": price, "size": size, "timestamp": WS + 30,
            "name": "display name", "bio": "dropped"}


TAKER = [trade("0xa", "0xT", UP, "Up", "BUY", 0.4, 10)]
ALL = TAKER + [trade("0xa", "0xM", UP, "Up", "SELL", 0.4, 10)]


def make_handler(event=EVENT, calls=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(req.url))
        if req.url.host == "gamma-api.polymarket.com":
            slug = req.url.params["slug"]
            body = [event] if slug == f"btc-updown-5m-{WS}" else []
        elif req.url.path == "/v2/trades":
            rows = ALL if req.url.params.get("taker_only") == "false" else TAKER
            body = {"data": rows, "pagination": {"has_more": False}}
        else:
            return httpx.Response(404)
        return httpx.Response(200, content=json.dumps(body))
    return handler


def client(handler):
    s = HttpSettings.from_config(loader.load("research"))
    s = HttpSettings(**{**s.__dict__, "requests_per_second": 1000.0, "max_retries": 0})
    return IntlReadOnlyClient(s, transport=httpx.MockTransport(handler))


@pytest.fixture
def product():
    return loader.product(loader.load("research"), "btc-5m")


async def test_backfill_writes_window_and_is_idempotent(tmp_path, product):
    store = Store(tmp_path, product.name)
    calls: list[str] = []
    async with client(make_handler(calls=calls)) as c:
        rep = await backfill(c, store, product, WS, WS + 300)
    assert (rep.expected, rep.written, rep.taker_fills, rep.all_fills) == (1, 1, 1, 2)
    assert store.has_window(WS)

    m = store.load("markets")
    assert m["up_won"].to_list() == [False] and m["condition_id"].to_list() == [COND]
    t = store.load("trades_all")
    assert t.height == 2 and "bio" not in t.columns and "name" not in t.columns
    assert t["window_start"].to_list() == [WS, WS]

    n = len(calls)
    async with client(make_handler(calls=calls)) as c:
        rep2 = await backfill(c, store, product, WS, WS + 300)
    assert rep2.already_present == 1 and rep2.written == 0 and len(calls) == n


async def test_unresolved_and_missing_windows_are_reported_not_written(tmp_path, product):
    ev = copy.deepcopy(EVENT)
    ev["markets"][0]["umaResolutionStatus"] = "proposed"
    store = Store(tmp_path, product.name)
    async with client(make_handler(event=ev)) as c:
        rep = await backfill(c, store, product, WS, WS + 600)
    assert rep.unresolved == [WS] and rep.missing_event == [WS + 300]
    assert not store.has_window(WS)


async def test_one_bad_window_does_not_stop_the_run(tmp_path, product):
    ev = copy.deepcopy(EVENT)
    ev["markets"][0]["eventStartTime"] = "2020-01-01T00:00:00Z"  # slug/time mismatch
    store = Store(tmp_path, product.name)
    async with client(make_handler(event=ev)) as c:
        rep = await backfill(c, store, product, WS, WS + 600)
    assert list(rep.failed) == [WS] and "eventStartTime" in rep.failed[WS]
    assert rep.missing_event == [WS + 300]


def test_store_write_is_atomic_and_load_filters(tmp_path):
    store = Store(tmp_path, "p")
    for ws in (0, 300, 600):
        store.write("markets", ws, pl.DataFrame({"window_start": [ws]}))
    assert not list(tmp_path.rglob("*.tmp"))
    assert store.load("markets", 300, 600)["window_start"].to_list() == [300]
    with pytest.raises(FileNotFoundError):
        store.load("trades_all")


def test_load_reads_only_files_in_range(tmp_path):
    store = Store(tmp_path, "p")
    for ws in (0, 300, 86400 * 3):
        store.write("trades_taker", ws, pl.DataFrame({"window_start": [ws]}))
    assert [f.stem for f in store.files("trades_taker", 300, 86400)] == ["300"]
    assert store.load("trades_taker", 0, 301)["window_start"].to_list() == [0, 300]
    with pytest.raises(FileNotFoundError):
        store.load("trades_taker", 600, 900)


def test_scan_live_table_tolerates_all_null_column(tmp_path):
    # A feed that had not synced when a file was written leaves an all-null column.
    store = Store(tmp_path, "btc-usd", venue="index")
    store.write("brti_proxy_ws", 1_000, pl.DataFrame({"calc_ms": [1_000_000],
                                                       "cryptocom_mid": [None]}))
    store.write("brti_proxy_ws", 2_000, pl.DataFrame({"calc_ms": [2_000_000],
                                                       "cryptocom_mid": [9.5e4]}))
    out = store.scan("brti_proxy_ws").collect().sort("calc_ms")
    assert out["cryptocom_mid"].to_list() == [None, 9.5e4]
