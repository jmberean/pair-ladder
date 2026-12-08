"""W3.4 (own check): K handling when the app starts mid-window (k_ours null).

Reads only data/live_us/live/ logs (no keyed calls, no code edits):
  1. raw venue GET /v1/market/slug responses: is priceToBeat stable across polls per slug?
  2. kpi_*.jsonl window records and events_*.jsonl 'k' events: k_ours vs venue K, per window.
  3. decisions_*.jsonl: which windows reach quoting with k_ours null, and how far into the
     window the run first decided (mid-window start).
  4. close_ours (app.py:2889 uses mean_prints(end)) vs the next window's venue K, whose grid
     ends at end - 1 (fair.py, E5). Reported as a window-clustered mean.

Intervals: window-clustered cluster-t (census/stats.py:cluster_t_ratio), one cluster per window.
"""

from __future__ import annotations

import glob
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from census.stats import cluster_t_ratio  # noqa: E402

LIVE = ROOT / "data" / "live_us" / "live"


def jsonl(pattern: str):
    for path in sorted(glob.glob(str(pattern))):
        with open(path) as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)


def fmt_ci(vals: list[float]) -> str:
    if len(vals) < 2:
        return f"n={len(vals)} (too few)"
    a = np.asarray(vals, float)
    m, lo, hi, _ = cluster_t_ratio(a, np.ones(a.size))
    return f"mean={m:+.3f} [{lo:+.3f}, {hi:+.3f}] (n_win={a.size}, sd={a.std(ddof=1):.3f})"


def part1_price_to_beat_stability() -> None:
    print("=== 1. priceToBeat per slug across raw venue polls ===")
    seen: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in jsonl(LIVE / "raw" / "venue_*.jsonl"):
        path = r.get("path") or ""
        if not path.startswith("/v1/market/slug/") or r.get("status") != 200:
            continue
        slug = path.rsplit("/", 1)[-1]
        try:
            body = json.loads(r["resp"])
        except (TypeError, json.JSONDecodeError):
            continue
        atp = (body.get("market") or {}).get("assetPriceTerms") or {}
        ptb = atp.get("priceToBeat")
        if isinstance(ptb, dict):
            ptb = ptb.get("value")
        if ptb is None:
            continue
        seen[slug].append((float(r["t"]), float(ptb)))
    n_slugs = len(seen)
    changed = {s: v for s, v in seen.items() if len({round(x[1], 6) for x in v}) > 1}
    polls = sum(len(v) for v in seen.values())
    print(f"slugs with a priceToBeat in raw venue logs: {n_slugs} ({polls} polls)")
    print(f"slugs whose priceToBeat changed between polls: {len(changed)}")
    for s, v in list(changed.items())[:10]:
        vals = sorted({round(x[1], 2) for x in v})
        print(f"  {s}: distinct={vals[:5]} polls={len(v)}")


def part2_k_vs_ours() -> dict[tuple[str, str], dict]:
    print("\n=== 2. k_ours (our proxy, 60 prints ending start-1) vs venue K ===")
    wins: dict[tuple[str, str], dict] = {}
    for r in jsonl(LIVE / "kpi_*.jsonl"):
        if r.get("kind") == "window":
            wins[(r["run"], r["slug"])] = {
                "start": r.get("start"), "end": r.get("end"), "k": r.get("k"),
                "k_ours": r.get("k_ours"), "close_ours": r.get("close_ours"),
                "up_won": r.get("up_won"), "quote_s": r.get("quote_s", 0.0),
                "fills": r.get("fills", 0),
            }
    first_t: dict[tuple[str, str], float] = {}
    for r in jsonl(LIVE / "decisions_*.jsonl"):
        if r.get("kind") == "decision":
            key = (r["run"], r["slug"])
            if key not in first_t or r["t"] < first_t[key]:
                first_t[key] = r["t"]
    for key, w in wins.items():
        w["first_decision_after_start_s"] = (
            None if key not in first_t or w["start"] is None else round(first_t[key] - w["start"], 1)
        )
    have = [(k, w) for k, w in wins.items() if w["k"] is not None and w["k_ours"] is not None]
    null = [(k, w) for k, w in wins.items() if w["k"] is not None and w["k_ours"] is None]
    print(f"windows in kpi: {len(wins)}; with venue K: {sum(1 for w in wins.values() if w['k'] is not None)}")
    print(f"  k_ours present: {len(have)}   k_ours null: {len(null)}")
    diffs = [(w["k_ours"] - w["k"]) / w["k"] * 1e4 for _, w in have]
    print(f"  (k_ours - K)/K in bp, present windows: {fmt_ci(diffs)}")
    print(f"  max |diff| = {max(abs(d) for d in diffs):.3f} bp; windows with |diff| > k_match_bp (1.0): "
          f"{sum(abs(d) > 1.0 for d in diffs)}")
    print("  null windows: first decision seconds after window start:")
    for k, w in sorted(null, key=lambda x: x[0][1]):
        print(f"    {k[0]} {k[1]} first_dec_after_start_s={w['first_decision_after_start_s']} "
              f"quote_s={w['quote_s']:.1f} fills={w['fills']}")
    fd_have = [w["first_decision_after_start_s"] for _, w in have
               if w["first_decision_after_start_s"] is not None]
    print(f"  present windows: first decision after start s, median={np.median(fd_have):.1f}"
          if fd_have else "  present windows: none")
    return wins


