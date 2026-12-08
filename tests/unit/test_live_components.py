"""The live maker's pure parts: quoter (7.4), exit manager (7.5), risk (7.6), fair value
(7.3) and the in-process index feed."""
import asyncio
import math
import threading

import numpy as np
import pytest

from config import loader
from index.brti import IndexResult
from model.volatility import har_features, predict_har
from recorder.store import Store
from strategy.live.exits import exit_decision
from strategy.live.fair import blend, fair
from strategy.live.index_feed import HAR5_300S_FIT, IndexFeed
from strategy.live.params import LiveParams
from strategy.live.quoter import (
    gamma_eff,
    half_spread,
    keep_resting,
    late_ramp,
    no_quote_reason,
    target_quotes,
    v_max_eff,
)
from strategy.live.risk import Risk, Switch, Switches
from venues.pm_us.books import Book

P = LiveParams()


def book(bids, asks, t=0.0) -> Book:
    return Book(tuple(bids), tuple(asks), t)


# ---- quoter -------------------------------------------------------------------------------
def test_half_spread_floor_and_latency_term():
    assert half_spread(P, 0.0, 1.0) == pytest.approx(0.01)          # h_min binds
    h = half_spread(P, 20.0, 1.0)                                    # 20c/bp, 1 bp/sqrt(s)
    assert h == pytest.approx(0.005 + 1.5 * 0.20 * math.sqrt(P.tau_gap_s))


def test_quotes_join_without_crossing_or_pennying_ourselves():
    b = book([(0.74, 300), (0.73, 50)], [(0.75, 300)])
    wants, r = target_quotes(P, 0.745, 0.01, 0.0, b, {"bid": {}, "ask": {}}, 0.01)
    assert {(w.side, w.price) for w in wants} == {("bid", 0.73), ("ask", 0.76)}
    # fair well above the touch: improve the bid by one tick, never up to the ask
    wants, _ = target_quotes(P, 0.90, 0.01, 0.0, b, {"bid": {}, "ask": {}}, 0.01)
    assert dict((w.side, w.price) for w in wants)["bid"] == 0.74       # 1-tick spread: no room
    b2 = book([(0.70, 300)], [(0.75, 300)])
    wants, _ = target_quotes(P, 0.90, 0.01, 0.0, b2, {"bid": {}, "ask": {}}, 0.01)
    assert dict((w.side, w.price) for w in wants)["bid"] == 0.71
    # our own 0.71 bid alone at the top: the others' best is 0.70, so stay at 0.71
    b3 = book([(0.71, 1), (0.70, 300)], [(0.75, 300)])
    wants, _ = target_quotes(P, 0.90, 0.01, 0.0, b3, {"bid": {0.71: 1}, "ask": {}}, 0.01)
    assert dict((w.side, w.price) for w in wants)["bid"] == 0.71


def test_inventory_skews_and_q_max_pulls_the_adding_side():
    b = book([(0.50, 300)], [(0.60, 300)])
    _, r0 = target_quotes(P, 0.55, 0.02, 0.0, b, {}, 0.01)
    _, r5 = target_quotes(P, 0.55, 0.02, 5.0, b, {}, 0.01)
    assert r5 == pytest.approx(r0 - 0.02 * 5 / P.q_max)
    wants, _ = target_quotes(P, 0.55, 0.02, P.q_max, b, {}, 0.01)
    assert [w.side for w in wants] == ["ask"]


def test_keep_resting_rules():
    kw = dict(p_fair=0.50, p_at_quote=0.50, r=0.50, h=0.02, theta=0.5)
    assert keep_resting("bid", 0.47, 0.47, others_best=0.47, **kw)
    assert keep_resting("bid", 0.47, 0.48, others_best=0.47, **kw)        # safe, at the touch
    assert not keep_resting("bid", 0.46, 0.48, others_best=0.47, **kw)    # fell behind
    assert not keep_resting("bid", 0.495, 0.47, others_best=0.47, **kw)   # wrong side of r
    assert not keep_resting("bid", 0.47, 0.46, others_best=0.47,
                            **{**kw, "p_fair": 0.52})                      # fair moved > theta h


