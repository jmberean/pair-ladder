"""pilot_report on run boundaries and the app's newer fields (audit W7-2, W2-15, W7-4, W7-6): the
ledger cash of one run is only the rows written during it, the counterfactual edge is read on one
ladder slot, no-mid marks are counted apart from late ones, and two-sided uptime and cooldown
skips print when the app writes them and "-" when it does not. Run directories are built in
tmp_path, two runs in one directory and one ledger."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

RUN_A = "20261208T100000Z-AAAA"
RUN_B = "20261208T110000Z-BBBB"
DAY = "2026-12-08"
SLUG = "cpc-btc-updown-5m-2026-12-08-1000z"
WIN = {"kind": "window", "slug": SLUG, "start": 0.0, "end": 300.0, "up_won": True,
       "net_usd": 0.6, "contracts": 1.0, "fills": 1, "quote_s": 100.0}


@pytest.fixture
def report():
    path = Path(__file__).resolve().parents[2] / "scripts" / "pilot_report.py"
    spec = importlib.util.spec_from_file_location("pilot_report_scope", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def write_run(data: Path, run_id: str, *, started, ended=None, ledger_expected=None,
              summary_extra=None, stats=None, events=(), fills=(), shadow=(), windows=()) -> None:
    """One run as the app writes it, into the shared <data>/live directory."""
    root = data / "live"
    (root / "raw").mkdir(parents=True, exist_ok=True)
    man = {
        "run_id": run_id, "started": started, "environment": "live_us", "convention": "yes",
        "identity": {"git_commit": "abc", "git_dirty": False, "tracked_changes": 0,
                     "untracked_files": 0},
        "guard_caps": {"max_loss_usd": 10.0}, "params": {},
        "start": {"cash": 10.0, "open_orders": [], "ledger_expected_cash": ledger_expected},
    }
    (root / f"manifest_{run_id}.json").write_text(json.dumps(man))
    summary = {"run_id": run_id, "exit_reason": "duration reached", "venue_delta_usd": 0.0,
               "capture": {"failed": None, "dropped": 0, "records": {}}, "stats": stats or {}}
    if ended is not None:
        summary["ended"] = ended
    summary.update(summary_extra or {})
    (root / f"summary_{run_id}.json").write_text(json.dumps(summary))
    for name, rows in ((f"events_{DAY}.jsonl", events), (f"fills_{DAY}.jsonl", fills),
                       (f"shadow_{DAY}.jsonl", shadow), (f"kpi_{DAY}.jsonl", windows)):
        with (root / name).open("a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({"run": run_id, **r}) + "\n")


def write_ledger(data: Path, rows) -> None:
    ledger = data / "ledger"
    ledger.mkdir(parents=True, exist_ok=True)
    (ledger / "live_us.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def fill_row(fid, side="bid", price=0.40, qty=1.0, **kw):
    base = {"kind": "fill", "fid": fid, "slug": SLUG, "side": side, "price": price, "qty": qty,
            "exit": False, "ghost": False, "t_src": "private", "t": 10.0, "t_to_close": 200.0}
    return {**base, **kw}


def mark(id_, h, cents, **kw):
    return {"kind": "mark", "id": id_, "h": h, "cents": cents, "mid": 0.5, **kw}


def shadow_fill(sid, anchor, offset, size, *, blocked, qty=1.0):
    return {"kind": "shadow_fill", "sid": sid, "slug": SLUG, "anchor": anchor, "side": "bid",
            "offset": offset, "size": size, "qty": qty, "price": 0.4, "blocked": blocked,
            "t": 10.0, "t_to_close": 200.0}


# ---- W7-2: the ledger cash of a run is the rows written during the run -------------------

def test_each_run_reports_only_the_ledger_cash_written_during_it(tmp_path, report):
    data = tmp_path / "data"
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=0.0, windows=[WIN])
    write_run(data, RUN_B, started=300.0, ended=400.0, ledger_expected=-1.0, windows=[WIN])
    write_ledger(data, [
        {"type": "fill", "cash_usd": "-1.00", "local_ts": 150.0},
        {"type": "fill", "cash_usd": "5.00", "local_ts": 350.0},
    ])
    root = data / "live"
    a = report.build(report.load_run(root, RUN_A))
    b = report.build(report.load_run(root, RUN_B))
    # the whole file holds both runs: A used to report -1.00 + 5.00 and B +4.00 for the same reason
    assert a["pnl"]["ledger_delta_usd"] == pytest.approx(-1.0)
    assert b["pnl"]["ledger_delta_usd"] == pytest.approx(5.0)


def test_rows_on_the_start_and_end_times_belong_to_the_run(tmp_path, report):
    data = tmp_path / "data"
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=0.0, windows=[WIN])
    write_ledger(data, [
        {"type": "fill", "cash_usd": "-0.25", "local_ts": 100.0},
        {"type": "fill", "cash_usd": "-0.50", "local_ts": 200.0},
        {"type": "fill", "cash_usd": "-9.00", "local_ts": 200.5},
    ])
    rep = report.build(report.load_run(data / "live", RUN_A))
    assert rep["pnl"]["ledger_delta_usd"] == pytest.approx(-0.75)


def test_a_run_with_no_expected_cash_baseline_has_no_ledger_delta(tmp_path, report):
    data = tmp_path / "data"
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=None, windows=[WIN])
    write_ledger(data, [{"type": "fill", "cash_usd": "-0.50", "local_ts": 150.0}])
    rep = report.build(report.load_run(data / "live", RUN_A))
    assert rep["pnl"]["ledger_delta_usd"] is None


# ---- W2-15: the counterfactual edge is the touch, offset 0, one contract slot ------------

def test_blocked_cost_reads_only_the_touch_offset_zero_one_contract_slot(tmp_path, report):
    data = tmp_path / "data"
    shadow = [
        shadow_fill("s1", "touch", 0, 1.0, blocked="quoting"),
        shadow_fill("s2", "fair", 1, 2.0, blocked="quoting"),
        shadow_fill("s3", "touch", 0, 2.0, blocked="quoting"),
        mark("s1", "settle", 10.0),
        mark("s2", "settle", 50.0),
        mark("s3", "settle", 40.0),
    ]
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=0.0, shadow=shadow,
              windows=[WIN])
    rep = report.build(report.load_run(data / "live", RUN_A))
    cost = rep["blocked_cost"]["quoting"]
    assert cost["slot"] == "touch|k0|size 1"
    assert cost["fills"] == 1 and cost["contracts"] == pytest.approx(1.0)
    assert cost["edge_usd"] == pytest.approx(0.10)
    text = report.render(rep)
    assert "ladder slot touch|k0|size 1 only" in text


# ---- W7-6, W7-4 and the app's counters: printed when present, "-" when not ----------------

def _with_new_fields(data: Path) -> None:
    fills = [fill_row("f1", "bid", 0.40, 1.0), fill_row("f2", "bid", 0.45, 1.0)]
    # f1 has no mid at 30 s (one-sided book): the app writes a no-mid row, no value
    marks = [mark("f1", "30", None, reason="no_mid", lag_s=0.0),
             mark("f2", "30", 3.0, lag_s=0.0, at_h=True, mid_age_s=0.1)]
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=0.0,
              summary_extra={"two_sided_s": 60.0, "two_sided_uptime": 0.25},
              stats={"cooldown_skips": 7, "marks_no_mid": 1},
              fills=[*fills, *marks], windows=[WIN])


def test_two_sided_uptime_cooldown_and_missing_marks_print_when_the_app_writes_them(
        tmp_path, report, capsys):
    data = tmp_path / "data"
    _with_new_fields(data)
    rep = report.build(report.load_run(data / "live", RUN_A))
    assert rep["two_sided_uptime"] == 0.25 and rep["two_sided_s"] == 60.0
    assert rep["cooldown_skips"] == 7
    assert rep["marks_missing_no_mid"]["30"] == 1
    assert rep["marks_missing_no_mid"]["5"] == 0
    assert rep["marks_dropped_late"] == {}          # a no-mid row is not a late mark
    text = report.render(rep)
    assert "two-sided uptime 0.250" in text
    assert "cooldown skips (requote cooldown, not 429s): 7" in text
    assert "30 s marks missing (no mid): 1" in text


def test_a_run_from_before_the_new_fields_prints_dashes(tmp_path, report):
    data = tmp_path / "data"
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=0.0,
              fills=[fill_row("f1", "bid", 0.40, 1.0)], windows=[WIN])
    rep = report.build(report.load_run(data / "live", RUN_A))
    assert rep["two_sided_uptime"] is None and rep["cooldown_skips"] is None
    assert rep["marks_missing_no_mid"] is None
    text = report.render(rep)
    assert "two-sided uptime -" in text
    assert "cooldown skips (requote cooldown, not 429s): -" in text
    assert "1 s marks missing (no mid): -" in text and "30 s marks missing (no mid): -" in text


def test_the_no_mid_counts_are_per_horizon_for_fills_with_no_usable_mark(tmp_path, report):
    data = tmp_path / "data"
    fills = [fill_row("f1", "bid", 0.40, 1.0), fill_row("f2", "ask", 0.60, 1.0)]
    marks = [mark("f1", "1", None, reason="no_mid", lag_s=0.0),
             mark("f1", "5", None, reason="no_mid", lag_s=0.0),
             mark("f2", "5", 2.0, lag_s=0.0, at_h=True, mid_age_s=0.1),
             mark("f2", "5", None, reason="no_mid", lag_s=0.0)]     # a value beside it wins
    write_run(data, RUN_A, started=100.0, ended=200.0, ledger_expected=0.0,
              fills=[*fills, *marks], windows=[WIN])
    rep = report.build(report.load_run(data / "live", RUN_A))
    assert rep["marks_missing_no_mid"]["1"] == 1
    assert rep["marks_missing_no_mid"]["5"] == 1      # f1 only: f2 has its value
    assert rep["marks_missing_no_mid"]["30"] == 0


# ---- the report's JSON reader (orjson, with json as the fallback) -------------------------

def test_loads_reads_nan_literals_the_way_json_does(report):
    assert report.loads('{"a": 1, "b": [true, null]}') == {"a": 1, "b": [True, None]}
    nan = report.loads('{"a": NaN}')["a"]        # orjson refuses NaN; json reads it
    assert nan != nan


def test_jsonl_reads_a_line_with_a_nan_literal_as_a_row(tmp_path, report):
    path = tmp_path / "x.jsonl"
    path.write_text('{"kind": "mark", "cents": NaN}\n{"kind": "mark", "cents": 2.5}\n')
    rows = report._jsonl(path)
    assert [r["kind"] for r in rows] == ["mark", "mark"]
    assert rows[1]["cents"] == 2.5