def part3_quoting_while_null(wins: dict) -> None:
    print("\n=== 3. decisions with venue K and k_ours null (app.py:1566-1567 check skipped) ===")
    per_win: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for r in jsonl(LIVE / "decisions_*.jsonl"):
        if r.get("kind") != "decision" or r.get("k") is None or r.get("k_ours") is not None:
            continue
        key = (r["run"], r["slug"])
        per_win[key][0] += 1
        if r.get("quoting"):
            per_win[key][1] += 1
        if r.get("wants"):
            per_win[key][2] += 1
    tot = sum(v[0] for v in per_win.values())
    q = sum(v[1] for v in per_win.values())
    wq = sum(v[2] for v in per_win.values())
    n_q_win = sum(1 for v in per_win.values() if v[1] > 0)
    print(f"decisions with K set and k_ours null: {tot} in {len(per_win)} windows; "
          f"quoting=True on {q} decisions across {n_q_win} windows; decisions with wants: {wq}")
    for key, v in sorted(per_win.items(), key=lambda x: x[0][1]):
        if v[1] > 0:
            print(f"  {key[0]} {key[1]}: decisions={v[0]} quoting={v[1]} wants={v[2]}")


def part4_close_ours(wins: dict) -> None:
    print("\n=== 4. close_ours (mean_prints(end), app.py:2889) vs next window's venue K ===")
    k_by_start: dict[float, float] = {}
    for (_, _), w in wins.items():
        if w["k"] is not None and w["start"] is not None:
            k_by_start[float(w["start"])] = float(w["k"])
    errs = []
    for (run, slug), w in wins.items():
        if w["close_ours"] is None or w["end"] is None:
            continue
        nk = k_by_start.get(float(w["end"]))
        if nk is None:
            continue
        errs.append((run, slug, (w["close_ours"] - nk) / nk * 1e4))
    if errs:
        print(f"(close_ours - next K)/K in bp: {fmt_ci([e for _, _, e in errs])}")
        print("  (the next window's K is the mean of the 60 prints ending at its start - 1 = this "
              "window's end - 1, so the correct close is mean_prints(end - 1))")
    else:
        print("no matched pairs")


def part5_disk_bias(wins: dict) -> None:
    """Bias of the recorded proxy's 60-print averages against the venue K, at the three grid
    points that matter: start-1 (K itself), end-1 (the close grid, E5) and end (what app.py
    computes as close_ours). Uses data/index/btc-usd/brti_proxy_ws (same algorithm as the live
    feed; the live k_ours values are reported in part 2)."""
    import polars as pl
    print("\n=== 5. proxy 60-print averages vs venue K on the recorded proxy (brti_proxy_ws) ===")
    files = sorted(glob.glob(str(ROOT / "data/index/btc-usd/brti_proxy_ws/**/*.parquet"), recursive=True))
    df = (pl.concat([pl.read_parquet(f, columns=["calc_ms", "value"]) for f in files])
          .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null())
          .select((pl.col("calc_ms") // 1000).alias("s"), "value").unique("s").sort("s"))
    px = dict(zip(df["s"].to_list(), df["value"].to_list(), strict=True))

    def avg(last: int) -> float | None:
        vals = [px.get(last - i) for i in range(60)]
        return None if any(v is None for v in vals) else sum(vals) / 60.0

    k_by_start = {float(w["start"]): float(w["k"]) for w in wins.values()
                  if w["k"] is not None and w["start"] is not None}
    rows = {"start-1 vs K": [], "end-1 vs K_next": [], "end vs K_next": []}
    drift = []
    for (run, slug), w in wins.items():
        if w["k"] is None or w["start"] is None:
            continue
        ws, we = int(w["start"]), int(w["end"])
        k = float(w["k"])
        a0 = avg(ws - 1)
        if a0 is not None:
            rows["start-1 vs K"].append((run, slug, (a0 - k) / k * 1e4))
        kn = k_by_start.get(float(we))
        if kn is None:
            continue
        a_e1, a_e = avg(we - 1), avg(we)
        if a_e1 is not None:
            rows["end-1 vs K_next"].append((run, slug, (a_e1 - kn) / kn * 1e4))
        if a_e is not None:
            rows["end vs K_next"].append((run, slug, (a_e - kn) / kn * 1e4))
        if a_e1 is not None and a_e is not None:
            drift.append((run, slug, (a_e - a_e1) / a_e1 * 1e4))
    for label, lst in rows.items():
        if lst:
            print(f"  {label:18s}: {fmt_ci([x[2] for x in lst])}")
    if drift:
        print(f"  mean price drift term (end - (end-1)) in bp: {fmt_ci([x[2] for x in drift])}")
    print("  if the end-1 bias matches the start-1 bias, the close grid is not biased and the "
          "end-vs-end-1 gap is the off-by-one drift")


def main() -> None:
    part1_price_to_beat_stability()
    wins = part2_k_vs_ours()
    part3_quoting_while_null(wins)
    part4_close_ours(wins)
    part5_disk_bias(wins)


if __name__ == "__main__":
    main()