def test_keep_resting_without_chase_keeps_a_safe_quote_behind_the_touch():
    """Dec 7 live run 2: someone improved on 81 of 82 quotes; chasing churned into 429s."""
    kw = dict(p_fair=0.50, p_at_quote=0.50, r=0.50, h=0.02, theta=0.5, chase_touch=False)
    assert keep_resting("bid", 0.46, 0.48, others_best=0.47, **kw)        # behind: kept
    assert keep_resting("ask", 0.54, 0.52, others_best=0.53, **kw)
    assert keep_resting("bid", 0.46, 0.48, others_best=None, **kw)        # alone on the side
    assert not keep_resting("bid", 0.495, 0.47, others_best=0.47, **kw)   # wrong side of r
    assert not keep_resting("ask", 0.505, 0.53, others_best=0.53, **kw)
    assert not keep_resting("bid", 0.46, 0.45, others_best=0.47,
                            **{**kw, "p_fair": 0.52})                      # fair moved > theta h
    assert not keep_resting("bid", 0.46, None, others_best=0.47, **kw)    # no longer wanted


def test_live_config_does_not_chase_the_touch_and_requotes_less():
    import tomllib
    from pathlib import Path

    from strategy.live.params import LiveParams
    cfg = tomllib.loads((Path(__file__).parents[2] / "config" / "live_us.toml").read_text())
    p = LiveParams.from_config(cfg)
    assert p.chase_touch is False
    assert p.theta >= 1.5
    assert p.min_requote_ms >= 1500.0
    assert LiveParams().chase_touch is True   # research default unchanged


def test_no_quote_rules():
    base = dict(start=1000.0, end=1300.0, p_fair=0.75, mid=0.75, delta_c_per_bp=1.0,
                sigma_bp=0.7, h=0.01, nowcast_ok=True)
    assert no_quote_reason(P, now=1100.0, **base) is None
    assert no_quote_reason(P, now=1001.0, **base) == "too early in window"
    assert no_quote_reason(P, now=1290.0, **{**base, "p_fair": 0.5, "mid": 0.75}) == "late zone"
    assert no_quote_reason(P, now=1100.0, **{**base, "mid": 0.5}) == "outside moneyness band"
    assert no_quote_reason(P, now=1100.0, **{**base, "delta_c_per_bp": 40.0}) \
        == "delta/latency rule"
    assert no_quote_reason(P, now=1200.0, **{**base, "p_fair": 0.5, "nowcast_ok": False}) \
        == "nowcast off near 50c, last 120 s"



def test_band_edges_are_symmetric_in_floats():
    """abs(0.70 - 0.5) is 0.19999999999999996: a 0.70 mid sat outside a 0.20 edge while 0.30
    was inside (Dec 7 live decision rows)."""
    from dataclasses import replace
    p = replace(P, min_abs_moneyness=0.20, max_abs_moneyness=0.40)
    base = dict(start=1000.0, end=1300.0, delta_c_per_bp=1.0, sigma_bp=0.7, h=0.01,
                nowcast_ok=True)
    for mid in (0.30, 0.70, 0.10, 0.90):
        assert no_quote_reason(p, now=1100.0, p_fair=mid, mid=mid, **base) is None, mid


def test_band_hysteresis_applies_only_while_resting():
    from dataclasses import replace
    p = replace(P, min_abs_moneyness=0.20, max_abs_moneyness=0.40, band_hysteresis=0.02)
    base = dict(start=1000.0, end=1300.0, delta_c_per_bp=1.0, sigma_bp=0.7, h=0.01,
                nowcast_ok=True)
    for mid in (0.69, 0.31, 0.915, 0.085):     # just outside the band, inside the margin
        assert no_quote_reason(p, now=1100.0, p_fair=mid, mid=mid, **base) \
            == "outside moneyness band", mid
        assert no_quote_reason(p, now=1100.0, p_fair=mid, mid=mid, resting=True, **base) \
            is None, mid
    for mid in (0.675, 0.93):                  # beyond the margin: leave even when resting
        assert no_quote_reason(p, now=1100.0, p_fair=mid, mid=mid, resting=True, **base) \
            == "outside moneyness band", mid

