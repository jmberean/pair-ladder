"""Win/loss analysis of the live maker fills (research only, read-only on data/).

Reads the live fills, events and decisions logs under data/live_us/live/ and the recorded
BTC 5m books under data/us/btc-5m/books/. Writes reports/win_loss_analysis.json and prints a
summary. Nothing under data/ is written.

Conventions (as in strategy/live/kpi.py):
  * s = +1 for a bid fill (we bought Up), -1 for an ask fill (we sold Up).
  * Markouts and settlement are cents per contract, positive = favourable to us:
    cents = 100 * s * (ref - price), where ref is the venue mid at t + h, or the settlement
    value (1 if Up won, else 0) for "settle".
  * "Aligned" features are signed so that + means "with us" for the fill's side.
  * The window (slug) is the statistical unit: clusters for every interval and test.
  * Ghost fills (kill switch 9, venue fills we did not see) and taker exits are kept out of the
    maker analysis and reported apart. An estimated-time fill keeps its settlement mark only.

Usage:
  uv run python scripts/win_loss_analysis.py [--json reports/win_loss_analysis.json] [--boot 2000]
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
import zlib
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl
from scipy import stats

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "data" / "live_us" / "live"
BOOKS = ROOT / "data" / "us" / "btc-5m" / "books"
ET = ZoneInfo("America/New_York")
UTC = UTC

INSTANT_S = 0.5  # "instant" fill: detected within 0.5 s of the quote
JUMP_C = 2.0  # a venue jump of 2c or more
SHORT_HORIZONS = ("1", "5")
LATE_BASE_S, LATE_PER_H = 0.25, 0.1  # kpi.mark_timely, for old-style marks
FRESH_BOOK_S = 1.0  # kpi.FRESH_BOOK_S, for exact marks
CLOSING_INTENTS = ("ORDER_INTENT_SELL_LONG", "ORDER_INTENT_SELL_SHORT")
ALPHA = 0.05


# ---------------------------------------------------------------- loading


def read_jsonl(paths: list[Path]) -> list[dict]:
    rows: list[dict] = []
    for p in paths:
        with p.open() as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    return rows


def load_books(
    until: float | None = None,
) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """Per slug: receive time (ms), best bid, best ask and mid, sorted by time. Rows with both
    sides only (a one-sided book has no mid). Rows after `until` (epoch s) are dropped."""
    files = sorted(BOOKS.glob("**/*.parquet"))
    lf = pl.scan_parquet([str(f) for f in files], extra_columns="ignore", missing_columns="insert")
    lf = lf.select(["recv_ms", "slug", "best_bid", "best_ask"]).filter(
        pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null()
    )
    if until is not None:
        lf = lf.filter(pl.col("recv_ms") <= until * 1000.0)
    df = lf.sort(["slug", "recv_ms"]).collect()
    out = {}
    for (slug,), g in df.group_by(["slug"], maintain_order=True):
        bb = g["best_bid"].to_numpy()
        ba = g["best_ask"].to_numpy()
        out[slug] = (g["recv_ms"].to_numpy(), bb, ba, (bb + ba) / 2.0)
    return out


class Books:
    def __init__(self, data):
        self.d = data

    def _series(self, slug):
        return self.d.get(slug)

    def mids_between(self, slug, t0, t1):
        s = self._series(slug)
        if s is None:
            return np.array([])
        ts, _, _, mid = s
        i0 = np.searchsorted(ts, t0 * 1000.0, side="left")
        i1 = np.searchsorted(ts, t1 * 1000.0, side="right")
        return mid[i0:i1]

    def range_c(self, slug, t0, t1):
        m = self.mids_between(slug, t0, t1)
        return float("nan") if m.size == 0 else float((m.max() - m.min()) * 100.0)

    def last_touch(self, slug, t):
        """Best bid, best ask and the age (s) of the last frame at or before t."""
        s = self._series(slug)
        if s is None:
            return None
        ts, bb, ba, _ = s
        i = np.searchsorted(ts, t * 1000.0, side="right") - 1
        if i < 0:
            return None
        return float(bb[i]), float(ba[i]), (t * 1000.0 - ts[i]) / 1000.0

    def mid_at(self, slug, t):
        h = self.last_touch(slug, t)
        return float("nan") if h is None else (h[0] + h[1]) / 2.0


def decision_books(decisions: list[dict], after_ms: float) -> dict:
    """Venue top of book from the decision log (about once a second), for times after the book
    recorder stops. Each decision carries the venue bid and ask it saw."""
    acc: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for d in decisions:
        v = d.get("venue") or {}
        bid, ask = v.get("bid"), v.get("ask")
        t_ms = float(d["t"]) * 1000.0
        if bid is None or ask is None or t_ms <= after_ms or not d.get("slug"):
            continue
        acc[d["slug"]].append((t_ms, float(bid), float(ask)))
    out = {}
    for slug, xs in acc.items():
        xs.sort()
        ts = np.array([x[0] for x in xs])
        bb = np.array([x[1] for x in xs])
        ba = np.array([x[2] for x in xs])
        out[slug] = (ts, bb, ba, (bb + ba) / 2.0)
    return out


def merge_books(rec: dict, dec: dict) -> dict:
    """Recorder rows, then decision-log rows after the recorder's last frame, per slug."""
    out = dict(rec)
    for slug, (ts2, bb2, ba2, _) in dec.items():
        if slug in out:
            ts1, bb1, ba1, _ = out[slug]
            ts = np.concatenate([ts1, ts2])
            bb = np.concatenate([bb1, bb2])
            ba = np.concatenate([ba1, ba2])
            o = np.argsort(ts, kind="stable")
            ts, bb, ba = ts[o], bb[o], ba[o]
            out[slug] = (ts, bb, ba, (bb + ba) / 2.0)
        else:
            out[slug] = (ts2, bb2, ba2, (bb2 + ba2) / 2.0)
    return out


def slug_for(start_epoch: float) -> str:
    return (
        "cpc-btc-updown-5m-"
        + datetime.fromtimestamp(start_epoch, UTC).strftime("%Y-%m-%d-%H%M")
        + "z"
    )


def mark_valid(h: str, m: dict) -> bool:
    """kpi.mark_timely: an exact mark counts when its book frame is fresh; settle always counts."""
    if h == "settle":
        return True
    if m.get("at_h") is not None:
        return bool(m["at_h"]) and (m.get("mid_age_s") is None or m["mid_age_s"] <= FRESH_BOOK_S)
    lag = m.get("lag_s")
    return lag is not None and lag <= LATE_BASE_S + LATE_PER_H * float(h)


# ---------------------------------------------------------------- statistics


def _finite(a):
    a = np.asarray(a, dtype=float)
    return a[np.isfinite(a)]


