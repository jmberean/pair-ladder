"""Band A/B readout: arm by window parity, as LiveParams.arm does."""
import importlib.util
import sys
from pathlib import Path

import pytest

_root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_root / "scripts"))
_spec = importlib.util.spec_from_file_location(
    "band_ab_readout", _root / "scripts" / "band_ab_readout.py")
ab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ab)


def test_arm_matches_liveparams_parity():
    from strategy.live.params import LiveParams
    p = LiveParams(ab={"min_abs_moneyness": 0.28})
    rows = [{"slug": "e"}, {"slug": "o"}]
    fills = {"e": [{"window_start": 1796875800.0}], "o": [{"window_start": 1796876100.0}]}
    arms = ab.arm_of(rows, fills)
    assert arms["e"] == p.arm(1796875800.0)[0]
    assert arms["o"] == p.arm(1796876100.0)[0]
    assert {arms["e"], arms["o"]} == {"A", "B"}


def test_stats_worst10_and_sd():
    s = ab.stats([0.1] * 9 + [-0.5])
    assert s["n"] == 10 and s["worst10_mean_c"] == pytest.approx(-50.0)
    assert s["win_share"] == 0.9 and s["mean_c"] == pytest.approx(4.0)