# ---- exit manager --------------------------------------------------------------------------
def test_exit_none_when_flat_or_bid_too_low():
    assert exit_decision(0.0, 0.5, 0.02, 10, 0.49, 0.51, 0.0695, 0.7) is None
    assert exit_decision(2.0, 0.60, 0.02, 10, 0.50, 0.62, 0.0695, 0.7) is None


def test_exit_aggressive_when_bid_beats_hold_and_forced_beyond_q_max():
    e = exit_decision(4.0, 0.60, 0.02, 10, 0.62, 0.64, 0.0695, 0.7)
    assert e and e.side == "ask" and e.price == 0.62 and e.qty == 4.0
    e = exit_decision(-3.0, 0.40, 0.02, 10, 0.36, 0.38, 0.0695, 0.7)
    assert e and e.side == "bid" and e.price == 0.38
    e = exit_decision(12.0, 0.60, 0.02, 10, 0.10, 0.64, 0.0695, 0.7)
    assert e and e.qty == 2.0 and e.reason.startswith("forced")


# ---- risk ----------------------------------------------------------------------------------
def test_breakers():
    r = Risk(P)
    for i in range(4):
        assert r.on_fill(100 + i, "bid") is None
    assert r.on_fill(104, "bid").startswith("one-sided")
    assert r.paused(105)
    r2 = Risk(P)
    for _ in range(P.markout_n - 1):
        assert r2.on_markout(0, -1.5) is None
    assert r2.on_markout(0, -1.5).startswith("markout")
    r3 = Risk(P)
    for _ in range(P.losing_windows - 1):
        assert r3.on_window(0, -0.1) is None
    assert r3.on_window(0, None) is None          # no fills: streak unchanged
    assert r3.on_window(0, -0.1) == "losing windows"
    r4 = Risk(P)
    for i in range(9):
        r4.on_order(i, True)
    assert r4.on_order(9, False).startswith("reject rate")


def test_limits_and_spot_shock():
    r = Risk(P)
    assert r.blocked_sides(0.0, 0.5, 50.0) == {}
    assert "bid" in r.blocked_sides(9.0, 0.6, 20.0)            # delta dollars 1.8 > 1.0
    assert "ask" in r.blocked_sides(-9.0, 0.4, 1.0)            # worst case 9 x 0.6 > 5
    assert r.spot_shock(10.0, 0.7) and not r.spot_shock(5.0, 0.7)


# ---- fair value ----------------------------------------------------------------------------
def test_blend_and_fair_value_direction():
    assert blend(0.8, None, 0.5) == 0.8
    assert blend(0.8, 0.6, 1.0) == pytest.approx(0.8)
    assert 0.6 < blend(0.8, 0.6, 0.5) < 0.8
    k = 90000.0
    flat = fair(1100.0, 1000.0, 1300.0, k, lambda t: k, k, 0.7e-4, 0.2, None, 1.0)
    assert flat.p_model == pytest.approx(0.5, abs=0.02)
    up = fair(1100.0, 1000.0, 1300.0, k, lambda t: k, k * (1 + 5e-4), 0.7e-4, 0.2, None, 1.0)
    # plan 7.3: all 60 closing prints ahead, the first 140 s away:
    # Var = sigma^2 I^2 (140 + sum (m/60)^2, m = 1..59: the plan's "19.5") + W_F^2 s_e^2
    from scipy.stats import norm
    i = k * (1 + 5e-4)
    units = 140 + sum((m / 60) ** 2 for m in range(1, 60))
    var = (0.7e-4 * i) ** 2 * units + (0.2e-4 * i) ** 2
    assert up.p_model == pytest.approx(norm.cdf((i - k) / math.sqrt(var)), abs=1e-9)
    assert up.delta_c_per_bp > 0


