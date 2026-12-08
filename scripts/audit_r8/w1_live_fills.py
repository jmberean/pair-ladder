"""W1 Part 1: Comprehensive live maker fill & markout audit through run 85164.

Read-only on data/. Writes nothing to repo (prints structured tables + optional JSON).
Respects strategy/live/kpi.py rules:
  - Excludes ghosts and taker exits from maker KPIs (reports them apart).
  - Applies kpi.valid_marks (drops 1s/5s for estimated-time fills) and kpi.mark_timely.
  - Reports window-clustered 95% t-intervals (kpi.ratio_ci / cluster_t_ratio), n_fills,
    contracts, and n_windows (G). Splits rule regimes cleanly.
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.live import kpi  # noqa: E402

LIVE = ROOT / "data" / "live_us" / "live"
BOOKS = ROOT / "data" / "us" / "btc-5m" / "books"
MARKETS = ROOT / "data" / "us" / "btc-5m" / "markets"

REGIME_MAP = {
    "20261207T151029Z-99286": "R1_init",
    "20261207T151459Z-356": "R1_init",
    "20261207T153637Z-2854": "R2_gtd_ab",
    "20261207T161708Z-8647": "R2_gtd_ab",
    "20261207T172759Z-18009": "R2_gtd_ab",
    "20261207T174826Z-19848": "R2_gtd_ab",
    "20261207T223754Z-40866": "R2_gtd_ab",
    "20261208T002653Z-51490": "R2_gtd_ab",
    "20261208T031559Z-66676": "R2_gtd_ab",
    "20261208T033852Z-68280": "R2_gtd_ab",
    "20261208T042707Z-73487": "R3_trend_ab",
    "20261208T045750Z-77893": "R3_trend_ab",
    "20261208T052806Z-81038": "R3_trend_ab_abort",
    "20261208T052827Z-81211": "R3_trend_ab",
    "20261208T150030Z-85164": "R3_trend_ab_reconcile_fix",
}


def read_jsonl(pattern: str) -> list[dict]:
    rows = []
    for p in sorted(LIVE.glob(pattern)):
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def load_books_merged(decisions: list[dict]) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Per slug: sorted (t_s, mid) from parquet books, filling >1s gaps from decisions."""
    files = sorted(BOOKS.glob("date=2026-12-0[78]/*.parquet"))
    lf = (
        pl.scan_parquet([str(f) for f in files], extra_columns="ignore", missing_columns="insert")
        .select(["recv_ms", "slug", "best_bid", "best_ask"])
        .filter(pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null())
        .sort(["slug", "recv_ms"])
    )
    df = lf.collect()
    rec_by_slug: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for (slug,), g in df.group_by(["slug"], maintain_order=True):
        ts = g["recv_ms"].to_numpy().astype(float) / 1000.0
        mid = ((g["best_bid"] + g["best_ask"]) / 2.0).to_numpy().astype(float)
        rec_by_slug[slug] = (ts, mid)

    dec_acc: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for d in decisions:
        v = d.get("venue") or {}
        bid, ask = v.get("bid"), v.get("ask")
        slug = d.get("slug")
        if bid is not None and ask is not None and slug:
            dec_acc[slug].append((float(d["t"]), (float(bid) + float(ask)) / 2.0))

    merged: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    all_slugs = set(rec_by_slug) | set(dec_acc)
    for slug in all_slugs:
        if slug in rec_by_slug and slug not in dec_acc:
            merged[slug] = rec_by_slug[slug]
        elif slug in dec_acc and slug not in rec_by_slug:
            xs = sorted(dec_acc[slug])
            merged[slug] = (np.array([x[0] for x in xs]), np.array([x[1] for x in xs]))
        else:
            ts1, m1 = rec_by_slug[slug]
            dec_pts = []
            for t, m in sorted(dec_acc[slug]):
                i = np.searchsorted(ts1, t, side="right") - 1
                if i < 0 or abs(t - ts1[i]) > 1.0:
                    i2 = i + 1
                    if i2 >= len(ts1) or abs(ts1[i2] - t) > 1.0:
                        dec_pts.append((t, m))
            if dec_pts:
                ts2 = np.array([x[0] for x in dec_pts])
                m2 = np.array([x[1] for x in dec_pts])
                ts = np.concatenate([ts1, ts2])
                mm = np.concatenate([m1, m2])
                o = np.argsort(ts, kind="stable")
                merged[slug] = (ts[o], mm[o])
            else:
                merged[slug] = (ts1, m1)
    return merged, rec_by_slug