def cluster_mean(y, w, g) -> dict:
    """Quantity-weighted mean with a cluster-robust (by window) interval, G-1 df."""
    y = np.asarray(y, float)
    w = np.asarray(w, float)
    g = np.asarray(g)
    ok = np.isfinite(y)
    y, w, g = y[ok], w[ok], g[ok]
    out = {"n": int(y.size), "clusters": int(np.unique(g).size) if y.size else 0}
    if y.size == 0 or w.sum() <= 0:
        return out | {"mean": None, "lo": None, "hi": None, "p": None}
    W = w.sum()
    mean = float((w * y).sum() / W)
    out["mean"] = mean
    G = out["clusters"]
    if G < 2:
        return out | {"lo": None, "hi": None, "p": None}
    e = w * (y - mean)
    S = np.array([e[g == k].sum() for k in np.unique(g)])
    var = G / (G - 1) * float((S**2).sum()) / W**2
    se = math.sqrt(var)
    tc = stats.t.ppf(1 - ALPHA / 2, G - 1)
    out.update(
        se=se,
        lo=mean - tc * se,
        hi=mean + tc * se,
        p=float(2 * stats.t.sf(abs(mean / se), G - 1)) if se > 0 else None,
    )
    return out


def cluster_diff(y, x, g) -> dict:
    """mean(y | x=1) - mean(y | x=0), OLS with a cluster-robust (CR1) variance, G-1 df."""
    y = np.asarray(y, float)
    x = np.asarray(x, float)
    g = np.asarray(g)
    ok = np.isfinite(y) & np.isfinite(x)
    y, x, g = y[ok], x[ok], g[ok]
    n1, n0 = int((x == 1).sum()), int((x == 0).sum())
    out = {"n_on": n1, "n_off": n0}
    G = int(np.unique(g).size)
    out["clusters"] = G
    if n1 == 0 or n0 == 0 or G < 2:
        return out | {"diff": None, "lo": None, "hi": None, "p": None}
    X = np.column_stack([np.ones_like(x), x])
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    e = y - X @ beta
    XtX_inv = np.linalg.inv(X.T @ X)
    meat = np.zeros((2, 2))
    for k in np.unique(g):
        m = g == k
        sc = X[m].T @ e[m]
        meat += np.outer(sc, sc)
    n, kp = X.shape
    c = G / (G - 1) * (n - 1) / (n - kp)
    V = c * XtX_inv @ meat @ XtX_inv
    se = math.sqrt(V[1, 1])
    tc = stats.t.ppf(1 - ALPHA / 2, G - 1)
    d = float(beta[1])
    out.update(
        diff=d,
        se=se,
        lo=d - tc * se,
        hi=d + tc * se,
        p=float(2 * stats.t.sf(abs(d / se), G - 1)) if se > 0 else None,
        mean_on=float(y[x == 1].mean()),
        mean_off=float(y[x == 0].mean()),
    )
    return out


def auc(score, lab) -> float:
    """P(score of a winner > score of a loser) + 0.5 P(tie); lab True = winner."""
    score = np.asarray(score, float)
    lab = np.asarray(lab, bool)
    pos, neg = score[lab], score[~lab]
    if pos.size == 0 or neg.size == 0:
        return float("nan")
    ranks = stats.rankdata(np.concatenate([pos, neg]))
    r = ranks[: pos.size].sum()
    return float((r - pos.size * (pos.size + 1) / 2) / (pos.size * neg.size))


def cluster_boot(stat, g, B: int, seed: int, null: float) -> dict:
    """Window-clustered bootstrap of stat(idx). Percentile interval; two-sided p from the
    bootstrap distribution against `null` (approximate: few clusters)."""
    g = np.asarray(g)
    groups = np.unique(g)
    idx_by = {k: np.where(g == k)[0] for k in groups}
    est = stat(np.arange(g.size))
    rng = np.random.default_rng(seed)
    vals = []
    for _ in range(B):
        pick = rng.integers(0, groups.size, size=groups.size)
        idx = np.concatenate([idx_by[groups[j]] for j in pick])
        v = stat(idx)
        if v is not None and np.isfinite(v):
            vals.append(v)
    if not vals or est is None or not np.isfinite(est):
        return {"est": est, "lo": None, "hi": None, "p": None, "boot_n": len(vals)}
    vals = np.asarray(vals)
    lo, hi = np.percentile(vals, [100 * ALPHA / 2, 100 * (1 - ALPHA / 2)])
    p = min(1.0, 2 * min((vals <= null).mean(), (vals >= null).mean()))
    return {"est": float(est), "lo": float(lo), "hi": float(hi), "p": float(p), "boot_n": len(vals)}


def bh(pvals: dict[str, float | None]) -> dict[str, float | None]:
    """Benjamini-Hochberg q-values over the non-null p-values."""
    items = [(k, p) for k, p in pvals.items() if p is not None and np.isfinite(p)]
    items.sort(key=lambda kv: kv[1])
    m = len(items)
    q: dict[str, float | None] = {k: None for k in pvals}
    running = 1.0
    for rank in range(m, 0, -1):
        k, p = items[rank - 1]
        running = min(running, p * m / rank)
        q[k] = float(running)
    return q


def _clean(o):
    """Replace NaN and infinities with None so the JSON is strict."""
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (float, np.floating)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def r(x, nd=3):
    if x is None:
        return None
    if isinstance(x, (float, np.floating)):
        if not np.isfinite(x):
            return None
        return round(float(x), nd)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.bool_,)):
        return bool(x)
    return x


# ---------------------------------------------------------------- build tables