def test_fair_value_needs_the_close_grid_prints():
    with pytest.raises(ValueError):
        fair(1290.0, 1000.0, 1300.0, 90000.0, lambda t: None, 90000.0, 0.7e-4, 0.2, None, 1.0)


# ---- index feed (no network: driven directly) ------------------------------------------------
def test_index_feed_prints_ihat_sigma_and_residuals(tmp_path):
    f = IndexFeed(loader.load("research"), Store(tmp_path, "x", venue="index"),
                  ret_s=5, halflife_s=60)
    v = 90000.0
    for s in range(1000, 1100):
        f.on_nowcast(s - 0.1, v + 1.0)
        v *= 1 + (1e-4 if s % 2 else -1e-4)
        f.on_print(s, v)
    assert f.mean_prints(1099) == pytest.approx(sum(f.prints[s] for s in range(1040, 1100)) / 60)
    assert f.mean_prints(2000) is None
    f.on_nowcast(1099.5, f.now_val + 9.0)
    assert f.i_hat() == pytest.approx(f.prints[1099] + 9.0)
    assert 0.3e-4 <= f.sigma(0.3, 5.0) <= 5e-4
    assert f.s_e_bp() is not None and len(f.last_resid_bp(3)) == 3
    assert f.staleness(1099.6, 2.0, 0.5) is None
    assert f.staleness(1103.0, 2.0, 0.5) == "index print stale"


def test_live_params_defaults_and_live_us_config():
    p = LiveParams()
    assert p.vol_model == "ewma"
    assert p.use_kalman_nowcast is False
    assert p.min_requote_ms == 0.0
    assert p.sigma_cap_bp == 20.0

    live = LiveParams.from_config(loader.load("live_us"))
    assert live.vol_model == "har5"
    assert live.use_kalman_nowcast is True
    assert live.sigma_cap_bp == 20.0
    assert live.min_requote_ms == 1500.0   # Dec 7 live run 2 churn

    with pytest.raises(ValueError, match="vol_model"):
        LiveParams(vol_model="garch")
    with pytest.raises(ValueError, match="min_requote_ms"):
        LiveParams(min_requote_ms=-1.0)


def test_index_feed_har5_warmup_fallback_and_active(tmp_path):
    cfg = loader.load("research")
    f = IndexFeed(cfg, Store(tmp_path, "har", venue="index"),
                  ret_s=5, halflife_s=300.0, vol_model="har5")
    assert f.keep_s >= 22000

    # Generate a 22,000-second price series (> 6h) with a calm early regime and volatile end.
    rng = np.random.default_rng(42)
    n = 22000
    step_sigma = np.where(np.arange(n - 1) < n - 600, 0.8e-4, 2.5e-4)
    rets = rng.normal(0.0, step_sigma)
    px = np.empty(n, dtype=float)
    px[0] = 90000.0
    px[1:] = 90000.0 * np.exp(np.cumsum(rets))

    # First 1,000 seconds (< 30 min): HAR must fall back cleanly to EWMA 5s.
    for s in range(1000):
        f.on_print(s, float(px[s]))
    assert not f.har_active
    assert f.var_har is None
    assert f.var_ewma is not None
    assert f.sigma(0.3, 20.0) == pytest.approx(
        min(max(math.sqrt(f.var_ewma) * 1e4, 0.3), 20.0) * 1e-4
    )

    # Just past 30 min (1,805 s): HAR activates even before 6 h is full.
    for s in range(1000, 1805):
        f.on_print(s, float(px[s]))
    assert f.har_active
    assert f.var_har is not None

    # Full > 6 h (22,000 s): online HAR-5s must match offline model/volatility.py predict_har.
    for s in range(1805, n):
        f.on_print(s, float(px[s]))
    assert f.har_active
    x_har = har_features(px, ret_s=5, windows_s=HAR5_300S_FIT.windows_s)
    expected_var = float(predict_har(x_har[-1:], HAR5_300S_FIT)[0])
    assert f.var_har == pytest.approx(expected_var, rel=1e-9)
    assert f.sigma(0.3, 20.0) == pytest.approx(math.sqrt(expected_var), rel=1e-9)


