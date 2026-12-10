"""Past runs for the dashboard's History tab (read-only, from the run records on disk).

One row per run: when, how long, why it stopped, the posture it ran (commit, lock, ramp, A/B arms),
P&L at the venue, and the window scorecard (traded, won, win rate, avg win, avg loss, worst), plus
every settled window for a drill-down. Sources: `summary_<run>.json` (end state, written at stop),
`manifest_<run>.json` (code and params at start) and the `events_<day>.jsonl` streams
(`window_result`, latched kill switches, the `start` row).

The live app calls `run_history` from a worker thread (the dashboard's GET /api/history), so
nothing here runs on the trading loop. Events files are scanned once per change (cache keyed by
(st_mtime_ns, st_size), so a same-mtime rewrite of a different size is seen), only the newest
`_MAX_FILES` are kept, and only lines that mention one of the three kinds are parsed.

Gemini audit #22 (cache key and eviction) and #15 (carried windows: a window this run did not
open, settled after a 2-hour rotation, has no cost basis here; its row says "carried": true and is
left out of the scorecard).
"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict, defaultdict
from pathlib import Path

_MAX_FILES = 10
_CACHE: OrderedDict[Path, tuple[tuple[int, int], dict]] = OrderedDict()
_LOCK = threading.Lock()
_KEYS = ('"window_result"', '"latched"', '"kind":"start"', '"kind": "start"')


def _scan_events(path: Path) -> dict:
    """{run: {"windows": [...], "halts": [...], "start": {...}}} for one events file, cached."""
    st = path.stat()
    # st_mtime as a float can repeat for two writes within one tick; the size and the exact ns
    # mtime together catch a rewrite that the float key would have missed.
    key = (st.st_mtime_ns, st.st_size)
    with _LOCK:
        hit = _CACHE.get(path)
        if hit and hit[0] == key:
            _CACHE.move_to_end(path)
            return hit[1]
    out: dict = defaultdict(lambda: {"windows": [], "halts": [], "start": None})
    with path.open(errors="replace") as f:
        for ln in f:
            if not any(k in ln for k in _KEYS):
                continue
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            run = e.get("run")
            if not run:
                continue
            kind = e.get("kind")
            if kind == "window_result":
                out[run]["windows"].append({"slug": e.get("slug"), "pnl": e.get("pnl"),
                                            "fills": e.get("fills"), "up_won": e.get("up_won"),
                                            "window_s": e.get("window_s"), "t": e.get("t"),
                                            "carried": e.get("carried") is True})
            elif kind == "kill_switch" and e.get("state") == "latched":
                out[run]["halts"].append({"t": e.get("t"), "name": e.get("name"),
                                          "reason": e.get("reason")})
            elif kind == "start" and out[run]["start"] is None:
                ab = e.get("ab") or (e.get("params") or {}).get("ab")
                out[run]["start"] = {"t": e.get("t"), "cash": e.get("cash"), "ab": ab}
    res = dict(out)
    with _LOCK:
        _CACHE[path] = (key, res)
        _CACHE.move_to_end(path)
        while len(_CACHE) > _MAX_FILES:   # the oldest-used file goes; today's stays hot
            _CACHE.popitem(last=False)
    return res


def _read_json(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def run_history(root: str | Path, current_run: str | None = None) -> list[dict]:
    """Every run under `root`, newest first."""
    root = Path(root)
    ev: dict = defaultdict(lambda: {"windows": [], "halts": [], "start": None})
    for p in sorted(root.glob("events_*.jsonl")):
        for run, d in _scan_events(p).items():
            ev[run]["windows"] += d["windows"]
            ev[run]["halts"] += d["halts"]
            ev[run]["start"] = ev[run]["start"] or d["start"]
    runs = {p.name[len("manifest_"):-len(".json")] for p in root.glob("manifest_*.json")}
    runs |= {p.name[len("summary_"):-len(".json")] for p in root.glob("summary_*.json")}
    rows = []
    for run in runs:
        man = _read_json(root / f"manifest_{run}.json") or {}
        summ = _read_json(root / f"summary_{run}.json")
        e = ev.get(run, {"windows": [], "halts": [], "start": None})
        params = man.get("params") or {}
        ident = man.get("identity") or {}
        ws = sorted(e["windows"], key=lambda w: w.get("t") or 0)
        # Carried windows (opened by an earlier run) are kept for the drill-down but do not count:
        # their P&L omits the cost paid before this run started.
        scored = [w for w in ws if not w.get("carried")]
        traded = [w for w in scored if (w.get("fills") or 0) > 0 and w.get("pnl") is not None]
        wins = [w["pnl"] for w in traded if w["pnl"] > 0]
        losses = [w["pnl"] for w in traded if w["pnl"] < 0]
        started = (summ or {}).get("started") or man.get("started") or (e["start"] or {}).get("t")
        ended = (summ or {}).get("ended")
        status = ("running" if run == current_run else
                  "stopped" if summ else "no summary (crashed or killed)")
        rows.append({
            "run": run, "status": status, "started": started, "ended": ended,
            "minutes": round((ended - started) / 60, 1) if started and ended else None,
            "exit_reason": (summ or {}).get("exit_reason"),
            "commit": (ident.get("git_commit") or "")[:7], "dirty": bool(ident.get("git_dirty")),
            "posture": {k: params.get(k) for k in ("lock_win_c", "close_ramp_c", "flatten_at_s",
                                                   "reduce_outside_band", "fast_nowcast",
                                                   "model_weight") if k in params},
            "ab": (e["start"] or {}).get("ab"),
            "cash_start": (summ or {}).get("cash_start") or (e["start"] or {}).get("cash"),
            "cash_end": (summ or {}).get("cash_end"),
            "venue_pnl": (summ or {}).get("venue_delta_usd"),
            "window_pnl": round(sum(w["pnl"] for w in traded), 4) if traded else 0.0,
            "fills": (summ or {}).get("fills"),
            "windows": len(scored), "traded": len(traded), "won": len(wins),
            "win_rate": len(wins) / len(traded) if traded else None,
            "avg_win": sum(wins) / len(wins) if wins else None,
            "avg_loss": sum(losses) / len(losses) if losses else None,
            "worst": min((w["pnl"] for w in traded), default=None),
            "halts": e["halts"], "window_list": ws,
        })
    rows.sort(key=lambda r: r["started"] or 0, reverse=True)
    return rows
