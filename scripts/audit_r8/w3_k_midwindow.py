"""W3.4: K handling when app starts mid-window (k_ours null) and close_ours off-by-1.

Inspects all live runs in data/live_us/live/:
  - events_*.jsonl ("window", "k" events)
  - summary_*.json ("windows" array: k, k_ours, k_err_bp, close_ours, up_won)
  - decisions_*.jsonl (when k is set vs k_ours is null -> K mismatch guard bypassed)
  - brti_proxy_ws on disk: can k_ours be reconstructed causally for mid-window starts?
"""

from __future__ import annotations

import glob
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_proxy_1s_map() -> dict[int, float]:
    files = sorted(glob.glob("data/index/btc-usd/brti_proxy_ws/**/*.parquet", recursive=True))
    df = (
        pl.scan_parquet(files)
        .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null())
        .select((pl.col("calc_ms") // 1000).alias("s"), "value")
        .unique("s")
        .sort("s")
        .collect()
    )
    return dict(zip(df["s"].to_numpy().tolist(), df["value"].to_numpy().tolist(), strict=True))


def main() -> None:
    proxy_1s = load_proxy_1s_map()
    print(f"Loaded {len(proxy_1s)} 1s prints from data/index/btc-usd/brti_proxy_ws")

    # 1. Inspect summary_*.json windows across all live runs
    print("\n=== 1. LIVE RUN SUMMARIES: k vs k_ours & close_ours ===")
    n_tot_win = 0
    n_k_present = 0
    n_k_ours_present = 0
    n_k_ours_null_midstart = 0
    close_err_current = []
    close_err_fixed = []

    k_events_all = []
    for path in sorted(glob.glob("data/live_us/live/events_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "k":
                    k_events_all.append(r)

    k_by_slug = {r["slug"]: float(r["k"]) for r in k_events_all if r.get("k") is not None}

    kpi_windows = []
    for kpath in sorted(glob.glob("data/live_us/live/kpi_*.jsonl")):
        with open(kpath) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "window":
                    kpi_windows.append(r)

    for w in kpi_windows:
        run_id = w["run"]
        n_tot_win += 1
        slug = w["slug"]
        ws = w.get("start")
        we = w.get("end")
        k = w.get("k")
        ko = w.get("k_ours")
        if k is not None:
            n_k_present += 1
        if ko is not None:
            n_k_ours_present += 1
        elif k is not None:
            n_k_ours_null_midstart += 1

        recon_k = None
        if ws is not None:
            vals = [proxy_1s.get(int(ws) - 1 - i) for i in range(60)]
            if all(v is not None for v in vals):
                recon_k = sum(vals) / 60.0

        recon_err_bp = None
        if recon_k is not None and k is not None:
            recon_err_bp = (recon_k - k) / k * 1e4

        print(
            f"  {run_id} | {slug} | k={k} k_ours={ko} k_err_bp={w.get('k_err_bp')} | "
            f"disk_recon_k={None if recon_k is None else round(recon_k, 2)} "
            f"(err={None if recon_err_bp is None else round(recon_err_bp, 3)} bp)"
        )

    print(
        f"\nSummary totals: windows={n_tot_win}, k_present={n_k_present}, "
        f"k_ours_present={n_k_ours_present}, k_ours_null_while_k_present={n_k_ours_null_midstart}"
    )

    # 2. Check all "k" events across live runs (including mid-window starts that didn't settle in summary)
    print("\n=== 2. ALL 'k' EVENTS IN events_*.jsonl ===")
    n_kev = 0
    n_ko_null = 0
    n_recon_ok = 0
    recon_errs = []
    # Also find window start for each slug
    win_start_by_slug = {}
    for path in sorted(glob.glob("data/live_us/live/events_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "window" and r.get("start"):
                    win_start_by_slug[r["slug"]] = int(r["start"])

    for r in k_events_all:
        n_kev += 1
        slug = r["slug"]
        k = float(r["k"])
        ko = r.get("k_ours")
        ws = win_start_by_slug.get(slug)
        recon_k = None
        if ws is not None:
            vals = [proxy_1s.get(ws - 1 - i) for i in range(60)]
            if all(v is not None for v in vals):
                recon_k = sum(vals) / 60.0
                n_recon_ok += 1
                recon_errs.append((recon_k - k) / k * 1e4)
        if ko is None:
            n_ko_null += 1
        print(
            f"  run={r['run']} slug={slug} after_s={r.get('after_s')} k={k:.2f} "
            f"k_ours={ko} diff_bp={r.get('diff_bp')} disk_recon_err_bp="
            f"{None if recon_k is None else round((recon_k - k) / k * 1e4, 3)}"
        )
    print(
        f"\nk events total={n_kev}, k_ours is None={n_ko_null} ({100*n_ko_null/max(n_kev,1):.1f}%), "
        f"disk brti_proxy_ws reconstructable={n_recon_ok}/{n_kev}"
    )
    if recon_errs:
        arr = np.array(recon_errs)
        print(
            f"Disk recon K error vs venue K (n={arr.size}): mean={arr.mean():+.3f} bp, "
            f"sd={arr.std(ddof=1):.3f} bp, max|err|={np.abs(arr).max():.3f} bp"
        )

    # 3. Check quoting time while k_ours is None in decisions_*.jsonl
    print("\n=== 3. QUOTING DECISIONS WHILE k_ours IS NULL (k_match_bp bypassed) ===")
    by_run_slug = defaultdict(lambda: [0, 0])  # [total_with_k, quoting_with_k_ours_null]
    with_ko_null_tot = 0
    with_ko_null_quoting = 0
    for path in sorted(glob.glob("data/live_us/live/decisions_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") != "decision":
                    continue
                if r.get("k") is not None and r.get("k_ours") is None:
                    with_ko_null_tot += 1
                    by_run_slug[(r["run"], r["slug"])][0] += 1
                    if r.get("quoting"):
                        with_ko_null_quoting += 1
                        by_run_slug[(r["run"], r["slug"])][1] += 1
    print(
        f"Decisions with k!=None and k_ours==None: {with_ko_null_tot} across {len(by_run_slug)} (run,slug) windows; "
        f"quoting=True on {with_ko_null_quoting}"
    )
    for (run, slug), (tot, qt) in sorted(by_run_slug.items()):
        print(f"  {run} {slug}: dec_with_ko_null={tot}, quoting={qt}")

    # 4. Verify close_ours off-by-1 bug in strategy/live/app.py:2803
    print("\n=== 4. close_ours OFF-BY-1 CHECK (end vs end - 1) ===")
    close_pairs = []
    for w in kpi_windows:
        we = w.get("end")
        co = w.get("close_ours")
        if we is None or co is None:
            continue
        nxt_k = None
        for slug2, ws2 in win_start_by_slug.items():
            if ws2 == we and slug2 in k_by_slug:
                nxt_k = k_by_slug[slug2]
                break
        if nxt_k is None:
            continue
        vals_end = [proxy_1s.get(int(we) - i) for i in range(60)]
        vals_endm1 = [proxy_1s.get(int(we) - 1 - i) for i in range(60)]
        m_end = sum(vals_end) / 60.0 if all(v is not None for v in vals_end) else None
        m_endm1 = sum(vals_endm1) / 60.0 if all(v is not None for v in vals_endm1) else None
        close_pairs.append((w["run"], w["slug"], co, nxt_k, m_end, m_endm1))
    print(f"Matched close_ours vs next_K pairs: {len(close_pairs)}")
    errs_co, errs_me, errs_mem1 = [], [], []
    for run_id, slug, co, nk, me, mem1 in close_pairs:
        err_co = (nk - co) / nk * 1e4
        err_me = None if me is None else (nk - me) / nk * 1e4
        err_mem1 = None if mem1 is None else (nk - mem1) / nk * 1e4
        errs_co.append(err_co)
        if err_me is not None and err_mem1 is not None:
            errs_me.append(err_me)
            errs_mem1.append(err_mem1)
        print(
            f"  {run_id} {slug}: app_close_ours={co:.2f} next_K={nk:.2f} err={err_co:+.3f}bp | "
            f"proxy(end) err={None if err_me is None else round(err_me, 3)} | "
            f"proxy(end-1) err={None if err_mem1 is None else round(err_mem1, 3)}"
        )
    if errs_co:
        a = np.array(errs_co)
        print(f"app_close_ours vs next_K (n={a.size}): mean={a.mean():+.3f} bp, sd={a.std(ddof=1):.3f} bp")
    if errs_mem1:
        ae, am = np.array(errs_me), np.array(errs_mem1)
        print(
            f"Overlapping disk proxy (n={ae.size}): mean_prints(end) sd={ae.std(ddof=1):.3f} bp vs "
            f"mean_prints(end-1) sd={am.std(ddof=1):.3f} bp"
        )


if __name__ == "__main__":
    main()
