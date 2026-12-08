"""W1-c: tail-taker break-even with the 0.11 fee, and live A/B power.

Read-only. Run: uv run python scripts/audit_r8/w1_c_power_tail.py
1. Break-even win rate for a 1-contract taker at price p: WR* = p + fee(p) (ledger/fees.py,
   per order, banker's rounding). Binomial probability of the observed all-win record at WR*.
   Inputs are the fills in scripts/audit_r8/w1_tail_taker.py (Stage B, net-of-fee primary,
   26 fills, 0.949 mean price, 1c fee on 0.93 to 0.95) and its Stage A bins (0.11 fee).
2. Window-level dispersion of our settled c per contract (live, 39 windows), and the
   number of windows for a two-arm A/B (odd/even windows, as the app does) to detect d c.
   n_total = 4 (z_{1-a/2} + z_{power})^2 sd^2 / d^2 (two arms of n/2 windows each), where sd is
   the per-contract sd of the window residual (num_w - theta den_w) / mean(den).
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "audit_r8"))

import w1_c_filters_oos as fo  # noqa: E402

from ledger.fees import us_taker_fee  # noqa: E402
from strategy.live import kpi  # noqa: E402


def fee_c(p: float) -> float:
    return float(us_taker_fee("0.11", 1, f"{p:.4f}")) * 100


def tail_breakeven() -> None:
    print("=== 1. TAIL TAKER BREAK-EVEN, 1 contract, fee theta 0.11 ===")
    for p in (0.93, 0.94, 0.945, 0.95, 0.955, 0.96, 0.97, 0.98, 0.99, 0.995):
        f = fee_c(p)
        print(f"  price {p:.3f}: fee {f:4.2f}c  break-even win rate {p*100+f:6.2f}%")
    # Stage B primary: 26 fills, mean price 0.949, mean fee 0.69c (18 fills at 1c, 8 at 0)
    mean_px, mean_fee, n = 0.949, 0.0069, 26
    wr_be = mean_px + mean_fee
    p_all_win = wr_be ** n
    lo = stats.beta.ppf(0.025, n, 1)  # Clopper-Pearson lower bound for 26 of 26
    print(f"\n  Stage B primary (26 fills, 26 wins): break-even win rate {wr_be*100:.2f}%.")
    print(f"  P(26 of 26 wins | win rate = break-even) = {p_all_win:.3f}: the record cannot separate +4c from zero.")
    print(f"  Clopper-Pearson 95% lower bound on the win rate: {lo*100:.1f}%; EV at the bound: "
          f"{(lo - wr_be)*100:+.1f}c per contract.")
    # Stage A conservative bins (w1_tail_taker output, 0.11 fee): win rate vs cap+fee
    print("\n  Stage A bins (Venn-Abers conservative, 0.11 fee): EV at the observed win rate minus cap+fee")
    bins = [("[0.930,0.952)", 0.9375, 0.9204, 0.9416, 0.940, 0.0100),
            ("[0.952,0.970)", 0.9673, 0.9550, 0.9634, 0.961, 0.0000),
            ("[0.970,0.990)", 0.9839, 0.9767, 0.9781, 0.980, 0.0000),
            ("[0.990,0.995)", 0.9976, 0.9930, 0.9927, 0.990, 0.0000),
            ("[0.995,1.000]", 0.9981, 0.9958, 0.9984, 0.990, 0.0000)]
    print(f"  {'bin':<14} {'WR obs':>7} {'CP low':>7} {'price':>6} {'fee c':>6} {'EV obs c':>9} {'EV at CP low c':>15}")
    for name, wr, cpl, _, px, fee in bins:
        ev = (wr - px - fee) * 100
        ev_lo = (cpl - px - fee) * 100
        print(f"  {name:<14} {wr*100:>6.2f}% {cpl*100:>6.2f}% {px:>6.3f} {fee*100:>6.2f} {ev:>+8.2f}c {ev_lo:>+14.2f}c")


def ab_power() -> None:
    print("\n=== 2. LIVE A/B POWER (window = unit) ===")
    mk = fo.load_markets()
    up = dict(zip(mk["slug"].to_list(), mk["up"].to_list()))
    import glob
    import json
    LIVE = ROOT / "data" / "live_us" / "live"
    ev_up = {}
    for f in glob.glob(str(LIVE / "events_*.jsonl")):
        for line in open(f, encoding="utf-8"):
            e = json.loads(line) if line.strip() else {}
            if e.get("kind") in ("window_result", "settled_carryover") and e.get("slug") and e.get("up_won") is not None:
                ev_up.setdefault(e["slug"], bool(e["up_won"]))
    for k, v in ev_up.items():
        up.setdefault(k, v)
    fills = []
    for f in glob.glob(str(LIVE / "fills_*.jsonl")):
        for line in open(f, encoding="utf-8"):
            r = json.loads(line) if line.strip() else {}
            if r.get("kind") == "fill" and not r.get("exit") and not kpi.is_ghost(r) and r.get("slug") in up:
                fills.append(r)
    per_w = {}
    for r in fills:
        s = 1.0 if r["side"] == "bid" else -1.0
        v = s * (up[r["slug"]] - float(r["price"])) * 100 * float(r["qty"])
        a = per_w.setdefault(r["slug"], [0.0, 0.0])
        a[0] += v
        a[1] += float(r["qty"])
    num = np.array([a[0] for a in per_w.values()])  # c per window
    den = np.array([a[1] for a in per_w.values()])  # contracts per window
    G = len(num)
    theta = num.sum() / den.sum()
    # Ratio estimator (census.stats.cluster_t_ratio linearisation): residual per window
    # z_w = num_w - theta den_w; the per-contract sd that governs a difference of arm ratios.
    sd_eff = math.sqrt(np.sum((num - theta * den) ** 2) / (G - 1)) / den.mean()
    print(f"  windows with settled maker fills: {G}; contracts per window {den.mean():.1f} "
          f"(min {den.min():.0f}, max {den.max():.0f}); fills contracts {den.sum():.0f}")
    print(f"  pooled c per contract {theta:+.2f}; per-window total pnl sd {num.std(ddof=1):.1f}c; "
          f"effective per-contract sd (ratio residual) {sd_eff:.2f}c")
    z = stats.norm.ppf(0.975) + stats.norm.ppf(0.8)
    print("  two-arm A/B (odd/even windows), 5% two-sided, 80% power: total windows = 4 z^2 sd^2 / d^2")
    for d in (1.0, 2.0, 3.0, 4.0, 6.0, 9.0):
        n_tot = 4 * z ** 2 * sd_eff ** 2 / d ** 2
        print(f"    effect {d:4.1f} c/contract: {math.ceil(n_tot):5d} windows total ({math.ceil(n_tot/2)} per arm)")
    print("")


def markout5_power() -> None:
    """Same power calc with the 5 s markout as the per-fill readout (kpi-valid marks)."""
    import glob
    import json
    LIVE = ROOT / "data" / "live_us" / "live"
    marks: dict = {}
    fills = []
    for f in glob.glob(str(LIVE / "fills_*.jsonl")):
        for line in open(f, encoding="utf-8"):
            r = json.loads(line) if line.strip() else {}
            if r.get("kind") == "mark" and kpi.mark_timely(r["h"], r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s")):
                marks.setdefault(r["id"], {})[r["h"]] = float(r["cents"])
            elif r.get("kind") == "fill" and not r.get("exit") and not kpi.is_ghost(r):
                fills.append(r)
    per = {}
    for r in fills:
        m5 = marks.get(r["fid"], {}).get("5")
        if m5 is None:
            continue
        a = per.setdefault(r["slug"], [0.0, 0.0])
        a[0] += float(r["qty"]) * m5
        a[1] += float(r["qty"])
    num = np.array([a[0] for a in per.values()])
    den = np.array([a[1] for a in per.values()])
    G = len(num)
    theta = num.sum() / den.sum()
    sd_eff = math.sqrt(np.sum((num - theta * den) ** 2) / (G - 1)) / den.mean()
    print("\n=== 3. A/B POWER IF THE READOUT IS THE 5 s MARKOUT ===")
    print(f"  windows {G}, contracts {den.sum():.0f}; pooled 5 s {theta:+.2f}c; effective per-contract sd {sd_eff:.2f}c")
    z = stats.norm.ppf(0.975) + stats.norm.ppf(0.8)
    for d in (1.0, 1.5, 2.0, 3.0):
        print(f"    effect {d:3.1f} c/contract: {math.ceil(4 * z ** 2 * sd_eff ** 2 / d ** 2):4d} windows total")


if __name__ == "__main__":
    tail_breakeven()
    ab_power()
    markout5_power()
