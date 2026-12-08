"""W2-7: sizing of the uptime candidates (no code changed).

(a) Requote cooldown (min_requote_ms, 1500 ms, quoter/app.py:1761-1767): cancel-to-replace gaps on
    a side, and how much of each gap the cooldown itself adds. Counterfactual: the gap with a
    cooldown of X ms (X = 250, 500, 1000, 1500), replacing right after the cancel ack (50 ms).
    Seconds are side-seconds; shown against live seconds (all runs).
(b) K3 threshold (kill_nowcast_bp 2.0): K3 trips from the events, with the residual in the event
    text; seconds that a limit of 2.5 or 3.0 bp would have left open (trip length 3 s each).
(c) Widen (fair.py / quoter.py half_spread): nowcast_ok is false when s_e >= 0.5 bp (or a last-3
    residual >= 1 bp). Then h += |delta|/100 x s_e. With h = c0 + c1 x |delta|/100 x sigma x sqrt(tau)
    + widen, the widened share of (h - c0) is s_e / (c1 x sigma_bp x sqrt(tau) + s_e) and does not
    depend on delta. Reported per quoting row (c0 0.5c, c1 1.5, tau 0.19 s from params.py).
Run: uv run python scripts/audit_r8/w2_c_candidates.py
"""

from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict

import w2_c_common as C

C0, C1 = 0.005, 1.5
TAU = 0.15 - 0.01 + 0.05   # our_reaction_p95_s - (competitor + venue taker delay) + tau_floor_s
LIVE = 0.0


def cooldown_gaps(run: dict) -> list[tuple[float, float]]:
    """(gap, cooldown-bound seconds) for each requote/refresh cancel and its re-place on the side."""
    out = []
    ev = sorted([e for e in run["events"] if e.get("kind") in ("placed", "canceled")], key=lambda e: e["t"])
    last_place: dict[str, float] = {}
    pend: dict[str, float] = {}
    for e in ev:
        s = e.get("side")
        if e["kind"] == "canceled":
            if e.get("why") in ("requote", "refresh good-till"):
                pend[s] = e["t"]
        else:
            if s in pend:
                ct = pend.pop(s)
                gap = e["t"] - ct
                if gap < 30:
                    lp = last_place.get(s, -1e18)
                    out.append((gap, max(0.0, min(gap, lp + 1.5 - ct))))
            last_place[s] = e["t"]
    return out


