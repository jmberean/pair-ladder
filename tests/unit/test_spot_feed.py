import pytest

from strategy.live.spot_feed import SpotFeed


def tick(feed, t, bid, ask, product="XRP-USD"):
    feed.on_message({"channel": "ticker", "events": [{"tickers": [
        {"product_id": product, "best_bid": str(bid), "best_ask": str(ask)}]}]}, t)


def test_ticker_sets_the_mid_and_ignores_other_products():
    f = SpotFeed("XRP-USD")
    tick(f, 10.0, 2.00, 2.02)
    tick(f, 10.5, 9.0, 9.1, product="SOL-USD")
    assert f.i_hat() == pytest.approx(2.01) and f.now_t == 10.5 - 0.5


def test_prints_volatility_and_k_average():
    f = SpotFeed("XRP-USD", ret_s=5)
    for s in range(100, 170):
        tick(f, s - 0.2, 2.0 + 0.001 * (s % 3), 2.0 + 0.001 * (s % 3))
        f.on_second(s, float(s))
    assert f.n_ret == 65 and f.var_ewma is not None
    assert f.sigma(0.3, 20.0) > 0.3e-4
    assert f.mean_prints(169) == pytest.approx(sum(f.prints[169 - i] for i in range(60)) / 60)
    assert f.s_e_bp() == pytest.approx(0.0)
    assert f.last_resid_bp(3) == [0.0, 0.0, 0.0]


def test_heartbeats_keep_a_quiet_coin_fresh_and_a_dead_socket_stale():
    f = SpotFeed("XRP-USD")
    tick(f, 100.0, 2.0, 2.0)
    f.on_second(100, 100.0)
    f.on_message({"channel": "heartbeats"}, 102.5)
    f.on_second(102, 102.5)
    assert f.staleness(103.0, 3.0, 3.0) is None
    assert f.staleness(108.0, 3.0, 3.0) == "index print stale"
    f.on_second(108, 108.0)               # no frame for 5.5 s: no print
    assert 108 not in f.prints


def test_spot_move_in_bp():
    f = SpotFeed("XRP-USD")
    tick(f, 10.0, 2.0, 2.0)
    tick(f, 14.0, 2.002, 2.002)
    assert f.move_bp(14.0, 5.0) == pytest.approx(10.0)
    assert f.spot_move_bp(14.0, 5.0) == pytest.approx(10.0)
