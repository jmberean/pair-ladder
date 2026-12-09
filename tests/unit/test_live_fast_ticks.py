"""Fast ticks (Coinbase Exchange ticker, Binance.US book ticker; Dec 9): the level-carrying
composite, and the off / shadow / main switch in IndexFeed. Shadow must not change the live
nowcast; main must drive it with the fast composite."""
import math

import pytest

from config import loader
from index.stream_recorder import StreamRecorder
from recorder.store import Store
from strategy.live.fast_ticks import FastTicks
from strategy.live.index_feed import IndexFeed
from strategy.live.params import LiveParams

S0 = 1_796_700_000


def test_composite_carries_each_feed_onto_the_anchor_level():
    f = FastTicks(tau_s=60.0)
    f.on_tick("coinbase_exch", S0, 100.0)
    f.on_tick("binanceus", S0, 101.0)          # a basis of +1 vs the index
    assert f.composite(S0, 100.5) == pytest.approx(100.5)
    # both feeds jump +0.2%; the anchor (median) has not moved yet
    f.on_tick("coinbase_exch", S0 + 0.1, 100.2)
    f.on_tick("binanceus", S0 + 0.1, 101.202)
    c = f.composite(S0 + 0.1, 100.5)
    assert c == pytest.approx(100.5 * 1.002, rel=1e-5)   # the move shows at once


def test_stale_feeds_drop_out_and_none_before_an_anchor():
    f = FastTicks(max_age_s=2.0)
    f.on_tick("coinbase_exch", S0, 100.0)
    assert f.composite(S0, None) is None          # no offset yet
    assert f.composite(S0, 100.0) == pytest.approx(100.0)
    assert f.composite(S0 + 5, 100.0) is None     # stale
    f.on_tick("coinbase_exch", S0 + 1, float("nan"))
    assert f.updates == 1                         # a bad tick is ignored


def test_offset_follows_the_anchor_slowly():
    f = FastTicks(tau_s=60.0)
    f.on_tick("coinbase_exch", S0, 100.0)
    f.composite(S0, 100.0)
    f.on_tick("coinbase_exch", S0 + 60, 100.0)
    c = f.composite(S0 + 60, 101.0)               # anchor 1% higher for one time constant
    expect = 100.0 * math.exp((1 - math.exp(-1)) * math.log(1.01))
    assert c == pytest.approx(expect, rel=1e-9)


def _feed(tmp_path, name, mode):
    f = IndexFeed(loader.load("research"), Store(tmp_path / name, "btc-usd-paper", venue="index"),
                  nowcast_ms=0)
    f.configure(use_kalman_nowcast=True, fast_nowcast=mode)
    return f


def test_shadow_leaves_the_live_nowcast_alone_and_main_drives_it(tmp_path, monkeypatch):
    state = {}
    monkeypatch.setattr(StreamRecorder, "nowcast", lambda self, t: dict(state["row"]))
    off, shadow, main = (_feed(tmp_path, n, n) for n in ("off", "shadow", "main"))
    assert off.fast is None and shadow.fast is not None and main.fast_main
    for i in range(120):
        t = S0 + i + 0.5
        med = 90_000.0 + 10 * math.sin(i / 7)
        fast = med * (1 + 2e-4 * math.sin(i / 3))       # fast feed with its own moves
        state["row"] = {"calc_ms": int(t * 1000), "nowcast": med, "n": 7}
        for f in (shadow, main):
            f.fast.on_tick("coinbase_exch", t, fast)
        for f in (off, shadow, main):
            f.nowcast(t)
            f.on_print(S0 + i + 1, med)
    assert shadow.now_val == off.now_val and shadow.i_hat() == off.i_hat()
    assert shadow.shadow_val == pytest.approx(shadow.fast_val)
    assert main.now_val == pytest.approx(main.fast_val) and main.now_val != off.now_val
    assert main.shadow_val == pytest.approx(off.now_val)            # the median is the shadow
    assert isinstance(shadow.shadow_s_e_bp(), float)


def test_configure_and_params_reject_an_unknown_mode(tmp_path):
    with pytest.raises(ValueError):
        _feed(tmp_path, "bad", "fastest")
    assert LiveParams().fast_nowcast == "off"