def build(fills_raw, events, decisions, books: Books):
    marks_by_fid: dict[str, dict[str, dict]] = defaultdict(dict)
    for m in fills_raw:
        if m["kind"] == "mark":
            marks_by_fid[m["id"]][m["h"]] = m
    fills = [x for x in fills_raw if x["kind"] == "fill"]

    up_won = {}
    for e in events:
        if e["kind"] == "window_result":
            up_won[e["slug"]] = bool(e["up_won"])
    placed = {}
    for e in events:
        if e["kind"] == "placed":
            placed.setdefault(e["id"], e)
    dec_by = defaultdict(list)
    for d in decisions:
        if d.get("quoting") is None:
            continue
        dec_by[(d["run"], d["slug"])].append(d)
    for v in dec_by.values():
        v.sort(key=lambda d: d["t"])
    dec_t = {k: [d["t"] for d in v] for k, v in dec_by.items()}

    def decision_before(run, slug, t):
        key = (run, slug)
        if key not in dec_t:
            return None
        i = bisect.bisect_right(dec_t[key], t + 1e-6) - 1
        return None if i < 0 else dec_by[key][i]

    rows = []
    for f in fills:
        s = 1.0 if f["side"] == "bid" else -1.0
        t = f["t"]
        tq = f["t_quote"]
        slug = f["slug"]
        ghost = bool(f.get("ghost")) or f.get("t_src") == "ghost"
        pl_rec = placed.get(f["order"], {})
        intent = pl_rec.get("intent")
        marks = {}
        for h, m in marks_by_fid.get(f["fid"], {}).items():
            if h == "settle" or mark_valid(h, m):
                marks[h] = float(m["cents"])
        # keep the mark for each horizon only where it is valid for this fill
        if f.get("t_src") == "estimated":
            marks = {h: c for h, c in marks.items() if h not in SHORT_HORIZONS}
        ghost_settle = None
        if ghost:
            # a ghost has no markouts; its settlement is what the app's window row counted
            sm = marks_by_fid.get(f["fid"], {}).get("settle")
            ghost_settle = None if sm is None else float(sm["cents"])
            marks = {}
        d = decision_before(f["run"], slug, tq)
        touch_q = books.last_touch(slug, tq)
        touch_f = books.last_touch(slug, t)
        mid_f = books.mid_at(slug, t)
        mid_m2 = books.mid_at(slug, t - 2.0)
        mid_m60 = books.mid_at(slug, t - 60.0)
        rec = {
            "run": f["run"],
            "slug": slug,
            "fid": f["fid"],
            "order": f["order"],
            "t": t,
            "t_quote": tq,
            "date_utc": datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d"),
            "window_start": f.get("window_start"),
            "window_end": f.get("window_end"),
            "side": f["side"],
            "s": s,
            "price": float(f["price"]),
            "qty": float(f["qty"]),
            "exit": bool(f.get("exit")),
            "ghost": ghost,
            "t_src": f.get("t_src"),
            "intent": intent,
            "closes": intent in CLOSING_INTENTS,
            "marks": marks,
            "ghost_settle_c": ghost_settle,
            "settle_src": "settlement" if "settle" in marks else None,
            "up_won": up_won.get(slug),
            # fill-record features (as of detection; book fields may lag by up to ~1 s)
            "ttf_s": f.get("time_to_fill_s"),
            "instant": None if f.get("time_to_fill_s") is None else f["time_to_fill_s"] < INSTANT_S,
            "cancel_race": bool(f.get("cancel_race")),
            "queue_at_quote": f.get("queue_at_quote"),
            "p_fair": f.get("p_fair"),
            "edge_c": None if f.get("p_fair") is None else s * (f["p_fair"] - f["price"]) * 100.0,
            "dist_50_c": abs(f["price"] - 0.5) * 100.0,
            "spread_rec_c": None
            if f.get("ask") is None or f.get("bid") is None
            else (f["ask"] - f["bid"]) * 100.0,
            "imbalance_al": None if f.get("imbalance") is None else s * f["imbalance"],
            "flow1_al": None if f.get("flow_1s") is None else s * f["flow_1s"],
            "flow5_al": None if f.get("flow_5s") is None else s * f["flow_5s"],
            "spot1_al_bp": None if f.get("spot_move_1s_bp") is None else s * f["spot_move_1s_bp"],
            "spot5_al_bp": None if f.get("spot_move_5s_bp") is None else s * f["spot_move_5s_bp"],
            "spot_k_al_bp": None if f.get("spot_to_k_bp") is None else s * f["spot_to_k_bp"],
            "t_to_close_s": f.get("t_to_close"),
            "hour_et": datetime.fromtimestamp(t, ET).hour
            + datetime.fromtimestamp(t, ET).minute / 60.0,
            "ask_side": f["side"] == "ask",
            "opens": intent not in CLOSING_INTENTS if intent else None,
            "quoted_h_c": None if d is None or d.get("h") is None else d["h"] * 100.0,
            "sigma_bp": None if d is None else d.get("sigma_bp"),
        }
        # recorded book: touch at quote time (positive = quoted behind the touch), path features
        if touch_q is not None:
            bb, ba, _ = touch_q
            rec["depth_at_quote_c"] = (
                (bb - f["price"]) * 100.0 if s > 0 else (f["price"] - ba) * 100.0
            )
        else:
            rec["depth_at_quote_c"] = None
        rec["range30_c"] = books.range_c(slug, t - 30.0, t)
        rec["range60_c"] = books.range_c(slug, t - 60.0, t)
        r2 = books.range_c(slug, t - 2.0, t)
        rec["jump2_pre_fill"] = None if not np.isfinite(r2) else bool(r2 >= JUMP_C)
        rq = books.range_c(slug, tq - 2.0, tq)
        rec["jump2_pre_quote"] = None if not np.isfinite(rq) else bool(rq >= JUMP_C)
        if np.isfinite(mid_f) and np.isfinite(mid_m2):
            mv2 = (mid_f - mid_m2) * 100.0
            rec["against2_fill"] = bool(-s * mv2 >= JUMP_C)
            rec["mid_move2_al_c"] = s * mv2
        else:
            rec["against2_fill"] = None
            rec["mid_move2_al_c"] = None
        rec["trend60_al_c"] = (
            s * (mid_f - mid_m60) * 100.0 if np.isfinite(mid_f) and np.isfinite(mid_m60) else None
        )
        rec["spread_book_c"] = None if touch_f is None else (touch_f[1] - touch_f[0]) * 100.0
        rows.append(rec)

    # Signed flow with our own fills' prints taken out. Each of our fills is a print on the
    # venue tape (a sell if we bought), so it sits inside the 1 s and 5 s flow windows; its size
    # is removed here, with the same sign convention as the aligned flow.
    by_slug = defaultdict(list)
    for x in rows:
        by_slug[x["slug"]].append(x)
    for x in rows:
        if x["flow1_al"] is None or x["flow5_al"] is None:
            continue
        own1 = sum(
            y["s"] * y["qty"] for y in by_slug[x["slug"]] if x["t"] - 1.0 < y["t"] <= x["t"] + 1e-6
        )
        own5 = sum(
            y["s"] * y["qty"] for y in by_slug[x["slug"]] if x["t"] - 5.0 < y["t"] <= x["t"] + 1e-6
        )
        x["flow1_exown_al"] = x["flow1_al"] + x["s"] * own1
        x["flow5_exown_al"] = x["flow5_al"] + x["s"] * own5

    # A window closed by a flatten (an exit fill in the same run and window): the maker fills'
    # outcome is their value at the exit price, s * (p_exit - price). The exit closed the net
    # position, so settlement no longer applies to those contracts, even when the market has
    # resolved. Summed over the group this equals the cash P&L when the net is closed; the check
    # below records the net position after the exits (0 when the close was complete).
    flatten_checks = []
    by_win = defaultdict(list)
    for x in rows:
        by_win[(x["run"], x["slug"])].append(x)
    for key, xs in by_win.items():
        exits = [x for x in xs if x["exit"]]
        if not exits:
            continue
        qx = sum(x["qty"] for x in exits)
        px = sum(x["price"] * x["qty"] for x in exits) / qx
        net = sum(x["s"] * x["qty"] for x in xs if not x["ghost"])  # exits included: 0 when flat
        flatten_checks.append(
            {
                "run": key[0],
                "slug": key[1],
                "maker_net_before_exit": round(net - sum(x["s"] * x["qty"] for x in exits), 4),
                "exit_price": round(px, 4),
                "exit_qty": round(qx, 4),
                "net_after_all_fills": round(net, 4),
            }
        )
        for x in xs:
            if x["exit"] or x["ghost"]:
                continue
            x["marks"]["settle"] = 100.0 * x["s"] * (px - x["price"])
            x["settle_src"] = "flatten"

    # Any other fill with no settlement mark of its own, in a window another run settled (the
    # outcome is a property of the market), takes that outcome.
    for x in rows:
        if x["exit"] or x["ghost"] or "settle" in x["marks"] or x["up_won"] is None:
            continue
        x["marks"]["settle"] = 100.0 * x["s"] * ((1.0 if x["up_won"] else 0.0) - x["price"])
        x["settle_src"] = "window_result"
    return rows, placed, flatten_checks


