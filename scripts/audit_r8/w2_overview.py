"""W2 Audit: Overview of all live runs, parameter regimes, and quoting uptime."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"
RUNS_DIR = ROOT / "data" / "live_us" / "runs" / "live"


def load_manifests() -> list[dict]:
    out = []
    for p in sorted(LIVE_DIR.glob("manifest_*.json")):
        m = json.loads(p.read_text(encoding="utf-8"))
        run_id = p.stem.removeprefix("manifest_")
        sp = LIVE_DIR / f"summary_{run_id}.json"
        s = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else None
        rp = RUNS_DIR / run_id / "report.json"
        r = json.loads(rp.read_text(encoding="utf-8")) if rp.exists() else None
        out.append({"run_id": run_id, "manifest": m, "summary": s, "report": r})
    return out


def main() -> None:
    runs = load_manifests()
    print(f"Total manifests in {LIVE_DIR}: {len(runs)}")
    key_params = [
        "asset", "horizon", "theta", "chase_touch", "c0", "c1", "inv_gamma",
        "min_abs_moneyness", "max_abs_moneyness", "band_hysteresis",
        "min_requote_ms", "force_reconcile_min_s", "vol_model", "use_kalman_nowcast",
        "kill_nowcast_bp", "s_e_max_bp", "nowcast_resid_bp", "late_window_s",
        "gtd_s", "gtd_refresh_s", "trend_guard_c", "ab",
    ]
    prev_p = None
    for item in runs:
        rid = item["run_id"]
        m = item["manifest"]
        s = item["summary"]
        r = item["report"]
        p = m.get("params", {})
        diffs = {}
        if prev_p is not None:
            for k in sorted(set(p) | set(prev_p)):
                if p.get(k) != prev_p.get(k):
                    diffs[k] = (prev_p.get(k), p.get(k))
        prev_p = p

        exit_why = s.get("exit_reason") if s else "NO_SUMMARY"
        quote_s = r.get("quote_s") if r else (s.get("quote_s") if s else None)
        live_s = r.get("live_s") if r else (s.get("live_s") if s else None)
        uptime = (quote_s / live_s) if (quote_s is not None and live_s) else None
        fills_n = len(r.get("fills", [])) if r else None
        if r and "fills_n" in r:
            fills_n = r["fills_n"]
        # Check report.json keys
        wins_n = r.get("windows_settled") if r else None
        if r and "kpis" in r:
            pass
        print(f"\n=== {rid} ===")
        print(f"  start={m.get('start_iso', m.get('t_start'))}  exit={exit_why}")
        print(f"  live_s={live_s}  quote_s={quote_s}  uptime={f'{uptime:.3f}' if uptime is not None else '-'}")
        if r:
            print(f"  report keys: {sorted(r.keys())[:15]}...")
            print(f"  attempts={r.get('attempts')} placed={r.get('placed')} fills={r.get('fills')} contracts={r.get('contracts')} windows_quoted={r.get('windows_quoted')} windows_settled={r.get('windows_settled')}")
            tbr = r.get("time_by_reason")
            if tbr:
                print(f"  time_by_reason: {tbr}")
        if diffs:
            print(f"  param diffs vs prev: {diffs}")
        else:
            subset = {k: p.get(k) for k in key_params}
            print(f"  initial params: {subset}")


if __name__ == "__main__":
    main()
