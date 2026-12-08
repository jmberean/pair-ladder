"""Shadow composite nowcast: weighted venue composite, its wiring into IndexFeed, the
`nowcast_shadow_weights` parameter, and the decision-row keys. The shadow must never change the
live (median-driven) nowcast path."""
import math
import random
from pathlib import Path

import pytest

from config import loader
from index.stream_recorder import StreamRecorder
from recorder.store import Store
from strategy.live.index_feed import IndexFeed
from strategy.live.params import LiveParams
from tests.unit.test_live_app import T0, frame, make_app, run

VENUES = ("coinbase", "kraken", "bitstamp", "gemini", "cryptocom", "bullish", "lmax")
S0 = 1_796_700_000  # a whole second for the feed tests


@pytest.fixture
def feed(tmp_path):
    return IndexFeed(
        loader.load("research"),
        Store(tmp_path, "btc-usd-paper", venue="index"),
        nowcast_ms=0,
    )


def _row(t: float, mids: dict) -> dict:
    present = [m for m in mids.values() if m is not None]
    row = {"calc_ms": int(round(t * 1000)),
           "nowcast": sum(present) / len(present) if present else None, "n": len(present)}
    row.update({f"{k}_mid": mids.get(k) for k in VENUES})
    return row


def _script(n: int) -> list[tuple[float, dict, int, float]]:
    """Deterministic spot updates and whole-second prints: venue mids scatter around a common
    index with fixed bp offsets, and kraken drops out every 11th second."""
    rng = random.Random(20261208)
    offsets = {"coinbase": 0.5, "kraken": -0.8, "bitstamp": 1.2, "gemini": 0.0,
               "cryptocom": 0.3, "bullish": -0.4, "lmax": 0.6}
    out = []
    for i in range(n):
        s = S0 + i
        index = 90_000.0 + 40.0 * math.sin(i / 35) + 15.0 * math.sin(i / 4)
        mids = {v: index * (1 + off * 1e-4 + rng.gauss(0, 3e-5)) for v, off in offsets.items()}
        if i % 11 == 5:
            mids["kraken"] = None
        printed = index * (1 + rng.gauss(0, 1e-5))
        out.append((s - 0.5, _row(s - 0.5, mids), s, printed))
    return out


def test_composite_is_the_renormalised_weighted_mean(feed):
    feed.configure(shadow_weights={"coinbase": 2.0, "kraken": 1.0, "bitstamp": 1.0,
                                   "gemini": 0.0})
    full = _row(1.0, {"coinbase": 100.0, "kraken": 101.0, "bitstamp": 107.0, "gemini": 1000.0})
    # (2*100 + 1*101 + 1*107) / 4; the zero-weight gemini mid (1000) is ignored
    assert feed.composite(full) == pytest.approx(102.0)

    no_kraken = _row(1.0, {"coinbase": 100.0, "kraken": None, "bitstamp": 107.0})
    assert feed.composite(no_kraken) == pytest.approx((2 * 100.0 + 107.0) / 3)

    only_bitstamp = _row(1.0, {"coinbase": None, "kraken": None, "bitstamp": 107.0})
    assert feed.composite(only_bitstamp) == pytest.approx(107.0)

    # only a zero-weight venue present: nothing to average
    only_gemini = _row(1.0, {"gemini": 1000.0, "coinbase": None, "kraken": None,
                             "bitstamp": None})
    assert feed.composite(only_gemini) is None

    none_present = _row(1.0, {})
    assert feed.composite(none_present) is None


def test_configure_rejects_a_venue_the_feed_does_not_have(feed):
    with pytest.raises(ValueError, match="nope"):
        feed.configure(shadow_weights={"nope": 1.0})
    assert feed.shadow_nc is None
    assert feed.shadow_weights == {}


def test_no_shadow_configured_means_no_shadow_state(feed, monkeypatch):
    state = {}
    monkeypatch.setattr(StreamRecorder, "nowcast", lambda self, t: state["row"])
    state["row"] = _row(S0, {"coinbase": 90_000.0, "kraken": 90_001.0})
    feed.nowcast(S0)

    assert feed.shadow_nc is None
    assert feed.shadow_val is None
    assert feed.shadow_s_e_bp() is None
    assert feed.shadow_resid_bp() is None
    assert feed.composite(state["row"]) is None
    assert feed.now_val is not None  # the main path still ran