def window_table(rows, events, books: Books):
    """One row per (run, slug): fills, P&L from settlement marks, and the app's window row.

    A window's start comes from its fills, or from its slug when it had none."""
    wr = {}
    for e in events:
        if e["kind"] == "window_result":
            wr[(e.get("run", "-"), e["slug"])] = e
    by = defaultdict(list)
    for r_ in rows:
        by[(r_["run"], r_["slug"])].append(r_)
    out = []
    for key in sorted(set(by) | set(wr)):
        run, slug = key
        fs = by.get(key, [])
        res = wr.get(key)
        if fs and fs[0]["window_start"] is not None:
            start = float(fs[0]["window_start"])
        else:
            start = datetime.strptime(slug[-16:], "%Y-%m-%d-%H%Mz").replace(tzinfo=UTC).timestamp()
        maker = [x for x in fs if not x["ghost"] and not x["exit"]]
        settled = [x for x in maker if "settle" in x["marks"]]
        pnl_maker = sum(x["qty"] * x["marks"]["settle"] / 100.0 for x in settled)
        ghosts = [x for x in fs if x["ghost"]]
        pnl_ghost = sum(x["qty"] * (x["ghost_settle_c"] or 0.0) / 100.0 for x in ghosts)
        mids = books.mids_between(slug, start, start + 300.0)
        rng_c = float((mids.max() - mids.min()) * 100.0) if mids.size else float("nan")
        net_c = float((mids[-1] - mids[0]) * 100.0) if mids.size else float("nan")
        q = 0.0
        peak = 0.0
        for x in sorted(fs, key=lambda z: z["t"]):
            q += x["s"] * x["qty"]
            peak = max(peak, abs(q))
        out.append(
            {
                "run": run,
                "slug": slug,
                "date_utc": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%d"),
                "maker_fills": len(maker),
                "maker_settled": len(settled),
                "maker_flatten_valued": sum(1 for x in settled if x["settle_src"] == "flatten"),
                "maker_contracts": sum(x["qty"] for x in maker),
                "ghosts": len(ghosts),
                "exits": sum(1 for x in fs if x["exit"]),
                "pnl_maker_usd": pnl_maker,
                "pnl_ghost_usd": pnl_ghost,
                "window_result_pnl": None if res is None else float(res["pnl"]),
                "window_result_fills": None if res is None else int(res["fills"]),
                "up_won": None if res is None else bool(res["up_won"]),
                "mid_range_c": rng_c,
                "mid_net_c": net_c,
                "chop_ratio": None
                if not np.isfinite(rng_c) or rng_c == 0 or not np.isfinite(net_c)
                else abs(net_c) / rng_c,
                "peak_abs_q": peak,
            }
        )
    return out


# ---------------------------------------------------------------- summaries


def kpi_block(rows, label):
    """Per-contract cents at each horizon, cluster-t intervals, and totals. Maker, non-ghost."""
    maker = [x for x in rows if not x["ghost"] and not x["exit"]]
    out = {
        "label": label,
        "fills": len(maker),
        "contracts": round(sum(x["qty"] for x in maker), 2),
        "windows": len({x["slug"] for x in maker}),
    }
    for h in ("1", "5", "30", "60", "settle"):
        sel = [x for x in maker if h in x["marks"]]
        y = [x["marks"][h] for x in sel]
        w = [x["qty"] for x in sel]
        g = [x["slug"] for x in sel]
        res = cluster_mean(y, w, g)
        out[f"c_per_contract_{h}"] = {k: r(v, 3) for k, v in res.items()}
    usd = [x["qty"] * x["marks"]["settle"] / 100.0 for x in maker if "settle" in x["marks"]]
    out["settle_usd"] = r(sum(usd), 4)
    out["settle_n"] = len(usd)
    return out


def run_kpis(rows, runs_in_order, B, seed):
    blocks = []
    for run in runs_in_order:
        rr = [x for x in rows if x["run"] == run]
        if not rr:
            continue
        blocks.append(kpi_block(rr, run))
    blocks.append(kpi_block(rows, "ALL"))
    for d in sorted({x["date_utc"] for x in rows}):
        blocks.append(kpi_block([x for x in rows if x["date_utc"] == d], f"date {d}"))
    return blocks


FEATURES = [
    # name, kind ("bin"/"cont"), description
    ("instant", "bin", "fill detected < 0.5 s after the quote"),
    ("ttf_s", "cont", "seconds from quote to fill"),
    ("cancel_race", "bin", "a cancel was already sent for this order when it filled"),
    ("queue_at_quote", "cont", "contracts ahead of us at quote time"),
    ("depth_at_quote_c", "cont", "quote behind the recorded touch at quote time (c; 0 = at touch)"),
    ("quoted_h_c", "cont", "model half-width h at quote (c)"),
    ("edge_c", "cont", "model edge at fill: s*(p_fair - price) (c)"),
    ("dist_50_c", "cont", "fill price distance from 50c (c)"),
    ("spread_rec_c", "cont", "book spread at detection (c)"),
    ("imbalance_al", "cont", "top-of-book size imbalance, + = with us"),
    ("flow1_al", "cont", "signed venue volume, 1 s, + = with us"),
    ("flow5_al", "cont", "signed venue volume, 5 s, + = with us"),
    ("flow1_exown_al", "cont", "as flow1_al, our own fills' prints removed"),
    ("flow5_exown_al", "cont", "as flow5_al, our own fills' prints removed"),
    ("spot1_al_bp", "cont", "Coinbase spot move 1 s, + = with us (bp)"),
    ("spot5_al_bp", "cont", "Coinbase spot move 5 s, + = with us (bp)"),
    ("spot_k_al_bp", "cont", "spot vs K, + = with us (bp)"),
    ("t_to_close_s", "cont", "seconds left in the window at fill"),
    ("hour_et", "cont", "hour of day, New York time"),
    ("ask_side", "bin", "ask fill (we sold Up)"),
    ("opens", "bin", "fill opened inventory (not a closing intent)"),
    ("range30_c", "cont", "venue mid range over 30 s before fill (c)"),
    ("range60_c", "cont", "venue mid range over 60 s before fill (c)"),
    ("trend60_al_c", "cont", "venue mid change over 60 s, + = with us (c)"),
    ("jump2_pre_quote", "bin", "venue mid range >= 2c in 2 s before the quote"),
    ("jump2_pre_fill", "bin", "venue mid range >= 2c in 2 s before the fill"),
    ("against2_fill", "bin", "venue mid moved >= 2c against us in 2 s before the fill"),
    ("mid_move2_al_c", "cont", "venue mid change over 2 s before fill, + = with us (c)"),
    ("sigma_bp", "cont", "model volatility (bp/s) at quote"),
]