def main() -> None:
    print("(a) requote cooldown sensitivity")
    gaps_all: list[float] = []
    live_all = 0.0
    per_run_cool = defaultdict(float)
    for rid in C.run_ids():
        run = C.load_run(rid)
        live_all += run["report"].get("live_s", 0.0)
        for g, c in cooldown_gaps(run):
            gaps_all.append(g)
            per_run_cool[rid] += c
    n = len(gaps_all)
    print(f"   cancel->replace pairs (requote, refresh) n={n}, gap p50 {statistics.median(gaps_all):.2f} s, "
          f"mean {statistics.mean(gaps_all):.2f} s, total {sum(gaps_all):.0f} side-s")
    base_cool = sum(per_run_cool.values())
    print(f"   cooldown-bound side-seconds at 1500 ms: {base_cool:.0f} s = {100 * base_cool / live_all:.1f}% of live time")
    for x_ms in (1000, 500, 250):
        x = x_ms / 1000.0
        saved = 0.0
        for rid in C.run_ids():
            run = C.load_run(rid)
            ev = sorted([e for e in run["events"] if e.get("kind") in ("placed", "canceled")], key=lambda e: e["t"])
            last_place, pend = {}, {}
            for e in ev:
                s = e.get("side")
                if e["kind"] == "canceled":
                    if e.get("why") in ("requote", "refresh good-till"):
                        pend[s] = e["t"]
                else:
                    if s in pend:
                        ct = pend.pop(s)
                        gap = e["t"] - ct
                        if gap < 30:
                            lp = last_place.get(s, -1e18)
                            c_1500 = max(0.0, min(gap, lp + 1.5 - ct))
                            c_x = max(0.0, min(gap, lp + x - ct))
                            saved += c_1500 - c_x
                    last_place[s] = e["t"]
        print(f"   cooldown {x_ms:>5} ms (vs 1500): side-seconds recovered {saved:.0f} s = {100 * saved / live_all:.1f}% "
              f"of live time, per side (a both-sides gap is two side-seconds)")

    print("\n(b) K3 threshold what-if (trip lengths from the events; each trip = ~3 prints)")
    mags: list[float] = []
    lens: list[float] = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        ev = [e for e in run["events"] if e.get("kind") == "kill_switch" and e.get("name") == "k3_nowcast"]
        on = None
        for e in ev:
            if e.get("state") == "tripped":
                m = re.search(r"residual ([\d.]+) bp", e.get("reason") or "")
                on = (e["t"], float(m.group(1)) if m else None)
            elif e.get("state") == "cleared" and on is not None:
                mags.append(on[1] or 0.0)
                lens.append(e["t"] - on[0])
                on = None
    tot = sum(lens)
    print(f"   trips {len(mags)}, total halted {tot:.0f} s = {100 * tot / live_all:.1f}% of live time; "
          f"residual at trip p50 {statistics.median(mags):.2f} bp, p90 {sorted(mags)[int(0.9 * len(mags))]:.2f}")
    for lim in (2.5, 3.0):
        kept = sum(L for m, L in zip(mags, lens, strict=True) if m < lim)
        print(f"   limit {lim} bp: trips at residual < {lim} bp would not halt: {kept:.0f} s "
              f"= {100 * kept / live_all:.1f}% of live time (trip residuals are the first breach, not all)")

    print("\n(c) widen share of the spread term on quoting rows (implied from logged h, s_e, sigma_bp)")
    shares, widen_c = [], []
    for rid in C.run_ids():
        run = C.load_run(rid)
        for r in run["decisions"]:
            if not r.get("quoting") or r.get("h") is None or r.get("s_e_bp") is None or r.get("sigma_bp") is None:
                continue
            se, sig, h = r["s_e_bp"], r["sigma_bp"], r["h"]
            if h <= 0.01 + 1e-9 or se <= 0:
                continue
            a = C1 * sig * math.sqrt(TAU)
            share = se / (a + se) if se >= 0.5 else 0.0   # only when nowcast_ok is false (s_e >= 0.5)
            shares.append(share)
            widen_c.append((h - C0) * share * 100)
    if shares:
        print(f"   quoting rows with h above the 1-tick floor: n={len(shares)}; widened (s_e>=0.5) share "
              f"{100 * sum(1 for s in shares if s > 0) / len(shares):.1f}%")
        print(f"   widen as % of (h - c0): median {100 * statistics.median(shares):.0f}% (on widened rows "
              f"{100 * statistics.median([s for s in shares if s > 0]):.0f}%)")
        print(f"   implied widen in cents: median {statistics.median(widen_c):.2f}c, p90 {sorted(widen_c)[int(0.9 * len(widen_c))]:.2f}c")
    print("\nCAVEAT: sigma_bp and s_e are logged per decision row; tau 0.19 s from params.py; the widen formula is"
          " from fair.py/quoter.py as read on Dec 8; implied values, not a replay.")


def placement() -> None:
    """(e) Where the live quotes sit: ticks from fair (p_fair) and from the touch, on quoting rows."""
    from_fair, from_touch_b, from_touch_a = [], [], []
    for rid in C.run_ids():
        run = C.load_run(rid)
        for r in run["decisions"]:
            if not r.get("quoting") or not r.get("venue") or r.get("p_fair") is None:
                continue
            v = r["venue"]
            for s, p, q in r["wants"]:
                if s == "bid" and v.get("bid") is not None:
                    from_fair.append((r["p_fair"] - p) / 0.01)
                    from_touch_b.append((v["bid"] - p) / 0.01)
                if s == "ask" and v.get("ask") is not None:
                    from_fair.append((p - r["p_fair"]) / 0.01)
                    from_touch_a.append((p - v["ask"]) / 0.01)
    def q(xs: list[float]) -> str:
        if not xs:
            return "-"
        xs = sorted(xs)
        return f"p10 {xs[len(xs)//10]:.1f}  p50 {xs[len(xs)//2]:.1f}  p90 {xs[9*len(xs)//10]:.1f}"
    print("\n(e) live quote distance, in ticks (1 tick = 1c), quoting rows with a wanted quote")
    print(f"   from fair p (both sides, n={len(from_fair)}): {q(from_fair)}")
    print(f"   behind the same-side touch, bids (n={len(from_touch_b)}): {q(from_touch_b)}")
    print(f"   behind the same-side touch, asks (n={len(from_touch_a)}): {q(from_touch_a)}")
    print("   (positive = behind the touch; a bid at the best bid is 0, one tick inside it is -1)")


if __name__ == "__main__":
    main()
    placement()

