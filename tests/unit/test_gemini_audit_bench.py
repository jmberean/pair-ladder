"""Gemini audit #5, #11, #14, #18, #24: the research bench statistics and scripts.

The scripts run whole sims, so these tests check the statistics on synthetic data and the wiring
(which config a script reads) on the real live config, without running a bench.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _bench():
    return _load("room_bench")


def _ar1(n: int, phi: float, rng: np.random.Generator) -> np.ndarray:
    x = np.zeros(n)
    eps = rng.normal(0.0, 0.01, n)
    for t in range(1, n):
        x[t] = phi * x[t - 1] + eps[t]
    return x


def _two_day_res(phi: float = 0.9, n: int = 288, seed: int = 1):
    """Two days of n windows, base pnl 0 and an autocorrelated paired difference."""
    rng = np.random.default_rng(seed)
    res: dict = {}
    days = ["2026-12-07", "2026-12-08"]
    for di, d in enumerate(days):
        diff = _ar1(n, phi, rng) + 0.001
        base, var = {}, {}
        for i in range(n):
            slug = f"btc-updown-5m-{1_765_000_000 + di * 86_400 + 300 * i:010d}"
            base[slug] = (0.0, 1)
            var[slug] = (float(diff[i]), 1)
        res[(d, "base")] = base
        res[(d, "v")] = var
    return days, res


def test_block_bootstrap_is_wider_than_iid_and_not_collapsed() -> None:
    """Serially dependent windows: the 1 h block interval is wider than the iid one, and the
    block bootstrap is not just the two day means (a day-block resample has 3 values here)."""
    b = _bench()
    days, res = _two_day_res()
    s = b.score(days, res, "v", np.random.default_rng(7))
    iid_w = s["hi_c"] - s["lo_c"]
    blk_w = s["bhi_c"] - s["blo_c"]
    assert blk_w > 1.5 * iid_w
    assert "dlo_c" in s and "dhi_c" in s                              # legacy day-block keys kept
    assert s["block_windows"] == 12

    by_day = [np.array([res[(d, "v")][k][0] - res[(d, "base")][k][0]
                        for k in sorted(res[(d, "v")])]) for d in days]
    bbs = b.block_bootstrap_means(by_day, np.random.default_rng(3))
    assert len(np.unique(np.round(bbs, 12))) > 1000
    assert np.isclose(np.mean(bbs), np.concatenate(by_day).mean(), atol=0.1 * np.std(bbs) + 1e-4)


def test_block_bootstrap_handles_short_days() -> None:
    """A day shorter than the block (and a single window) wraps and stays finite."""
    b = _bench()
    out = b.block_bootstrap_means([np.array([0.1, -0.2, 0.3, 0.05, 0.0]), np.array([0.4])],
                                  np.random.default_rng(0), n_boot=50)
    assert out.shape == (50,) and np.all(np.isfinite(out))


def test_passes_gates_confirm_on_the_block_bound_only() -> None:
    """Explore ignores the intervals. Confirm uses the block lower bound, not the iid one."""
    b = _bench()
    s = {"n": 10, "diff_c": 1.0, "mean_c": 0.5, "win_both": 0.6, "base_win_both": 0.4,
         "lo_c": 0.5, "hi_c": 2.0, "blo_c": -2.0, "bhi_c": 3.0}
    assert b.passes(s, False, {}) is True
    assert b.passes(s, True, {}) is False                       # block bound -2c fails confirm
    s2 = {**s, "lo_c": -2.0, "blo_c": -0.5}
    assert b.passes(s2, True, {}) is True                       # iid bound no longer gates


def test_report_shows_block_length_and_interval() -> None:
    b = _bench()
    days, res = _two_day_res()
    s = b.score(days, res, "v", np.random.default_rng(7))
    row = {"variant": "C1:a", "params": {}, "config": {}, "explore": s, "explore_pass": False}
    doc = {"explore_days": days, "confirm_days": [], "refused": [], "confirm_all": False,
           "approximations": "", "base_config": {}, "secs": 0, "rows": [row]}
    md = b.to_md(doc)
    assert "moving blocks of 12 windows" in md
    line = md.split("C1:a")[1].split("\n")[0]
    assert "block " in line


def test_roundtrip_close_band_is_a_parameter() -> None:
    """Gemini audit #14: the in-band test takes the live band, not 0.08..0.42."""
    rt = _load("roundtrip_decomp_20261209")
    assert rt.close_how(0.75, True, 0.20, 0.40) == "T-90 taker"
    assert rt.close_how(0.60, False, 0.20, 0.40) == "maker outside band"   # |0.10| < 0.20
    assert rt.close_how(0.60, False, 0.08, 0.42) == "maker in band"        # the old literal
    assert rt.close_how(0.70, False, 0.20, 0.40) == "maker in band"        # edge, 0.20 exactly
    assert rt.close_how(0.30, False, 0.20, 0.40) == "maker in band"


def test_roundtrip_band_comes_from_the_live_config() -> None:
    rb = _bench()
    live, _ = rb.base()
    cfg = tomllib.loads((ROOT / "config/live_us.toml").read_text())["live"]
    assert live.min_abs_moneyness == cfg["min_abs_moneyness"]
    assert live.max_abs_moneyness == cfg["max_abs_moneyness"]


def test_tail_summary_reports_traded_windows_and_big_losses() -> None:
    """Gemini audit #18: traded-window sd and worst-10% next to the all-window ones, and
    P(pnl < -25c) per 100 windows."""
    tc = _load("tail_check_20261209")
    p = np.array([-0.30, -0.30] + [0.10] * 8 + [0.0] * 10)
    f = np.array([1] * 10 + [0] * 10)
    t = tc.summarize(p, f)
    assert t["traded"] == 10
    assert np.isclose(t["sd_traded"], np.std([-0.30, -0.30] + [0.10] * 8))
    assert t["worst10_traded"] == -0.30              # 10% of 10 traded windows = 1 window
    assert t["worst10"] == -0.30                     # 10% of 20 windows = 2 windows, mean -0.30
    assert t["p_lt_m25_per100"] == 10.0             # 2 of 20 windows below -25c
    assert np.isclose(t["sd"], np.std(p))


def test_fastfeed_bench_setup_uses_live_switches_and_bench_base() -> None:
    """Gemini audit #11: the bench base config (live_cadence on, queue_credit off) and the live
    lock, ramp, flatten and band switches, with model_weight as the only change."""
    ff = _load("fastfeed_replay_20261209")
    params, cfg = ff.bench_setup(0.25)
    live = tomllib.loads((ROOT / "config/live_us.toml").read_text())["live"]
    assert params.model_weight == 0.25 and cfg.params is params
    assert cfg.live_cadence is True and cfg.queue_credit is False
    assert cfg.lock_win_c == params.lock_win_c == live["lock_win_c"]
    assert cfg.close_ramp_c == params.close_ramp_c == live["close_ramp_c"]
    assert cfg.flatten_at_s == params.flatten_at_s == live["flatten_at_s"]
    assert cfg.reduce_outside_band is True
    assert ff.bench_setup(0.0)[0].model_weight == 0.0


def test_ruff_excludes_agents_dir() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert ".agents" in cfg["tool"]["ruff"]["extend-exclude"]