def feature_table(maker, B, seed):
    """Winners vs losers on every feature. Labels: W30 = 30 s markout > 0 vs < 0; Ws = settle."""
    out = []
    g_all = np.array([x["slug"] for x in maker])
    out_m30 = np.array([x["marks"].get("30", np.nan) for x in maker], float)
    out_set = np.array([x["marks"].get("settle", np.nan) for x in maker], float)
    tests = {}
    for name, kind, desc in FEATURES:
        vals = np.array(
            [np.nan if x.get(name) is None else float(x.get(name)) for x in maker], float
        )
        block = {"feature": name, "kind": kind, "desc": desc, "n": int(np.isfinite(vals).sum())}
        for lab_name, y in (("W30", out_m30), ("Ws", out_set)):
            m = np.isfinite(vals) & np.isfinite(y) & (y != 0)
            if m.sum() < 8 or len({bool(v) for v in y[m] > 0}) < 2:
                block[lab_name] = None
                continue
            lab = y[m] > 0
            gg = g_all[m]
            vv = vals[m]

            def stat(idx, vv=vv, lab=lab):
                a = auc(vv[idx], lab[idx])
                return a if np.isfinite(a) else None

            res = cluster_boot(
                stat, gg, B, seed + zlib.crc32(f"{name}|{lab_name}".encode()) % 100000, 0.5
            )
            med_w = float(np.median(vv[lab])) if lab.any() else None
            med_l = float(np.median(vv[~lab])) if (~lab).any() else None
            # the same AUC within each trading day: a crude split check, no interval
            dates_m = np.array([x["date_utc"] for x in maker])[m]
            by_day = {}
            for dd in sorted(str(x) for x in set(dates_m)):
                sel = np.array([str(x) == dd for x in dates_m])
                if sel.sum() >= 4 and len(set(lab[sel])) == 2:
                    by_day[str(dd)] = r(auc(vv[sel], lab[sel]), 3)
            block[lab_name] = {
                "n": int(m.sum()),
                "winners": int(lab.sum()),
                "losers": int((~lab).sum()),
                "median_win": r(med_w, 3),
                "median_lose": r(med_l, 3),
                "auc": r(res["est"], 3),
                "auc_lo": r(res["lo"], 3),
                "auc_hi": r(res["hi"], 3),
                "p": r(res["p"], 4),
                "clusters": int(np.unique(gg).size),
                "auc_by_day": by_day,
            }
            tests[f"{name}|{lab_name}"] = res["p"]
        # effect of the feature on the outcome itself (cents), binary and rank
        for oname, y in (("m30", out_m30), ("settle", out_set)):
            m = np.isfinite(vals) & np.isfinite(y)
            if m.sum() < 8:
                block[f"{oname}_effect"] = None
                continue
            if kind == "bin":
                d = cluster_diff(y[m], vals[m], g_all[m])
                block[f"{oname}_effect"] = {
                    "type": "diff",
                    "n_on": d["n_on"],
                    "n_off": d["n_off"],
                    "diff_c": r(d.get("diff"), 2),
                    "lo": r(d.get("lo"), 2),
                    "hi": r(d.get("hi"), 2),
                    "p": r(d.get("p"), 4),
                    "mean_on": r(d.get("mean_on"), 2),
                    "mean_off": r(d.get("mean_off"), 2),
                }
            else:
                sub_v, sub_y, sub_g = vals[m], y[m], g_all[m]

                def rho_sub(idx, a=sub_v, b=sub_y):
                    rr_, _ = stats.spearmanr(a[idx], b[idx])
                    return None if not np.isfinite(rr_) else float(rr_)

                res = cluster_boot(
                    rho_sub,
                    sub_g,
                    B,
                    seed + zlib.crc32(f"{name}|rho|{oname}".encode()) % 100000,
                    0.0,
                )
                block[f"{oname}_effect"] = {
                    "type": "spearman",
                    "n": int(m.sum()),
                    "rho": r(res["est"], 3),
                    "lo": r(res["lo"], 3),
                    "hi": r(res["hi"], 3),
                    "p": r(res["p"], 4),
                }
                tests[f"{name}|rho_{oname}"] = res["p"]
        out.append(block)
    q = bh({k: v for k, v in tests.items() if k.endswith(("|W30", "|Ws"))})
    for block in out:
        for lab_name in ("W30", "Ws"):
            if block.get(lab_name):
                block[lab_name]["bh_q"] = r(q.get(f"{block['feature']}|{lab_name}"), 4)
    return out, q


def window_summary(wins):
    maker = [w for w in wins if w["maker_fills"] > 0]
    tot = sum(w["pnl_maker_usd"] for w in maker)
    srt = sorted(maker, key=lambda w: w["pnl_maker_usd"], reverse=True)
    best2 = sum(w["pnl_maker_usd"] for w in srt[:2])
    worst2 = sum(w["pnl_maker_usd"] for w in srt[-2:])
    pos = sum(w["pnl_maker_usd"] for w in maker if w["pnl_maker_usd"] > 0)
    neg = sum(w["pnl_maker_usd"] for w in maker if w["pnl_maker_usd"] < 0)
    wins_n = sum(1 for w in maker if w["pnl_maker_usd"] > 0)
    rng_pnl = [
        (w["mid_range_c"], w["pnl_maker_usd"]) for w in maker if np.isfinite(w["mid_range_c"])
    ]
    rho_rng = (
        stats.spearmanr([a for a, _ in rng_pnl], [b for _, b in rng_pnl])
        if len(rng_pnl) > 3
        else None
    )
    chop = [(w["chop_ratio"], w["pnl_maker_usd"]) for w in maker if w["chop_ratio"] is not None]
    rho_chop = (
        stats.spearmanr([a for a, _ in chop], [b for _, b in chop]) if len(chop) > 3 else None
    )
    peak = [(w["peak_abs_q"], w["pnl_maker_usd"]) for w in maker]
    rho_peak = (
        stats.spearmanr([a for a, _ in peak], [b for _, b in peak]) if len(peak) > 3 else None
    )
    return {
        "windows_with_maker_fills": len(maker),
        "windows_positive": wins_n,
        "total_maker_usd": r(tot, 4),
        "sum_positive_windows_usd": r(pos, 4),
        "sum_negative_windows_usd": r(neg, 4),
        "best_two_usd": r(best2, 4),
        "worst_two_usd": r(worst2, 4),
        "spearman_range_vs_pnl": None
        if rho_rng is None
        else {"rho": r(rho_rng[0], 3), "p": r(rho_rng[1], 4)},
        "spearman_chop_vs_pnl": None
        if rho_chop is None
        else {"rho": r(rho_chop[0], 3), "p": r(rho_chop[1], 4)},
        "spearman_peak_inventory_vs_pnl": None
        if rho_peak is None
        else {"rho": r(rho_peak[0], 3), "p": r(rho_peak[1], 4)},
    }


