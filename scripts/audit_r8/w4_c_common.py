"""Shared loaders for the W4 (execution speed, rate budget) audit scripts. Read-only.

Every number here comes from the run logs under data/live_us/live/ (events, hot, decisions,
competition, raw/venue, raw/private). Statistical intervals are window-clustered: the unit is the
5-minute window, so orders inside one window are resampled together.
"""

from __future__ import annotations

import json
import math
import random
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE = ROOT / "data" / "live_us" / "live"
RAW_WS_DIR = ROOT / "data" / "us" / "raw_ws"

# Runs in the order the brief names them. 85164 is the latest; 81211 is the last run before the
# Dec 8 reconcile fix (the fix is uncommitted in strategy/live/app.py, see notes in the report).
RUN_LATEST = "20261208T150030Z-85164"
RUN_PRE_FIX = "20261208T052827Z-81211"
RUN_77893 = "20261208T045750Z-77893"


def run_date(run_id: str) -> str:
    """'20261208T150030Z-85164' -> '2026-12-08' (the UTC date the run's log files carry)."""
    d = run_id[:8]
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}"


def read_run_lines(path: Path, run_id: str) -> list[dict]:
    """Every record of `path` whose 'run' is `run_id`. A substring test first keeps this fast."""
    out: list[dict] = []
    if not path.exists():
        return out
    with path.open() as f:
        for line in f:
            if run_id not in line:
                continue
            r = json.loads(line)
            if r.get("run") == run_id:
                out.append(r)
    return out


def load_run(run_id: str) -> dict:
    """All per-run streams. Keys: events, hot (order id -> hot record), decisions, competition,
    venue (raw HTTP attempts, in file order), priv (raw private WS frames), start_t, end_t."""
    d = run_date(run_id)
    events = read_run_lines(LIVE / f"events_{d}.jsonl", run_id)
    hot_rows = read_run_lines(LIVE / f"hot_{d}.jsonl", run_id)
    hot = {r["id"]: r for r in hot_rows if r.get("kind") == "order"}
    hot_lags = [r for r in hot_rows if r.get("kind") == "lag"]
    decisions = read_run_lines(LIVE / f"decisions_{d}.jsonl", run_id)
    competition = read_run_lines(LIVE / f"competition_{d}.jsonl", run_id)
    venue = read_run_lines(LIVE / "raw" / f"venue_{d}.jsonl", run_id)
    priv = read_run_lines(LIVE / "raw" / f"private_{d}.jsonl", run_id)
    starts = [e["t"] for e in events if e.get("kind") == "start"]
    stops = [e["t"] for e in events if e.get("kind") == "stop"]
    start_t = min(starts) if starts else min(e["t"] for e in events)
    end_t = max(stops) if stops else max(e["t"] for e in events)
    return {
        "run_id": run_id, "date": d, "events": events, "hot": hot, "hot_lags": hot_lags,
        "decisions": decisions, "competition": competition, "venue": venue, "priv": priv,
        "start_t": start_t, "end_t": end_t,
    }


def windows_of(events: list[dict]) -> list[tuple[float, float, str]]:
    """(start, end, slug) for each window the run saw, sorted by start."""
    ws = [(e["start"], e["end"], e["slug"]) for e in events if e.get("kind") == "window"]
    return sorted(ws)


def window_at(windows: list[tuple[float, float, str]], t: float) -> str | None:
    for s, e, slug in windows:
        if s <= t < e:
            return slug
    return None


def priv_order_frames(priv: list[dict]) -> dict[str, list[tuple[float, str, float | None]]]:
    """order id -> [(our receive time, order state, cumQuantity)] in receive order.

    Walks each private frame for any dict that has an id, a state and a marketSlug (the order
    record inside an orderSubscriptionUpdate execution). Position frames carry no such record."""
    out: dict[str, list[tuple[float, str, float | None]]] = defaultdict(list)

    def walk(obj, t: float) -> None:
        if isinstance(obj, dict):
            oid = obj.get("id")
            if isinstance(oid, str) and "state" in obj and "marketSlug" in obj:
                cum = obj.get("cumQuantity")
                out[oid].append((t, str(obj.get("state") or ""),
                                 float(cum) if cum is not None else None))
            for v in obj.values():
                if isinstance(v, dict | list):
                    walk(v, t)
        elif isinstance(obj, list):
            for it in obj:
                if isinstance(it, dict | list):
                    walk(it, t)

    for rec in priv:
        raw = rec.get("raw")
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        walk(msg, rec["t"])
    for k in out:
        out[k].sort(key=lambda x: x[0])
    return dict(out)


def pctls(xs, qs=(0.5, 0.95)) -> dict:
    """n, p50, p95 (linear interpolation), min, max. Values are returned unrounded."""
    v = sorted(x for x in xs if x is not None and not math.isnan(x))
    n = len(v)
    if n == 0:
        return {"n": 0}
    out: dict = {"n": n, "min": v[0], "max": v[-1]}
    for q in qs:
        k = (n - 1) * q
        lo, hi = math.floor(k), math.ceil(k)
        out[f"p{int(round(q * 100))}"] = v[lo] + (v[hi] - v[lo]) * (k - lo)
    return out


def fmt(d: dict, digits: int = 1) -> str:
    if not d or d.get("n", 0) == 0:
        return "n=0"
    parts = [f"n={d['n']}"]
    for k in ("p50", "p95"):
        if k in d:
            parts.append(f"{k}={d[k]:.{digits}f}")
    return " ".join(parts)


def cluster_ci_quantile(values_by_cluster: dict[str, list[float]], q: float = 0.5,
                        reps: int = 2000, seed: int = 7) -> tuple[float | None, float | None]:
    """Window-clustered bootstrap 95% interval for a quantile: resample whole windows with
    replacement, pool their values, take the quantile. Returns (lo, hi)."""
    keys = [k for k, v in values_by_cluster.items() if v]
    if len(keys) < 2:
        return None, None
    rng = random.Random(seed)
    stats = []
    for _ in range(reps):
        pool: list[float] = []
        for _ in keys:
            pool.extend(values_by_cluster[keys[rng.randrange(len(keys))]])
        pool.sort()
        k = (len(pool) - 1) * q
        lo, hi = math.floor(k), math.ceil(k)
        stats.append(pool[lo] + (pool[hi] - pool[lo]) * (k - lo))
    stats.sort()
    return stats[int(0.025 * reps)], stats[min(reps - 1, int(0.975 * reps))]
