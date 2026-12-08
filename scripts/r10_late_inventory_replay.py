"""What the late terminal-sd budget would have removed from the live BTC 5m fills.

Read-only on <fills-dir>/fills_*.jsonl. Windows are (run, slug). Each window is replayed in
time order tracking inventory q. A fill is BLOCKED when it adds to |q| and
|q_after| x sqrt(p(1 - p)) >= v_max_eff(left) x (1 - 0.03), with p the fill's mid (fallback
p_fair) and left its t_to_close; a blocked fill is dropped and q is unchanged. Window P&L is
cash + q_final x outcome, with the outcome (0 or 1, Up price) read from the settle mark:
round(price + sgn x cents / 100), sgn +1 for a bid and -1 for an ask. Fees are ignored.

LIMITATION: this drops fills. It cannot replay the stronger inventory skew (gamma x mult) or
the fills a different quote would have got, so it understates the full rule's effect on
inventory and ignores any adverse selection the changed quotes would add.

uv run python scripts/r10_late_inventory_replay.py \
    [--fills-dir data/live_us/live] [--json PATH]
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import random
import statistics
from collections import defaultdict

from strategy.live.params import LiveParams
from strategy.live.quoter import v_max_eff

MARGIN = 1.0 - 0.03            # LIMIT_PLACE_MARGIN: a new quote must clear the limit by 3%
CONFIG = (180.0, 0.6, 1.5)
GRID_START = (120.0, 180.0, 240.0)
GRID_FLOOR = (0.5, 0.6, 0.8)
STOP_S = 60.0                  # [live] stop_quoting_s (config/live_us.toml, since Dec 8)
# budget at the ramp start; 5 = v_max_usd, the linear-from-v_max form that blocked almost nothing
GRID_VSTART = (5.0, 2.0, 1.5, 1.2)
SEED = 20261208


def load(fills_dir: str) -> dict[tuple[str, str], list[dict]]:
    fills: dict[str, dict] = {}
    settle: dict[str, float] = {}
    for path in sorted(glob.glob(os.path.join(fills_dir, "fills_*.jsonl"))):
        with open(path) as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("kind") == "fill":
                    if r.get("exit") or r.get("ghost") or "btc-updown-5m" not in r.get("slug", ""):
                        continue
                    fills[r["fid"]] = r
                elif r.get("kind") == "mark" and str(r.get("h")) == "settle":
                    if r.get("cents") is not None:
                        settle[r["id"]] = float(r["cents"])
    windows: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for fid, r in fills.items():
        if fid not in settle:
            continue
        sgn = 1.0 if r["side"] == "bid" else -1.0
        r = {**r, "settle_c": settle[fid],
             "outcome": float(round(r["price"] + sgn * settle[fid] / 100.0))}
        windows[(r["run"], r["slug"])].append(r)
    for k in list(windows):
        rows = [r for r in windows[k] if (r.get("t_to_close") or 0.0) >= STOP_S]
        rows.sort(key=lambda r: r["t"])
        if rows:
            windows[k] = rows
        else:
            del windows[k]
    return windows


def replay(rows: list[dict], params: LiveParams | None) -> tuple[float, int, list[dict]]:
    """Window P&L with the rule (None: baseline), the number blocked and the blocked rows."""
    q = cash = 0.0
    out = None
    blocked: list[dict] = []
    for r in rows:
        sgn = 1.0 if r["side"] == "bid" else -1.0
        q_after = q + sgn * r["qty"]
        if params is not None and abs(q_after) > abs(q) + 1e-9:
            p = r.get("mid") if r.get("mid") is not None else r.get("p_fair")
            left = r.get("t_to_close")
            if p is not None and left is not None:
                sd = abs(q_after) * math.sqrt(max(p * (1 - p), 0.0))
                if sd >= v_max_eff(params, left) * MARGIN:
                    blocked.append(r)
                    continue
        q = q_after
        cash -= sgn * r["qty"] * r["price"]
        out = r["outcome"]
    final = cash + (q * out if out is not None else 0.0)
    return final, len(blocked), blocked


def boot_ci(diffs: list[float], n: int = 4000) -> tuple[float, float]:
    rng = random.Random(SEED)
    g = len(diffs)
    means = sorted(sum(diffs[rng.randrange(g)] for _ in range(g)) / g for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def p_touch(mean: float, sd: float, n: int = 24, floor: float = -3.0, sims: int = 20000) -> float:
    rng = random.Random(SEED)
    hit = 0
    for _ in range(sims):
        cum = 0.0
        for _ in range(n):
            cum += rng.gauss(mean, sd)
            if cum <= floor:
                hit += 1
                break
    return hit / sims


def run_rule(windows, start: float, floor: float, v_start: float) -> dict:
    params = LiveParams(stop_quoting_s=STOP_S, late_inv_start_s=start, late_v_floor_usd=floor,
                        late_v_start_usd=v_start)
    keys = sorted(windows)
    base = [replay(windows[k], None)[0] for k in keys]
    res = [replay(windows[k], params) for k in keys]
    rule = [x[0] for x in res]
    blocked = [r for x in res for r in x[2]]
    diffs = [b - a for a, b in zip(base, rule, strict=True)]
    lo, hi = boot_ci(diffs)
    sd_b = statistics.stdev(base) if len(base) > 1 else 0.0
    sd_r = statistics.stdev(rule) if len(rule) > 1 else 0.0
    return {
        "start_s": start, "floor_usd": floor, "v_start_usd": v_start, "n_windows": len(keys),
        "blocked_fills": len(blocked),
        "blocked_settle_c": (statistics.mean(
            r["settle_c"] for r in blocked) if blocked else None),
        "base_total": sum(base), "rule_total": sum(rule),
        "base_mean": statistics.mean(base), "rule_mean": statistics.mean(rule),
        "base_sd": sd_b, "rule_sd": sd_r,
        "diff_mean": statistics.mean(diffs), "diff_ci95": [lo, hi],
        "p_touch_base": p_touch(statistics.mean(base), sd_b),
        "p_touch_rule": p_touch(statistics.mean(rule), sd_r),
    }


def fmt(r: dict, mark: str = " ") -> str:
    bs = r["blocked_settle_c"]
    return (f"{mark} start {r['start_s']:4.0f} vstart {r['v_start_usd']:.1f} "
            f"floor {r['floor_usd']:.2f} | W {r['n_windows']:3d} "
            f"blocked {r['blocked_fills']:3d} settle "
            f"{'  n/a ' if bs is None else f'{bs:+6.2f}c'} | total ${r['base_total']:+7.2f} -> "
            f"${r['rule_total']:+7.2f} | mean ${r['base_mean']:+.4f} -> ${r['rule_mean']:+.4f}"
            f" sd {r['base_sd']:.3f} -> {r['rule_sd']:.3f} | diff ${r['diff_mean']:+.4f} "
            f"[{r['diff_ci95'][0]:+.4f}, {r['diff_ci95'][1]:+.4f}] | P(24w touches -$3) "
            f"{r['p_touch_base']:.1%} -> {r['p_touch_rule']:.1%}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fills-dir", default="data/live_us/live")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    windows = load(args.fills_dir)
    n_fills = sum(len(v) for v in windows.values())
    print(f"{n_fills} live BTC 5m maker fills with a settle mark in {len(windows)} windows "
          f"({args.fills_dir})")
    print("LIMITATION: drops fills only; it cannot replay the stronger skew or the fills a "
          "different quote would have got.")
    rows = []
    for start in GRID_START:
        for v_start in GRID_VSTART:
            for floor in GRID_FLOOR:
                r = run_rule(windows, start, floor, v_start)
                rows.append(r)
                print(fmt(r, "*" if (start, floor, v_start) == CONFIG else " "))
    print(f"* = the config values {CONFIG} (start s, floor $, start budget $). Baseline is the "
          f"same fills with no rule; fills under the {STOP_S:g} s stop are dropped from both.")
    if args.json:
        with open(args.json, "w") as fh:
            json.dump({"fills_dir": args.fills_dir, "rows": rows}, fh, indent=2)


if __name__ == "__main__":
    main()