def test_shadow_runs_beside_the_main_nowcast_without_changing_it(tmp_path, monkeypatch):
    state = {}
    monkeypatch.setattr(StreamRecorder, "nowcast", lambda self, t: state["row"])
    weights = {"coinbase": 2.0, "kraken": 1.0, "bitstamp": 1.0}

    def build(name, **configure):
        f = IndexFeed(loader.load("research"), Store(tmp_path / name, "btc-usd-paper",
                                                     venue="index"), nowcast_ms=0)
        f.configure(use_kalman_nowcast=True, **configure)
        return f

    with_shadow = build("a", shadow_weights=weights)
    without = build("b")
    assert with_shadow.nowcaster is not None and without.nowcaster is not None

    for t, row, s, printed in _script(240):
        state["row"] = row
        with_shadow.nowcast(t)
        without.nowcast(t)
        with_shadow.on_print(s, printed)
        without.on_print(s, printed)

    shadow_resid = with_shadow.shadow_resid_bp()
    assert isinstance(shadow_resid, float)
    assert isinstance(with_shadow.shadow_s_e_bp(), float)
    assert without.shadow_resid_bp() is None

    # the live path is untouched by the shadow
    assert with_shadow.i_hat() == without.i_hat()
    assert with_shadow.now_val == without.now_val
    assert with_shadow.last_resid_bp() == without.last_resid_bp()
    assert with_shadow.s_e_bp() == without.s_e_bp()
    # and the shadow really is a different series
    assert shadow_resid != with_shadow.last_resid_bp(1)[-1]


def test_zero_weight_and_missing_venues_are_renormalised_out_of_the_shadow(feed, monkeypatch):
    state = {}
    monkeypatch.setattr(StreamRecorder, "nowcast", lambda self, t: state["row"])
    feed.configure(shadow_weights={"coinbase": 1.0, "kraken": 0.0})
    state["row"] = _row(S0, {"coinbase": 90_000.0, "kraken": 90_500.0})
    feed.nowcast(S0)
    assert feed.shadow_val == pytest.approx(90_000.0)
    assert feed.shadow_nc.spot == pytest.approx(90_000.0)


def test_live_params_normalise_shadow_weights_from_a_dict():
    p = LiveParams(nowcast_shadow_weights={"kraken": 2.0, "coinbase": 1.0})
    assert p.nowcast_shadow_weights == (("coinbase", 1.0), ("kraken", 2.0))


def test_live_params_accept_a_tuple_of_pairs_and_an_empty_set():
    p = LiveParams(nowcast_shadow_weights=(("kraken", 1.0), ("coinbase", 0.0)))
    assert p.nowcast_shadow_weights == (("coinbase", 0.0), ("kraken", 1.0))
    assert LiveParams(nowcast_shadow_weights={}).nowcast_shadow_weights == ()
    assert LiveParams().nowcast_shadow_weights == ()


def test_live_params_reject_a_negative_weight():
    with pytest.raises(ValueError, match="nowcast_shadow_weights"):
        LiveParams(nowcast_shadow_weights={"coinbase": 1.0, "kraken": -0.5})


def test_live_params_reject_all_zero_weights():
    with pytest.raises(ValueError, match="nowcast_shadow_weights"):
        LiveParams(nowcast_shadow_weights={"coinbase": 0.0, "kraken": 0.0})


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_live_params_reject_non_finite_weights(bad):
    with pytest.raises(ValueError, match="nowcast_shadow_weights"):
        LiveParams(nowcast_shadow_weights={"coinbase": bad})


class _Capture:
    """Stands in for DurableLog: `LiveApp._write` only calls `write`."""

    failed = None

    def __init__(self) -> None:
        self.records: list[tuple[str, dict]] = []

    def write(self, stream, record, *, sync=False):
        self.records.append((stream, record))

    def write_json(self, name, record):
        self.records.append((name, record))


def test_decision_row_carries_the_shadow_keys(tmp_path: Path, monkeypatch):
    import time

    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    _venue, books, app = make_app(tmp_path, clock)
    cap = _Capture()
    app.capture = cap
    frame(books, clock)
    run(app, clock, 2)
    app._after_tick(clock[0])   # the live loop runs decision rows through _research, not tick

    rows = [r for stream, r in cap.records if stream == "decisions"]
    assert rows, "no decision row was written"
    row = rows[-1]
    assert "s_e_comp_bp" in row and "nowcast_resid_comp_bp" in row
    # the test feed has no shadow, so both are None
    assert row["s_e_comp_bp"] is None
    assert row["nowcast_resid_comp_bp"] is None
