"""Drills for the calendar: Thursday venue maintenance, macro releases and a missing next
window. Each halt cancels every quote and sends nothing until the blackout clears."""

from datetime import datetime
from zoneinfo import ZoneInfo

from strategy.live.params import LiveParams
from tests.fault.conftest import ASSET, BASE, HORIZON, STEP
from venues.pm_us.markets import slug_for

THU_0600_ET = 1796900400.0      # Thursday 10 Dec 2026, 06:00 America/New_York


def test_thursday_maintenance_cancels_from_ten_minutes_before_and_resumes_at_eight(rigs):
    """Venue maintenance (plan 7.7, Thursday 06:00 to 08:00 ET, venue mode for kill switch
    #5): quoting stops and every quote is cancelled 10 minutes before the start. Nothing is
    sent through the window. Quoting resumes at 08:00 once the window has been open 3 s."""
    rig = rigs(at=THU_0600_ET - 630)          # 05:49:30, so the window's successor is looked up
    rig.quote()
    rig.advance(30.0)                          # 05:50: the lead starts
    rig.frame()
    rig.tick()
    assert rig.venue.orders == []
    assert "calendar_maintenance" in (rig.app.decision.halt or "")
    assert rig.app.snapshot()["blackouts"]["calendar_maintenance"]["state"] == "tripped"
    rig.assert_held(ticks=3)
    rig.clock[0] = THU_0600_ET + 2 * 3600 - 1        # 07:59:59
    rig.frame()
    rig.tick()
    assert "calendar_maintenance" in (rig.app.decision.halt or "")
    rig.clock[0] = THU_0600_ET + 2 * 3600            # 08:00:00: the blackout is over
    rig.frame()
    rig.tick()
    assert rig.app.snapshot()["blackouts"]["calendar_maintenance"]["state"] != "tripped"
    rig.clock[0] += 4.0                              # the new window has been open 3 s
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


def test_macro_release_blacks_out_two_minutes_either_side_and_cancels(rigs):
    """Macro blackout (plan 7.6 calendar, scheduled releases, plus or minus 2 min; no numbered
    kill switch): quoting stops and
    quotes are cancelled inside the blackout, including its last second, and resumes one
    second after it."""
    release = BASE + 450
    event = datetime.fromtimestamp(release, ZoneInfo("America/New_York")).isoformat()
    rig = rigs(at=release - 121, params=LiveParams(macro_events=(event,)))
    rig.quote()
    rig.clock[0] = release - 120             # the blackout starts
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [] and "calendar_macro" in (rig.app.decision.halt or "")
    bl = rig.app.snapshot()["blackouts"]["calendar_macro"]
    assert bl["state"] == "tripped" and "macro release" in bl["reason"]
    rig.assert_held(ticks=2)
    rig.clock[0] = release + 120             # still inside
    rig.frame()
    rig.tick()
    assert "calendar_macro" in (rig.app.decision.halt or "")
    rig.clock[0] = release + 121             # out of it
    rig.frame()
    rig.tick()
    assert rig.app.snapshot()["blackouts"]["calendar_macro"]["state"] != "tripped"
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


def test_a_missing_next_window_pauses_sixty_seconds_before_the_end_until_it_is_listed(rig):
    """Missing next window (plan 7.2 and 7.7; no numbered kill switch): a window whose
    successor is not listed 60 s before it ends pauses the product, since windows that would
    overlap maintenance are not listed. The pause cancels the quotes; it clears once the
    successor appears."""
    successor = slug_for(ASSET, HORIZON, BASE + STEP * 2)
    rig.venue.unlisted.add(successor)
    rig.clock[0] = BASE + 310
    rig.quote()
    rig.clock[0] = BASE + STEP * 2 - 59     # 59 s before the end
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [] and "calendar_next_window" in (rig.app.decision.halt or "")
    rig.assert_held(ticks=3)
    rig.venue.unlisted.clear()              # the successor is listed now
    rig.clock[0] += 3.0
    rig.frame()
    rig.tick()
    rig.tick()
    assert rig.app.snapshot()["blackouts"]["calendar_next_window"]["state"] != "tripped"
    # the pause has cleared; what quotes now is the normal rule set (late in the window the
    # delta rule can hold quotes, which is not this blackout)
    assert rig.app.decision.halt is None, rig.app.decision.reason