def test_index_feed_kalman_nowcast_reduces_basis_residuals(tmp_path):
    cfg = loader.load("research")
    f_raw = IndexFeed(cfg, Store(tmp_path, "raw", venue="index"), use_kalman_nowcast=False)
    f_cal = IndexFeed(cfg, Store(tmp_path, "cal", venue="index"), use_kalman_nowcast=True)
    assert f_cal.nowcaster is not None

    rng = np.random.default_rng(7)
    spot = 90000.0
    basis_bp = 0.0
    for s in range(1000, 1180):
        spot *= 1.0 + float(rng.normal(0.0, 0.6e-4))
        # Mean-reverting basis around +2 bp (phi = 0.3 -> naive diff amplifies noise).
        basis_bp = 0.3 * basis_bp + 0.7 * 2.0 + float(rng.normal(0.0, 0.25))
        idx = spot * (1.0 + basis_bp * 1e-4)
        f_raw.on_nowcast(s - 0.02, spot)
        f_cal.on_nowcast(s - 0.02, spot)
        f_raw.on_print(s, idx)
        f_cal.on_print(s, idx)

    assert f_cal.s_e_bp() is not None and f_raw.s_e_bp() is not None
    assert f_cal.s_e_bp() < f_raw.s_e_bp()
    assert len(f_cal.last_resid_bp(3)) == 3
    f_cal.on_nowcast(1179.5, spot + 5.0)
    assert f_cal.i_hat() == pytest.approx(
        f_cal.nowcaster.predict(spot=spot + 5.0, t=1179.5)
    )


def test_index_feed_sample_async_offloads_compute_to_worker_thread(tmp_path):
    cfg = loader.load("research")
    f = IndexFeed(cfg, Store(tmp_path, "async", venue="index"))
    main_tid = threading.get_ident()
    compute_tids: list[int] = []

    def fake_compute(snap, t):
        compute_tids.append(threading.get_ident())
        return IndexResult(value=90123.45, raw=90123.45, used=["coinbase"])

    f.proxy.compute = fake_compute
    asyncio.run(f.sample_async(1000.0))
    assert compute_tids and compute_tids[0] != main_tid
    assert f.rows[-1]["value"] == pytest.approx(90123.45)
    assert f.prints[1000] == pytest.approx(90123.45)


# ---- kill switch 2 and item 2: exit guards (buffer, minimum size, fee basis, stale book) ----
def test_exit_buffer_must_be_cleared_before_a_taker_exit():
    # q=4 long, hold 0.596 at p_fair 0.60; the net fee is about 0.5c a contract, unrebated 1.75c
    base = dict(q=4.0, p_fair=0.60, h=0.02, q_max=10.0, bid=0.61, ask=0.63, theta=0.0695,
                rebate=0.70)
    assert exit_decision(**base) is not None
    assert exit_decision(**base, buffer=0.02) is None
    assert exit_decision(**base, fee_unrebated=True) is None


def test_exit_minimum_size_and_forced_exit():
    base = dict(p_fair=0.60, h=0.02, q_max=10.0, bid=0.62, ask=0.64, theta=0.0695, rebate=0.70)
    assert exit_decision(q=2.0, **base) is not None
    assert exit_decision(q=2.0, **base, min_qty=3.0) is None
    # beyond q_max the excess still goes out, whatever the minimum says
    e = exit_decision(q=12.0, **{**base, "bid": 0.10}, min_qty=50.0)
    assert e is not None and e.reason.startswith("forced")


