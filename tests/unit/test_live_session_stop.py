"""Session loss stop (`LiveParams.session_stop_usd`, 2026-12-08): a run stops once its settled
window P&L reaches minus the limit. It is not an orderly stop, so `--flatten-on-stop` never fires
on it. The fakes and helpers are test_live_app's."""
import asyncio
import time
from dataclasses import replace
from pathlib import Path

import pytest

from strategy.live.app import ORDERLY_STOPS
from strategy.live.params import LiveParams
from tests.unit.test_live_app import SLUG, T0, frame, make_app, market, run


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    return clock, venue, books, app


def _set_limit(app, usd: float, *, no_exits: bool = False) -> None:
    # no_exits: a 1-contract position is below exit_min_qty, so the exit manager never takes it
    # off before the window settles (the end-to-end tests want the bid to ride to settlement)
    extra = {"exit_min_qty": 5.0} if no_exits else {}
    app.p = replace(app.p, session_stop_usd=usd, **extra)
    app.base_p = replace(app.base_p, session_stop_usd=usd, **extra)


def _session_events(app) -> list[dict]:
    return [e for e in app.recent if e["kind"] == "session_stop"]


# ---- 1. params ------------------------------------------------------------------------------

def test_params_default_is_off():
    assert LiveParams().session_stop_usd == 0.0


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
def test_params_reject_negative_or_non_finite_limit(bad):
    with pytest.raises(ValueError, match="session_stop_usd"):
        LiveParams(session_stop_usd=bad)


# ---- 2. _session_stop_check directly --------------------------------------------------------

def test_losses_stop_only_once_the_running_total_reaches_the_limit(env):
    clock, venue, books, app = env
    _set_limit(app, 3.0)
    app._session_stop_check(-1.0)
    app._session_stop_check(-1.5)                      # total -2.5: above the limit
    assert app.session_pnl == pytest.approx(-2.5)
    assert app.stop_request is False and app.exit_reason is None
    assert _session_events(app) == []
    app._session_stop_check(-0.5)                      # total -3.0: reaches -3.0
    assert app.session_pnl == pytest.approx(-3.0)
    assert app.stop_request is True
    assert app.exit_reason.startswith("session loss stop:")
    assert "-3.00 USD" in app.exit_reason and "limit -3" in app.exit_reason
    ev = _session_events(app)
    assert len(ev) == 1 and ev[0]["pnl"] == pytest.approx(-3.0) and ev[0]["limit"] == 3.0


def test_limit_zero_never_stops(env):
    clock, venue, books, app = env
    _set_limit(app, 0.0)
    app._session_stop_check(-100.0)
    assert app.session_pnl == pytest.approx(-100.0)
    assert app.stop_request is False and app.exit_reason is None
    assert _session_events(app) == []


def test_a_gain_offsets_earlier_losses(env):
    clock, venue, books, app = env
    _set_limit(app, 3.0)
    app._session_stop_check(-2.5)
    app._session_stop_check(+1.0)                      # total -1.5
    app._session_stop_check(-1.4)                      # total -2.9: still above -3.0
    assert app.session_pnl == pytest.approx(-2.9)
    assert app.stop_request is False and app.exit_reason is None
    assert _session_events(app) == []


def test_an_existing_exit_reason_is_not_overwritten(env):
    clock, venue, books, app = env
    _set_limit(app, 3.0)
    app.exit_reason = "stop requested (dashboard)"
    app._session_stop_check(-5.0)
    assert app.exit_reason == "stop requested (dashboard)"
    assert app.stop_request is True
    assert len(_session_events(app)) == 1


# ---- 3. the exit reason is not an orderly stop ----------------------------------------------

def test_session_loss_reason_is_not_an_orderly_stop():
    assert "session loss stop: x".startswith(ORDERLY_STOPS) is False


# ---- 4. end to end through _settlements -----------------------------------------------------

def _fill_bid_and_settle_down(clock, venue, books, app) -> None:
    frame(books, clock)
    run(app, clock)
    venue.fill(venue.orders[0]["id"])                  # a bid around 0.74
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.fills and app.fills[0].side == "bid"
    clock[0] = T0 + 330                                 # window over, settled Down: the bid loses
    venue.market_doc = market(resolved_up=False)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))


def test_losing_window_over_the_limit_requests_a_stop(env):
    clock, venue, books, app = env
    _set_limit(app, 0.05, no_exits=True)
    _fill_bid_and_settle_down(clock, venue, books, app)
    assert app.results[-1]["pnl"] < -0.05
    assert app.session_pnl == pytest.approx(app.results[-1]["pnl"])
    assert app.stop_request is True
    assert app.exit_reason.startswith("session loss stop:")
    assert len(_session_events(app)) == 1


def test_the_same_losing_window_with_the_limit_off_does_not_stop(env):
    clock, venue, books, app = env
    _set_limit(app, 0.0, no_exits=True)
    _fill_bid_and_settle_down(clock, venue, books, app)
    assert app.results[-1]["pnl"] < -0.05
    assert app.stop_request is False and app.exit_reason is None
    assert _session_events(app) == []
