from recorder.signals import parse_cb, parse_kalshi_book


def test_parse_coinbase_trades_and_ticker():
    msg = {"channel": "market_trades", "timestamp": "2026-12-06T19:02:52.294841934Z",
           "sequence_num": 11, "events": [{"type": "update", "trades": [
               {"product_id": "BTC-USD", "trade_id": "1", "price": "46136", "size": "0.1",
                "time": "2026-12-06T19:02:52.211545Z", "side": "BUY"},
               {"product_id": "BIP-20DEC30-CDE", "trade_id": "2", "price": "46150",
                "size": "3", "time": "2026-12-06T19:02:52.3Z", "side": "SELL"}]}]}
    trades, tickers = parse_cb(msg, 5)
    assert [t["taker_buys"] for t in trades] == [False, True]   # side is the maker's
    assert trades[0]["ts_ns"] % 10**9 == 211545000 and tickers == []
    tk = {"channel": "ticker", "timestamp": "2026-12-06T19:02:51.740844242Z", "events": [
        {"type": "update", "tickers": [{"product_id": "BTC-USD", "price": "46136",
                                        "best_bid": "46136", "best_ask": "46136.01",
                                        "best_bid_quantity": "0.05",
                                        "best_ask_quantity": "0.004"}]}]}
    _, tickers = parse_cb(tk, 6)
    assert tickers[0]["best_ask"] == 46136.01 and tickers[0]["ts_ns"] % 10**9 == 740844242


def test_parse_kalshi_book_yes_ask_from_no_bids():
    d = {"orderbook_fp": {"no_dollars": [["0.2300", "4309.11"], ["0.2500", "1927.04"]],
                          "yes_dollars": [["0.7200", "5201.77"], ["0.7400", "17396.36"]]}}
    r = parse_kalshi_book(d, "T", 100, 7)
    assert (r["yes_bid"], r["yes_bid_qty"], r["yes_ask"], r["yes_ask_qty"]) == (
        0.74, 17396.36, 0.75, 1927.04)
    assert parse_kalshi_book({}, "T", 100, 7)["yes_bid"] is None