def mid_at(books: dict[str, tuple[np.ndarray, np.ndarray]], slug: str, t: float, max_age: float = 5.0) -> float | None:
    s = books.get(slug)
    if s is None:
        return None
    ts, mm = s
    i = np.searchsorted(ts, t, side="right") - 1
    if i < 0 or (t - ts[i]) > max_age:
        return None
    return float(mm[i])


def trend_60s(books: dict[str, tuple[np.ndarray, np.ndarray]], slug: str, t: float) -> float | None:
    """Replicate app._trend(slug, book, 60.0): mid(t) - mid(t0) where t0 <= t - 60."""
    s = books.get(slug)
    if s is None:
        return None
    ts, mm = s
    i_now = np.searchsorted(ts, t, side="right") - 1
    if i_now < 0 or (t - ts[i_now]) > 5.0:
        return None
    i_60 = np.searchsorted(ts, t - 60.0, side="right") - 1
    if i_60 < 0:
        return None
    # Check that history spans back at least 60s from window start (no stale pre-window carryover > 10s gap? app collects per slug only while subscribed)
    if (t - 60.0) - ts[i_60] > 10.0:
        return None
    return float(mm[i_now] - mm[i_60])


def load_market_outcomes() -> dict[str, bool]:
    files = sorted(MARKETS.glob("date=2026-12-0[78]/*.parquet"))
    if not files:
        return {}
    df = (
        pl.scan_parquet([str(f) for f in files], extra_columns="ignore", missing_columns="insert")
        .select(["slug", "up_won"])
        .filter(pl.col("up_won").is_not_null())
        .collect()
    )
    return {r["slug"]: bool(r["up_won"]) for r in df.iter_rows(named=True)}


def fmt_ci(d: dict, nd: int = 2) -> str:
    if d.get("value") is None:
        return "-"
    lo, hi = d.get("lo"), d.get("hi")
    ci = "" if lo is None else f" [{lo:+.{nd}f}, {hi:+.{nd}f}]"
    return f"{d['value']:+.{nd}f}{ci} (n={int(d['den'])}c/{d['n_clusters']}w)"


def summarize_group(fills: list[dict], horizons: tuple[str, ...] = ("1", "5", "30", "60", "settle")) -> dict:
    """Use kpi.valid_marks + kpi.ratio_ci for each horizon."""
    res = {"n_fills": len(fills), "contracts": sum(f["qty"] for f in fills), "windows": len({f["slug"] for f in fills})}
    for h in horizons:
        rows = []
        n_f = 0
        for f in fills:
            vm = kpi.valid_marks(f)
            val = vm.get(h)
            if val is not None:
                rows.append((f["slug"], f["qty"] * float(val), f["qty"]))
                n_f += 1
        ci = kpi.ratio_ci(rows)
        ci["n_fills"] = n_f
        res[h] = ci
    return res


def print_table(title: str, groups: list[tuple[str, list[dict]]], horizons=("1", "5", "30", "60", "settle")):
    print(f"\n=== {title} ===")
    hdr = f"{'Slice':<34} {'fills':>5} {'qty':>6} {'W':>3} | " + " | ".join(f"{h:>25}" for h in horizons)
    print(hdr)
    print("-" * len(hdr))
    for name, fs in groups:
        s = summarize_group(fs, horizons)
        cols = []
        for h in horizons:
            d = s[h]
            if d["value"] is None:
                cols.append(f"{'-':>25}")
            else:
                lo, hi = d["lo"], d["hi"]
                ci_s = f"[{lo:+.1f},{hi:+.1f}]" if lo is not None else "[n/a]"
                cols.append(f"{d['value']:+.2f} {ci_s} ({d['n_fills']}/{d['n_clusters']})".rjust(25))
        print(f"{name:<34} {s['n_fills']:>5} {s['contracts']:>6.1f} {s['windows']:>3} | " + " | ".join(cols))


