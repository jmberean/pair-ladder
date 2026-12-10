"""The W4-2 tick floor and the W4-6 parallel side creates: params, the book wake-up event,
`LiveApp._wait_next` and `LiveApp._act`."""
import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from strategy.live import app as app_mod
from strategy.live.params import LiveParams
from tests.unit.test_live_app import SLUG, T0, frame, make_app, run
from venues.pm_us.books import VenueBooks

_REAL_SLEEP = asyncio.sleep     # the sleeps fixture patches asyncio.sleep globally


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    return clock, venue, books, app


@pytest.fixture
def checked_env(tmp_path, monkeypatch):
    """Venue checks run against a venue whose convention is yes: both sides quote."""
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, checks=True, convention="yes")
    return clock, venue, books, app


def md_frame(slug: str = SLUG) -> dict:
    return {"marketData": {"marketSlug": slug, "state": "MARKET_STATE_OPEN",
                           "bids": [{"px": {"value": "0.74"}, "qty": "10"}],
                           "offers": [{"px": {"value": "0.75"}, "qty": "10"}]}}


def trade_frame(slug: str = SLUG) -> dict:
    return {"trade": {"marketSlug": slug, "price": {"value": "0.74"}, "qty": "1"}}


# ---- LiveParams -------------------------------------------------------------------------------

def test_speed_switches_default_off():
    p = LiveParams()
    assert p.tick_floor_ms == 0.0
    assert p.parallel_sides is False


@pytest.mark.parametrize("bad", [-0.1, float("nan"), float("inf"), 50.5, 1e6])
def test_tick_floor_outside_zero_to_loop_interval_raises(bad):
    # loop_interval_s defaults to 0.05, so the ceiling is 1000 * 0.05 = 50 ms
    with pytest.raises(ValueError, match="tick_floor_ms"):
        LiveParams(tick_floor_ms=bad)


def test_tick_floor_bounds_are_accepted():
    assert LiveParams(tick_floor_ms=0.0).tick_floor_ms == 0.0
    assert LiveParams(tick_floor_ms=50.0).tick_floor_ms == 50.0
    assert LiveParams(tick_floor_ms=10.0, loop_interval_s=0.02).tick_floor_ms == 10.0
    with pytest.raises(ValueError, match="tick_floor_ms"):
        LiveParams(tick_floor_ms=10.0, loop_interval_s=0.005)


def test_parallel_sides_as_an_ab_switch_must_be_a_bool():
    with pytest.raises(ValueError, match="switch"):
        LiveParams(ab={"parallel_sides": 1})
    assert LiveParams(ab={"parallel_sides": True}).ab == (("parallel_sides", True),)


# ---- VenueBooks.updated -----------------------------------------------------------------------

def test_market_data_frame_sets_updated_and_a_trade_does_not():
    books = VenueBooks()
    books.updated = asyncio.Event()
    books.on_frame(1000, trade_frame())
    assert not books.updated.is_set()
    books.on_frame(1001, md_frame())
    assert books.updated.is_set()
    assert books.frames == 1


def test_books_without_an_updated_event_take_frames_unchanged():
    books = VenueBooks()
    assert books.updated is None
    books.on_frame(1000, md_frame())
    books.on_frame(1001, trade_frame())
    assert books.frames == 1
    assert books.books[SLUG].mid == pytest.approx(0.745)


# ---- LiveApp._wait_next -----------------------------------------------------------------------

@pytest.fixture
def sleeps(monkeypatch):
    """Records each asyncio.sleep the app awaits; the real sleep is cut to a single yield."""
    calls = []
    async def rec(delay, *a, **kw):
        calls.append(delay)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(app_mod.asyncio, "sleep", rec)
    return calls


def test_wait_next_without_a_floor_sleeps_the_loop_interval(env, sleeps):
    _, _, books, app = env
    assert app.base_p.tick_floor_ms == 0.0
    asyncio.run(app._wait_next())
    assert sleeps == [app.p.loop_interval_s]
    assert books.updated is None            # the book event is not used at all


def test_wait_next_with_a_floor_creates_the_event_and_waits_for_it(env, sleeps):
    _, _, books, app = env
    app.p = replace(app.p, tick_floor_ms=10.0)
    app.base_p = replace(app.base_p, tick_floor_ms=10.0)
    assert books.updated is None
    asyncio.run(app._wait_next())
    assert isinstance(books.updated, asyncio.Event)
    assert not books.updated.is_set()       # cleared after the wait
    assert sleeps[0] == pytest.approx(0.010)


def test_wait_next_with_a_floor_returns_after_the_floor_when_the_event_is_set(env, sleeps):
    _, _, books, app = env
    app.p = replace(app.p, tick_floor_ms=10.0)
    app.base_p = replace(app.base_p, tick_floor_ms=10.0)
    books.updated = asyncio.Event()
    books.updated.set()

    async def go():
        await app._wait_next()
        return books.updated.is_set()

    assert asyncio.run(go()) is False      # the event was cleared
    assert sleeps == [pytest.approx(0.010)]  # only the floor: no wait on the event