def test_exit_never_fires_on_a_book_older_than_the_fair_input_allows():
    base = dict(q=4.0, p_fair=0.60, h=0.02, q_max=10.0, bid=0.62, ask=0.64, theta=0.0695,
                rebate=0.70)
    assert exit_decision(**base, book_age_s=0.2, max_book_age_s=0.5) is not None
    assert exit_decision(**base, book_age_s=0.8, max_book_age_s=0.5) is None
    # forced exits are held too: the touch is not the price the fair value was made against
    assert exit_decision(**{**base, "q": 12.0}, book_age_s=0.8, max_book_age_s=0.5) is None


# ---- item 3: limits count resting orders (worst case) ----------------------------------------
def test_limits_count_resting_bids_in_the_long_worst_case():
    r = Risk(P)                                  # d_max $1 a bp
    # q=2 at 40c a bp is $0.80: inside the limit alone, past it with two resting bids
    assert r.blocked_sides(2.0, 0.5, 40.0) == {}
    assert "bid" in r.blocked_sides(2.0, 0.5, 40.0, resting_bid=2.0)
    # the reducing side is never blocked
    assert set(r.blocked_sides(5.0, 0.5, 40.0, size=1.0)) == {"bid"}


def test_limits_count_resting_asks_in_the_short_worst_case():
    r = Risk(P)
    assert r.blocked_sides(0.0, 0.5, 40.0, resting_ask=1.0) == {}    # $0.40
    assert "ask" in r.blocked_sides(0.0, 0.5, 40.0, resting_ask=3.0)  # $1.20


def test_a_resting_quote_is_checked_the_same_way_it_was_placed():
    # the placement check uses the size of the quote; once it rests, the check must agree
    r = Risk(P)
    for q in (1.0, 2.0, 3.0):
        placed = r.blocked_sides(q, 0.5, 40.0, size=1.0)
        resting = r.blocked_sides(q, 0.5, 40.0, resting_bid=1.0, size=1.0)
        assert placed == resting


# ---- item 1: post-only crossing rejects have their own breaker ---------------------------------
def test_postonly_crosses_are_not_genuine_errors():
    r = Risk(P)
    for i in range(20):
        assert r.on_order(i, True) is None
    for i in range(5):                           # 5 of 25: 20%, under the 50% limit
        assert r.on_order(20 + i, False, postonly=True) is None
    assert r.paused(30) is None
    reason = None
    for i in range(40):                          # a flood of crosses: their own pause
        reason = r.on_order(30 + i * 0.1, False, postonly=True) or reason
    assert reason is not None and reason.startswith("post-only rejects")
    assert r.order_counts(34)["error"] == 0


def test_genuine_errors_still_trip_the_reject_breaker_alone():
    r = Risk(P)
    for i in range(9):
        r.on_order(i, True)
    assert r.on_order(9, False).startswith("reject rate")


# ---- throttled quoting (kill switch 8): safe quotes stay, price drift is not requoted ----------
def test_throttled_keep_resting_keeps_a_safe_quote_despite_drift():
    kw = dict(p_fair=0.50, p_at_quote=0.50, r=0.50, h=0.02, theta=0.5, others_best=0.47)
    assert not keep_resting("bid", 0.47, 0.48, **{**kw, "p_fair": 0.52})
    assert keep_resting("bid", 0.47, 0.48, throttled=True, **{**kw, "p_fair": 0.52})
    assert not keep_resting("bid", 0.495, 0.47, throttled=True, **kw)   # wrong side of r
    assert not keep_resting("bid", 0.47, None, throttled=True, **kw)    # no longer wanted


# ---- the switch registry ----------------------------------------------------------------------
def test_switches_trip_clear_and_latch():
    sw = Switches(Switch("auto"), Switch("latched", latch=True), Switch("soft", halts=False))
    assert sw.update("auto", 1.0, True, "x") == "tripped"
    assert sw.halt_reasons() == ["auto: x"]
    assert sw.update("auto", 2.0, True, "y") is None and sw.get("auto").reason == "y"
    assert sw.update("auto", 3.0, False) == "cleared" and sw.halt_reasons() == []
    assert sw.update("latched", 4.0, True, "z") == "latched"
    assert sw.update("latched", 5.0, False) is None           # only release() clears a latch
    assert sw.active("latched") and sw.halt_reasons() == ["latched: z"]
    assert sw.release("latched", 6.0) and not sw.active("latched")
    assert not sw.release("latched", 7.0)                     # nothing to release
    assert sw.update("soft", 8.0, True, "s") == "tripped"
    assert sw.halt_reasons() == []                            # a non-halting switch never halts
    assert sw.active("soft")
    assert sw.as_dict()["soft"]["state"] == "tripped"



