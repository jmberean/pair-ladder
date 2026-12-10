"""Gemini audit #17 (dashboard): the snapshot carries the window's own band and close-out, the
page has no hardcoded band text, and operator pause/resume are stamped for the app's flatten."""
from dataclasses import dataclass

from strategy.live.params import LiveParams
from strategy.live.ui import PAGE, Dashboard, window_band

# A window start on a 300 s boundary (arm A/B parity is decided by the window's start).
START = 1_800_000_000.0


class SnapApp:
    def __init__(self, window, base_p=None):
        self.stop_request = self.manual_pause = self.cancel_request = False
        self.wind_down = False
        self.logged = []
        self._window = window
        if base_p is not None:
            self.base_p = base_p

    def snapshot(self):
        return {"now": 1.0, "stats": {}, "window": self._window}

    def log(self, kind, **kw):
        self.logged.append((kind, kw))


def window(start=START):
    return {"slug": "cpc-btc-updown-5m-2027-01-15-1200z", "start": start, "end": start + 300}


def test_snapshot_carries_band_and_flatten_at_s():
    base = LiveParams(min_abs_moneyness=0.20, max_abs_moneyness=0.40, flatten_at_s=90.0)
    snap = Dashboard(SnapApp(window(), base)).state()
    assert snap["band"] == {"arm": "A", "min_abs_moneyness": 0.20, "max_abs_moneyness": 0.40}
    assert snap["flatten_at_s"] == 90.0


def test_snapshot_without_window_has_no_band():
    base = LiveParams(flatten_at_s=90.0)
    snap = Dashboard(SnapApp(None, base)).state()
    assert snap["band"] is None and snap["flatten_at_s"] is None


def test_snapshot_without_parameters_has_no_band():
    snap = Dashboard(SnapApp(window())).state()
    assert snap["band"] is None and snap["flatten_at_s"] is None


@dataclass(frozen=True)
class ArmParams:
    min_abs_moneyness: float
    max_abs_moneyness: float
    flatten_at_s: float


class ArmedBase:
    """Stands in for LiveParams with a different band on odd windows (arm B)."""

    def arm(self, window_start):
        if int(window_start) // 300 % 2 == 1:
            return "B", ArmParams(0.28, 0.44, 0.0)
        return "A", ArmParams(0.20, 0.40, 90.0)


def test_band_and_close_out_follow_the_window_arm():
    odd = START + 300          # int(start) // 300 is odd: arm B
    even = START               # arm A
    assert window_band(SnapApp(window(even), ArmedBase()), window(even)) == (
        {"arm": "A", "min_abs_moneyness": 0.20, "max_abs_moneyness": 0.40}, 90.0)
    assert window_band(SnapApp(window(odd), ArmedBase()), window(odd)) == (
        {"arm": "B", "min_abs_moneyness": 0.28, "max_abs_moneyness": 0.44}, 0.0)


def test_pause_and_resume_are_stamped_for_the_flatten_check():
    import time

    app = SnapApp(None)
    dash = Dashboard(app)
    before = time.time()
    assert dash.act("/api/pause") == {"ok": True}
    assert app.manual_pause is True and app._operator_pause_t >= before
    assert not hasattr(app, "_operator_resume_t")
    assert dash.act("/api/resume") == {"ok": True}
    assert app.manual_pause is False and app._operator_resume_t >= app._operator_pause_t


def test_page_band_text_is_not_hardcoded_and_uses_eastern_time():
    html = PAGE.read_text()
    assert "10–30c" not in html and "70–90c" not in html
    assert "bandText(s.band, s.flatten_at_s)" in html
    assert 'timeZone: "America/New_York"' in html
