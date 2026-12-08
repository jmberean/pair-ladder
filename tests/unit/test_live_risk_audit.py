"""Pre-pilot audit, risk and quoter rules: M3 (late window from params), M5 (reject latch),
P5 (toxicity pull). Fake clock only; every time is passed in."""

from __future__ import annotations

from dataclasses import replace

from strategy.live.params import LiveParams
from strategy.live.quoter import no_quote_reason
from strategy.live.risk import Risk, ToxicityPull

P = LiveParams()


# ---- M3: the nowcast late window comes from LiveParams.late_window_s ------------------------
def test_nowcast_late_window_is_a_param_not_a_constant():
    base = dict(start=1000.0, end=1300.0, p_fair=0.5, mid=0.75, delta_c_per_bp=1.0,
                sigma_bp=0.7, h=0.01, nowcast_ok=False)
    p60 = replace(P, late_window_s=60.0)
    # 100 s to go: inside the 120 s default, outside a 60 s window
    assert no_quote_reason(P, now=1200.0, **base) == "nowcast off near 50c, last 120 s"
    assert no_quote_reason(p60, now=1200.0, **base) is None
    # 50 s to go: inside the 60 s window, and the reason names the configured value
    assert no_quote_reason(p60, now=1250.0, **base) == "nowcast off near 50c, last 60 s"


# ---- M5: kill switch 6 "manual on repeat" ---------------------------------------------------
def reject_pause(r: Risk, t: float) -> str | None:
    """One genuine reject-rate pause: nine good orders, then one error (10% > 5%)."""
    for i in range(9):
        assert r.on_order(t + i * 0.1, True) is None
    return r.on_order(t + 0.9, False)


def test_three_reject_pauses_within_an_hour_latch_until_released():
    r = Risk(P)
    assert reject_pause(r, 0.0).startswith("reject rate")
    assert reject_pause(r, 400.0).startswith("reject rate")    # the first pause has ended
    assert not r.reject_latched
    assert reject_pause(r, 800.0).startswith("reject latch")
    assert r.reject_latched
    assert r.paused(800.0) == "reject latch: 3 reject-rate pauses in 1 h; manual reset"
    # the pause ends on its own clock, but the latch does not
    for i in range(20):
        assert r.on_order(1200.0 + i, True) is None
    assert r.paused(1200.0).startswith("reject latch")
    assert reject_pause(r, 1500.0).startswith("reject latch")  # a fourth storm does not clear it
    assert r.paused(10_000.0).startswith("reject latch")
    r.release_reject_latch()
    assert not r.reject_latched
    assert r.paused(10_000.0) is None


def test_a_released_latch_starts_counting_afresh():
    r = Risk(P)
    for t in (0.0, 400.0, 800.0):
        reject_pause(r, t)
    assert r.reject_latched
    r.release_reject_latch()
    reject_pause(r, 10_000.0)                  # one pause after release is not enough
    assert not r.reject_latched
    reject_pause(r, 10_400.0)
    assert not r.reject_latched
    reject_pause(r, 10_800.0)
    assert r.reject_latched


def test_pauses_outside_the_window_do_not_count_together():
    r = Risk(P)
    reject_pause(r, 0.0)
    reject_pause(r, 400.0)
    reject_pause(r, 4500.0)                    # the first two are now more than an hour old
    assert not r.reject_latched
    reject_pause(r, 4900.0)
    assert not r.reject_latched
    reject_pause(r, 5300.0)                    # 4500, 4900, 5300 fall within the hour
    assert r.reject_latched


def test_an_error_burst_inside_one_pause_is_one_pause():
    r = Risk(P)
    for i in range(10):
        r.on_order(100.0 + i * 0.01, True)
    for i in range(12):                        # a storm in the same second: one pause
        r.on_order(101.0 + i * 0.01, False)
    assert r.paused(101.5).startswith("reject rate")
    assert not r.reject_latched


def test_post_only_pauses_never_latch():
    r = Risk(P)
    for k in range(6):                         # six post-only floods, each its own pause
        t = k * 400.0
        reasons = [r.on_order(t + i * 0.01, False, postonly=True) for i in range(30)]
        assert any(x and x.startswith("post-only rejects") for x in reasons)
    assert not r.reject_latched
    assert (r.paused(2000.1) or "").startswith("post-only rejects")   # its 60 s pause is on
    r.release_reject_latch()                   # a no-op when nothing is latched
    assert not r.reject_latched


# ---- P5: toxicity pull on the 1 s spot move ----------------------------------------------
def test_toxicity_pull_is_off_by_default():
    tox = ToxicityPull(P)
    for i in range(400):                       # more than toxicity_min_obs, all quiet
        tox.observe(float(i), float(i % 7))
    assert tox.reason(399.0, 1000.0) is None


def test_toxicity_pull_needs_min_obs_and_pulls_only_above_the_percentile():
    tox = ToxicityPull(replace(P, toxicity_pull=True, toxicity_min_obs=10,
                               toxicity_pull_pctile=0.9))
    tox.observe(0.0, None)                     # unknown moves are not samples
    for t in range(9):
        tox.observe(float(t), float(t + 1))    # moves of 1 to 9 bp
    assert tox.reason(8.0, 50.0) is None       # 9 samples: below min_obs
    tox.observe(9.0, 10.0)                     # 10 samples, 1 to 10 bp
    # nearest-rank p90 of 1..10 is the 9th value
    assert tox.reason(9.0, 9.0) is None        # equal to the quantile is not above it
    assert tox.reason(9.0, 1.0) is None
    assert tox.reason(9.0, None) is None
    assert tox.reason(9.0, -9.5) == "toxicity pull: 1 s spot move 9.50 bp above p90 9.00 bp"


def test_toxicity_samples_age_out_of_the_window():
    tox = ToxicityPull(replace(P, toxicity_pull=True, toxicity_min_obs=3,
                               toxicity_window_s=60.0))
    for t in range(3):
        tox.observe(float(t), 50.0)            # big moves at t = 0..2
    for t in range(100, 103):
        tox.observe(float(t), 1.0)             # quiet, 100 s later: the big ones have aged out
    # with the big moves held, the p90 would be 50 bp and a 5 bp move would not pull
    assert tox.reason(102.0, 5.0) == "toxicity pull: 1 s spot move 5.00 bp above p90 1.00 bp"


# ---- post-only crosses reported after the create answered 200 (Dec 8) ----------------------
def test_async_postonly_reclassifies_the_ok_entry_instead_of_adding_one():
    r = Risk(P)
    for i in range(3):
        assert r.on_order(100.0 + i, True) is None
    assert r.on_async_postonly(102.5) is None
    assert [k for _, k in r.orders] == ["ok", "ok", "postonly"]
    assert r.order_counts(102.5) == {"ok": 2, "error": 0, "postonly": 1}


def test_async_postonly_without_an_ok_entry_is_recorded_as_its_own_entry():
    r = Risk(P)
    r.on_async_postonly(100.0)
    assert [k for _, k in r.orders] == ["postonly"]


def test_async_postonly_runs_the_post_only_rate_check_and_trips_its_own_pause():
    r = Risk(P)
    for i in range(10):
        r.on_order(100.0 + i, True)
    # 10 orders: 5 of them reclassified is 50%, not above postonly_reject_rate_max (0.5)
    reasons = [r.on_async_postonly(110.0 + i) for i in range(6)]
    assert reasons[:5] == [None] * 5
    assert reasons[5] is not None and reasons[5].startswith("post-only rejects 6/10")
    assert (r.paused(115.0) or "").startswith("post-only rejects")
    assert not r.reject_latched
