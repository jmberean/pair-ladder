import asyncio

import numpy as np
import polars as pl
import pytest

from config import loader
from model.volatility import ewma_variance
from recorder.store import Store
from strategy.live import index_feed
from strategy.live.index_feed import SEED_MAX_AGE_S, SEED_MIN_COVERAGE, SEED_SPAN_S, IndexFeed

FIRST_LIVE_S = 1_796_700_000


@pytest.fixture
def feed(tmp_path):
    return IndexFeed(
        loader.load("research"),
        Store(tmp_path, "btc-usd-paper", venue="index"),
        nowcast_ms=0,
        vol_model="har5",
        use_kalman_nowcast=True,
    )


def test_seed_warms_volatility_and_price_grid_without_advancing_live_clocks(feed):
    seconds = range(FIRST_LIVE_S - SEED_SPAN_S, FIRST_LIVE_S)
    prices = 90_000 + 10 * np.sin(np.arange(SEED_SPAN_S) / 30)
    feed.seed(zip(seconds, prices, strict=True))

    expected = ewma_variance(prices, ret_s=feed.ret_s, halflife_s=feed.halflife_s)
    assert feed.var_ewma == pytest.approx(expected[-1], rel=1e-9, abs=0)
    assert feed.har_active
    assert feed.mean_prints(FIRST_LIVE_S - 1) == pytest.approx(prices[-60:].mean())
    assert feed.last_print_t is None
    assert feed.nowcaster.last_print_t is None
    assert feed.i_hat() is None
    assert feed.staleness(FIRST_LIVE_S, 2, 2) == "index print stale"


def test_first_live_print_uses_seed_at_the_coverage_boundary(feed):
    count = int(SEED_SPAN_S * SEED_MIN_COVERAGE)
    feed.arm_seed(
        [(t, 90_000.0) for t in range(FIRST_LIVE_S - count, FIRST_LIVE_S)]
        + [(FIRST_LIVE_S - 1, 90_002.0), (FIRST_LIVE_S, 1.0), (FIRST_LIVE_S + 1, 1.0)]
    )
    feed.on_print(FIRST_LIVE_S, 90_001.0)

    assert feed.seed_report["seeded"]
    assert feed.seed_report["coverage"] == SEED_MIN_COVERAGE
    assert feed.seed_report["prints"] == count
    assert feed.seed_report["last_age_s"] == 1.0
    assert feed.seed_report["har_active"]
    assert feed.print_at(FIRST_LIVE_S - 1) == 90_002.0
    assert feed.print_at(FIRST_LIVE_S) == 90_001.0
    assert feed.print_at(FIRST_LIVE_S + 1) is None
    assert feed.nowcaster.last_print_t == FIRST_LIVE_S
    assert feed.last_resid_bp() == []


@pytest.mark.parametrize(
    ("last_age", "count", "expected_age"),
    [(1, 1_889, 1.0), (int(SEED_MAX_AGE_S), 2_000, SEED_MAX_AGE_S)],
)
def test_seed_falls_back_when_unique_coverage_or_freshness_fails(
    feed, last_age, count, expected_age
):
    end = FIRST_LIVE_S - last_age + 1
    recorded = [(t, 90_000.0) for t in range(end - count, end)]
    feed.arm_seed(
        recorded * 2 + [(FIRST_LIVE_S - 2, float("nan")), (FIRST_LIVE_S, 1.0)]
    )
    feed.on_print(FIRST_LIVE_S, 90_001.0)

    assert not feed.seed_report["seeded"]
    assert feed.seed_report["prints"] == count
    assert feed.seed_report["last_age_s"] == expected_age
    assert feed.prints == {FIRST_LIVE_S: 90_001.0}
    assert feed.var_ewma is None
    assert not feed.har_active


def test_run_reads_recorded_parquet_after_warmup(feed, tmp_path, monkeypatch):
    store = Store(tmp_path, "btc-usd", venue="index")
    now = FIRST_LIVE_S - 5.5

    async def warmup(seconds):
        nonlocal now
        now += seconds
        stamp = FIRST_LIVE_S - 1
        store.write(
            "brti_proxy_ws",
            stamp,
            pl.DataFrame(
                {"calc_ms": [stamp * 1000, stamp * 1000 + 200], "value": [90_000.0, 1.0]}
            ),
        )

    monkeypatch.setattr(index_feed.time, "time", lambda: now)
    monkeypatch.setattr(index_feed.asyncio, "sleep", warmup)
    feed.specs = []
    feed.deep = {}
    asyncio.run(feed.run(duration_s=0))
    feed.on_print(FIRST_LIVE_S, 90_001.0)

    assert feed.seed_report["prints"] == 1
    assert feed.seed_report["last_age_s"] == 1.0
    assert not feed.seed_report["seeded"]  # The only recorded second is fresh but insufficient.


def test_a_print_one_recorder_flush_old_still_seeds(feed):
    """stream-brti flushes every 60 s, so the newest print on disk is often tens of seconds old
    (17 s in the Dec 8 paper smoke). That must still seed."""
    last_age = 17
    end = FIRST_LIVE_S - last_age + 1
    feed.arm_seed([(t, 90_000.0 + (t % 7)) for t in range(end - 2_080, end)])
    feed.on_print(FIRST_LIVE_S, 90_001.0)
    assert feed.seed_report["seeded"]
    assert feed.seed_report["last_age_s"] == 17.0
    assert feed.var_ewma is not None
