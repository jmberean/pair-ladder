"""Offline test of "when not to quote" and "when to quote" for the BTC 5m maker (research only).

The model does not predict price. On a 1 s grid, inside each window, with the mid in the band and
more than 60 s before close, a hypothetical 1-contract maker quote is placed at the touch (a bid at
the best bid, an ask at the best ask). It lives until the touch on its side moves (its cancel lands
65 ms after that frame), 10 s pass, or 60 s before close. Fills come from the queue model of
scripts/calibrate_fill_model.py (35 ms to live; half credit, strict reported too) on the complete
Time & Sales tape. Outcome P&L in cents per contract: the 30 s markout side x (mid at fill + 30 s
- price) if filled, else 0. Settlement P&L is the robustness check.

Models, both on features known at placement: a logistic regression of a bad fill (filled and worse
than -1c), with its threshold chosen on training data; and a depth-2 gradient boosting regressor of
expected P&L. Policies: skip when the logistic p(bad) is above the training-chosen threshold, skip
when the predicted P&L is below 0, and "best moments" that quote only in the top 10% or 25% of
training-set predictions. Walk-forward: 2-hour test blocks, expanding training set of windows that
ended before the block. The window is the statistical unit (cluster t with G - 1 df).

  uv run python scripts/quote_filter_test.py [--json reports/quote_filter_test.json]

Reads data/us/btc-5m (books, T&S, stream trades, markets), data/signals/coinbase (BTC-USD trades)
and reports/live_fills_20261207.csv. Writes only the JSON report.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
from scipy import optimize, stats

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import loader  # noqa: E402
from strategy.live.params import LiveParams  # noqa: E402

US = ROOT / "data" / "us" / "btc-5m"
COINBASE = ROOT / "data" / "signals" / "coinbase"
LIVE_CSV = ROOT / "reports" / "live_fills_20261207.csv"
OUT = ROOT / "reports" / "quote_filter_test.json"

LIVE_OFFSET_MS = 35  # calibrate_fill_model.LIVE_S
CANCEL_MS = 65  # calibrate_fill_model.CANCEL_S
TIMEOUT_MS = 10_000
NO_NEW_MS = 60_000
MARKOUT_MS = 30_000
BAD_C = 1.0
JUMP_C = 2.0
JUMP_CAP_S = 300.0
GRID_START_MS = 5_000  # features look back 5 s, so the first 5 s of a window get no candidates
GRID_MAX_DEV = 0.4
LEVELS = 10
EPS = 1e-9
PX_TOL = 5e-5
OPEN = "MARKET_STATE_OPEN"
WINDOW_MS = 300_000
WARM_UP_MS = 6 * 3_600_000
BLOCK_MS = 2 * 3_600_000
BANDS = {"0.0-0.4": (0.0, 0.4), "0.2-0.4": (0.2, 0.4)}
CREDITS = {"half": 0.5, "strict": 0.0}
PRIMARY = ("0.0-0.4", "half")
MOMENTUM = [(0.25, "0.25s"), (0.5, "0.5s"), (1.0, "1s"), (2.0, "2s"), (5.0, "5s")]
FEATURES = [
    "spread_c",
    "imbalance_side",
    "own_size_log",
    "opp_size_log",
    "own_deep_log",
    "opp_deep_log",
    *[f"mid_chg_{n}_c" for _, n in MOMENTUM],
    "touch_chg_1s",
    "touch_chg_5s",
    "own_size_chg_0.5s",
    "own_size_chg_1s",
    "ts_vol_1s_log",
    "ts_vol_5s_log",
    "flow_1s_side",
    "flow_5s_side",
    "spot_1s_bp_side",
    "spot_5s_bp_side",
    "since_jump_s",
    "secs_to_close",
    "abs_dev",
    "secs_since_open",
    "is_bid",
]
BOOK_COLS = [
    "recv_ms", "slug", "state", "best_bid", "best_ask", "bid_size", "ask_size",
    "bid_px", "bid_sz", "ask_px", "ask_sz",
]  # fmt: skip
STREAM_COLS = ["recv_ms", "trade_ms", "slug", "trade_id", "price", "qty", "taker_buys_up"]


# --- parameters and small helpers -----------------------------------------------------------


def btc_params() -> LiveParams:
    """The BTC 5m live parameters: [live], then [live_5m], as cli._asset_params merges them."""
    cfg = loader.load("live_us")
    live = {**dict(cfg.get("live", {})), **dict(cfg.get("live_5m", {})), "horizon": "5m"}
    return LiveParams.from_config({**cfg, "live": live})


def _f(s: pl.Series) -> np.ndarray:
    return s.cast(pl.Float64).fill_null(np.nan).to_numpy()


def _ffill(a: np.ndarray) -> np.ndarray:
    n = a.size
    if n == 0:
        return a.copy()
    idx = np.where(~np.isnan(a), np.arange(n), 0)
    np.maximum.accumulate(idx, out=idx)
    return a[idx]


def cluster_t(x: np.ndarray, g: np.ndarray) -> dict[str, Any]:
    """Mean with a window-clustered t interval (G - 1 df), as scripts/replay_alt_quotes.py."""
    n = x.size
    if n == 0:
        return {"n": 0, "G": 0, "mean": None, "lo": None, "hi": None}
    m = float(x.mean())
    _, inv = np.unique(g, return_inverse=True)
    inv = inv.ravel()
    G = int(inv.max()) + 1
    if G < 2:
        return {"n": n, "G": G, "mean": m, "lo": None, "hi": None}
    s = np.bincount(inv, weights=x - m, minlength=G)
    se = math.sqrt(float((s**2).sum()) * G / (G - 1)) / n
    q = float(stats.t.ppf(0.975, G - 1))
    return {"n": n, "G": G, "mean": m, "lo": m - q * se, "hi": m + q * se}


def iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%MZ")


# --- data -----------------------------------------------------------------------------------


def load_markets() -> pl.DataFrame:
    return (
        pl.read_parquet(str(US / "markets" / "*" / "*.parquet"))
        .select("slug", "window_start", "window_end", "up_won", pl.col("tick").fill_null(0.01))
        .filter(pl.col("up_won").is_not_null())
        .unique("slug")
        .sort("window_start")
    )


def day_span(d: Path) -> tuple[int, int]:
    """A T&S trading day D covers (D-1 22:00, D 22:00] UTC, in ms."""
    day = datetime.fromisoformat(d.name.removeprefix("date=")).replace(tzinfo=UTC)
    end = day.replace(hour=22)
    return int((end - timedelta(days=1)).timestamp() * 1000), int(end.timestamp() * 1000)


def scan_files(
    files: list[Path], cols: list[str], filt: pl.Expr
) -> tuple[pl.DataFrame | None, list[str]]:
    """Read each parquet file that is complete; a file still being written is skipped."""
    parts, skipped = [], []
    for f in files:
        try:
            df = (
                pl.scan_parquet(str(f), extra_columns="ignore", missing_columns="insert")
                .select(cols)
                .filter(filt)
                .collect()
            )
        except Exception:  # no footer yet, or unreadable
            skipped.append(f.name)
            continue
        if df.height:
            parts.append(df)
    return (pl.concat(parts) if parts else None), skipped


def _levels(px_lists: list, sz_lists: list, best: np.ndarray, best_sz: np.ndarray):
    """Top LEVELS of each frame, padded with NaN prices and zero sizes."""
    n = best.size
    px = np.full((n, LEVELS), np.nan)
    sz = np.zeros((n, LEVELS))
    for i in range(n):
        pxs = px_lists[i]
        if pxs:
            szs = sz_lists[i] or []
            m = min(len(pxs), len(szs), LEVELS)
            px[i, :m] = [np.nan if v is None else v for v in pxs[:m]]
            sz[i, :m] = [0.0 if v is None else v for v in szs[:m]]
        elif not np.isnan(best[i]):
            px[i, 0] = best[i]
            sz[i, 0] = 0.0 if np.isnan(best_sz[i]) else best_sz[i]
    return px, sz


def book_arrays(g: pl.DataFrame) -> dict[str, Any]:
    """One window's book frames. Only OPEN frames feed the fill model and the features (as in
    calibrate_fill_model.load_books); nonopen_t lets a candidate check the last frame's state."""
    t = g["recv_ms"].to_numpy().astype(np.int64)
    is_open = (g["state"] == OPEN).to_numpy()
    bb, ba = _f(g["best_bid"]), _f(g["best_ask"])
    bpx, bsz = _levels(g["bid_px"].to_list(), g["bid_sz"].to_list(), bb, _f(g["bid_size"]))
    apx, asz = _levels(g["ask_px"].to_list(), g["ask_sz"].to_list(), ba, _f(g["ask_size"]))
    o = is_open
    ot = t[o]
    obb, oba = bb[o], ba[o]
    two = ~np.isnan(obb) & ~np.isnan(oba)
    midff = _ffill(np.where(two, (obb + oba) / 2, np.nan))
    jump = np.abs(np.diff(midff, prepend=np.nan)) >= JUMP_C / 100
    lastjump = _ffill(np.where(jump, ot.astype(float), np.nan))
    chg = np.zeros(ot.size)
    chg[1:] = (obb[1:] != obb[:-1]) | (oba[1:] != oba[:-1])
    return {
        "ot": ot,
        "ot_l": ot.tolist(),
        "obb": obb,
        "oba": oba,
        "obpx": bpx[o],
        "obsz": bsz[o],
        "oapx": apx[o],
        "oasz": asz[o],
        "midff": midff,
        "lastjump": lastjump,
        "cpad": np.concatenate([[0.0], np.cumsum(chg)]),
        "nonopen_t": t[~o],
    }