# ---------------------------------------------------------------- candidate rules


def rule_defs():
    """Candidate filters: a fill is removed when the rule fires. Each threshold is a round
    number chosen from the feature table before the rule was written (not scanned over), so
    the family is still small and selection is not hidden. Fill removal approximates a quote
    that would have been pulled at the same moment; it ignores replacement fills."""
    return [
        (
            "R1 no fill on the wrong side of K (index vs K, against us)",
            lambda x: x["spot_k_al_bp"] is not None and x["spot_k_al_bp"] < 0,
        ),
        (
            "R2 no fill after spot moved 1 bp or more against us in the last 1 s",
            lambda x: x["spot1_al_bp"] is not None and x["spot1_al_bp"] <= -1.0,
        ),
        (
            "R3 no fill against a 60 s venue trend of 3c or more",
            lambda x: x["trend60_al_c"] is not None and x["trend60_al_c"] <= -3.0,
        ),
        (
            "R4 no fill when the 5 s tape flow (own prints removed) is with us",
            lambda x: x.get("flow5_exown_al") is not None and x["flow5_exown_al"] > 0,
        ),
        (
            "R5 control: no fill within 0.5 s of the quote (the Dec 7 finding)",
            lambda x: x["instant"] is True,
        ),
    ]


def evaluate_rules(maker, B, seed, union_of=4, exclude_slug=None):
    """Each candidate rule (and the union of the first `union_of`, to show overlap) on the same
    fills: fills kept, outcome per contract, total settlement P&L change with a window-clustered
    bootstrap interval, the change in each trading day, and BH q-values across the rules."""
    out = []
    g = np.array([x["slug"] for x in maker])
    settle_usd = np.array(
        [x["qty"] * x["marks"].get("settle", np.nan) / 100.0 for x in maker], float
    )
    qty = np.array([x["qty"] for x in maker], float)
    m30 = np.array([x["marks"].get("30", np.nan) for x in maker], float)
    dates = np.array([x["date_utc"] for x in maker])
    ok_s = np.isfinite(settle_usd)
    not_excl = np.array([x["slug"] != exclude_slug for x in maker])
    named = rule_defs()
    fires = [np.array([bool(fn(x)) for x in maker]) for _, fn in named]

    def summarise(name, fire, control=False):
        keep = ~fire
        rem = fire & ok_s

        def delta_stat(idx, fire=fire):
            f = fire[idx] & ok_s[idx]
            return float(-settle_usd[idx][f].sum())

        boot = cluster_boot(delta_stat, g, B, seed + zlib.crc32(name.encode()) % 100000, 0.0)
        dates_info = {}
        for d in sorted(set(dates)):
            md = dates == d
            fd = fire & md
            kd = keep & md
            dates_info[d] = {
                "removed": int(fd.sum()),
                "removed_m30_c": r(np.nanmean(m30[fd]) if np.isfinite(m30[fd]).any() else None, 2),
                "kept_m30_c": r(np.nanmean(m30[kd]) if np.isfinite(m30[kd]).any() else None, 2),
                "removed_settle_c": r(
                    100.0 * settle_usd[fd & ok_s].sum() / qty[fd & ok_s].sum()
                    if qty[fd & ok_s].sum() > 0
                    else None,
                    2,
                ),
                "kept_settle_c": r(
                    100.0 * settle_usd[kd & ok_s].sum() / qty[kd & ok_s].sum()
                    if qty[kd & ok_s].sum() > 0
                    else None,
                    2,
                ),
                "delta_usd": r(-settle_usd[fd & ok_s].sum(), 4),
            }
        return {
            "rule": name,
            "control": control,
            "fired": int(fire.sum()),
            "kept": int(keep.sum()),
            "of": int(len(maker)),
            "removed_settle_c_per_contract": r(
                100.0 * settle_usd[rem].sum() / qty[rem].sum() if qty[rem].sum() > 0 else None, 2
            ),
            "kept_settle_c_per_contract": r(
                100.0 * settle_usd[keep & ok_s].sum() / qty[keep & ok_s].sum()
                if qty[keep & ok_s].sum() > 0
                else None,
                2,
            ),
            "baseline_settle_c_per_contract": r(
                100.0 * settle_usd[ok_s].sum() / qty[ok_s].sum() if qty[ok_s].sum() > 0 else None, 2
            ),
            "removed_m30_c": r(
                np.nanmean(m30[fire]) if fire.any() and np.isfinite(m30[fire]).any() else None, 2
            ),
            "kept_m30_c": r(
                np.nanmean(m30[keep]) if keep.any() and np.isfinite(m30[keep]).any() else None, 2
            ),
            "baseline_m30_c": r(np.nanmean(m30) if np.isfinite(m30).any() else None, 2),
            "baseline_settle_usd": r(settle_usd[ok_s].sum(), 4),
            "delta_usd_if_removed": r(-settle_usd[rem].sum(), 4),
            "delta_usd_without_excluded_window": r(-settle_usd[rem & not_excl].sum(), 4),
            "excluded_window": exclude_slug,
            "delta_usd_boot": {k: r(v, 4) for k, v in boot.items()},
            "p_boot": r(boot["p"], 4),
            "by_date": dates_info,
        }

    for (name, _), fire in zip(named, fires, strict=True):
        out.append(summarise(name, fire, control=name.startswith("R5")))
    if union_of:
        uni = np.zeros(len(maker), bool)
        for fire in fires[:union_of]:
            uni |= fire
        out.append(
            summarise(f"union of R1 to R{union_of} (overlap check, not a separate rule)", uni)
        )
    q = bh({o["rule"]: o["p_boot"] for o in out if not o["rule"].startswith("union")})
    for o in out:
        o["bh_q"] = r(q.get(o["rule"]), 4)
    return out


# ---------------------------------------------------------------- quoting checks


