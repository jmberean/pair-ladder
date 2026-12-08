"""W1-c: holdout check of the two live quote filters on fills after the win/loss cutoff.

Read-only. Run: uv run python scripts/audit_r8/w1_c_holdout_kz.py
The win/loss analysis (docs/results/win_loss_analysis_20261208.md) used fills up to
2026-12-08 03:52 UTC (cutoff 1796701920). Fills after it were not used to pick the rules.
Rules (fixed, no fitting): keep a fill only if the index is on its side of K (kz: side *
spot_to_k_bp >= 0), and keep it unless the venue mid moved >= 3c against it in the last 60 s
(trend guard; a missing trend is kept, as the app does). Settlement P&L, held to close.
Window-clustered cluster-t intervals on the lift (kept mean minus all mean).
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import polars as pl
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "audit_r8"))

import w1_c_filters_oos as fo  # noqa: E402
import w1_live_fills as lf  # noqa: E402

from strategy.live import kpi  # noqa: E402

CUT = 1796701920  # 2026-12-08 03:52:00 UTC


def lift_ci(y: np.ndarray, keep: np.ndarray, slugs: np.ndarray):
    ids = {w: i for i, w in enumerate(np.unique(slugs))}
    wid = np.array([ids[w] for w in slugs])
    G = len(ids)
    num_k = np.bincount(wid, weights=y * keep, minlength=G)
    cnt_k = np.bincount(wid, weights=keep.astype(float), minlength=G)
    num_a = np.bincount(wid, weights=y, minlength=G)
    cnt_a = np.bincount(wid, minlength=G).astype(float)
    frac = cnt_k.sum() / cnt_a.sum()
    z = num_k - frac * num_a - (cnt_k - frac * cnt_a) * (num_a.sum() / cnt_a.sum())
    se = np.sqrt(G / (G - 1) * np.sum(z ** 2)) / cnt_a.sum()
    lift = num_k.sum() / cnt_k.sum() - num_a.sum() / cnt_a.sum()
    tc = stats.t.ppf(0.975, G - 1)
    return lift, lift - tc * se, lift + tc * se, G


def main() -> None:
    fills_raw = lf.read_jsonl("fills_*.jsonl")
    events = lf.read_jsonl("events_*.jsonl")
    decisions = lf.read_jsonl("decisions_*.jsonl")
    books, _ = lf.load_books_merged(decisions)
    mk = fo.load_markets()
    up = dict(zip(mk["slug"].to_list(), mk["up"].to_list()))
    for e in events:
        if e.get("kind") in ("window_result", "settled_carryover") and e.get("slug") and e.get("up_won") is not None:
            up.setdefault(e["slug"], bool(e["up_won"]))
    rows = []
    for f in fills_raw:
        if f.get("kind") != "fill" or f.get("exit") or kpi.is_ghost(f) or f["slug"] not in up:
            continue
        s = 1.0 if f["side"] == "bid" else -1.0
        price = float(f["price"])
        tr = lf.trend_60s(books, f["slug"], float(f["t"]))
        kz = f.get("spot_to_k_bp")
        rows.append({"run": f["run"], "t": float(f["t"]), "slug": f["slug"],
                     "y": s * (up[f["slug"]] - price) * 100,
                     "trend_w": None if tr is None else s * tr * 100,
                     "kz_w": None if kz is None else s * float(kz)})
    df = pl.DataFrame(rows)
    for label, sub in (("before cutoff (used to pick the rules)", df.filter(pl.col("t") <= CUT)),
                       ("AFTER cutoff (holdout)", df.filter(pl.col("t") > CUT))):
        print(f"\n{label}: fills {sub.height}, windows {sub['slug'].n_unique()}, runs {sub['run'].n_unique()}")
        y = sub["y"].to_numpy()
        slugs = sub["slug"].to_numpy()
        keep_kz = (sub["kz_w"] >= 0).fill_null(True).to_numpy()
        keep_tr = (sub["trend_w"] > -3.0).fill_null(True).to_numpy()
        for name, keep in (("index on our side of K", keep_kz), ("trend guard 3c/60s", keep_tr)):
            lift, lo, hi, G = lift_ci(y, keep, slugs)
            print(f"  {name:<24} skip {100*(1-keep.mean()):5.1f}%  kept {y[keep].mean():+6.2f}c  "
                  f"skipped {y[~keep].mean():+6.2f}c  lift {lift:+6.2f} [{lo:+6.2f}, {hi:+6.2f}] G={G}")


if __name__ == "__main__":
    main()
