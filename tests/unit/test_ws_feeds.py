"""WebSocket book handlers on recorded-shape messages (no network)."""

import pytest

from index import ws_feeds as w
from index.ws_feeds import LiveBook, Resync, kraken_checksum


def live(name="x"):
    b = LiveBook(name)
    b.connected = True
    return b


def test_coinbase_snapshot_update_and_sequence_gap():
    b = live()
    snap = {"channel": "l2_data", "sequence_num": 0, "events": [{
        "type": "snapshot", "product_id": "BTC-USD",
        "updates": [{"side": "bid", "price_level": "100", "new_quantity": "1"},
                    {"side": "offer", "price_level": "101", "new_quantity": "2"}]}]}
    w.coinbase(b, snap)
    w.coinbase(b, {"channel": "subscriptions", "sequence_num": 1, "events": []})
    w.coinbase(b, {"channel": "l2_data", "sequence_num": 2, "events": [{
        "type": "update", "product_id": "BTC-USD",
        "updates": [{"side": "bid", "price_level": "100", "new_quantity": "0"},
                    {"side": "bid", "price_level": "99", "new_quantity": "3"}]}]})
    assert b.bids == {99.0: 3.0} and b.asks == {101.0: 2.0}
    with pytest.raises(Resync, match="gap"):
        w.coinbase(b, {"channel": "l2_data", "sequence_num": 4, "events": []})


def test_coinbase_update_before_snapshot_resyncs():
    with pytest.raises(Resync):
        w.coinbase(live(), {"channel": "l2_data", "sequence_num": 0, "events": [
            {"type": "update", "product_id": "BTC-USD", "updates": []}]})


def kraken_msg(typ, bids, asks, book=None):
    d = {"symbol": "BTC/USD", "bids": [{"price": p, "qty": q} for p, q in bids],
         "asks": [{"price": p, "qty": q} for p, q in asks]}
    if book is not None:
        d["checksum"] = kraken_checksum(book)
    return {"channel": "book", "type": typ, "data": [d]}


def test_kraken_checksum_format():
    b = live()
    b.replace([(58941.2, 0.0001)], [(58942.0, 1.5)])
    # asks then bids; "58942.0"+"1.50000000" -> "589420150000000"; bid -> "58941210000"
    import zlib
    assert kraken_checksum(b) == zlib.crc32(b"58942015000000058941210000")


def test_kraken_update_with_checksum_and_mismatch():
    b = live()
    w.kraken(b, kraken_msg("snapshot", [(100.0, 1.0)], [(101.0, 1.0)]))
    expect = live()
    expect.replace([(100.0, 1.0), (99.5, 2.0)], [(101.0, 1.0)])
    w.kraken(b, kraken_msg("update", [(99.5, 2.0)], [], book=expect))
    assert b.bids == {100.0: 1.0, 99.5: 2.0}
    bad = kraken_msg("update", [(99.0, 1.0)], [])
    bad["data"][0]["checksum"] = 12345
    with pytest.raises(Resync, match="checksum"):
        w.kraken(b, bad)


def test_kraken_truncates_to_subscribed_depth(monkeypatch):
    monkeypatch.setattr(w, "KRAKEN_DEPTH", 2)
    b = live()
    w.kraken(b, kraken_msg("snapshot", [(100.0, 1), (99.0, 1)], [(101.0, 1), (102.0, 1)]))
    w.kraken(b, kraken_msg("update", [(100.5, 1)], []))
    assert sorted(b.bids) == [100.0, 100.5]


def test_cryptocom_sequence_and_error():
    b = live()
    w.cryptocom(b, {"result": {"channel": "book", "data": [
        {"bids": [["100", "1", "1"]], "asks": [["101", "1", "1"]], "u": 10}]}})
    w.cryptocom(b, {"result": {"channel": "book.update", "data": [
        {"update": {"bids": [["100", "0", "0"], ["99", "2", "1"]], "asks": []},
         "u": 11, "pu": 10}]}})
    assert b.bids == {99.0: 2.0}
    with pytest.raises(Resync, match="gap"):
        w.cryptocom(b, {"result": {"channel": "book.update", "data": [
            {"update": {"bids": [], "asks": []}, "u": 13, "pu": 12}]}})
    with pytest.raises(Resync, match="40003"):
        w.cryptocom(live(), {"code": 40003, "message": "Unsupported depth"})


def test_snapshot_style_feeds():
    b = live()
    w.bitstamp(b, {"event": "data", "data": {"bids": [["100", "1"]], "asks": [["101", "2"]]}})
    assert b.asks == {101.0: 2.0}
    b = live()
    w.bullish(b, {"type": "snapshot", "dataType": "V1TALevel2",
                  "data": {"bids": ["100", "1", "99", "2"], "asks": ["101", "3"]}})
    assert b.bids == {100.0: 1.0, 99.0: 2.0}
    b = live()
    w.lmax(b, {"type": "ORDER_BOOK", "instrument_id": "btc-usd", "status": "OPEN",
               "bids": [{"price": "100", "quantity": "1"}],
               "asks": [{"price": "101", "quantity": "1"}]})
    assert b.synced
    w.lmax(b, {"type": "ORDER_BOOK", "instrument_id": "btc-usd", "status": "CLOSED"})
    assert not b.synced and b.snapshot(0, 0.06) is None


def test_gemini_first_message_is_the_book():
    b = live()
    w.gemini(b, {"type": "l2_updates", "symbol": "BTCUSD",
                 "changes": [["buy", "100", "1"], ["sell", "101", "1"]]})
    w.gemini(b, {"type": "l2_updates", "symbol": "BTCUSD", "changes": [["buy", "100", "0"]]})
    assert b.bids == {} and b.asks == {101.0: 1.0}


def test_deep_supplement_only_beyond_stream_range():
    b = live()
    b.replace([(100.0, 1), (99.9, 1)], [(100.1, 1), (100.2, 1)])
    b.deep_bids = [(100.0, 9), (99.95, 9), (99.5, 5)]  # first two overlap the stream
    b.deep_asks = [(100.15, 9), (100.6, 5)]
    snap = b.snapshot(0.0, 0.06)
    assert snap.bids.tolist() == [[100.0, 1], [99.9, 1], [99.5, 5]]
    assert snap.asks.tolist() == [[100.1, 1], [100.2, 1], [100.6, 5]]


def test_disconnected_book_is_not_usable():
    b = live()
    b.replace([(100.0, 1)], [(101.0, 1)])
    b.connected = False
    assert b.snapshot(0.0, 0.06) is None


def test_proxy_seconds_streaming_rows_keep_whole_seconds():
    import polars as pl

    from index.validate import proxy_seconds

    df = pl.DataFrame({"calc_ms": [1000_000, 1000_200, 1001_000], "raw": [1.0, 2.0, 3.0],
                       "n_used": [7, 7, 7], "a_age_ms": [5, 5, 5]})
    assert proxy_seconds(df)["ts"].to_list() == [1000, 1001]
    assert proxy_seconds(df)["proxy"].to_list() == [1.0, 3.0]