def main():
    fills_raw = read_jsonl("fills_*.jsonl")
    events = read_jsonl("events_*.jsonl")
    decisions = read_jsonl("decisions_*.jsonl")
    books, rec_books = load_books_merged(decisions)
    mkt_outcomes = load_market_outcomes()

    # Build marks by fid strictly using kpi.mark_timely
    marks_by_fid: dict[str, dict[str, float]] = defaultdict(dict)
    dropped_timely: Counter = Counter()
    total_marks: Counter = Counter()
    for r in fills_raw:
        if r.get("kind") == "mark":
            h = r["h"]
            total_marks[h] += 1
            if kpi.mark_timely(h, r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s")):
                marks_by_fid[r["id"]][h] = float(r["cents"])
            else:
                dropped_timely[h] += 1

    # Window outcomes & metadata from events
    win_up: dict[str, bool] = dict(mkt_outcomes)
    win_arm: dict[tuple[str, str], str] = {}
    win_result_runs: set[tuple[str, str]] = set()
    flattened_rs: dict[tuple[str, str], float] = {}  # (run, slug) -> flatten exit price
    for e in events:
        k = e.get("kind")
        run = e.get("run")
        slug = e.get("slug")
        if k == "window" and run and slug and e.get("ab_arm"):
            win_arm[(run, slug)] = e["ab_arm"]
        if k == "window_result" and slug and e.get("up_won") is not None:
            win_up[slug] = bool(e["up_won"])
            if run:
                win_result_runs.add((run, slug))
        if k == "settled_carryover" and slug and e.get("up_won") is not None:
            win_up[slug] = bool(e["up_won"])
        if k == "flatten" and run and slug and e.get("ok") and e.get("result") == "sent":
            flattened_rs[(run, slug)] = float(e["price"])

    # Build fill records
    all_fills = [r for r in fills_raw if r.get("kind") == "fill"]
    ghosts = []
    exits = []
    makers = []

    for r in all_fills:
        f = dict(r)
        fid = f["fid"]
        f["marks"] = dict(marks_by_fid.get(fid, {}))
        is_flat_win = (f["run"], f["slug"]) in flattened_rs and (f["run"], f["slug"]) not in win_result_runs
        f["flattened_window"] = is_flat_win
        f["regime"] = REGIME_MAP.get(f["run"], "unknown")
        # Parity from window_start (5m = 300s) matching Params.arm
        ws = f.get("window_start")
        parity_arm = "B" if (ws is not None and int(ws) // 300 % 2 == 1) else "A"
        f["ab_arm"] = win_arm.get((f["run"], f["slug"]), parity_arm)
        f["up_won"] = win_up.get(f["slug"])
        s = 1.0 if f["side"] == "bid" else -1.0
        f["s"] = s

        # Pure settlement mark only for non-flattened windows
        if not is_flat_win and "settle" not in f["marks"] and f["up_won"] is not None:
            u = 1.0 if f["up_won"] else 0.0
            f["marks"]["settle"] = round(100.0 * s * (u - float(f["price"])), 4)
            f["settle_imputed_from_outcome"] = True
        else:
            f["settle_imputed_from_outcome"] = False

        if is_flat_win:
            f["marks"].pop("settle", None)
            flat_px = flattened_rs[(f["run"], f["slug"])]
            f["closeout_c"] = round(100.0 * s * (flat_px - float(f["price"])), 4)
        else:
            f["closeout_c"] = f["marks"].get("settle")

        if kpi.is_ghost(f):
            ghosts.append(f)
        elif f.get("exit"):
            exits.append(f)
        else:
            # Enrich features for maker fills
            t = float(f["t"])
            slug = f["slug"]
            tr60 = trend_60s(books, slug, t)
            f["trend60_c"] = None if tr60 is None else tr60 * 100.0
            f["trend60_al_c"] = None if tr60 is None else s * tr60 * 100.0
            f["idx_k_bp_al"] = None if f.get("spot_to_k_bp") is None else s * float(f["spot_to_k_bp"])
            f["imp_p"] = float(f["price"]) if s > 0 else (1.0 - float(f["price"]))
            # Mid at fill
            mf = f.get("mid")
            if mf is None:
                mf = mid_at(books, slug, t)
            if mf is not None:
                diff_c = s * (float(mf) - float(f["price"])) * 100.0
                if diff_c < -0.5:
                    f["book_pos"] = "through"
                elif diff_c <= 0.5:
                    f["book_pos"] = "at_touch"
                else:
                    f["book_pos"] = "rested_behind"
            else:
                f["book_pos"] = "unknown"
            # Pre-fill mid at t - 45ms from recorded parquet books (causal, before trade impact)
            mp = mid_at(rec_books, slug, t - 0.045) if f.get("t_src") == "private" else None
            if mp is not None:
                d_pre = s * (mp - float(f["price"])) * 100.0
                if d_pre < -0.5:
                    f["pre_book_pos"] = "through"
                elif d_pre <= 0.5:
                    f["pre_book_pos"] = "at_touch"
                else:
                    f["pre_book_pos"] = "rested_behind"
            else:
                f["pre_book_pos"] = "unknown"
            makers.append(f)

    print("=== LIVE DATA INVENTORY (THROUGH 20261208T150030Z-85164) ===")
    print(f"Total fill records: {len(all_fills)} (qty {sum(r['qty'] for r in all_fills):.2f})")
    print(f"  Maker fills: {len(makers)} (qty {sum(r['qty'] for r in makers):.2f}, windows={len({r['slug'] for r in makers})})")
    print(f"    - private t_src: {sum(1 for r in makers if r.get('t_src')=='private')}")
    print(f"    - estimated t_src: {sum(1 for r in makers if r.get('t_src')=='estimated')} (1s/5s excluded by kpi.valid_marks)")
    print(f"    - in flattened windows: {sum(1 for r in makers if r['flattened_window'])} across {len({(r['run'], r['slug']) for r in makers if r['flattened_window']})} windows")
    print(f"    - in settled windows: {sum(1 for r in makers if not r['flattened_window'])} across {len({r['slug'] for r in makers if not r['flattened_window']})} windows")
    print(f"  Taker exits: {len(exits)} (qty {sum(r['qty'] for r in exits):.2f}): {[(r['run'][-5:], r['slug'][-10:], r['side'], r['qty'], r['price']) for r in exits]}")
    print(f"  Ghosts (K9): {len(ghosts)} (qty {sum(r['qty'] for r in ghosts):.2f}): {[(r['run'][-5:], r['slug'][-10:], r['side'], r['qty'], r['price']) for r in ghosts]}")
    print(f"  Marks dropped by kpi.mark_timely: {dict(dropped_timely)} out of {dict(total_marks)}")

    # Check runs breakdown
    by_run = defaultdict(list)
    for f in makers:
        by_run[f["run"]].append(f)
    run_groups = [(f"{r[-5:]} ({REGIME_MAP.get(r,'?')})", by_run[r]) for r in sorted(by_run)]
    run_groups.append(("ALL MAKER (pooled)", makers))
    run_groups.append(("SETTLED WINDOWS ONLY", [f for f in makers if not f["flattened_window"]]))
    run_groups.append(("FLATTENED WINDOWS ONLY", [f for f in makers if f["flattened_window"]]))
    print_table("BY RUN AND WINDOW CLOSE TYPE", run_groups)

    # Check if settle mark exists on flattened windows vs settled windows
    flat_fs = [f for f in makers if f["flattened_window"]]
    sett_fs = [f for f in makers if not f["flattened_window"]]
    sett_pnl_usd = sum(f["qty"] * f["marks"]["settle"] / 100.0 for f in sett_fs if "settle" in f["marks"])
    flat_pnl_usd = sum(f["qty"] * f["closeout_c"] / 100.0 for f in flat_fs if f["closeout_c"] is not None)
    ghost_pnl_usd = sum(f["qty"] * f["marks"]["settle"] / 100.0 for f in ghosts if "settle" in f["marks"])
    # Check closeout-valued cluster CI across all 315 maker fills (39 windows)
    closeout_rows = [(f["slug"], f["qty"] * f["closeout_c"], f["qty"]) for f in makers if f["closeout_c"] is not None]
    closeout_ci = kpi.ratio_ci(closeout_rows)
    print("\n=== P&L RECONCILIATION ===")
    print(f"  Settled maker ({len(sett_fs)} fills / {len({f['slug'] for f in sett_fs})} w): ${sett_pnl_usd:+.4f}")
    print(f"  Flattened closeout maker ({len(flat_fs)} fills / {len({f['slug'] for f in flat_fs})} w): ${flat_pnl_usd:+.4f}")
    print(f"  All maker closeout-valued ({len(makers)} fills / {closeout_ci['n_clusters']} w): {closeout_ci['value']:+.2f} [{closeout_ci['lo']:+.2f}, {closeout_ci['hi']:+.2f}] c/contract (${sett_pnl_usd+flat_pnl_usd:+.4f})")
    print(f"  Ghosts ({len(ghosts)} fills): ${ghost_pnl_usd:+.4f}")

    # Split 1: Implied price bucket + Longshot/Fav + Direction
    def imp_bucket(f):
        p = f["imp_p"]
        if p <= 0.30 + 1e-9:
            return "<=0.30 (Longshot)"
        if p < 0.50:
            return "(0.30, 0.50)"
        if p < 0.70 - 1e-9:
            return "[0.50, 0.70)"
        return ">=0.70 (Favourite)"

    g_imp = defaultdict(list)
    for f in makers:
        g_imp[imp_bucket(f)].append(f)
    order_imp = ["<=0.30 (Longshot)", "(0.30, 0.50)", "[0.50, 0.70)", ">=0.70 (Favourite)"]
    print_table("1A. IMPLIED PRICE BUCKET", [(k, g_imp[k]) for k in order_imp if g_imp[k]])

    # Sub-split by Up Bid vs Up Ask in Longshot/Fav
    g_dir = [
        ("px<=0.30 Bid Up (Longshot)", [f for f in makers if f["price"] <= 0.30 + 1e-9 and f["s"] > 0]),
        ("px>=0.70 Ask Up (Longshot)", [f for f in makers if f["price"] >= 0.70 - 1e-9 and f["s"] < 0]),
        ("px<=0.30 Ask Up (Favourite)", [f for f in makers if f["price"] <= 0.30 + 1e-9 and f["s"] < 0]),
        ("px>=0.70 Bid Up (Favourite)", [f for f in makers if f["price"] >= 0.70 - 1e-9 and f["s"] > 0]),
    ]
    print_table("1B. IMPLIED PRICE x SIDE (DIRECTION CHECK)", g_dir)
    for label, fs in g_dir:
        wins_seen = {f["slug"]: f["up_won"] for f in fs if f["up_won"] is not None}
        up_wins = sum(1 for v in wins_seen.values() if v)
        up_fills = sum(1 for f in fs if f["up_won"])
        print(f"  {label}: {up_wins}/{len(wins_seen)} windows up_won=True ({up_fills}/{len(fs)} fills)")

    # Split 2: Time left (t_to_close)
    def ttc_b(f):
        t = f.get("t_to_close")
        if t is None:
            return "missing"
        if t >= 240:
            return ">=240s (0-60s elapsed)"
        if t >= 180:
            return "180-240s (60-120s)"
        if t >= 120:
            return "120-180s (120-180s)"
        if t >= 60:
            return "60-120s (180-240s)"
        return "<60s (240-300s)"

    g_ttc = defaultdict(list)
    for f in makers:
        g_ttc[ttc_b(f)].append(f)
    order_ttc = [">=240s (0-60s elapsed)", "180-240s (60-120s)", "120-180s (120-180s)", "60-120s (180-240s)", "<60s (240-300s)"]
    print_table("2. TIME TO CLOSE (t_to_close)", [(k, g_ttc[k]) for k in order_ttc if g_ttc[k]])

    # Split 3: Side vs 60s venue trend
    def tr_b(f):
        v = f["trend60_al_c"]
        if v is None:
            return "missing (<60s or gap)"
        if v <= -3.0:
            return "against >=3c"
        if v < 0:
            return "against (0, 3c)"
        if v < 3.0:
            return "with [0, 3c)"
        return "with >=3c"

    g_tr = defaultdict(list)
    for f in makers:
        g_tr[tr_b(f)].append(f)
    print_table("3. SIDE VS 60s VENUE TREND", [
        ("against (all <0)", [f for f in makers if f["trend60_al_c"] is not None and f["trend60_al_c"] < 0]),
        ("with (all >=0)", [f for f in makers if f["trend60_al_c"] is not None and f["trend60_al_c"] >= 0]),
        ("against >=3c", g_tr["against >=3c"]),
        ("against (0, 3c)", g_tr["against (0, 3c)"]),
        ("with [0, 3c)", g_tr["with [0, 3c)"]),
        ("with >=3c", g_tr["with >=3c"]),
        ("missing (<60s or gap)", g_tr["missing (<60s or gap)"]),
    ])

    # Split 4: Index vs K
    print_table("4. INDEX VS K (aligned with us)", [
        ("against K (<0 bp)", [f for f in makers if f["idx_k_bp_al"] is not None and f["idx_k_bp_al"] < 0]),
        ("with K (>=0 bp)", [f for f in makers if f["idx_k_bp_al"] is not None and f["idx_k_bp_al"] >= 0]),
        ("against K (< -10 bp)", [f for f in makers if f["idx_k_bp_al"] is not None and f["idx_k_bp_al"] < -10]),
        ("against K [-10, 0 bp)", [f for f in makers if f["idx_k_bp_al"] is not None and -10 <= f["idx_k_bp_al"] < 0]),
        ("with K [0, 10 bp)", [f for f in makers if f["idx_k_bp_al"] is not None and 0 <= f["idx_k_bp_al"] < 10]),
        ("with K (>= 10 bp)", [f for f in makers if f["idx_k_bp_al"] is not None and f["idx_k_bp_al"] >= 10]),
    ])

    # Split 5: Queue position at quote (q0)
    print_table("5. QUEUE POSITION AT QUOTE (queue_at_quote)", [
        ("q0 == 0", [f for f in makers if f["queue_at_quote"] == 0]),
        ("0 < q0 <= 300", [f for f in makers if 0 < f["queue_at_quote"] <= 300]),
        ("300 < q0 <= 600", [f for f in makers if 300 < f["queue_at_quote"] <= 600]),
        ("q0 > 600", [f for f in makers if f["queue_at_quote"] > 600]),
    ])

    # Split 6: Time-to-fill & Book position at fill & Cancel race
    print_table("6. TIME TO FILL / BOOK POS / CANCEL RACE", [
        ("ttf < 0.5 s", [f for f in makers if f.get("time_to_fill_s") is not None and f["time_to_fill_s"] < 0.5]),
        ("ttf 0.5 - 2.0 s", [f for f in makers if f.get("time_to_fill_s") is not None and 0.5 <= f["time_to_fill_s"] < 2.0]),
        ("ttf >= 2.0 s", [f for f in makers if f.get("time_to_fill_s") is not None and f["time_to_fill_s"] >= 2.0]),
        ("through (s*(mid-px)<-0.5c)", [f for f in makers if f["book_pos"] == "through"]),
        ("at_touch (|mid-px|<=0.5c)", [f for f in makers if f["book_pos"] == "at_touch"]),
        ("rested_behind (>+0.5c)", [f for f in makers if f["book_pos"] == "rested_behind"]),
        ("PRE-FILL t-45ms: through", [f for f in makers if f["pre_book_pos"] == "through"]),
        ("PRE-FILL t-45ms: at_touch", [f for f in makers if f["pre_book_pos"] == "at_touch"]),
        ("PRE-FILL t-45ms: rested_behind", [f for f in makers if f["pre_book_pos"] == "rested_behind"]),
        ("cancel_race == True", [f for f in makers if f.get("cancel_race")]),
        ("cancel_race == False", [f for f in makers if not f.get("cancel_race")]),
    ])

    # Split 7: A/B arm split cleanly by regime!
    r2 = [f for f in makers if f["regime"] == "R2_gtd_ab"]
    r3_pre = [f for f in makers if f["regime"] == "R3_trend_ab"]
    r3_85164 = [f for f in makers if f["regime"] == "R3_trend_ab_reconcile_fix"]
    r3_all = r3_pre + r3_85164
    print_table("7. A/B ARM BY RULE REGIME (NEVER POOLED ACROSS REGIMES)", [
        ("R2_gtd (2854..68280) Arm A 10/3", [f for f in r2 if f["ab_arm"] == "A"]),
        ("R2_gtd (2854..68280) Arm B 30/5", [f for f in r2 if f["ab_arm"] == "B"]),
        ("R3_trend (73487..81211) Arm A off", [f for f in r3_pre if f["ab_arm"] == "A"]),
        ("R3_trend (73487..81211) Arm B 3c", [f for f in r3_pre if f["ab_arm"] == "B"]),
        ("R3_85164 (reconcile fix) Arm A", [f for f in r3_85164 if f["ab_arm"] == "A"]),
        ("R3_85164 (reconcile fix) Arm B", [f for f in r3_85164 if f["ab_arm"] == "B"]),
        ("R3_all (73487..85164) Arm A off", [f for f in r3_all if f["ab_arm"] == "A"]),
        ("R3_all (73487..85164) Arm B 3c", [f for f in r3_all if f["ab_arm"] == "B"]),
    ])

    # Check 85164 through-rate vs 73487..81211
    print("\n=== 85164 RECONCILE FIX CHECK ===")
    for name, sub in [("73487..81211", r3_pre), ("85164", r3_85164)]:
        n = len(sub)
        thr = sum(1 for f in sub if f["book_pos"] == "through")
        beh = sum(1 for f in sub if f["book_pos"] == "rested_behind")
        cr = sum(1 for f in sub if f.get("cancel_race"))
        print(f"  {name}: n={n}, through={thr} ({thr/n*100:.1f}%), behind={beh} ({beh/n*100:.1f}%), cancel_race={cr} ({cr/n*100:.1f}%)")


if __name__ == "__main__":
    main()
