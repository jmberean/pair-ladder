"""Codex audit #25, #28 and #29: the room bench's base, promotion and pass gates."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]


def _bench():
    spec = importlib.util.spec_from_file_location("room_bench", ROOT / "scripts/room_bench.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_mean_must_be_positive_for_a_pass() -> None:
    """Variant wins 50% (base 40%, both traded all 100), diff +0.4c, but the variant's own mean
    is -0.1c: no PASS. The old gate passed it."""
    b = _bench()
    rng = np.random.default_rng(7)
    res = {}
    res[("2026-12-07", "base")] = {f"w{i}": ((0.01 if i < 40 else -0.015), 1.0)
                                    for i in range(100)}
    res[("2026-12-07", "v")] = {f"w{i}": ((0.01 if i < 50 else -0.012), 1.0)
                                for i in range(100)}
    s = b.score(["2026-12-07"], res, "v", rng)
    assert s["mean_c"] < 0 and s["diff_c"] > 0.3
    assert b.passes(s, False, {}) is False


def test_abstention_cannot_pass_on_a_one_sided_win_share() -> None:
    """Base trades 100 windows and wins 40. The variant trades only 10 of them, wins 6 of those
    10 (the base wins the same 6 on those windows). Own-denominator shares say 60% vs 40%; on the
    windows both traded the shares are equal. No PASS."""
    b = _bench()
    rng = np.random.default_rng(7)
    res = {("2026-12-07", "base"): {}, ("2026-12-07", "v"): {}}
    for i in range(100):
        base_win = i < 6 or 10 <= i < 44          # 40 wins; of the first ten, the same six
        res[("2026-12-07", "base")][f"w{i}"] = (0.01 if base_win else -0.01, 1.0)
        if i < 10:
            v_win = i < 6
            res[("2026-12-07", "v")][f"w{i}"] = (0.01 if v_win else -0.01, 1.0)
        else:
            res[("2026-12-07", "v")][f"w{i}"] = (0.0, 0.0)
    s = b.score(["2026-12-07"], res, "v", rng)
    assert s["win"] > s["base_win"] + 0.15            # the own-denominator gap that used to pass
    assert s["win_both"] == s["base_win_both"]
    assert b.passes(s, False, {}) is False


def test_day_block_interval_is_wider_when_windows_are_correlated() -> None:
    b = _bench()
    rng = np.random.default_rng(7)
    days = ["2026-12-07", "2026-12-08", "2026-12-09"]
    res = {}
    for d, shift in zip(days, (0.02, -0.01, 0.03), strict=True):
        res[(d, "base")] = {f"{d}-{i}": (0.0, 1.0) for i in range(30)}
        res[(d, "v")] = {f"{d}-{i}": (shift, 1.0) for i in range(30)}   # one day, one signal
    s = b.score(days, res, "v", rng)
    assert "dlo_c" in s and "dhi_c" in s
    assert (s["dhi_c"] - s["dlo_c"]) > (s["hi_c"] - s["lo_c"])


def test_promotion_needs_explore_and_confirm() -> None:
    b = _bench()
    assert b.promoted({"explore_pass": False, "confirm_pass": True}) is False
    assert b.promoted({"explore_pass": True, "confirm_pass": False}) is False
    assert b.promoted({"explore_pass": True, "confirm_pass": True}) is True


def test_bench_base_is_operational_parity() -> None:
    b = _bench()
    _, cfg = b.base()
    assert cfg.live_cadence is True
    assert cfg.queue_credit is False


def test_report_prints_the_remaining_approximations() -> None:
    b = _bench()
    doc = {"explore_days": ["2026-12-07"], "confirm_days": [], "refused": [], "rows": [],
           "secs": 0, "base_config": dict(b.BENCH_BASE_CONFIG),
           "approximations": b.APPROXIMATIONS}
    md = b.to_md(doc)
    assert "guard" in md and "K" in md and "live_cadence" in md
