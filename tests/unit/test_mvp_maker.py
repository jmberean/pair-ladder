from strategy.mvp_maker import MakerParams, desired_quotes, diff_orders
from venues.pm_us.markets import Window, book_age_s
from venues.pm_us.orders import Quote

P = MakerParams(asset="btc", horizon="5m", contracts=1.0, min_seconds_left=60,
                min_seconds_after_open=20, requote_interval_s=1.0, edge_ticks=0,
                max_spread_ticks=10, min_abs_moneyness=0.0, max_abs_moneyness=0.30,
                max_book_age_s=3.0)
W = Window("s", 1000.0, 1300.0, 0.01, 0.01, 0.11, {})


def test_joins_touch_both_sides_when_verified():
    want, why = desired_quotes(W, 1100, 0.45, 0.47, 0.0, P, "yes", 10)
    assert [(q.side, q.price_up, q.qty) for q in want] == [("bid", 0.45, 1.0),
                                                           ("ask", 0.47, 1.0)]


def test_no_short_while_convention_unverified_but_sells_inventory():
    want, _ = desired_quotes(W, 1100, 0.45, 0.47, 0.0, P, "unverified", 10)
    assert [q.side for q in want] == ["bid"]
    want, _ = desired_quotes(W, 1100, 0.45, 0.47, 0.5, P, "unverified", 10)
    assert [(q.side, q.qty) for q in want] == [("bid", 1.0), ("ask", 0.5)]


def test_no_quotes_outside_conditions():
    assert desired_quotes(W, 1010, 0.45, 0.47, 0, P, "yes", 10) == ([], "too early in window")
    assert desired_quotes(W, 1250, 0.45, 0.47, 0, P, "yes", 10)[1] == "too close to window end"
    assert desired_quotes(W, 1100, None, 0.47, 0, P, "yes", 10)[1] == "one-sided book"
    assert desired_quotes(W, 1100, 0.30, 0.45, 0, P, "yes", 10)[1] == "spread too wide"
    assert desired_quotes(W, 1100, 0.85, 0.86, 0, P, "yes", 10)[1] == "outside moneyness band"


def test_inventory_cap_drops_the_side_that_adds():
    want, _ = desired_quotes(W, 1100, 0.45, 0.47, 10.0, P, "yes", 10)
    assert [q.side for q in want] == ["ask"]
    want, _ = desired_quotes(W, 1100, 0.45, 0.47, -10.0, P, "yes", 10)
    assert [q.side for q in want] == ["bid"]


def test_diff_keeps_matching_orders_and_replaces_others():
    want = [Quote("s", "bid", 0.45, 1), Quote("s", "ask", 0.47, 1)]
    oo = [{"id": "a", "intent": "ORDER_INTENT_BUY_LONG", "price": {"value": "0.45"}},
          {"id": "b", "intent": "ORDER_INTENT_BUY_SHORT", "price": {"value": "0.48"}},
          {"id": "c", "intent": "ORDER_INTENT_BUY_LONG", "price": {"value": "0.45"}}]
    cancel, place = diff_orders(want, oo, "yes")
    assert [o["id"] for o in cancel] == ["b", "c"]  # wrong price; duplicate
    assert [(q.side, q.price_up) for q in place] == [("ask", 0.47)]
    cancel, _ = diff_orders(want, [{"id": "d", "intent": "ORDER_INTENT_BUY_SHORT",
                                    "price": {"value": "0.53"}}], "no")
    assert cancel == []  # Down price 0.53 is an Up ask at 0.47


def test_stale_or_undated_book_means_no_quotes():
    assert desired_quotes(W, 1100, 0.45, 0.47, 0, P, "yes", 10, 3.5)[1] == "stale book"
    assert desired_quotes(W, 1100, 0.45, 0.47, 0, P, "yes", 10, None)[1] == "stale book"
    assert desired_quotes(W, 1100, 0.45, 0.47, 0, P, "yes", 10, 2.9)[0]


def test_moneyness_band_has_a_floor():
    from dataclasses import replace
    band = replace(P, min_abs_moneyness=0.20, max_abs_moneyness=0.40)
    assert desired_quotes(W, 1100, 0.45, 0.47, 0, band, "yes", 10)[1] == \
        "outside moneyness band"                               # mid 0.46: too near 50c
    assert desired_quotes(W, 1100, 0.74, 0.75, 0, band, "yes", 10)[0]   # 0.745: inside
    assert desired_quotes(W, 1100, 0.25, 0.26, 0, band, "yes", 10)[0]   # 0.255: inside
    assert desired_quotes(W, 1100, 0.93, 0.94, 0, band, "yes", 10)[1] == \
        "outside moneyness band"                               # 0.935: beyond 0.40


def test_book_age_from_ns_transact_time():
    t = 1796595961.300657   # 2026-12-06T22:26:01.300657611Z
    book = {"transactTime": "2026-12-06T22:26:01.300657611Z"}
    assert abs(book_age_s(book, t + 2.5) - 2.5) < 1e-3
    assert book_age_s({}, t) is None
