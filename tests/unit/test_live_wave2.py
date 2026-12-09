"""Round 8 live decision, balance and rollover regressions, exercised with the fake venue."""
import asyncio
import time
from dataclasses import replace

import pytest

from config import loader
from strategy.live.app import K9, K11, WIND_DOWN_DONE
from strategy.live.fair import fair
from strategy.live.params import LiveParams
from tests.unit.test_live_app import SLUG, T0, K, frame, make_app, market, run


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, config_conv="yes")
    return clock, venue, books, app


def test_k_source_and_rolling_median(env, monkeypatch):
    clock, venue, books, app = env
    frame(books, clock)
    asyncio.run(app._windows(clock[0]))
    w = app.window
    monkeypatch.setattr(app.feed, "mean_prints", lambda _: None)
    asyncio.run(app._k(w, clock[0]))
    assert app._fair_k(SLUG) == (K, "venue", 0)
    for i in range(14):
        slug = f"previous-{i}"
        app.k[slug], app.k_ours[slug] = K, K + i
        app._note_k_offset(slug)
        app._note_k_offset(slug)
    assert app._fair_k(SLUG) == (K + 7.5, "venue+offset", 7.5)
    monkeypatch.setattr(app.feed, "mean_prints", lambda _: K + 3)
    asyncio.run(app._k(w, clock[0]))
    expected_k = K + 3
    assert app._fair_k(SLUG) == (expected_k, "ours", 3)
    d = app._decide(w, clock[0])
    assert d.fair.p_model == fair(clock[0], w.start, w.end, expected_k, app.feed.print_at,
                                  app.feed.i_hat(), .7e-4, .2, books.get(SLUG).mid,
                                  app.p.model_weight).p_model
    rows = []
    monkeypatch.setattr(app, "_write", lambda stream, row, **kwargs: rows.append(row))
    app._decision_row(w, clock[0], d)
    assert (rows[-1]["k"], rows[-1]["fair_k"], rows[-1]["k_src"], rows[-1]["k_offset"]) == (
        K, expected_k, "ours", 3)
    app.k_ours[SLUG] = K + 2 * K * app.p.k_match_bp / 1e4
    assert "K mismatch" in app._decide(w, clock[0]).reason


def test_k_side_blocks_only_adverse_makers_and_uses_model_k(env):
    clock, venue, books, app = env
    app.p = replace(app.p, model_weight=0.0, k_side_block=True)
    frame(books, clock)
    asyncio.run(app._windows(clock[0]))
    w = app.window
    app.k[SLUG], app.k_ours[SLUG] = K, K + 3
    for price, blocked, expected in [(K + 1, "bid", {"ask"}), (K + 5, "ask", {"bid"}),
                                     (K + 3, None, {"bid", "ask"})]:
        app.feed.level = price
        d = app._decide(w, clock[0])
        assert {want.side for want in d.wants} == expected, d.reason
        assert d.reason == (f"k-side block: {blocked}" if blocked else None)
    app.feed.level = None
    assert app._decide(w, clock[0]).reason == "warming up: no index nowcast"


def test_aa_and_boolean_r1_override():
    p = LiveParams.from_config(loader.load("live_us"))
    arm, b = p.arm(p.horizon_s)
    # arm B is the base plus the configured [live.ab] overrides (an A/A when they change nothing)
    assert p.arm(0)[0] == "A" and arm == "B" and b == replace(p, **dict(p.ab))
    r1 = replace(p, ab={"k_side_block": True})
    assert r1.arm(0)[1].k_side_block is False
    assert r1.arm(p.horizon_s)[1].k_side_block is True


def test_k11_releases_on_observed_balance_and_preserves_k9(env):
    _, _, _, app = env
    events = []
    app.log = lambda kind, **kw: events.append((kind, kw))
    app.p = replace(app.p, balance_lag_s=10)
    app._balance_check(0, 20.0, 0)
    app._latch(K9, 0, "position mismatch")
    app._balance_check(1, 20.10, 0)
    app._balance_check(10, 20.10, 0)
    assert app.switches.active(K11)
    app._balance_check(11, 20.10, 0)
    assert not app.switches.active(K11) and app.switches.active(K9)
    assert any(kw.get("approved_by") == "auto: gap within 0.10 USD" for _, kw in events)
    app._balance_check(12, 11.10, 0)
    assert app.switches.active(K11)


def test_k11_hold_restarts_after_large_gap_or_outage_and_can_be_disabled(env):
    _, _, _, app = env
    app.p = replace(app.p, balance_lag_s=10, reconcile_positions_s=2)
    app._balance_check(0, 20, 0)
    for t, balance in [(1, 20.05), (4, 20.11), (6, 20.05), (10, 20.05), (30, 20.05)]:
        app._balance_check(t, balance, 0)
        assert app.switches.active(K11)
    app.p = replace(app.p, k11_auto_release_usd=0)
    for t in range(31, 45):
        app._balance_check(t, 20.05, 0)
    assert app.switches.active(K11)


def test_resolution_without_successor_books_settlement_and_finishes_wind_down(env, monkeypatch):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    venue.fill(venue.orders[0]["id"])
    app.wind_down = True
    clock[0] += app.p.reconcile_orders_s + 1
    frame(books, clock)
    run(app, clock)
    assert app.q[SLUG] == 1
    # The venue already paid the long and removed it from positions before our final read.
    venue.pos = 0
    venue.cash += 1
    venue.market_doc = market(resolved_up=True)
    async def no_listing(*args, **kwargs):
        return None
    monkeypatch.setattr("strategy.live.app.window_at", no_listing)
    clock[0] = T0 + 321
    run(app, clock)
    assert app.window is None
    assert len(app.results) == 1 and app.results[0]["up_won"]
    assert app.stop_request and app.exit_reason == WIND_DOWN_DONE
    assert not app.switches.active(K9) and not app.switches.active(K11)
    clock[0] += 1
    run(app, clock)
    assert len(app.results) == 1


def test_model_weight_is_an_ab_arm_key():
    """Dec 9: arm B can price partly off the (fast-tick) model while arm A centres on the mid."""
    from strategy.live.params import LiveParams
    p = LiveParams(model_weight=0.0, ab={"model_weight": 0.25})
    assert p.arm(0)[1].model_weight == 0.0
    assert p.arm(p.horizon_s)[1].model_weight == 0.25