def test_wait_next_with_a_floor_returns_early_when_a_frame_lands_in_the_floor(env, sleeps):
    _, _, books, app = env
    app.p = replace(app.p, tick_floor_ms=10.0)
    app.base_p = replace(app.base_p, tick_floor_ms=10.0)
    books.updated = asyncio.Event()

    async def go():
        async def book_arrives():
            await _REAL_SLEEP(0)
            books.updated.set()

        t = asyncio.create_task(book_arrives())
        await app._wait_next()
        await t
        return books.updated.is_set()

    assert asyncio.run(go()) is False
    # the floor sleep, then the wait on the event (its timeout is loop_interval_s - floor)
    assert sleeps == [pytest.approx(0.010)]


def test_wait_next_with_a_floor_and_no_frame_gives_up_at_the_loop_interval(env, monkeypatch):
    _, _, books, app = env
    app.p = replace(app.p, tick_floor_ms=10.0)
    app.base_p = replace(app.base_p, tick_floor_ms=10.0)
    timeouts = []
    real_wait_for = asyncio.wait_for

    async def rec_wait_for(aw, timeout):
        timeouts.append(timeout)
        return await real_wait_for(aw, timeout)

    monkeypatch.setattr(app_mod.asyncio, "wait_for", rec_wait_for)
    asyncio.run(app._wait_next())
    assert timeouts == [pytest.approx(app.p.loop_interval_s - 0.010)]


def test_wait_next_falls_back_to_the_plain_sleep_without_an_updated_attribute(env, sleeps):
    _, _, _, app = env
    app.p = replace(app.p, tick_floor_ms=10.0)
    app.base_p = replace(app.base_p, tick_floor_ms=10.0)
    app.books = SimpleNamespace()           # a books object with no `updated` attribute
    asyncio.run(app._wait_next())
    assert sleeps == [app.p.loop_interval_s]


# ---- LiveApp._act: parallel side creates ------------------------------------------------------

def both_sides_decision(clock, app, books):
    """Runs the venue checks and the first quotes until both sides are wanted, then clears the
    orders those ticks placed: the _act tests need no resting orders, and place is faked."""
    for _ in range(10):
        frame(books, clock)
        run(app, clock)
        if {x.side for x in app.decision.wants} == {"bid", "ask"}:
            break
    d = app.decision
    assert d.reason is None and d.fair is not None, d.reason
    assert {x.side for x in d.wants} == {"bid", "ask"}
    app.orders.clear()
    return app.window, d


def fake_place(monkeypatch, app, log, raise_on=None):
    async def place(w, want, p_fair, exit=False, **kw):
        log.append(f"start:{want.side}")
        await asyncio.sleep(0)
        if want.side == raise_on:
            log.append(f"raise:{want.side}")
            raise RuntimeError(f"place failed for {want.side}")
        log.append(f"end:{want.side}")

    monkeypatch.setattr(app, "_place", place)


def test_act_places_both_sides_concurrently_when_parallel(checked_env, monkeypatch):
    clock, _, books, app = checked_env
    w, d = both_sides_decision(clock, app, books)
    app.p = replace(app.p, parallel_sides=True)
    log = []
    fake_place(monkeypatch, app, log)
    asyncio.run(app._act(w, clock[0], d))
    assert sorted(log[:2]) == ["start:ask", "start:bid"]
    assert set(log[2:]) == {"end:ask", "end:bid"}


def test_act_places_one_side_after_the_other_when_not_parallel(checked_env, monkeypatch):
    clock, _, books, app = checked_env
    w, d = both_sides_decision(clock, app, books)
    assert app.p.parallel_sides is False
    log = []
    fake_place(monkeypatch, app, log)
    asyncio.run(app._act(w, clock[0], d))
    assert len(log) == 4
    assert log[0].startswith("start:") and log[1] == log[0].replace("start", "end")
    assert log[2].startswith("start:") and log[3] == log[2].replace("start", "end")
    assert {log[0], log[2]} == {"start:bid", "start:ask"}


def test_act_parallel_failure_lets_the_other_side_finish_then_raises(checked_env, monkeypatch):
    clock, _, books, app = checked_env
    w, d = both_sides_decision(clock, app, books)
    app.p = replace(app.p, parallel_sides=True)
    log = []
    fake_place(monkeypatch, app, log, raise_on="bid")
    with pytest.raises(RuntimeError, match="place failed for bid"):
        asyncio.run(app._act(w, clock[0], d))
    assert "end:ask" in log            # the other side ran to completion
    assert "raise:bid" in log
