"""Phase 5 net gate as a power target (plan 12, restated Dec 8: round 8 audit W7-7)."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "pilot_report", Path(__file__).resolve().parents[2] / "scripts" / "pilot_report.py")
rep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rep)


@pytest.mark.parametrize(("value", "lo", "hi", "status"), [
    (None, None, None, "no data"),
    (0.5, None, None, "insufficient-n"),          # one window: no interval yet
    (2.0, 0.5, 3.5, "insufficient-n"),            # lower bound above 0 but the interval is wide
    (0.3, 0.01, 0.59, "pass"),                    # half-width 0.29c, lower bound above 0
    (0.2, -0.1, 0.5, "fail"),                     # tight, lower bound below 0
    (0.3, 0.0, 0.6, "fail"),                      # half-width exactly 0.3c, lower bound 0
])
def test_p5_net_waits_for_a_tight_interval_then_needs_a_positive_lower_bound(value, lo, hi, status):
    assert rep.p5_net_status(value, lo, hi) == status
