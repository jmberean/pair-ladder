# ruff: noqa: E501
"""Gemini audit #22 (history cache key and eviction) and #15 (carried windows out of the scorecard)."""
import json
import os

from strategy.live import history
from strategy.live.history import run_history


def _rows(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _manifest(root, run="r1"):
    (root / f"manifest_{run}.json").write_text(json.dumps({"params": {}, "identity": {}}))


def _win(t, pnl, fills=2, carried=None, slug="a-2026-12-09-1430z"):
    row = {"t": t, "run": "r1", "kind": "window_result", "slug": slug, "pnl": pnl,
           "fills": fills, "up_won": pnl > 0}
    if carried is not None:
        row["carried"] = carried
    return row


def test_same_mtime_with_a_new_size_is_seen(tmp_path):
    history._CACHE.clear()
    _manifest(tmp_path)
    f = tmp_path / "events_2026-12-09.jsonl"
    _rows(f, [_win(100, 0.04)])
    before_ns = f.stat().st_mtime_ns
    first = run_history(tmp_path, current_run="r2")[-1]
    assert first["traded"] == 1 and first["window_pnl"] == 0.04

    # Append a second window and put the old mtime back: same mtime_ns, larger size. The old
    # float-mtime key could not tell these apart and kept the stale scan.
    with f.open("a") as fh:
        fh.write(json.dumps(_win(200, -0.10, slug="a-2026-12-09-1435z")) + "\n")
    os.utime(f, ns=(before_ns, before_ns))
    assert f.stat().st_mtime_ns == before_ns

    second = run_history(tmp_path, current_run="r2")[-1]
    assert second["traded"] == 2 and second["won"] == 1
    assert second["window_pnl"] == -0.06 and second["worst"] == -0.10


def test_carried_windows_are_excluded_from_the_scorecard(tmp_path):
    history._CACHE.clear()
    _manifest(tmp_path)
    _rows(tmp_path / "events_2026-12-09.jsonl", [
        _win(100, 0.04, fills=2),                                   # opened in this run
        _win(300, 0.72, fills=1, carried=True, slug="a-2026-12-09-1440z"),   # cost paid in run 1
        _win(400, -0.70, fills=1, carried=True, slug="a-2026-12-09-1445z"),
        _win(500, -0.10, fills=3, carried=False, slug="a-2026-12-09-1450z"),
    ])
    row = run_history(tmp_path, current_run="r2")[-1]
    assert row["windows"] == 2
    assert row["traded"] == 2 and row["won"] == 1 and row["win_rate"] == 0.5
    assert row["window_pnl"] == -0.06
    assert row["avg_win"] == 0.04 and row["avg_loss"] == -0.10 and row["worst"] == -0.10
    # The drill-down still lists every settled window, the carried ones flagged.
    listed = row["window_list"]
    assert len(listed) == 4
    assert [w["carried"] for w in listed] == [False, True, True, False]


def test_cache_keeps_at_most_ten_event_files(tmp_path):
    history._CACHE.clear()
    for day in range(1, 13):
        _rows(tmp_path / f"events_2026-12-{day:02d}.jsonl", [_win(day, 0.01)])
    run_history(tmp_path, current_run="r2")
    assert len(history._CACHE) <= history._MAX_FILES == 10
