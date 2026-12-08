"""W2-1: seconds not quoting, by reason, across all collected live runs.

Reconstructs time per reason from decision rows (each row holds until the next, capped at 5 s)
and checks it against the app's own report.json (no_quote_s, quote_s). Pooled shares carry
window-clustered cluster-t intervals (kpi.ratio_ci; cluster = window slug).
Run: uv run python scripts/audit_r8/w2_c_uptime_by_reason.py
"""

from __future__ import annotations

from collections import defaultdict

import w2_c_common as C
from strategy.live import kpi


def main() -> None:
    pooled: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))  # reason -> slug -> s
    tot_by_slug: dict[str, float] = defaultdict(float)
    arm_secs: dict[tuple, float] = defaultdict(float)
    keys_seen: set[str] = set()
    for rid in C.run_ids():
        run = C.load_run(rid)
        rep = run["report"]
        ivs = C.decision_intervals(run["decisions"])
        rec: dict[str, float] = defaultdict(float)
        for r in ivs:
            k = C.reason_key(r)
            keys_seen.add(k)
            rec[k] += r["dt"]
            pooled[k][r["slug"]] += r["dt"]
            tot_by_slug[r["slug"]] += r["dt"]
            arm_secs[(r.get("ab_arm"), k == "quoting")] += r["dt"]
        q_rec = rec.get("quoting", 0.0)
        rep_nq = rep.get("no_quote_s", {})
        print(f"{rid}  live {rep.get('live_s', 0):7.1f}s  quote app {rep.get('quote_s', 0):7.1f}s  "
              f"reconstructed {q_rec:7.1f}s  uptime app {rep.get('uptime') or 0:.3f}  "
              f"fills {rep.get('fills_n')}  windows {rep.get('windows_settled', rep.get('windows'))}")
        diffs = {k: round(rep_nq.get(k, 0.0) - rec.get(k, 0.0), 1) for k in set(rep_nq) | set(rec)
                 if k != "quoting" and abs(rep_nq.get(k, 0.0) - rec.get(k, 0.0)) > 1.0}
        if diffs:
            print(f"    app vs reconstruction differ by more than 1 s: {diffs}")

    total_live = sum(tot_by_slug.values())
    n_win = len(tot_by_slug)
    print(f"\nPOOLED over {len(C.run_ids())} runs: {total_live:.0f} s live, {n_win} windows (clusters)")
    print(f"{'reason':<40} {'seconds':>9} {'share':>7} {'share 95% cluster-t':>24} {'windows':>8}")
    order = sorted(pooled, key=lambda k: -sum(pooled[k].values()))
    for k in order:
        rows = [(s, pooled[k].get(s, 0.0), tot_by_slug[s]) for s in tot_by_slug]
        ci = kpi.ratio_ci(rows)
        secs = sum(pooled[k].values())
        nw = sum(1 for s in pooled[k] if pooled[k][s] > 0)
        lo, hi = ci["lo"], ci["hi"]
        ci_s = "-" if lo is None else f"[{100*lo:5.1f}, {100*hi:5.1f}]%"
        print(f"{k:<40} {secs:9.1f} {100*secs/total_live:6.1f}% {ci_s:>24} {nw:8d}")
    up = kpi.ratio_ci([(s, pooled["quoting"].get(s, 0.0), tot_by_slug[s]) for s in tot_by_slug])
    print(f"\nPOOLED uptime {100*up['value']:.1f}% (cluster-t 95% [{100*up['lo']:.1f}, {100*up['hi']:.1f}], "
          f"{up['n_clusters']} windows, descriptive={up['descriptive']})")
    print("\nBy A/B arm (decision rows; arm B = trend guard on odd windows):")
    for arm in sorted({a for a, _ in arm_secs}, key=str):
        q = arm_secs.get((arm, True), 0.0)
        nq = arm_secs.get((arm, False), 0.0)
        print(f"  arm {arm}: quoting {q:.0f} s of {q + nq:.0f} s = {100 * q / max(q + nq, 1e-9):.1f}%")
    print("\nReasons seen (all runs):", sorted(keys_seen))


if __name__ == "__main__":
    main()