def test_inventory_risk_uses_gamma_p_one_minus_p():
    from strategy.live.exits import exit_decision
    from strategy.live.quoter import reservation
    assert reservation(0.25, 2.0, 0.05, 10.0, gamma=0.02) == pytest.approx(0.25 - 0.02 * 2 * 0.1875)
    assert reservation(0.25, 2.0, 0.05, 10.0) == pytest.approx(0.25 - 0.05 * 2 / 10)   # old form
    # Round 6's example: a vol spike widens h to 5.4c; with h in the hold value a long of 5 at
    # fair 0.70 was taker-exited at a 0.69 bid; with gamma p(1 - p) it is held.
    kw = dict(buffer=0.01, min_qty=5.0)
    assert exit_decision(5.0, 0.70, 0.054, 10.0, 0.69, 0.71, 0.0695, 0.70, **kw) is not None
    assert exit_decision(5.0, 0.70, 0.054, 10.0, 0.69, 0.71, 0.0695, 0.70, gamma=0.02,
                         **kw) is None


# ---- late inventory ramp (council 2026-12-08) -------------------------------------------------
PL = LiveParams(inv_gamma=0.02, stop_quoting_s=5.0, late_inv_start_s=180.0,
                late_v_floor_usd=0.60, late_gamma_mult=4.0)


def test_late_ramp_edges():
    assert late_ramp(P, 10.0) == 0.0                         # off by default
    assert late_ramp(PL, None) == 0.0
    assert late_ramp(PL, 300.0) == 0.0 and late_ramp(PL, 180.0) == 0.0
    assert late_ramp(PL, 92.5) == pytest.approx(0.5)         # midway between 180 and 5
    assert late_ramp(PL, 5.0) == 1.0 and late_ramp(PL, 1.0) == 1.0


def test_gamma_and_v_max_eff_values():
    assert gamma_eff(PL, 300.0) == pytest.approx(0.02)
    assert gamma_eff(PL, None) == pytest.approx(0.02)
    assert gamma_eff(PL, 92.5) == pytest.approx(0.02 * 2.5)
    assert gamma_eff(PL, 5.0) == pytest.approx(0.08)
    assert v_max_eff(PL, 300.0) == pytest.approx(5.0)
    assert v_max_eff(PL, 92.5) == pytest.approx(5.0 - 0.5 * 4.4)
    assert v_max_eff(PL, 5.0) == pytest.approx(0.60)
    assert v_max_eff(P, 5.0) == P.v_max_usd
    # a floor above the budget never raises it
    assert v_max_eff(LiveParams(v_max_usd=0.5, late_inv_start_s=100.0, late_v_floor_usd=0.9),
                     5.0) == 0.5


def test_blocked_sides_late_terminal_sd():
    r = Risk(PL)
    # p 0.70: x = 2 gives sd 0.917 over 0.60 x 0.97; x = 1 gives 0.458
    out = r.blocked_sides(1.0, 0.70, 1.0, size=1.0, left_s=5.0)
    assert set(out) == {"bid"} and "late terminal sd" in out["bid"]
    assert r.blocked_sides(0.0, 0.70, 1.0, size=1.0, left_s=5.0) == {}
    # the reducing ask at q = 2 is never blocked
    assert "ask" not in r.blocked_sides(2.0, 0.70, 1.0, size=1.0, left_s=5.0)
    # no left_s, or early in the window: today's result
    assert r.blocked_sides(1.0, 0.70, 1.0, size=1.0) == {}
    assert r.blocked_sides(1.0, 0.70, 1.0, size=1.0, left_s=300.0) == {}
    assert r.blocked_sides(11.0, 0.50, 1.0, size=1.0, left_s=300.0) == \
        Risk(P).blocked_sides(11.0, 0.50, 1.0, size=1.0)
    # the plain budget binding keeps the old reason text, even late
    assert "late" not in Risk(PL).blocked_sides(11.0, 0.50, 1.0, size=1.0, left_s=5.0)["bid"]


