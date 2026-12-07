"""Calendar blackouts (strategy/live/calendar.py): maintenance, macro releases, next window."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from strategy.live.calendar import Schedule, macro_epochs, parse_hhmm
from strategy.live.params import LiveParams

ET = ZoneInfo("America/New_York")


def at(y, mo, d, hh=0, mm=0, ss=0, tz=ET) -> float:
    return datetime(y, mo, d, hh, mm, ss, tzinfo=tz).timestamp()


def sched(**kw) -> Schedule:
    return Schedule.from_params(LiveParams(**kw))


def test_maintenance_starts_ten_minutes_early_and_ends_at_eight():
    s = sched()
    assert datetime(2026, 12, 10).weekday() == 3            # a Thursday
    assert s.maintenance(at(2026, 12, 10, 5, 49, 59)) is None
    assert "maintenance" in s.maintenance(at(2026, 12, 10, 5, 50))
    assert s.maintenance(at(2026, 12, 10, 7, 59, 59)) is not None
    assert s.maintenance(at(2026, 12, 10, 8, 0)) is None


def test_maintenance_is_thursday_only_and_uses_new_york_time_across_dst():
    s = sched()
    assert s.maintenance(at(2026, 12, 9, 6, 30)) is None     # Wednesday
    assert s.maintenance(at(2026, 12, 11, 6, 30)) is None    # Friday
    # July is EDT (UTC-4): the lead starts 05:50 EDT (09:50 UTC) and the window ends 08:00 EDT
    utc = ZoneInfo("UTC")
    assert s.maintenance(at(2026, 7, 9, 9, 49, tz=utc)) is None
    assert s.maintenance(at(2026, 7, 9, 9, 50, tz=utc)) is not None
    assert s.maintenance(at(2026, 7, 9, 11, 59, tz=utc)) is not None
    assert s.maintenance(at(2026, 7, 9, 12, 0, tz=utc)) is None


def test_macro_release_blackout_is_two_minutes_either_side():
    t = at(2026, 12, 10, 8, 30)
    s = sched(macro_events=("2026-12-10T08:30:00",))
    assert s.macro_release(t - 121) is None
    assert s.macro_release(t - 120) is not None
    assert s.macro_release(t) is not None
    assert s.macro_release(t + 120) is not None
    assert s.macro_release(t + 121) is None


def test_macro_events_read_naive_as_new_york_and_keep_aware_offsets():
    s = sched(macro_events=("2026-12-10T13:30:00+00:00",))   # 08:30 EST
    assert s.macro_release(at(2026, 12, 10, 8, 30)) is not None
    assert macro_epochs(("2026-12-10T14:00:00",), ET)[0][0] == at(2026, 12, 10, 14, 0)


def test_next_window_pauses_from_the_lead_until_it_is_listed():
    s = sched()                                 # next_window_lead_s = 60
    end = 1000.0
    assert s.next_window(end - 61, end, None) is None
    assert "next window not listed" in s.next_window(end - 60, end, None)
    assert s.next_window(end - 30, end, end) is None               # the successor is listed
    assert s.next_window(end - 30, end, end - 300) is not None    # the current window is not it


def test_bad_calendar_config_is_refused():
    with pytest.raises(ValueError, match="HH:MM"):
        LiveParams(maintenance_start="6am")
    with pytest.raises(ValueError, match="after"):
        LiveParams(maintenance_start="08:00", maintenance_end="06:00")
    with pytest.raises(ValueError, match="ISO datetime"):
        LiveParams(macro_events=("the next CPI release",))
    with pytest.raises(ValueError, match="calendar_tz"):
        LiveParams(calendar_tz="Mars/Olympus")
    with pytest.raises(ValueError):
        LiveParams(maintenance_weekday=7)
    assert parse_hhmm("06:00").hour == 6
