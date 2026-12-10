"""Codex audit #22 and #27, and the book-gap part of #37: index causality and gaps."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import polars as pl

from backtest import sim as sim_mod

ROOT = Path(__file__).resolve().parents[2]


def _sweep():
    spec = importlib.util.spec_from_file_location("sim_sweep_20261208",
                                                  ROOT / "scripts/sim_sweep_20261208.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules.setdefault("sim_sweep_20261208", mod)
    spec.loader.exec_module(mod)
    return mod


# ---- #27: index gaps ---------------------------------------------------------------------


def _proxy(rows: list[tuple[int, float | None, int | None]]) -> pl.DataFrame:
    """(calc_ms, value, avail_ms or None) rows; avail_ms is a column only when any row has one."""
    data = {"calc_ms": [r[0] for r in rows], "value": [r[1] for r in rows]}
    if any(r[2] is not None for r in rows):
        data["avail_ms"] = [r[2] for r in rows]
    return pl.DataFrame(data)


def test_null_proxy_run_is_a_gap_not_a_carried_price() -> None:
    """Seconds 10..29 are failed calculations (null rows), then the proxy recovers. The old code
    forward-filled 50,000 through the outage; now those seconds are NaN (missing prints)."""
    sw = _sweep()
    x = np.full(10, 50_000.0)                          # seconds 0..9 are settlement-based
    rows = [(s * 1000 + 200, None, None) for s in range(10, 30)]            # outage
    rows += [(30_000 + 200, 50_200.0, None)]                                # recovery
    t0, arr, gaps = sw.extend_index(0, x, _proxy(rows))
    assert t0 == 0
    assert np.all(np.isnan(arr[10:30]))
    assert np.isfinite(arr[31])
    assert (9, 31) in gaps


def test_delayed_row_is_published_when_it_was_available() -> None:
    """A row scheduled at second 30 that was computed at 33.5 s (a late wakeup) must not show
    before second 34."""
    sw = _sweep()
    x = np.full(10, 50_000.0)
    rows = [(30_000, 50_200.0, 33_500)]
    _, arr, _ = sw.extend_index(0, x, _proxy(rows))
    assert np.all(np.isnan(arr[10:34]))
    assert np.isclose(arr[34], 50_200.0)


def test_old_proxy_files_without_avail_use_the_scheduled_time() -> None:
    sw = _sweep()
    x = np.full(10, 50_000.0)
    _, arr, _ = sw.extend_index(0, x, _proxy([(12_000, 50_300.0, None)]))
    assert np.isclose(arr[12], 50_300.0)
    assert np.all(np.isnan(arr[10:12]))


def test_windows_touching_a_gap_are_skipped() -> None:
    sw = _sweep()
    gaps = [(1000, 1025)]
    assert sw.gap_overlaps(1010, 1310, gaps)            # starts inside the gap
    assert sw.gap_overlaps(1100, 1400, gaps)            # starts within the 600 s warm-up margin
    assert sw.gap_overlaps(1700, 2000, gaps) is False   # clear of it by more than the margin


# ---- #22: causal index ---------------------------------------------------------------------


def _load_span(root: Path):
    from model.blend_fit import load_index_span

    return load_index_span(root)


def _write_avg(root: Path, close: np.ndarray, t0: int) -> None:
    d = root / "us" / "asset_prices" / "btc"
    d.mkdir(parents=True)
    pl.DataFrame({"t": np.arange(t0, t0 + close.size, dtype=np.int64),
                  "close": close}).write_parquet(d / "series.parquet")


def test_reconstructed_index_leaks_later_averages(tmp_path: Path) -> None:
    """Why the loader drops windows below the span end: changing averages after a cutoff moves
    the prints before it (the reconstruction is two-sided)."""
    rng = np.random.default_rng(3)
    close = 50_000 + np.cumsum(rng.normal(0, 1.0, 600))
    _write_avg(tmp_path, close, 1_000_000)
    t0, x, end = _load_span(tmp_path)
    assert (t0, end) == (1_000_000, 1_000_000 + close.size)
    later = close.copy()
    later[400:] += 50.0
    _write_avg(tmp_path / "other", later, 1_000_000)
    _, x2, _ = _load_span(tmp_path / "other")
    assert not np.isclose(x[300], x2[300])             # a print well before the change moved


def test_window_causality_needs_the_warm_up_to_clear_the_span() -> None:
    end = 2_000_000
    assert sim_mod.window_is_causal(end + 3600 + 120, end)
    assert sim_mod.window_is_causal(end + 3600 - 1, end) is False     # warm-up starts below end
    assert sim_mod.window_is_causal(end + 5000, None)                 # no reconstruction


# ---- #37: book gaps inside a window ---------------------------------------------------------


def test_max_book_gap_sees_a_silent_stretch_between_two_live_ends() -> None:
    """Books at both ends and a 100 s silence in the middle (20 s to 120 s): the end-point check
    passes, the gap is 100 s."""
    lo, hi = 0, 300_000
    server = np.array([0, 10_000, 20_000, 120_000, 200_000, 210_000, 300_000], dtype=np.int64)
    assert sim_mod._max_book_gap_s(server, lo, hi) == 100.0
    assert sim_mod._max_book_gap_s(np.array([0, 300_000]), lo, hi) == 300.0
    assert sim_mod._max_book_gap_s(np.empty(0, dtype=np.int64), lo, hi) == 300.0