def test_target_quotes_lower_late_when_long():
    b = book([(0.50, 300)], [(0.60, 300)])
    early, r_e = target_quotes(PL, 0.55, 0.01, 3.0, b, {}, 0.01, left_s=300.0)
    late, r_l = target_quotes(PL, 0.55, 0.01, 3.0, b, {}, 0.01, left_s=5.0)
    assert r_l < r_e
    assert r_e == pytest.approx(0.55 - 0.02 * 3 * 0.55 * 0.45)
    assert r_l == pytest.approx(0.55 - 0.08 * 3 * 0.55 * 0.45)
    ask_e = {w.side: w.price for w in early}["ask"]
    ask_l = {w.side: w.price for w in late}["ask"]
    assert ask_l <= ask_e
    # ramp off: identical to left_s None
    assert target_quotes(P, 0.55, 0.01, 3.0, b, {}, 0.01, left_s=5.0) == \
        target_quotes(P, 0.55, 0.01, 3.0, b, {}, 0.01)


def test_late_params_validation():
    with pytest.raises(ValueError, match="late_inv_start_s"):
        LiveParams(late_inv_start_s=-1.0)
    with pytest.raises(ValueError, match="late_inv_start_s"):
        LiveParams(late_inv_start_s=5.0, stop_quoting_s=5.0)
    with pytest.raises(ValueError, match="late_v_floor_usd"):
        LiveParams(late_v_floor_usd=0.0)
    with pytest.raises(ValueError, match="late_gamma_mult"):
        LiveParams(late_gamma_mult=0.5)
    LiveParams(late_inv_start_s=180.0)


PLS = LiveParams(inv_gamma=0.02, stop_quoting_s=60.0, late_inv_start_s=180.0,
                 late_v_start_usd=1.5, late_v_floor_usd=0.60, late_gamma_mult=4.0)


def test_v_max_eff_starts_from_late_v_start():
    assert v_max_eff(PLS, 300.0) == pytest.approx(5.0)        # before the ramp: v_max_usd
    assert v_max_eff(PLS, 180.0) == pytest.approx(1.5)        # steps to the start budget
    assert v_max_eff(PLS, 120.0) == pytest.approx(1.05)       # halfway to the floor
    assert v_max_eff(PLS, 60.0) == pytest.approx(0.60)
    assert v_max_eff(PLS, None) == pytest.approx(5.0)
    # a start budget above v_max_usd never raises it
    assert v_max_eff(LiveParams(v_max_usd=1.0, stop_quoting_s=60.0, late_inv_start_s=180.0,
                                late_v_start_usd=3.0), 180.0) == pytest.approx(1.0)
    with pytest.raises(ValueError, match="late_v_start_usd"):
        LiveParams(late_v_start_usd=-1.0)


def test_late_budget_on_the_2000_window_bids():
    """Run 37863, 20:00: the adding bids at 128 s (q 1 -> 2, p ~0.69) and 122 s (q 2 -> 3,
    p ~0.65). With the config ramp the first is allowed and the second blocked."""
    r = Risk(PLS)
    assert "bid" not in r.blocked_sides(1.0, 0.69, 1.0, size=1.0, left_s=128.0)
    out = r.blocked_sides(2.0, 0.65, 1.0, size=1.0, left_s=122.0)
    assert "late terminal sd" in out["bid"]
    assert "ask" not in r.blocked_sides(3.0, 0.65, 1.0, size=1.0, left_s=122.0)
