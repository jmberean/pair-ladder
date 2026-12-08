"""Pre-pilot audit K1 (B3, M13, M14, 3.7): timely marks, ghost and estimated-time fills outside
the KPIs, the reserves verdict from the classifier event, short-only sign checks, and
pilot_report on a paper run directory. Run directories are small fakes built in tmp_path."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

from strategy.live import kpi

RUN = "RUN-K1"
DAY = "2026-12-06"
SLUG = "btc-updown-5m-k1"
WIN = {
    "kind": "window",
    "slug": SLUG,
    "start": 0.0,
    "end": 300.0,
    "up_won": True,
    "net_usd": 0.6,
    "contracts": 1.0,
    "fills": 1,
    "quote_s": 100.0,
}


@pytest.fixture
def report():
    path = Path(__file__).resolve().parents[2] / "scripts" / "pilot_report.py"
    spec = importlib.util.spec_from_file_location("pilot_report_k1", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def fill_row(fid, side, price, qty, **kw):
    base = {
        "kind": "fill",
        "fid": fid,
        "slug": SLUG,
        "side": side,
        "price": price,
        "qty": qty,
        "exit": False,
        "ghost": False,
        "t_src": "private",
        "t": 10.0,
        "t_to_close": 200.0,
    }
    return {**base, **kw}


def mark_row(fid, h, cents, **kw):
    return {"kind": "mark", "id": fid, "h": h, "cents": cents, "mid": 0.5, **kw}


def make_run(
    data: Path,
    *,
    sub="live",
    env="live_us",
    fills=(),
    marks=(),
    windows=(),
    events=(),
    venue=(),
    ledger=(),
) -> Path:
    """A run directory as the app writes it: <data>/<sub>, with the ledger at <data>/ledger."""
    root = data / sub
    (root / "raw").mkdir(parents=True, exist_ok=True)
    man = {
        "run_id": RUN,
        "started": 1.0,
        "environment": env,
        "convention": "unverified",
        "identity": {
            "git_commit": "abc",
            "git_dirty": False,
            "tracked_changes": 0,
            "untracked_files": 0,
        },
        "guard_caps": {"max_loss_usd": 10.0},
        "params": {"postonly_reject_re": "cross|participat|post.?only", "balance_tol_usd": 0.02},
        "start": {"cash": 15.0, "open_orders": [], "ledger_expected_cash": 0.0},
    }
    (root / f"manifest_{RUN}.json").write_text(json.dumps(man))
    summary = {
        "run_id": RUN,
        "exit_reason": "duration reached",
        "ended": 10.0,
        "venue_delta_usd": 0.0,
        "capture": {"failed": None, "dropped": 0, "records": {}},
    }
    (root / f"summary_{RUN}.json").write_text(json.dumps(summary))

    def jl(path: Path, rows) -> None:
        with path.open("w") as f:
            for r in rows:
                f.write(json.dumps({"run": RUN, **r}) + "\n")

    jl(root / f"events_{DAY}.jsonl", events)
    jl(root / f"fills_{DAY}.jsonl", [*fills, *marks])
    jl(root / f"kpi_{DAY}.jsonl", windows)
    jl(root / "raw" / f"venue_{DAY}.jsonl", venue)
    ledger_path = data / "ledger" / f"{env}.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text("".join(json.dumps(r) + "\n" for r in ledger))
    return root


def mixed_run(data: Path) -> Path:
    """One private fill with a late 5 s mark, one ghost, one estimated-time fill."""
    fills = [
        fill_row("a:1", "bid", 0.40, 1.0),
        fill_row("g:1", "bid", 0.45, 2.0, ghost=True, t_src="ghost"),
        fill_row("c:1", "ask", 0.60, 1.0, t_src="estimated"),
    ]
    marks = [
        mark_row("a:1", "1", 2.0, lag_s=0.0, at_h=True, mid_age_s=0.2),
        mark_row("a:1", "5", 9.0, lag_s=3.0),
        mark_row("a:1", "30", 3.0, lag_s=0.0),
        mark_row("a:1", "settle", 60.0, lag_s=300.0),
        mark_row("g:1", "1", 5.0, lag_s=0.0),
        mark_row("g:1", "settle", 55.0, lag_s=300.0),
        mark_row("c:1", "1", 1.0, lag_s=0.0),
        mark_row("c:1", "5", -2.0, lag_s=0.0),
        mark_row("c:1", "30", 4.0, lag_s=0.0),
        mark_row("c:1", "settle", -40.0, lag_s=300.0),
    ]
    # the window's net includes the ghost at its assumed price: 0.60 + 1.10 - 0.40 = 1.30
    win = {**WIN, "net_usd": 1.30, "contracts": 4.0, "fills": 3}
    return make_run(data, fills=fills, marks=marks, windows=[win])


# ---- kpi: the rules themselves -------------------------------------------------------------
def test_valid_marks_ghost_has_none_and_estimated_keeps_the_slow_horizons():
    marks = {"1": 1.0, "5": 2.0, "30": 3.0, "60": 4.0, "settle": 5.0}
    assert kpi.valid_marks({"ghost": True, "marks": marks}) == {}
    assert kpi.valid_marks({"t_src": "ghost", "marks": marks}) == {}
    assert kpi.valid_marks({"t_src": "estimated", "marks": marks}) == {
        "30": 3.0,
        "60": 4.0,
        "settle": 5.0,
    }
    assert kpi.valid_marks({"t_src": "private", "ghost": False, "marks": marks}) == marks
    assert kpi.valid_marks({"marks": marks}) == marks  # records without the keys: as before


def test_estimated_marks_are_the_one_and_five_second_marks_of_estimated_fills_only():
    marks = {"1": 1.0, "5": 2.0, "30": 3.0, "settle": 5.0}
    assert kpi.estimated_marks({"t_src": "estimated", "marks": marks}) == {"1": 1.0, "5": 2.0}
    assert kpi.estimated_marks({"t_src": "private", "marks": marks}) == {}
    assert kpi.estimated_marks({"t_src": "ghost", "marks": marks}) == {}


def test_mark_timely_exact_marks_need_a_fresh_book_and_ignore_their_lag():
    assert kpi.mark_timely("1", 3.0, at_h=True, mid_age_s=0.2)
    assert kpi.mark_timely("5", None, at_h=True)  # no book age recorded: still exact
    assert not kpi.mark_timely("1", 0.0, at_h=True, mid_age_s=1.5)
    assert not kpi.mark_timely("5", 0.0, at_h=False)  # not exact: judged by no lag rule


def test_mark_timely_old_marks_follow_the_lag_rule():
    assert kpi.mark_timely("1", 0.34)  # 0.25 + 0.1 * 1
    assert not kpi.mark_timely("1", 0.36)
    assert kpi.mark_timely("5", 0.74)  # 0.25 + 0.1 * 5
    assert not kpi.mark_timely("5", 0.76)
    assert not kpi.mark_timely("1", None)  # no lag recorded: fail closed
    assert kpi.mark_timely("settle", 300.0)  # settlement always counts


def test_markout_table_takes_ghosts_and_estimated_short_marks_out():
    fills = [
        {"slug": "a", "qty": 1.0, "marks": {"1": 2.0, "5": 4.0, "settle": 10.0}},
        {"slug": "b", "qty": 1.0, "t_src": "estimated", "marks": {"1": 6.0, "5": 8.0, "30": 1.0}},
        {"slug": "c", "qty": 5.0, "ghost": True, "t_src": "ghost", "marks": {"1": 100.0}},
    ]
    main = kpi.markout_table(fills, boot=0)
    assert (main["1"]["n_fills"], main["1"]["value"]) == (1, 2.0)
    assert (main["5"]["n_fills"], main["5"]["value"]) == (1, 4.0)
    assert (main["30"]["n_fills"], main["30"]["value"]) == (1, 1.0)
    assert (main["settle"]["n_fills"], main["settle"]["value"]) == (1, 10.0)
    est = kpi.markout_table(fills, boot=0, marks=kpi.estimated_marks)
    assert (est["1"]["n_fills"], est["1"]["value"]) == (1, 6.0)
    assert (est["5"]["n_fills"], est["5"]["value"]) == (1, 8.0)
    assert est["30"]["n_fills"] == 0


def test_exit_share_leaves_ghost_contracts_out():
    fills = [
        {"slug": "a", "qty": 1.0, "exit": True},
        {"slug": "a", "qty": 3.0, "exit": False, "ghost": True, "t_src": "ghost"},
    ]
    assert kpi.exit_share(fills, boot=0)["value"] == pytest.approx(1.0)


def test_windows_ex_ghosts_takes_the_ghost_contracts_and_pnl_out():
    wins = [{"slug": "s", "up_won": True, "net_usd": 1.30, "contracts": 4.0}]
    fills = [
        {"slug": "s", "side": "bid", "price": 0.40, "qty": 1.0, "ghost": False},
        {"slug": "s", "side": "bid", "price": 0.45, "qty": 2.0, "ghost": True, "t_src": "ghost"},
        {"slug": "s", "side": "ask", "price": 0.60, "qty": 1.0, "ghost": False},
    ]
    out = kpi.windows_ex_ghosts(wins, fills)
    assert out[0]["contracts"] == pytest.approx(2.0)
    assert out[0]["net_usd"] == pytest.approx(0.20)  # 1.30 - 2 * (1 - 0.45)
    assert kpi.windows_ex_ghosts(wins, [])[0]["net_usd"] == pytest.approx(1.30)


# ---- pilot_report: timing of marks --------------------------------------------------------
def test_a_mark_three_seconds_late_is_out_of_the_one_second_table(tmp_path, report):
    root = make_run(
        tmp_path,
        fills=[fill_row("x:1", "bid", 0.40, 1.0)],
        marks=[mark_row("x:1", "1", 9.0, lag_s=3.0), mark_row("x:1", "settle", 60.0)],
        windows=[WIN],
    )
    rep = report.build(report.load_run(root, RUN))
    assert rep["markout_c"]["1"]["n_fills"] == 0
    assert rep["marks_dropped_late"] == {"1": 1}


def test_an_exact_mark_is_kept_whatever_its_lag(tmp_path, report):
    root = make_run(
        tmp_path,
        fills=[fill_row("x:1", "bid", 0.40, 1.0)],
        marks=[
            mark_row("x:1", "1", 2.0, lag_s=3.0, at_h=True, mid_age_s=0.4),
            mark_row("x:1", "settle", 60.0),
        ],
        windows=[WIN],
    )
    rep = report.build(report.load_run(root, RUN))
    assert rep["markout_c"]["1"]["value"] == pytest.approx(2.0)
    assert rep["marks_dropped_late"] == {}


def test_an_exact_mark_on_a_stale_book_is_dropped(tmp_path, report):
    root = make_run(
        tmp_path,
        fills=[fill_row("x:1", "bid", 0.40, 1.0)],
        marks=[mark_row("x:1", "1", 2.0, lag_s=0.0, at_h=True, mid_age_s=1.5)],
        windows=[WIN],
    )
    rep = report.build(report.load_run(root, RUN))
    assert rep["markout_c"]["1"]["n_fills"] == 0
    assert rep["marks_dropped_late"] == {"1": 1}


# ---- pilot_report: ghost and estimated-time fills -----------------------------------------
def test_ghost_fill_is_in_no_markout_and_is_reported_apart(tmp_path, report, capsys):
    root = mixed_run(tmp_path)
    out = tmp_path / "r.json"
    assert report.main(["--root", str(root), "--json", str(out)]) == 0
    rep = json.loads(out.read_text())
    assert rep["markout_c"]["1"]["n_fills"] == 1  # the ghost's 5.0 is not in it
    assert rep["markout_c"]["1"]["value"] == pytest.approx(2.0)
    assert rep["markout_c"]["settle"]["value"] == pytest.approx(10.0)  # (60 - 40) / 2
    assert rep["orders"]["fills"] == 2 and rep["orders"]["contracts"] == pytest.approx(2.0)
    assert rep["ghost_fills"]["n"] == 1
    assert rep["ghost_fills"]["contracts"] == pytest.approx(2.0)
    assert rep["ghost_fills"]["pnl_in_app_net_usd"] == pytest.approx(1.10)
    # per contract: the window's 1.30 less the ghost's 1.10 over 4 less 2 contracts
    assert rep["net_c"]["value"] == pytest.approx(10.0)
    text = capsys.readouterr().out
    assert "ghost fills (kill switch 9" in text


def test_estimated_fill_five_second_mark_is_in_the_estimated_table_only(tmp_path, report, capsys):
    root = mixed_run(tmp_path)
    out = tmp_path / "r.json"
    assert report.main(["--root", str(root), "--json", str(out)]) == 0
    rep = json.loads(out.read_text())
    assert rep["estimated_fills"]["n"] == 1
    assert rep["markout_c"]["5"]["n_fills"] == 0  # the estimated 5 s mark (-2) is not here
    assert rep["markout_estimated_c"]["5"]["n_fills"] == 1
    assert rep["markout_estimated_c"]["5"]["value"] == pytest.approx(-2.0)
    assert rep["markout_estimated_c"]["1"]["value"] == pytest.approx(1.0)
    assert rep["markout_c"]["30"]["value"] == pytest.approx(3.5)  # estimated 30 s stays in
    text = capsys.readouterr().out
    assert "estimated-time fills: 1" in text and "NOT comparable" in text
    assert "marks dropped as late" in text and "'5': 1" in text


# ---- pilot_report: the balance verdict and the sign check (M13) ----------------------------
def _balance_read(send_t: float, cur: float) -> dict:
    return {
        "kind": "venue",
        "method": "GET",
        "path": "/v1/account/balances",
        "status": 200,
        "resp": json.dumps({"balances": [{"currency": "USD", "currentBalance": cur}]}),
        "send_t": send_t,
    }


def test_reserves_verdict_comes_from_the_classifier_event(tmp_path, report):
    root = make_run(
        tmp_path,
        events=[
            {
                "t": 9.0,
                "kind": "balance_reserves_classified",
                "reserves": True,
                "diff": -0.67,
                "reserved": 0.67,
            }
        ],
    )
    v = report.verify_items(report.load_run(root, RUN), re.compile("cross"))
    br = v["balance_reserves_resting"]
    assert br["verdict"] == "reserves"
    assert br["diff"] == -0.67 and br["reserved"] == 0.67


def test_reserves_verdict_says_does_not_reserve_when_the_event_says_so(tmp_path, report):
    root = make_run(
        tmp_path,
        events=[
            {
                "t": 9.0,
                "kind": "balance_reserves_classified",
                "reserves": False,
                "diff": 0.0,
                "reserved": 0.0,
            }
        ],
    )
    v = report.verify_items(report.load_run(root, RUN), re.compile("cross"))
    assert v["balance_reserves_resting"]["verdict"] == "does not reserve"


def test_reserves_is_not_settled_without_the_event_even_if_balances_moved(tmp_path, report):
    # the old snapshot comparison would have read these two reads; no event means no verdict
    root = make_run(
        tmp_path,
        venue=[_balance_read(9.0, 15.0), _balance_read(20.0, 14.0)],
    )
    v = report.verify_items(report.load_run(root, RUN), re.compile("cross"))
    assert v["balance_reserves_resting"]["verdict"] == "not settled"


def _positions(send_t: float, positions: dict) -> dict:
    return {
        "kind": "venue",
        "method": "GET",
        "path": "/v1/portfolio/positions",
        "status": 200,
        "resp": json.dumps({"positions": positions}),
        "send_t": send_t,
    }


def test_sign_check_counts_only_short_positions(tmp_path, report):
    root = make_run(
        tmp_path,
        venue=[
            _positions(
                9.5,
                {
                    "a": {"netPositionDecimal": "-2"},
                    "b": {"netPositionDecimal": "3"},
                    "c": {"netPositionDecimal": "0"},
                },
            )
        ],
    )
    v = report.verify_items(report.load_run(root, RUN), re.compile("cross"))
    assert v["net_position_sign_seen"] == {"negative": 1}


def test_sign_check_ignores_long_and_flat_positions(tmp_path, report):
    root = make_run(
        tmp_path,
        venue=[
            _positions(9.5, {"b": {"netPositionDecimal": "3"}, "c": {"netPositionDecimal": "0"}})
        ],
    )
    v = report.verify_items(report.load_run(root, RUN), re.compile("cross"))
    assert "negative" not in v["net_position_sign_seen"]
    assert v["net_position_sign_seen"] == {}


# ---- pilot_report: --root on a paper run (3.7) --------------------------------------------
def test_default_root_is_the_live_run_directory(report):
    assert report.DEFAULT_ROOT == report.ROOT / "data" / "live_us" / "live"


def test_root_takes_a_paper_run_directory_and_its_own_ledger(tmp_path, report, capsys):
    paper = make_run(
        tmp_path,
        sub="paper",
        env="paper",
        fills=[fill_row("p:1", "bid", 0.40, 1.0)],
        marks=[mark_row("p:1", "settle", 60.0)],
        windows=[{**WIN, "net_usd": 0.6}],
        ledger=[{"type": "fill", "cash_usd": "-0.40", "local_ts": 2.0}],
    )
    # the live ledger sits beside it and must not be read for a paper run
    live_ledger = tmp_path / "ledger" / "live_us.jsonl"
    live_ledger.write_text(json.dumps({"type": "fill", "cash_usd": "5.00"}) + "\n")
    out = tmp_path / "paper.json"
    assert report.main(["--root", str(paper), "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "environment paper" in text
    data = json.loads(out.read_text())
    assert data["environment"] == "paper"
    assert data["pnl"]["ledger_delta_usd"] == pytest.approx(-0.40)
    assert data["fills_n"] == 1
