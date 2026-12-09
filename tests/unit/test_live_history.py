# ruff: noqa: E501
import json

from strategy.live.history import run_history


def _w(f, rows):
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_run_history_scores_windows_and_marks_running(tmp_path):
    (tmp_path / "manifest_r1.json").write_text(json.dumps(
        {"params": {"lock_win_c": 1.0}, "identity": {"git_commit": "abcdef123", "git_dirty": False}}))
    (tmp_path / "summary_r1.json").write_text(json.dumps(
        {"started": 100.0, "ended": 7300.0, "exit_reason": "duration reached", "cash_start": 10.0,
         "cash_end": 10.05, "venue_delta_usd": 0.05, "fills": 9}))
    (tmp_path / "manifest_r2.json").write_text(json.dumps({"params": {}, "started": 8000.0}))
    _w(tmp_path / "events_2026-12-09.jsonl", [
        {"t": 100, "run": "r1", "kind": "start", "cash": 10.0, "params": {"ab": [["model_weight", 0.25]]}},
        {"t": 400, "run": "r1", "kind": "window_result", "slug": "a-2026-12-09-1430z", "pnl": 0.04, "fills": 2, "up_won": True},
        {"t": 700, "run": "r1", "kind": "window_result", "slug": "a-2026-12-09-1435z", "pnl": -0.10, "fills": 4, "up_won": False},
        {"t": 1000, "run": "r1", "kind": "window_result", "slug": "a-2026-12-09-1440z", "pnl": 0.0, "fills": 0, "up_won": True},
        {"t": 800, "run": "r1", "kind": "kill_switch", "name": "k11_balance", "state": "latched", "reason": "x"},
        {"t": 900, "run": "r1", "kind": "kill_switch", "name": "k3", "state": "tripped"},
    ])
    rows = run_history(tmp_path, current_run="r2")
    assert [r["run"] for r in rows] == ["r2", "r1"]
    r2, r1 = rows
    assert r2["status"] == "running" and r1["status"] == "stopped"
    assert r1["traded"] == 2 and r1["won"] == 1 and r1["win_rate"] == 0.5
    assert r1["avg_win"] == 0.04 and r1["avg_loss"] == -0.10 and r1["worst"] == -0.10
    assert r1["venue_pnl"] == 0.05 and r1["minutes"] == 120.0 and r1["commit"] == "abcdef1"
    assert r1["ab"] == [["model_weight", 0.25]] and len(r1["halts"]) == 1
    assert len(r1["window_list"]) == 3
