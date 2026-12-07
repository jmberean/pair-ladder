"""Unit tests for analytics/leadlag.py on small synthetic tapes."""

from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from analytics.leadlag import _verdict, cluster_boot, feed_path, find_jumps, run
from analytics.tape import Series, Tape, WindowTape

START = 1_000                  # window start, unix s
END = START + 300              # window end, unix s
T0 = (START + 100) * 1000      # jump time, ms: 100 s into the window


def _mid_steps(points: list[tuple[int, float]]) -> tuple[np.ndarray, np.ndarray]:
    """Venue mid on a 100 ms grid, stepping to each (t_ms, value) in turn."""
    t = np.arange(START * 1000, END * 1000, 100, dtype=np.int64)
    v = np.empty(t.size)
    for t_step, val in points:
        v[t >= t_step] = val
    return t, v


def _mid(pre: float, post: float, t0: int = T0) -> tuple[np.ndarray, np.ndarray]:
    return _mid_steps([(START * 1000, pre), (t0, post)])


def _window(t_ms: np.ndarray, v: np.ndarray, delta: float = 1.0) -> WindowTape:
    grid = np.arange(START, END, dtype=np.int64)
    return WindowTape(
        slug="btc-test", start=START, end=END, k=100_000.0, up_won=None,
        books=pl.DataFrame({"recv_ms": t_ms}), mid=Series(t_ms, v), grid_s=grid,
        p_model=np.full(grid.size, 0.5), delta_c_per_bp=np.full(grid.size, delta),
    )


def _feed(step_ms: int | None, *, base: float = 100_000.0, rel: float = 3e-4) -> Series:
    """1 s feed, flat at `base` and then `base * (1 + rel)` from step_ms (flat if None)."""
    t = np.arange(START * 1000 - 60_000, END * 1000 + 60_000, 1000, dtype=np.int64)
    if step_ms is not None:
        t = np.unique(np.append(t, step_ms))
    v = np.full(t.size, base)
    if step_ms is not None:
        v[t >= step_ms] = base * (1 + rel)
    return Series(t, v)


def _tape(w: WindowTape, nowcast: Series) -> Tape:
    flat = _feed(None)
    return Tape([w], nowcast, flat, flat)


@pytest.mark.parametrize("t0_s, expected", [(5, 0), (100, 1), (290, 0)])
def test_jump_found_once_only_inside_time_window(t0_s, expected):
    t0 = (START + t0_s) * 1000
    assert len(find_jumps(_window(*_mid(0.30, 0.33, t0)))) == expected


def test_jump_inside_band_found_once_with_its_fields():
    jumps = find_jumps(_window(*_mid(0.30, 0.33)))
    assert len(jumps) == 1            # the three candidate frames within refractory collapse
    j = jumps[0]
    assert (j.slug, j.t0_ms, j.sign) == ("btc-test", T0, 1)
    assert j.size_c == pytest.approx(3.0)
    assert j.delta == 1.0


@pytest.mark.parametrize("pre, post", [(0.95, 0.98), (0.50, 0.53)])
def test_jump_outside_band_ignored(pre, post):
    # |0.95 - 0.5| = 0.45 is above the band; |0.50 - 0.5| = 0 is below it
    assert find_jumps(_window(*_mid(pre, post))) == []


def test_refractory_absorbs_a_jump_at_plus_5s_and_keeps_one_at_plus_20s():
    # the step down at +5 s falls inside the 10 s refractory, the step up at +20 s does not
    t = _mid_steps([(START * 1000, 0.25), (T0, 0.28), (T0 + 5000, 0.25), (T0 + 20000, 0.28)])
    jumps = find_jumps(_window(*t))
    assert [(j.t0_ms, j.sign) for j in jumps] == [(T0, 1), (T0 + 20000, 1)]


def test_feed_that_moved_100ms_before_the_jump_leads():
    w = _window(*_mid(0.30, 0.33))
    j = find_jumps(w)[0]
    feed = _feed(T0 - 100)
    np.testing.assert_allclose(feed_path(feed, j, (0, 500)), [3.0, 3.0], atol=1e-9)
    res = run(_tape(w, feed), reps=200)
    assert res["n_jumps"] == 1
    assert res["lead"]["nowcast"]["pre"]["est"] == pytest.approx(1.0, abs=1e-6)
    assert res["lead"]["nowcast"]["catch_up"]["est"] == pytest.approx(0.0, abs=1e-6)
    assert res["spot_flat"]["n"] == 0    # the nowcast was not flat at the jump


def test_feed_that_moves_200ms_after_the_jump_catches_up_and_is_spot_flat():
    w = _window(*_mid(0.30, 0.33))
    res = run(_tape(w, _feed(T0 + 200)), reps=200)
    assert res["lead"]["nowcast"]["pre"]["est"] == pytest.approx(0.0, abs=1e-6)
    assert res["lead"]["nowcast"]["catch_up"]["est"] == pytest.approx(1.0, abs=1e-6)
    assert res["spot_flat"]["n"] == 1
    assert res["spot_flat"]["catch_up"]["nowcast"]["est"] == pytest.approx(1.0, abs=1e-6)


def test_cluster_boot_identical_windows_gives_mean_and_narrow_ci():
    vals = {f"w{i}": np.full(3, 2.5) for i in range(5)}
    mean, lo, hi = cluster_boot(vals, reps=500)
    assert mean == pytest.approx(2.5)
    assert hi - lo < 1e-9
    assert lo == pytest.approx(2.5)


def test_cluster_boot_spread_windows_gives_a_wide_ci_around_the_mean():
    mean, lo, hi = cluster_boot({"a": np.array([1.0, 1.0, 1.0]),
                                 "b": np.array([3.0, 3.0, 3.0])}, reps=2000)
    assert mean == pytest.approx(2.0)
    assert lo < 2.0 < hi


def test_cluster_boot_without_events_is_nan():
    mean, lo, hi = cluster_boot({"a": np.array([]), "b": np.array([])})
    assert np.isnan(mean) and np.isnan(lo) and np.isnan(hi)


def test_run_with_no_windows_reports_no_jumps_and_inconclusive():
    flat = _feed(None)
    res = run(Tape([], flat, flat, flat), reps=50)
    assert res["n_jumps"] == 0
    assert res["verdict"] == "inconclusive"


@pytest.mark.parametrize("best, hedged30, expected", [
    (0.6, 0.0, "Polymarket leads our feeds; venue-only moves are mostly a blind spot"),
    (0.1, -1.0, "venue-only jumps look like overshoots"),
    (0.3, -1.0, "inconclusive"),
    (0.1, 1.0, "inconclusive"),
    (float("nan"), -1.0, "inconclusive"),
])
def test_verdict_rules(best, hedged30, expected):
    assert _verdict(best, hedged30) == expected