def quoting_checks(events, placed, books: Books, rows):
    out = {}
    canc = {}
    for e in events:
        if e["kind"] == "canceled":
            canc.setdefault(e["id"], e)
    life = []
    why = Counter()
    for oid, p in placed.items():
        c = canc.get(oid)
        if c is None:
            continue
        why[c.get("why", "")] += 1
        life.append((c["send_t"] - p["send_t"], c.get("why", "")))
    lifes = np.array([x for x, _ in life]) if life else np.array([])
    rq = np.array([x for x, w in life if w == "requote"]) if life else np.array([])
    out["cancel_reasons"] = dict(why.most_common())
    out["quote_life_s"] = {
        "n_cancelled": int(lifes.size),
        "p50": r(float(np.median(lifes)), 3) if lifes.size else None,
        "requote_p50": r(float(np.median(rq)), 3) if rq.size else None,
        "requote_share_under_1s": r(float((rq < 1.0).mean()), 3) if rq.size else None,
    }
    # depth of placed orders behind the recorded touch at send time
    fill_ids = {x["order"] for x in rows if not x["ghost"] and not x["exit"]}
    depth_rows = []
    for oid, p in placed.items():
        if p.get("run") is None or p.get("send_t") is None:
            continue
        start = math.floor(p["send_t"] / 300.0) * 300.0
        slug = slug_for(start)
        th = books.last_touch(slug, p["send_t"])
        if th is None or th[2] > 1.0:
            continue
        bb, ba, _ = th
        dep = (bb - p["price"]) * 100.0 if p["side"] == "bid" else (p["price"] - ba) * 100.0
        depth_rows.append((dep, oid in fill_ids, p["run"]))
    if depth_rows:
        dep = np.array([d for d, _, _ in depth_rows])
        filled = np.array([f for _, f, _ in depth_rows])
        buckets = {
            "at_or_inside_touch": dep <= 0.5,
            "1c": (dep > 0.5) & (dep <= 1.5),
            "2_3c": (dep > 1.5) & (dep <= 3.5),
            "4c_plus": dep > 3.5,
        }
        out["placed_depth"] = {
            "n": int(dep.size),
            "median_depth_c": r(float(np.median(dep)), 2),
            "buckets": {
                k: {
                    "n": int(v.sum()),
                    "filled": int(filled[v].sum()),
                    "fill_rate": r(float(filled[v].mean()), 3) if v.any() else None,
                }
                for k, v in buckets.items()
            },
        }
    # kill switches, breakers, reconciliation anomalies
    kinds = Counter()
    for e in events:
        if e["kind"] in ("kill_switch",) and e.get("state") in ("tripped", "latched"):
            kinds[e["name"]] += 1
        elif e["kind"] in (
            "breaker",
            "position_mismatch",
            "stage_error",
            "order_lookup_failed",
            "flatten",
            "balance_pending",
        ):
            kinds[e["kind"]] += 1
    out["trip_and_anomaly_counts"] = dict(kinds.most_common())
    return out


# ---------------------------------------------------------------- main


def _f(x, nd=2):
    return "-" if x is None else f"{x:.{nd}f}"


