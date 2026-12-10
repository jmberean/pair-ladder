"""Traded-window scoring in pilot_report: windows still unsettled when a run stops are rebuilt
from the fill rows and the recorded outcome, with the app's own P&L formula (2026-12-10)."""
import importlib.util
from pathlib import Path

import polars as pl
import pytest

_spec = importlib.util.spec_from_file_location(
    "pilot_report", Path(__file__).resolve().parents[2] / "scripts" / "pilot_report.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)


def _fill(slug, side, price, qty=1.0, exit=False, fee=0.0, ws=1796875800.0):
    return {"kind": "fill", "slug": slug, "side": side, "price": price, "qty": qty,
            "exit": exit, "fee_gross_est": fee, "window_start": ws}


def _run(fills, results, rebate=0.0):
    ev = [{"kind": "window_result", **r} for r in results]
    return {"streams": {"fills": fills, "events": ev}, "params": {"taker_rebate": rebate}}


def test_window_pnl_matches_app_formula():
    fl = [_fill("a", "bid", 0.40, 2.0), _fill("a", "ask", 0.55, 1.0),
          _fill("a", "ask", 0.50, 1.0, exit=True, fee=0.02)]
    # Up won: bid 2*(1-0.40)=1.20; ask 1*(0.55-1)=-0.45; exit ask -0.50, fee -0.02*(1-0.5)
    assert pr.window_pnl(fl, True, 0.5) == pytest.approx(1.20 - 0.45 - 0.50 - 0.01)
    # Down won: bid -0.80; asks +0.55 +0.50; fee -0.01
    assert pr.window_pnl(fl, False, 0.5) == pytest.approx(-0.80 + 0.55 + 0.50 - 0.01)


def test_traded_windows_scores_unsettled_and_skips_carried():
    fills = [_fill("a", "bid", 0.40), _fill("b", "bid", 0.30, ws=1.0),
             _fill("c", "ask", 0.60, ws=2.0), _fill("d", "bid", 0.50, ws=3.0)]
    results = [{"slug": "a", "pnl": 0.60, "up_won": True},
               {"slug": "d", "pnl": -0.50, "up_won": False, "carried": True}]
    outcomes = {1.0: False, 2.0: None}   # b settled Down offline; c not recorded
    tw = pr.traded_windows(_run(fills, results), outcome=lambda ws: outcomes.get(ws))
    by = {r["slug"]: r for r in tw["rows"]}
    assert set(by) == {"a", "b", "c"}            # the carried window stays out
    assert by["a"] == {"slug": "a", "pnl": 0.60, "source": "app"}
    assert by["b"]["source"] == "offline" and by["b"]["pnl"] == pytest.approx(-0.30)
    assert by["c"] == {"slug": "c", "pnl": None, "source": "unscored"}
    assert (tw["n"], tw["n_app"], tw["n_offline"], tw["n_unscored"]) == (2, 1, 1, 1)
    assert tw["win_share"] == 0.5 and tw["mean_c"] == pytest.approx(15.0)
    assert tw["avg_win_c"] == pytest.approx(60.0) and tw["avg_loss_c"] == pytest.approx(-30.0)


def test_outcome_of_reads_resolved_record_only(tmp_path):
    ws = 1796875800
    d = tmp_path / "date=2026-12-10"
    d.mkdir()
    pl.DataFrame({"up_won": [True], "status": ["MARKET_STATUS_RESOLVED"]}).write_parquet(
        d / f"{ws}.parquet")
    assert pr.outcome_of(ws, [tmp_path]) is True
    pl.DataFrame({"up_won": [None], "status": ["MARKET_STATUS_OPEN"]},
                 schema={"up_won": pl.Boolean, "status": pl.String}).write_parquet(
        d / f"{ws + 300}.parquet")
    assert pr.outcome_of(ws + 300, [tmp_path]) is None
    assert pr.outcome_of(ws + 600, [tmp_path]) is None
