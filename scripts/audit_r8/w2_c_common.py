"""W2 audit shared loaders (read-only). Used by the w2_c_*.py scripts.

Run dirs: data/live_us/runs/live/<run_id>/ (report.json, decisions.jsonl, shadow.jsonl, ...).
Time in a state: a decision row holds until the next row, capped at CAP_S (pilot_report.quote_time
uses the same rule). Marks are kept with kpi.mark_timely, as the app's KPIs do.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RUNS = ROOT / "data" / "live_us" / "runs" / "live"
LIVE = ROOT / "data" / "live_us" / "live"
CAP_S = 5.0


def read_jsonl(p: Path) -> list[dict]:
    out = []
    if not p.exists():
        return out
    with p.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def run_ids() -> list[str]:
    return sorted(p.name for p in RUNS.iterdir() if (p / "report.json").exists())


def load_run(rid: str) -> dict:
    d = RUNS / rid
    rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
    man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    summ = json.loads((d / "summary.json").read_text(encoding="utf-8")) if (d / "summary.json").exists() else None
    return {
        "run_id": rid,
        "report": rep,
        "manifest": man,
        "summary": summ,
        "decisions": read_jsonl(d / "decisions.jsonl"),
        "shadow": read_jsonl(d / "shadow.jsonl"),
        "fills": read_jsonl(d / "fills.jsonl"),
        "events": read_jsonl(d / "events.jsonl"),
        "kpi": read_jsonl(d / "kpi.jsonl"),
    }


def params_of(run: dict) -> dict:
    return (run["manifest"] or {}).get("params", {})


def regime_key(run: dict) -> str:
    """Parameters that change quoting behaviour, in one string (A/B arms are kept apart)."""
    p = params_of(run)
    keys = ["theta", "chase_touch", "band_hysteresis", "min_requote_ms", "inv_gamma",
            "use_kalman_nowcast", "vol_model", "kill_nowcast_bp", "s_e_max_bp", "nowcast_resid_bp",
            "gtd_s", "gtd_refresh_s", "trend_guard_c", "ab"]
    return ";".join(f"{k}={p.get(k)}" for k in keys)


def decision_intervals(rows: list[dict]) -> list[dict]:
    """Each decision row with dt = time until the next row (capped). Last row gets dt 0."""
    rows = sorted(rows, key=lambda r: r["t"])
    out = []
    for a, b in zip(rows, rows[1:] + [None], strict=False):
        dt = 0.0 if b is None else min(b["t"] - a["t"], CAP_S)
        out.append({**a, "dt": dt})
    return out


def reason_key(r: dict) -> str:
    """Not-quoting category as the app's time-by-reason key (kpi and report use the same)."""
    if r.get("quoting"):
        return "quoting"
    if r.get("halt"):
        return "halt:" + str(r["halt"]).split(":")[0]
    rs = r.get("reason") or ""
    if not rs:
        return "no quote"
    if rs.startswith("feed healthy"):
        return "feed healthy, K1 resume wait"
    if rs.startswith("venue book"):
        return "venue book stale"
    return rs.split(":")[0].split(" (")[0].strip() or "other"


def shadow_fills(run: dict) -> list[dict]:
    """Shadow fills with their marks, kept only where the app's mark rule counts them."""
    from strategy.live import kpi

    marks: dict[str, dict[str, float]] = defaultdict(dict)
    for r in run["shadow"]:
        if r.get("kind") != "mark":
            continue
        ok = kpi.mark_timely(r["h"], r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s"))
        if ok:
            marks[r["id"]][r["h"]] = r["cents"]
    out = []
    for r in run["shadow"]:
        if r.get("kind") == "shadow_fill":
            out.append({**r, "marks": marks.get(r["sid"], {}), "run": run["run_id"]})
    return out