def trade_arrays(ms: np.ndarray, px: np.ndarray, q: np.ndarray) -> dict[str, Any]:
    cs = np.concatenate([[0.0], np.cumsum(q)])
    return {
        "t": ms.astype(np.int64),
        "px": px.astype(float),
        "q": q.astype(float),
        "cs": cs,
        "t_l": ms.astype(np.int64).tolist(),
        "px_l": px.astype(float).tolist(),
        "q_l": q.astype(float).tolist(),
    }


EMPTY_TRADES = trade_arrays(np.array([], np.int64), np.array([]), np.array([]))


def load_tns(dirs: list[Path], slugs: list[str]) -> dict[str, dict[str, Any]]:
    parts = []
    for d in dirs:
        for f in sorted(d.glob("*.parquet")):
            parts.append(
                pl.scan_parquet(str(f))
                .select("ts_ns", "slug", "price", "qty")
                .filter(pl.col("slug").is_in(slugs))
                .collect()
            )
    df = pl.concat(parts).with_columns((pl.col("ts_ns") // 1_000_000).alias("ms"))
    df = df.sort(["slug", "ms"], maintain_order=True)
    out = {}
    for key, g in df.partition_by("slug", as_dict=True).items():
        slug = key[0] if isinstance(key, tuple) else key
        out[slug] = trade_arrays(g["ms"].to_numpy(), g["price"].to_numpy(), g["qty"].to_numpy())
    return out


def load_stream(slugs: list[str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Retail stream prints (incomplete), by receipt time, signed by the taker side (Up terms)."""
    df, skipped = scan_files(
        sorted((US / "trades").glob("date=*/*.parquet")),
        STREAM_COLS,
        pl.col("slug").is_in(slugs),
    )
    if df is None:
        return {}, skipped
    df = (
        df.unique(subset=["slug", "trade_id", "trade_ms"], keep="first")
        .with_columns(
            pl.when(pl.col("taker_buys_up"))
            .then(pl.col("qty"))
            .otherwise(-pl.col("qty"))
            .alias("signed")
        )
        .sort(["slug", "recv_ms"], maintain_order=True)
    )
    out = {}
    for key, g in df.partition_by("slug", as_dict=True).items():
        slug = key[0] if isinstance(key, tuple) else key
        out[slug] = trade_arrays(
            g["recv_ms"].to_numpy(), g["price"].to_numpy(), g["signed"].to_numpy()
        )
    return out, skipped


def load_coinbase() -> tuple[dict[str, np.ndarray], list[str]]:
    df, skipped = scan_files(
        sorted((COINBASE / "trades").glob("date=*/*.parquet")),
        ["recv_ms", "trade_id", "product", "price"],
        pl.col("product") == "BTC-USD",
    )
    if df is None:
        raise SystemExit("no Coinbase BTC-USD trades found")
    df = df.unique(subset=["trade_id"], keep="first").sort("recv_ms")
    return {
        "t": df["recv_ms"].to_numpy().astype(np.int64),
        "p": df["price"].to_numpy().astype(float),
    }, skipped


def _asof_px(cb: dict[str, np.ndarray], x: np.ndarray) -> np.ndarray:
    j = np.searchsorted(cb["t"], x, side="right") - 1
    return np.where(j >= 0, cb["p"][np.maximum(j, 0)], np.nan)


# --- the fill model and the quoting lifecycle (calibrate_fill_model.py) ---------------------


def level_sizes(bk: dict[str, Any], idx: np.ndarray, side: int, P: Any) -> np.ndarray:
    """Displayed size at price P in OPEN frames idx; 0 where P improves the best (as in
    calibrate_fill_model.level_size); NaN where idx < 0."""
    i = np.asarray(idx, dtype=np.int64)
    ok = i >= 0
    ic = np.where(ok, i, 0)
    if side > 0:
        top, px, sz = bk["obb"][ic], bk["obpx"][ic], bk["obsz"][ic]
        blocked = top + EPS < P
    else:
        top, px, sz = bk["oba"][ic], bk["oapx"][ic], bk["oasz"][ic]
        blocked = top - EPS > P
    Pb = np.broadcast_to(np.asarray(P, dtype=float), i.shape)
    m = np.abs(px - Pb[:, None]) < PX_TOL
    s = np.where(m, sz, 0.0).sum(axis=1)
    s = np.where(blocked | np.isnan(top), 0.0, s)
    return np.where(ok, s, np.nan)


def simulate(bk, tp, side: int, P: float, t_ms: int, dead_ms: int, credit: float) -> int:
    """Fill time (ms) or -1, as calibrate_fill_model.simulate. Prints strictly through P fill;
    prints at P fill once their volume passes the queue ahead, which falls by `credit` times
    each unexplained drop in displayed size at P."""
    ot_l = bk["ot_l"]
    live = t_ms + LIVE_OFFSET_MS
    k0 = bisect.bisect_right(ot_l, live) - 1
    if k0 < 0:
        return -1
    kend = bisect.bisect_right(ot_l, dead_ms)
    S = level_sizes(bk, np.arange(k0, kend), side, P).tolist()
    Qcur = S_prev = S[0]
    vol_since = cum = 0.0
    pts, ppx, pq = tp["t_l"], tp["px_l"], tp["q_l"]
    j = bisect.bisect_right(pts, ot_l[k0])
    jend = bisect.bisect_right(pts, dead_ms)
    k = k0 + 1
    while j < jend or k < kend:
        if j < jend and (k >= kend or pts[j] <= ot_l[k]):
            ms, px, q = pts[j], ppx[j], pq[j]
            at_p = abs(px - P) < EPS
            if ms >= live:
                through = px < P - EPS if side > 0 else px > P + EPS
                if through:
                    return ms
                if at_p:
                    cum += q
                    if cum > Qcur + EPS:
                        return ms
            if at_p:
                vol_since += q
            j += 1
        else:
            s_now = S[k - k0]
            if credit > 0 and S_prev - s_now > 0:
                unexplained = max(0.0, (S_prev - s_now) - vol_since)
                Qcur = max(0.0, Qcur - credit * unexplained)
            vol_since = 0.0
            S_prev = s_now
            k += 1
    return -1


def lifetime(bk, side: int, P: float, t_ms: int, ko: int, we: int) -> tuple[int, int]:
    """When the cancel is decided: the first frame after t whose touch on this side is not P
    (code 0), else 10 s after t (code 1), else 60 s before close (code 2)."""
    bound = min(t_ms + TIMEOUT_MS, we - NO_NEW_MS)
    code = 1 if t_ms + TIMEOUT_MS <= we - NO_NEW_MS else 2
    kmax = bisect.bisect_right(bk["ot_l"], bound)
    if ko + 1 < kmax:
        touch = bk["obb"] if side > 0 else bk["oba"]
        mism = ~(np.abs(touch[ko + 1 : kmax] - P) < PX_TOL)
        if mism.any():
            j = ko + 1 + int(np.argmax(mism))
            return int(bk["ot_l"][j]), 0
    return bound, code


def markout(bk, side: int, fill_ms: np.ndarray, P: np.ndarray) -> np.ndarray:
    """30 s markout in cents: side x (mid at fill + 30 s - P); 0 where not filled."""
    filled = fill_ms >= 0
    ref = np.where(filled, fill_ms + MARKOUT_MS, 0)
    idx = np.searchsorted(bk["ot"], ref, side="right") - 1
    mid_then = np.where(idx >= 0, bk["midff"][np.maximum(idx, 0)], np.nan)
    return np.where(filled, side * (mid_then - P) * 100, 0.0)


# --- candidates and features ----------------------------------------------------------------


def features(bk, tp, sp, cb, side: int, P: np.ndarray, tt, kk, mid, ws: int, we: int) -> dict:
    """Features known at the placement time tt only (frames, prints and trades up to tt)."""
    ot, midff, obsz, oasz = bk["ot"], bk["midff"], bk["obsz"], bk["oasz"]
    top_b, top_a = obsz[kk, 0], oasz[kk, 0]
    own, opp = (top_b, top_a) if side > 0 else (top_a, top_b)
    own_deep = (obsz if side > 0 else oasz)[kk, 1:3].sum(axis=1)
    opp_deep = (oasz if side > 0 else obsz)[kk, 1:3].sum(axis=1)
    den = top_b + top_a
    f: dict[str, np.ndarray] = {
        "spread_c": (bk["oba"][kk] - bk["obb"][kk]) * 100,
        "imbalance_side": side
        * np.where(den > 0, (top_b - top_a) / np.where(den > 0, den, 1.0), np.nan),
        "own_size_log": np.log1p(own),
        "opp_size_log": np.log1p(opp),
        "own_deep_log": np.log1p(own_deep),
        "opp_deep_log": np.log1p(opp_deep),
    }
    now = midff[kk]
    for D, name in MOMENTUM:
        j = np.searchsorted(ot, tt - int(D * 1000), side="right") - 1
        ref = np.where(j >= 0, midff[np.maximum(j, 0)], np.nan)
        f[f"mid_chg_{name}_c"] = side * (now - ref) * 100
    for D, name in ((0.5, "0.5s"), (1.0, "1s")):
        j = np.searchsorted(ot, tt - int(D * 1000), side="right") - 1
        f[f"own_size_chg_{name}"] = level_sizes(bk, kk, side, P) - level_sizes(bk, j, side, P)
    for D, name in ((1.0, "1s"), (5.0, "5s")):
        j = np.searchsorted(ot, tt - int(D * 1000), side="right") - 1
        f[f"touch_chg_{name}"] = bk["cpad"][kk + 1] - bk["cpad"][j + 1]
    for D, name in ((1.0, "1s"), (5.0, "5s")):
        lo_ms = tt - int(D * 1000)
        a = np.searchsorted(tp["t"], lo_ms, side="right")
        b = np.searchsorted(tp["t"], tt, side="right")
        f[f"ts_vol_{name}_log"] = np.log1p(tp["cs"][b] - tp["cs"][a])
        a2 = np.searchsorted(sp["t"], lo_ms, side="right")
        b2 = np.searchsorted(sp["t"], tt, side="right")
        f[f"flow_{name}_side"] = side * (sp["cs"][b2] - sp["cs"][a2])
        spot_now = _asof_px(cb, tt)
        spot_then = _asof_px(cb, lo_ms)
        f[f"spot_{name}_bp_side"] = side * 1e4 * (spot_now / spot_then - 1)
    lj = bk["lastjump"][kk]
    f["since_jump_s"] = np.where(np.isnan(lj), JUMP_CAP_S, np.minimum(JUMP_CAP_S, (tt - lj) / 1000))
    f["secs_to_close"] = (we - tt) / 1000
    f["secs_since_open"] = (tt - ws) / 1000
    f["abs_dev"] = np.abs(mid - 0.5)
    f["is_bid"] = np.full(tt.size, 1.0 if side > 0 else 0.0)
    return f


def side_rows(bk, tp, sp, cb, side, ws, we, up_won, tick, tt, kk, mid) -> dict[str, np.ndarray]:
    """Candidates on one side: join the touch, and (where the spread is 2 ticks or more) one tick
    inside the touch, simulated with the same fill model for the best-moments check."""
    P = bk["obb"][kk] if side > 0 else bk["oba"][kk]
    spread = bk["oba"][kk] - bk["obb"][kk]
    ins_ok = spread >= 2 * tick - 1e-9
    Pin = np.round(P + side * tick, 4)
    m = tt.size
    dead = np.zeros(m, np.int64)
    why = np.zeros(m, np.int8)
    f_h = np.full(m, -1, np.int64)
    f_s = np.full(m, -1, np.int64)
    f_i = np.full(m, -1, np.int64)
    dead_i = np.zeros(m, np.int64)
    for r in range(m):
        t_r, k_r, P_r = int(tt[r]), int(kk[r]), float(P[r])
        trig, code = lifetime(bk, side, P_r, t_r, k_r, we)
        dead[r], why[r] = trig + CANCEL_MS, code
        f_h[r] = simulate(bk, tp, side, P_r, t_r, int(dead[r]), CREDITS["half"])
        f_s[r] = simulate(bk, tp, side, P_r, t_r, int(dead[r]), CREDITS["strict"])
        if ins_ok[r]:
            Pi = float(Pin[r])
            ti, _ = lifetime(bk, side, Pi, t_r, k_r, we)
            dead_i[r] = ti + CANCEL_MS
            f_i[r] = simulate(bk, tp, side, Pi, t_r, int(dead_i[r]), CREDITS["half"])
    pin_arr = np.where(ins_ok, Pin, np.nan)
    out: dict[str, np.ndarray] = {
        "t_ms": tt.astype(np.int64),
        "side": np.full(m, side, np.int64),
        "P": P,
        "mid": mid,
        "dead_ms": dead,
        "lifetime_end": why,
        "fill_h": f_h >= 0,
        "fill_ms_h": f_h,
        "pnl30_h": markout(bk, side, f_h, P),
        "fill_s": f_s >= 0,
        "fill_ms_s": f_s,
        "pnl30_s": markout(bk, side, f_s, P),
        "settle": side * (up_won - P) * 100,
        "ins_ok": ins_ok,
        "P_in": pin_arr,
        "fill_in": f_i >= 0,
        "fill_ms_in": f_i,
        "pnl30_in": np.where(ins_ok, markout(bk, side, f_i, np.where(ins_ok, Pin, P)), 0.0),
        "settle_in": np.where(ins_ok, side * (up_won - Pin) * 100, 0.0),
    }
    out.update(features(bk, tp, sp, cb, side, P, tt, kk, mid, ws, we))
    return out


def build_window(slug, ws, we, up_won, tick, bk, tp, sp, cb, stale_ms) -> dict | None:
    ot, obb, oba = bk["ot"], bk["obb"], bk["oba"]
    grid = np.arange(ws + GRID_START_MS, we - NO_NEW_MS + 1, 1000, dtype=np.int64)
    if grid.size == 0 or ot.size == 0:
        return None
    ko = np.searchsorted(ot, grid, side="right") - 1
    valid = ko >= 0
    kc = np.where(valid, ko, 0)
    fresh = valid & (grid - ot[kc] <= stale_ms)
    nt = bk["nonopen_t"]
    if nt.size:
        kn = np.searchsorted(nt, grid, side="right") - 1
        clean = (kn < 0) | (nt[np.maximum(kn, 0)] < ot[kc])
    else:
        clean = np.ones(grid.size, dtype=bool)
    two = ~np.isnan(obb[kc]) & ~np.isnan(oba[kc])
    mid = (obb[kc] + oba[kc]) / 2
    dev = np.abs(mid - 0.5)
    gen = valid & fresh & clean & two & (dev <= GRID_MAX_DEV + 1e-9)
    sel = np.nonzero(gen)[0]
    if sel.size == 0:
        return None
    tt, kk, mid_s = grid[sel], ko[sel], mid[sel]
    parts = [side_rows(bk, tp, sp, cb, s, ws, we, up_won, tick, tt, kk, mid_s) for s in (1, -1)]
    out = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    out["slug"] = np.array([slug] * out["t_ms"].size)
    out["ws_ms"] = np.full(out["t_ms"].size, ws, np.int64)
    return out


def placement_starts(slug, side, t, fill, fill_ms, dead, gap_ms: int) -> np.ndarray:
    """Baseline placement accounting: one live quote per side. A grid candidate is a placement
    only if no earlier placement on that side is still live (it is filled or cancelled), and at
    least gap_ms (min_requote_ms) has passed since the last placement on that side."""
    n = len(t)
    out = np.zeros(n, bool)
    sl, sd, tt = slug.tolist(), side.tolist(), t.tolist()
    fl, fm, dd = fill.tolist(), fill_ms.tolist(), dead.tolist()
    key, free, last = None, -1, None
    for i in range(n):
        k = (sl[i], sd[i])
        if k != key:
            key, free, last = k, -1, None
        if tt[i] < free:
            continue
        if last is not None and tt[i] - last < gap_ms:
            continue
        out[i] = True
        last = tt[i]
        free = fm[i] if fl[i] else dd[i]
    return out


# --- models ---------------------------------------------------------------------------------


def prep(Xtr: np.ndarray, Xte: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Impute NaN with the training mean, then standardize with training statistics."""
    mu = np.nanmean(Xtr, axis=0)
    mu = np.where(np.isnan(mu), 0.0, mu)
    Xtr = np.where(np.isnan(Xtr), mu, Xtr)
    Xte = np.where(np.isnan(Xte), mu, Xte)
    sd = Xtr.std(axis=0)
    sd = np.where(sd > 1e-12, sd, 1.0)
    return (Xtr - mu) / sd, (Xte - mu) / sd


def logit_fit(X: np.ndarray, y: np.ndarray, lam: float = 1e-3) -> np.ndarray:
    n, d = X.shape
    Xb = np.hstack([np.ones((n, 1)), X])

    def obj(w: np.ndarray):
        z = Xb @ w
        loss = np.mean(np.logaddexp(0.0, z) - y * z) + lam * np.sum(w[1:] ** 2)
        p = 1.0 / (1.0 + np.exp(-z))
        g = Xb.T @ (p - y) / n
        g[1:] += 2 * lam * w[1:]
        return loss, g

    return optimize.minimize(obj, np.zeros(d + 1), jac=True, method="L-BFGS-B").x


def logit_predict(w: np.ndarray, X: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-(w[0] + X @ w[1:])))


def pick_tau(p: np.ndarray, pnl: np.ndarray) -> float:
    """Threshold on p(bad) that maximizes training P&L of the rows kept (p <= tau)."""
    qs = np.unique(np.quantile(p, np.linspace(0.02, 1.0, 50)))
    vals = [pnl[p <= q].sum() for q in qs]
    return float(qs[int(np.argmax(vals))])


def _apply(node: tuple, Xb: np.ndarray) -> np.ndarray:
    out = np.zeros(Xb.shape[0])
    stack = [(node, np.arange(Xb.shape[0]))]
    while stack:
        nd, idx = stack.pop()
        if nd[0] == "leaf":
            out[idx] = nd[1]
            continue
        _, j, b, left, right = nd
        m = Xb[idx, j] <= b
        stack.append((left, idx[m]))
        stack.append((right, idx[~m]))
    return out


class Gbr:
    """Small gradient boosting regressor (depth 2, squared loss, row subsampling), in numpy.
    scikit-learn is not in this project's environment, so this stands in for
    GradientBoostingRegressor(max_depth=2, n_estimators=150, learning_rate=0.05, subsample=0.8)."""

    def __init__(self, n_trees=150, lr=0.05, min_leaf=200, subsample=0.8, bins=32, seed=7):
        self.n_trees, self.lr, self.min_leaf = n_trees, lr, min_leaf
        self.subsample, self.bins, self.seed = subsample, bins, seed

    def _bin(self, X: np.ndarray) -> np.ndarray:
        out = np.empty(X.shape, dtype=np.int64)
        for j, e in enumerate(self.edges):
            out[:, j] = np.searchsorted(e, X[:, j], side="right")
        return out

    def fit(self, X: np.ndarray, y: np.ndarray) -> Gbr:
        self.edges = [
            np.unique(np.quantile(X[:, j], np.linspace(0, 1, self.bins + 1)[1:-1]))
            for j in range(X.shape[1])
        ]
        self.B = self.bins + 1
        Xb = self._bin(X)
        rng = np.random.default_rng(self.seed)
        self.f0 = float(y.mean())
        pred = np.full(len(y), self.f0)
        self.trees: list[tuple] = []
        for _ in range(self.n_trees):
            resid = y - pred
            rows = rng.random(len(y)) < self.subsample
            tree = self._tree(Xb[rows], resid[rows])
            self.trees.append(tree)
            pred += self.lr * _apply(tree, Xb)
        return self

    def predict_binned(self, Xb: np.ndarray) -> np.ndarray:
        out = np.full(Xb.shape[0], self.f0)
        for tree in self.trees:
            out += self.lr * _apply(tree, Xb)
        return out

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.predict_binned(self._bin(X))

    def _best_split(self, Xb: np.ndarray, r: np.ndarray) -> tuple[int, int] | None:
        n, F = Xb.shape
        if n < 2 * self.min_leaf:
            return None
        B = self.B
        codes = (Xb + (np.arange(F) * B)[None, :]).ravel()
        cnt = np.bincount(codes, minlength=F * B).reshape(F, B).astype(float)
        sm = np.bincount(codes, weights=np.repeat(r, F), minlength=F * B).reshape(F, B)
        cl, sl = np.cumsum(cnt, axis=1), np.cumsum(sm, axis=1)
        nT, sT = cl[:, -1:], sl[:, -1:]
        nR, sR = nT - cl, sT - sl
        with np.errstate(divide="ignore", invalid="ignore"):
            gain = sl**2 / cl + sR**2 / nR - sT**2 / nT
        ok = (cl >= self.min_leaf) & (nR >= self.min_leaf)
        gain = np.where(ok, gain, -np.inf)
        j, b = np.unravel_index(int(np.argmax(gain)), gain.shape)
        if not np.isfinite(gain[j, b]):
            return None
        return int(j), int(b)

    def _tree(self, Xb: np.ndarray, r: np.ndarray) -> tuple:
        s = self._best_split(Xb, r)
        if s is None:
            return ("leaf", float(r.mean()))
        j, b = s
        left = Xb[:, j] <= b
        return ("split", j, b, self._child(Xb[left], r[left]), self._child(Xb[~left], r[~left]))

    def _child(self, Xb: np.ndarray, r: np.ndarray) -> tuple:
        s = self._best_split(Xb, r)
        if s is None:
            return ("leaf", float(r.mean()))
        j, b = s
        left = Xb[:, j] <= b
        return ("split", j, b, ("leaf", float(r[left].mean())), ("leaf", float(r[~left].mean())))

    def perm_importance(self, Xte: np.ndarray, y: np.ndarray, seed: int = 11) -> np.ndarray:
        """Increase in test MSE when one feature's bins are shuffled (2 repeats)."""
        rng = np.random.default_rng(seed)
        Xb = self._bin(Xte)
        base = float(np.mean((self.predict_binned(Xb) - y) ** 2))
        out = np.zeros(Xb.shape[1])
        for j in range(Xb.shape[1]):
            deltas = []
            for _ in range(2):
                Xp = Xb.copy()
                Xp[:, j] = rng.permutation(Xp[:, j])
                deltas.append(float(np.mean((self.predict_binned(Xp) - y) ** 2)) - base)
            out[j] = np.mean(deltas)
        return out


# --- evaluation -----------------------------------------------------------------------------


def compare(base, filt, row_w, G, pnl, settle, fill) -> dict[str, Any]:
    """Baseline vs filtered: placements, fills and P&L per window, per placement and per fill,
    with the paired per-window difference (cluster t over windows, G - 1 df)."""

    def arm(m: np.ndarray) -> dict[str, Any]:
        return {
            "n": int(m.sum()),
            "fills": int((m & fill).sum()),
            "w": np.bincount(row_w[m], weights=pnl[m], minlength=G),
            "s": np.bincount(row_w[m], weights=settle[m], minlength=G),
        }

    b, f = arm(base), arm(filt)
    gi = np.arange(G)
    d = f["w"] - b["w"]
    ds = f["s"] - b["s"]

    def block(a: dict, m: np.ndarray, name: str) -> dict[str, Any]:
        return {
            "placements": a["n"],
            "placements_per_window": a["n"] / G,
            "fills": a["fills"],
            "fills_per_window": a["fills"] / G,
            "fill_rate": a["fills"] / a["n"] if a["n"] else None,
            "pnl_per_window": float(a["w"].mean()),
            "settle_per_window": float(a["s"].mean()),
            "pnl_per_placement": cluster_t(pnl[m], row_w[m]),
            "pnl_per_fill": cluster_t(pnl[m & fill], row_w[m & fill]),
        }

    out = {
        "windows": G,
        "baseline": block(b, base, "base"),
        "filtered": block(f, filt, "filt"),
        "diff_pnl_per_window": cluster_t(d, gi),
        "diff_settle_per_window": cluster_t(ds, gi),
    }
    out["filtered"]["skip_share"] = 1 - f["n"] / b["n"] if b["n"] else None
    out["filtered"]["fills_kept_share"] = f["fills"] / b["fills"] if b["fills"] else None
    return out


def decile_table(pred, pnl, fill, row_w) -> list[dict[str, Any]]:
    """Test-set placements by decile of the out-of-fold predicted P&L (decile 10 = top)."""
    edges = np.quantile(pred, np.linspace(0, 1, 11))
    bins = np.clip(np.searchsorted(edges, pred, side="right") - 1, 0, 9)
    rows = []
    for k in range(10):
        m = bins == k
        rows.append(
            {
                "decile": k + 1,
                "placements": int(m.sum()),
                "mean_predicted": float(pred[m].mean()) if m.any() else None,
                "fill_rate": float((m & fill).sum() / m.sum()) if m.any() else None,
                "pnl_per_placement": cluster_t(pnl[m], row_w[m]),
                "pnl_per_fill": cluster_t(pnl[m & fill], row_w[m & fill]),
            }
        )
    return rows


def inside_compare(sel, row_w, G, join_eff, join_fill, in_eff, in_fill, join_s, in_s) -> dict:
    """Join the touch vs one tick inside, on the same placements (spread of 2 ticks or more)."""
    gi = np.arange(G)

    def arm(eff: np.ndarray, fl: np.ndarray, m: np.ndarray) -> dict[str, Any]:
        n = int(m.sum())
        return {
            "placements": n,
            "fills": int((m & fl).sum()),
            "fill_rate": float((m & fl).sum() / n) if n else None,
            "pnl_per_placement": cluster_t(eff[m], row_w[m]),
            "pnl_per_fill": cluster_t(eff[m & fl], row_w[m & fl]),
        }

    d = np.bincount(row_w[sel], weights=(in_eff - join_eff)[sel], minlength=G)
    ds = np.bincount(row_w[sel], weights=(in_s - join_s)[sel], minlength=G)
    return {
        "join": arm(join_eff, join_fill, sel),
        "inside": arm(in_eff, in_fill, sel),
        "diff_pnl_per_window": cluster_t(d, gi),
        "diff_settle_per_window": cluster_t(ds, gi),
        "windows": G,
    }


def run_config(df: pl.DataFrame, wins: pl.DataFrame, band: str, credit: str, gap_ms: int) -> dict:
    lo, hi = BANDS[band]
    c = "h" if credit == "half" else "s"
    sub = df.filter(
        (pl.col("abs_dev") >= lo - 1e-9) & (pl.col("abs_dev") <= hi + 1e-9)
    ).sort(["slug", "side", "t_ms"])
    slug = sub["slug"].to_numpy()
    side = sub["side"].to_numpy()
    t = sub["t_ms"].to_numpy()
    ws = sub["ws_ms"].to_numpy()
    fill = sub[f"fill_{c}"].to_numpy()
    fill_ms = sub[f"fill_ms_{c}"].to_numpy()
    dead = sub["dead_ms"].to_numpy()
    pnl = sub[f"pnl30_{c}"].to_numpy()
    settle = sub["settle"].to_numpy()
    start = placement_starts(slug, side, t, fill, fill_ms, dead, gap_ms)
    X = sub.select(FEATURES).to_numpy().astype(float)
    bad = fill & (pnl < -BAD_C)
    pnl_eff = np.where(fill, pnl, 0.0)
    settle_eff = np.where(fill, settle, 0.0)

    wsw = wins["ws_ms"].to_numpy()
    slugs_w = wins["slug"].to_list()
    first = int(wsw.min()) + WARM_UP_MS
    n_blocks = math.ceil((int(wsw.max()) + WINDOW_MS - first) / BLOCK_MS)
    test_w = [s for s, w in zip(slugs_w, wsw.tolist(), strict=True) if w >= first]
    pos = {s: i for i, s in enumerate(test_w)}
    G = len(test_w)

    n = len(t)
    in_test = np.zeros(n, bool)
    keep_l = np.zeros(n, bool)
    keep_g = np.zeros(n, bool)
    top10 = np.zeros(n, bool)
    top25 = np.zeros(n, bool)
    pred = np.full(n, np.nan)
    folds: list[dict] = []
    taus: list[float] = []
    imps: list[np.ndarray] = []
    for k in range(n_blocks):
        bs = first + k * BLOCK_MS
        be = bs + BLOCK_MS
        te = (ws >= bs) & (ws < be)
        tr = ws + WINDOW_MS <= bs
        if te.sum() == 0 or tr.sum() == 0:
            folds.append({"block_start": iso(bs), "skipped": True, "test_rows": int(te.sum())})
            continue
        Xtr, Xte = prep(X[tr], X[te])
        w = logit_fit(Xtr, bad[tr].astype(float))
        p_tr, p_te = logit_predict(w, Xtr), logit_predict(w, Xte)
        tau = pick_tau(p_tr, pnl_eff[tr])
        taus.append(tau)
        keep_l[te] = p_te <= tau
        gb = Gbr().fit(Xtr, pnl_eff[tr])
        pr_tr, pr_te = gb.predict(Xtr), gb.predict(Xte)
        keep_g[te] = pr_te >= 0
        top10[te] = pr_te >= np.quantile(pr_tr, 0.90)
        top25[te] = pr_te >= np.quantile(pr_tr, 0.75)
        pred[te] = pr_te
        in_test[te] = True
        imps.append(gb.perm_importance(Xte, pnl_eff[te]))
        folds.append(
            {
                "block_start": iso(bs),
                "train_windows": int((wsw + WINDOW_MS <= bs).sum()),
                "test_windows": int(((wsw >= bs) & (wsw < be)).sum()),
                "train_rows": int(tr.sum()),
                "test_rows": int(te.sum()),
                "tau_p_bad": round(tau, 4),
                "train_fill_rate": round(float(fill[tr].mean()), 4),
                "test_fill_rate": round(float(fill[te].mean()), 4),
            }
        )

    T = in_test
    row_w = np.array([pos[s] for s in slug[T]], dtype=int)
    start_t, fill_t = start[T], fill[T]
    settle_t = settle_eff[T]
    eff_t = pnl_eff[T]
    kl, kg, k10, k25 = keep_l[T], keep_g[T], top10[T], top25[T]
    all_t = np.ones(row_w.size, bool)

    # decile table and best-moments policies (spec accounting: every test placement)
    deciles = decile_table(pred[T], eff_t, fill_t, row_w)

    # join vs one tick inside, on the placements the best-moments policies would make
    ins_ok_t = sub["ins_ok"].to_numpy()[T]
    fill_in_t = sub["fill_in"].to_numpy()[T]
    pnl_in_eff = np.where(fill_in_t, sub["pnl30_in"].to_numpy()[T], 0.0)
    settle_in_eff = np.where(fill_in_t, sub["settle_in"].to_numpy()[T], 0.0)
    join_h_eff = np.where(sub["fill_h"].to_numpy()[T], sub["pnl30_h"].to_numpy()[T], 0.0)
    join_h_fill = sub["fill_h"].to_numpy()[T]
    join_h_settle = np.where(join_h_fill, sub["settle"].to_numpy()[T], 0.0)

    res: dict[str, Any] = {
        "band": band,
        "credit": credit,
        "windows_test": G,
        "test_rows": int(row_w.size),
        "test_blocks": len(folds),
        "folds": folds,
        "tau_p_bad_mean": float(np.mean(taus)) if taus else None,
        "logistic_all": compare(all_t, kl, row_w, G, eff_t, settle_t, fill_t),
        "logistic_episodes": compare(start_t, start_t & kl, row_w, G, eff_t, settle_t, fill_t),
        "gbr_all": compare(all_t, kg, row_w, G, eff_t, settle_t, fill_t),
        "gbr_episodes": compare(start_t, start_t & kg, row_w, G, eff_t, settle_t, fill_t),
        "best_top10_all": compare(all_t, k10, row_w, G, eff_t, settle_t, fill_t),
        "best_top25_all": compare(all_t, k25, row_w, G, eff_t, settle_t, fill_t),
        "deciles_gbr": deciles,
        "inside_vs_join": {
            "all_test_placements": inside_compare(
                ins_ok_t, row_w, G, join_h_eff, join_h_fill, pnl_in_eff, fill_in_t,
                join_h_settle, settle_in_eff,
            ),  # fmt: skip
            "top10": inside_compare(
                ins_ok_t & k10, row_w, G, join_h_eff, join_h_fill, pnl_in_eff, fill_in_t,
                join_h_settle, settle_in_eff,
            ),  # fmt: skip
            "top25": inside_compare(
                ins_ok_t & k25, row_w, G, join_h_eff, join_h_fill, pnl_in_eff, fill_in_t,
                join_h_settle, settle_in_eff,
            ),  # fmt: skip
        },
        "spread_2c_share_top10": float(ins_ok_t[k10].mean()) if k10.any() else None,
    }
    # feature importance: GBR permutation (mean over folds), and logistic coefficients fitted on
    # all rows of this configuration (in-sample; for direction and size only)
    if imps:
        imp = np.mean(np.vstack(imps), axis=0)
        res["importance_gbr_dmse"] = dict(
            sorted(zip(FEATURES, imp.tolist(), strict=True), key=lambda kv: -kv[1])
        )
    Xs_all, _ = prep(X, X)
    w_all = logit_fit(Xs_all, bad.astype(float))
    res["logistic_coef_full_sample"] = dict(
        sorted(zip(FEATURES, w_all[1:].tolist(), strict=True), key=lambda kv: -abs(kv[1]))
    )
    return res


def sanity(df: pl.DataFrame) -> dict[str, Any]:
    """Baseline checks on the primary configuration (both sides, all placements, half credit)."""
    lo, hi = BANDS["0.0-0.4"]
    sub = df.filter((pl.col("abs_dev") >= lo) & (pl.col("abs_dev") <= hi + 1e-9))
    fill = sub["fill_h"].to_numpy()
    pnl = sub["pnl30_h"].to_numpy()
    delay_s = (sub["fill_ms_h"].to_numpy() - sub["t_ms"].to_numpy()) / 1000.0
    g = sub["ws_ms"].to_numpy()
    _, gi = np.unique(g, return_inverse=True)
    gi = gi.ravel()
    out: dict[str, Any] = {
        "candidates": int(sub.height),
        "windows": int(np.unique(g).size),
        "fills": int(fill.sum()),
        "fill_rate": float(fill.mean()),
        "markout_30s_per_fill": cluster_t(pnl[fill], gi[fill]),
    }
    fast = fill & (delay_s <= 0.5)
    slow = fill & (delay_s > 0.5)
    out["instant_fill_le_0_5s"] = {
        "fills": int(fast.sum()),
        "markout_30s_per_fill": cluster_t(pnl[fast], gi[fast]),
    }
    out["fill_after_0_5s"] = {
        "fills": int(slow.sum()),
        "markout_30s_per_fill": cluster_t(pnl[slow], gi[slow]),
    }
    return out


def live_reference() -> dict[str, Any]:
    rows = list(csv.DictReader(LIVE_CSV.open()))

    def fl(x: str) -> float | None:
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    mo = [(fl(r["time_to_fill_s"]), fl(r["markout_30s_c"])) for r in rows]
    mo = [(a, b) for a, b in mo if b is not None]

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 2) if xs else None

    fast = [b for a, b in mo if a is not None and a < 0.5]
    slow = [b for a, b in mo if a is not None and a >= 0.5]
    return {
        "fills": len(rows),
        "markout_30s_mean_c": mean([b for _, b in mo]),
        "fast_lt_0_5s": {"n": len(fast), "markout_30s_mean_c": mean(fast)},
        "slow_ge_0_5s": {"n": len(slow), "markout_30s_mean_c": mean(slow)},
    }


def to_jsonable(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): to_jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [to_jsonable(v) for v in x]
    if isinstance(x, np.ndarray):
        return to_jsonable(x.tolist())
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.floating | float):
        v = float(x)
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(x, np.bool_):
        return bool(x)
    return x


# --- driver ---------------------------------------------------------------------------------


def build_dataset(p: LiveParams) -> tuple[pl.DataFrame, pl.DataFrame, dict[str, Any]]:
    counts: Counter = Counter()
    stale_ms = int(p.book_stale_s * 1000)
    mk = load_markets()
    slugs = mk["slug"].to_list()

    cb, cb_skipped = load_coinbase()
    counts["coinbase files skipped"] = len(cb_skipped)
    books_df, bk_skipped = scan_files(
        sorted((US / "books").glob("date=*/*.parquet")), BOOK_COLS, pl.col("slug").is_in(slugs)
    )
    counts["book files skipped"] = len(bk_skipped)
    if books_df is None:
        raise SystemExit("no book frames")
    books_df = books_df.unique(subset=["slug", "recv_ms"], keep="first", maintain_order=True)
    books_df = books_df.sort(["slug", "recv_ms"], maintain_order=True)
    books: dict[str, dict[str, Any]] = {}
    for key, g in books_df.partition_by("slug", as_dict=True).items():
        books[key[0] if isinstance(key, tuple) else key] = book_arrays(g)

    mk_b = mk.filter(pl.col("slug").is_in(list(books)))
    lo = int(mk_b["window_start"].min()) * 1000
    hi = int(mk_b["window_end"].max()) * 1000
    all_dirs = sorted((US / "tns").glob("date=*"))
    spans = {d: day_span(d) for d in all_dirs}
    need = [d for d in all_dirs if spans[d][0] < hi and spans[d][1] > lo]
    tns = load_tns(need, list(books))
    st, st_skipped = load_stream(list(books))
    counts["stream files skipped"] = len(st_skipped)
    all_spans = list(spans.values())

    parts: list[dict[str, np.ndarray]] = []
    sample: list[tuple[str, int]] = []
    for row in mk_b.iter_rows(named=True):
        slug = row["slug"]
        ws, we = int(row["window_start"]) * 1000, int(row["window_end"]) * 1000
        if not any(a <= ws and we <= b for a, b in all_spans):
            counts["no T&S coverage"] += 1
            continue
        if ws < int(cb["t"][0]) + 10_000:
            counts["before Coinbase coverage"] += 1
            continue
        sample.append((slug, ws))
        res = build_window(
            slug,
            ws,
            we,
            float(row["up_won"]),
            float(row["tick"]),
            books[slug],
            tns.get(slug, EMPTY_TRADES),
            st.get(slug, EMPTY_TRADES),
            cb,
            stale_ms,
        )
        if res is None:
            counts["windows with no candidate"] += 1
            continue
        parts.append(res)
    counts["windows in sample"] = len(sample)
    counts["windows with candidates"] = len(parts)
    df = pl.DataFrame({k: np.concatenate([x[k] for x in parts]) for k in parts[0]})
    wins = pl.DataFrame(
        {"slug": [s for s, _ in sample], "ws_ms": [w for _, w in sample]}
    ).sort("ws_ms")
    meta = {
        "counts": dict(counts),
        "book_first_ms": iso(int(books_df["recv_ms"].min())),
        "book_last_ms": iso(int(books_df["recv_ms"].max())),
        "tns_days_loaded": [d.name for d in need],
        "coinbase_first": iso(int(cb["t"][0])),
        "coinbase_last": iso(int(cb["t"][-1])),
        "candidate_rows": int(df.height),
        "candidate_rows_by_side": {
            "bid": int((df["side"] == 1).sum()),
            "ask": int((df["side"] == -1).sum()),
        },
        "ticks_seen": sorted(set(float(x) for x in mk_b["tick"].to_list())),
        "stale_ms": stale_ms,
        "min_requote_ms": int(p.min_requote_ms),
    }
    return df, wins, meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", default=str(OUT))
    args = ap.parse_args()
    p = btc_params()
    df, wins, meta = build_dataset(p)
    print(f"candidates {df.height}, windows {wins.height}")
    results: dict[str, Any] = {}
    for band in BANDS:
        for credit in CREDITS:
            key = f"{band}|{credit}"
            print(f"running {key} ...", flush=True)
            results[key] = run_config(df, wins, band, credit, int(p.min_requote_ms))
    out = {
        "data": meta,
        "live_reference_20261207": live_reference(),
        "sanity_primary": sanity(df),
        "primary": f"{PRIMARY[0]}|{PRIMARY[1]}",
        "configs": results,
        "notes": {
            "sim": "calibrate_fill_model.simulate rules; 35 ms to live, 65 ms to cancel",
            "features": FEATURES,
            "gbr": "numpy depth-2 boosting, stand-in for sklearn (not installed in this env)",
        },
    }
    path = Path(args.json)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(to_jsonable(out), indent=1))
    prim = results[f"{PRIMARY[0]}|{PRIMARY[1]}"]
    for name in ("logistic_all", "gbr_all", "gbr_episodes", "best_top10_all", "best_top25_all"):
        b, f = prim[name]["baseline"], prim[name]["filtered"]
        print(
            f"{name}: base/win {b['pnl_per_window']:.2f} filt/win {f['pnl_per_window']:.2f} "
            f"diff {prim[name]['diff_pnl_per_window']}"
        )
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