def print_report(out: dict) -> None:
    """A compact text view of the JSON, for the terminal."""
    s = out["summary"]
    print(
        f"cutoff {s['cutoff_utc']}; maker fills {s['maker_non_ghost']} "
        f"(private-time {s['maker_private_time']}, estimated {s['maker_estimated_time']}); "
        f"ghosts {s['ghosts']}; taker exits {s['taker_exits']}; "
        f"windows {s['windows_with_maker_fills']}"
    )
    print(
        f"settlement source {s['maker_settle_source']}; window_result reconciliation max gap "
        f"{s['window_result_recon_max_abs_usd']} USD over {s['window_result_recon_n']} windows"
    )
    print("\nKPI (maker, non-ghost; c per contract, window-clustered 95% t interval)")
    hdr = f"{'block':28s} {'fills':>5s} {'win':>4s} | "
    hdr += " ".join(f"{h:>14s}" for h in ("1 s", "5 s", "30 s", "settle"))
    print(hdr + " | settle USD")
    for b in out["kpi_blocks"]:
        cells = []
        for h in ("1", "5", "30", "settle"):
            c = b[f"c_per_contract_{h}"]
            cells.append(f"{_f(c.get('mean'))} [{_f(c.get('lo'), 1)},{_f(c.get('hi'), 1)}]")
        print(
            f"{b['label']:28s} {b['fills']:5d} {b['windows']:4d} | "
            + " ".join(f"{c:>14s}" for c in cells)
            + f" | {_f(b['settle_usd'], 2)}"
        )
    print("\nWin vs loss: AUC (winner > loser), window-bootstrap 95% interval; BH q over all tests")

    def _q(b):
        q = (b.get("Ws") or {}).get("bh_q")
        return 1.0 if q is None else q

    rows_ = sorted(out["features"], key=_q)
    for b in rows_[:14]:
        w = b.get("Ws") or {}
        w30 = b.get("W30") or {}
        print(
            f"  {b['feature']:18s} n{b['n']:4d}  settle AUC {_f(w.get('auc'))} "
            f"[{_f(w.get('auc_lo'))},{_f(w.get('auc_hi'))}] q{_f(w.get('bh_q'), 3)} "
            f"day {w.get('auc_by_day')}  | 30 s AUC {_f(w30.get('auc'))} q{_f(w30.get('bh_q'), 3)}"
        )
    print("\nCandidate rules (fills removed on the same sample; settle c/contract kept vs removed)")
    for rr in out["rules"]:
        d = rr["delta_usd_boot"]
        days = {k: v["delta_usd"] for k, v in rr["by_date"].items()}
        print(
            f"  {rr['rule'][:70]:70s} kept {rr['kept']:3d}/{rr['of']}  "
            f"removed {_f(rr['removed_settle_c_per_contract'], 1)} "
            f"kept {_f(rr['kept_settle_c_per_contract'], 1)}  "
            f"dUSD {_f(d.get('est'))} [{_f(d.get('lo'))},{_f(d.get('hi'))}] "
            f"q{_f(rr.get('bh_q'), 3)} days {days}"
        )
    ws = out["window_summary"]
    print(
        f"\nWindows: {ws['windows_with_maker_fills']} with fills, "
        f"{ws['windows_positive']} positive; "
        f"total maker {ws['total_maker_usd']} USD; best two {ws['best_two_usd']}, "
        f"worst two {ws['worst_two_usd']}; "
        f"range vs P&L {ws['spearman_range_vs_pnl']}; chop vs P&L {ws['spearman_chop_vs_pnl']}"
    )
    print(f"wrote json; runs {out['runs']}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=str(ROOT / "reports" / "win_loss_analysis.json"))
    ap.add_argument("--boot", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=20261208)
    ap.add_argument(
        "--until",
        type=float,
        default=None,
        help="epoch seconds: drop every record after this time, so a live run's "
        "later writes cannot change the numbers (default: all records)",
    )
    args = ap.parse_args(argv)

    fills_raw = read_jsonl(sorted(LIVE.glob("fills_2026-12-0*.jsonl")))
    events = read_jsonl(sorted(LIVE.glob("events_2026-12-0*.jsonl")))
    decisions = read_jsonl(sorted(LIVE.glob("decisions_2026-12-0*.jsonl")))
    if args.until is not None:
        # keep only windows that had ended by the cutoff, so no window is cut in the middle
        fills_raw = [
            x
            for x in fills_raw
            if x.get("t", 0) <= args.until
            and (x.get("kind") != "fill" or (x.get("window_end") or 0) <= args.until)
        ]
        keep_fids = {x["fid"] for x in fills_raw if x.get("kind") == "fill"}
        fills_raw = [x for x in fills_raw if x.get("kind") == "fill" or x.get("id") in keep_fids]
        events = [x for x in events if x.get("t", 0) <= args.until]
        decisions = [x for x in decisions if x.get("t", 0) <= args.until]
    rec_books = load_books(args.until)
    last_rec_ms = max((v[0][-1] for v in rec_books.values() if v[0].size), default=0.0)
    books = Books(merge_books(rec_books, decision_books(decisions, float(last_rec_ms))))
    # the recorder's last frame, for the record: later windows use the decision log's venue quotes
    recorder_last_utc = datetime.fromtimestamp(last_rec_ms / 1000.0, UTC).isoformat(
        timespec="seconds"
    )

    rows, placed, flatten_checks = build(fills_raw, events, decisions, books)
    runs = []
    for e in events:
        if e["kind"] == "start" and e.get("run") and e["run"] not in runs:
            runs.append(e["run"])
    for x in rows:
        if x["run"] not in runs:
            runs.append(x["run"])

    # the analysis set: maker, non-ghost, not an estimated-time fill
    maker_all = [x for x in rows if not x["ghost"] and not x["exit"]]
    feat_set = [x for x in maker_all if x["t_src"] == "private"]
    ghosts = [x for x in rows if x["ghost"]]
    exits = [x for x in rows if x["exit"]]

    kpis = run_kpis(maker_all, runs, args.boot, args.seed)
    feats, q_feat = feature_table(feat_set, args.boot, args.seed)
    wins = window_table(rows, events, books)
    wsum = window_summary(wins)
    # Sensitivity: the key features with the single worst window (by maker P&L) left out, so a
    # window that carries the loss cannot make a feature look strong or weak on its own.
    worst = min((w for w in wins if w["maker_fills"] > 0), key=lambda w: w["pnl_maker_usd"])
    sens = {
        "left_out_window": worst["slug"],
        "left_out_run": worst["run"],
        "left_out_pnl_usd": r(worst["pnl_maker_usd"], 4),
        "features": {},
    }
    for name in ("instant", "trend60_al_c", "spot_k_al_bp", "flow5_exown_al", "spot1_al_bp"):
        vals = np.array(
            [np.nan if x.get(name) is None else float(x[name]) for x in feat_set], float
        )
        keep_m = np.array([x["slug"] != worst["slug"] for x in feat_set])
        g_s = np.array([x["slug"] for x in feat_set])
        block = {}
        for lab_name, y in (
            ("settle", np.array([x["marks"].get("settle", np.nan) for x in feat_set], float)),
            ("W30", np.array([x["marks"].get("30", np.nan) for x in feat_set], float)),
        ):
            m = keep_m & np.isfinite(vals) & np.isfinite(y) & (y != 0)
            if m.sum() < 8 or len(set(y[m] > 0)) < 2:
                block[lab_name] = None
                continue
            vv, lab, gg = vals[m], (y[m] > 0), g_s[m]

            def st(idx, vv=vv, lab=lab):
                a = auc(vv[idx], lab[idx])
                return a if np.isfinite(a) else None

            res = cluster_boot(st, gg, args.boot, args.seed + 3, 0.5)
            block[lab_name] = {
                "n": int(m.sum()),
                "auc": r(res["est"], 3),
                "lo": r(res["lo"], 3),
                "hi": r(res["hi"], 3),
                "p": r(res["p"], 4),
            }
        sens["features"][name] = block
    rules = evaluate_rules(feat_set, args.boot, args.seed, exclude_slug=worst["slug"])
    checks = quoting_checks(events, placed, books, rows)

    # reconciliation: app window P&L vs settlement-mark P&L (ghosts included)
    recon = []
    for w in wins:
        if w["window_result_pnl"] is None:
            continue
        recon.append(w["window_result_pnl"] - (w["pnl_maker_usd"] + w["pnl_ghost_usd"]))
    recon_abs = [abs(x) for x in recon]

    # exits and ghosts in the window totals
    summary = {
        "run_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "recorder_books_last_frame_utc": recorder_last_utc,
        "fills_with_decision_book_fallback": int(
            sum(1 for x in feat_set if x["t"] * 1000.0 > last_rec_ms)
        ),
        "cutoff_epoch": args.until,
        "cutoff_utc": None
        if args.until is None
        else datetime.fromtimestamp(args.until, UTC).isoformat(timespec="seconds"),
        "fill_records": len(rows),
        "maker_non_ghost": len(maker_all),
        "maker_private_time": len(feat_set),
        "maker_estimated_time": len(maker_all) - len(feat_set),
        "maker_settle_source": dict(Counter(x["settle_src"] or "none" for x in maker_all)),
        "ghosts": len(ghosts),
        "ghost_settle_usd": r(
            sum(x["qty"] * (x["ghost_settle_c"] or 0.0) / 100 for x in ghosts), 4
        ),
        "taker_exits": len(exits),
        "exit_contracts": r(sum(x["qty"] for x in exits), 2),
        "windows_with_maker_fills": wsum["windows_with_maker_fills"],
        "window_result_recon_max_abs_usd": r(max(recon_abs), 4) if recon_abs else None,
        "window_result_recon_n": len(recon),
        "feature_set_fills": len(feat_set),
        "label_counts_m30": {
            "win": int(sum(1 for x in feat_set if x["marks"].get("30", 0) > 0)),
            "lose": int(sum(1 for x in feat_set if x["marks"].get("30", 0) < 0)),
            "tie_or_missing": int(
                sum(1 for x in feat_set if x["marks"].get("30", 0) == 0 or "30" not in x["marks"])
            ),
        },
        "label_counts_settle": {
            "win": int(sum(1 for x in feat_set if x["marks"].get("settle", 0) > 0)),
            "lose": int(sum(1 for x in feat_set if x["marks"].get("settle", 0) < 0)),
            "tie_or_missing": int(
                sum(
                    1
                    for x in feat_set
                    if x["marks"].get("settle", 0) == 0 or "settle" not in x["marks"]
                )
            ),
        },
        "instant_fills": int(sum(1 for x in feat_set if x["instant"])),
        "cancel_race_fills": int(sum(1 for x in feat_set if x["cancel_race"])),
        "bh_q_family_size": len(q_feat),
        "flatten_checks": flatten_checks,
    }
    out = {
        "summary": summary,
        "kpi_blocks": kpis,
        "leave_out_worst_window": sens,
        "features": feats,
        "windows": wins,
        "window_summary": wsum,
        "rules": rules,
        "quoting_checks": checks,
        "runs": runs,
        "notes": [
            "Maker set excludes ghosts (t_src ghost) and taker exits; estimated-time fills are "
            "in KPI settle totals only.",
            "Feature and label analysis uses private-time maker fills (feature_set_fills).",
            "Intervals are window-clustered; with about 20 windows they are rough and the "
            "bootstrap p-values approximate.",
            "Rule effects remove fills on the same sample and ignore replacement fills; "
            "they are not a backtest.",
        ],
    }
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w") as fh:
        json.dump(_clean(out), fh, indent=1, default=str, allow_nan=False)
    print_report(out)
    print(f"wrote {out_path}")


if __name__ == "__main__":
    sys.exit(main())
