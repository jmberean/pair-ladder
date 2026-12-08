"""Does a causal model of the market's own maker fills beat the trend guard? (BTC 5m, research only)

Population: every Time & Sales fill on the Polymarket US BTC 5m Dec 6 and Dec 7 trading days whose
taker side comes from the stream print or the quote rule (census/us_sides.py; tick-rule sides are
dropped). Each fill's maker is on the other side of the taker: side +1 (maker bought Up) when the
taker sold Up, -1 when the taker bought Up. Eligible: the fill is in the quoting band on the Up mid
at the feature time (primary |mid - 0.5| in 0.2 to 0.4; wide 0.0 to 0.4), more than 60 s before the
window closes, and the book, index, K, outcome and Coinbase features exist.

Features use only data received at or before (fill time - 45 ms). Labels: settlement P&L in cents
per contract, s * (outcome - price), where outcome is 1 if Up won; win = P&L > 0. Also the 30 s
markout on the venue mid (cents, s * (mid at t+30 s - price)).

Models (all fitted in numpy/scipy; scikit-learn is not installed):
  trend      the deployed guard as a score: venue mid change over 60 s, with us (cents)
  logit      L2 logistic regression on standardised features, target win
  gbm        depth-2 gradient-boosted trees (logistic loss, histogram splits), target win
  ridge      ridge regression on settlement P&L (cents)
  gbm_pnl    depth-2 boosted regression on settlement P&L (cents)
Each learned model is fitted twice: "full" (all features, including the Time & Sales volume that
is only published the next day) and "live" (the features the live app can see).

Validation: rolling 3-hour test blocks after a 4-hour warm-up, training on fills whose window had
ended before the block began (no look-ahead), and a static 60/40 split by window. Scores are pooled
across blocks. AUC has a window-cluster bootstrap interval. Filter economics skip the lowest-scored
fills at 10, 25 and 50% (threshold = that quantile of the training scores), and report P&L per
kept fill (linearised, window-clustered interval) and per window (cluster t, G - 1 df). The trend
rule is also run at its own -3c threshold and at quantile-matched skip rates, with a random-skip
control. Final check: models frozen on population windows that ended before the first live window,
applied to the live maker fills (flattened windows excluded).

Fill removal, not a backtest: skipping a fill removes its P&L and ignores the replacement quotes.
Writes reports/fill_outcome_model.json. Nothing under data/ is written.

  uv run python scripts/fill_outcome_model.py [--json reports/fill_outcome_model.json] [--quick]
"""

from __future__ import annotations

import os

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(_v, "1")
os.environ.setdefault("POLARS_MAX_THREADS", "2")

import argparse  # noqa: E402
import glob  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402
import polars as pl  # noqa: E402
from scipy import optimize, stats  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from census.us_sides import infer_sides  # noqa: E402
from recorder import tns as tns_mod  # noqa: E402
from recorder.store import Store  # noqa: E402

PRODUCT = "btc-5m"
DATA = ROOT / "data"
LIVE_DIR = DATA / "live_us" / "live"
DAYS = ("2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08")
LAG_MS = 45  # features use data received at or before fill time minus this
BOOK_AGE_MS = 2_000
SPOT_AGE_MS = 5_000
SKEW_MS = 5_000
LATE_MS = 60_000
TREND_RULE_C = 3.0
JUMP_C = 0.02
JUMP_LAG_MS = 2_000
JUMP_CAP_S = 600.0
SIGMA_WIN_MS = 300_000
SKIP_RATES = (0.10, 0.25, 0.50)
WARMUP_MS = 4 * 3_600_000
BLOCK_MS = 3 * 3_600_000
MIN_TRAIN = 2_000
LIVE_FILLS_PER_WINDOW = 5.9  # 1.18 maker fills per open minute x 5 min (markout calibration, Dec 8)
MIN_TEST = 200
PERM_N = 20_000
SEED = 20261208
BANDS = {"primary": (0.2, 0.4), "wide": (0.0, 0.4)}
HYPER = {"gbm_trees": 150, "gbm_depth": 2, "gbm_lr": 0.05, "gbm_min_leaf": 500,
         "gbm_row_frac": 0.5, "gbm_lambda": 1.0, "gbm_bins": 32, "logit_lambda": 1e-3,
         "ridge_lambda": 1e-3}

CORE = ["trend5_al", "trend15_al", "trend30_al", "trend60_al",
        "idx_k_bp_al", "idx_k_z_al", "secs_left", "abs_dist", "spread_c", "quote_behind_c",
        "maker_buy", "own_sz_log", "opp_sz_log", "imb_al", "own_d23_log", "opp_d23_log",
        "flow1_al", "flow5_al", "flow30_al", "range30_c", "since_jump_log",
        "spot1_al_bp", "spot5_al_bp", "spot30_al_bp", "hour_sin", "hour_cos"]
TS = ["ts_vol5_log", "ts_vol30_log"]
FEATS = CORE + TS
RAW = ["settle_c", "m30_c", "mid_c", "win"]
BOOK_KEYS = ["mid", "bid", "ask", "bsz", "asz", "b2", "b3", "a2", "a3"]
EMPTY = {k: np.zeros(0) for k in BOOK_KEYS + ["t", "lastjump"]}
EMPTY["t"] = np.zeros(0, dtype=np.int64)
EMPTY["lastjump"] = np.zeros(0, dtype=np.int64)
EMPTY_SUM = {"t": np.zeros(0, dtype=np.int64), "cs": np.zeros(1)}


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp())


def _iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%MZ")


def _day_dirs(table_root: Path) -> list[str]:
    out = []
    for d in DAYS:
        out += sorted(glob.glob(str(table_root / f"date={d}" / "*.parquet")))
    return out


# ---------------------------------------------------------------- loading

def load_markets(root: Path) -> pl.DataFrame:
    files = []
    for d in DAYS:
        mdir = root / "us" / PRODUCT / "markets" / f"date={d}"
        files += sorted(glob.glob(str(mdir / "*.parquet")))
    parts = [pl.read_parquet(f).select("slug", "window_start", "window_end", "up_won",
                                       "price_to_beat") for f in files]
    df = pl.concat(parts, how="diagonal_relaxed").unique("slug", keep="first")
    return df.select("slug", ws=pl.col("window_start").cast(pl.Int64),
                     we=pl.col("window_end").cast(pl.Int64),
                     up=pl.col("up_won").cast(pl.Float64),
                     K=pl.col("price_to_beat").cast(pl.Float64))


def load_tns(root: Path) -> pl.DataFrame:
    df = tns_mod.load(root, PRODUCT, DAYS[1], DAYS[3])
    return df.with_row_index("rid")


def load_books(root: Path) -> pl.DataFrame:
    files = _day_dirs(root / "us" / PRODUCT / "books")
    lf = pl.scan_parquet(files, extra_columns="ignore", missing_columns="insert")
    lf = lf.filter(pl.col("state") == "MARKET_STATE_OPEN", pl.col("best_bid").is_not_null(),
                   pl.col("best_ask").is_not_null(), pl.col("best_bid") < pl.col("best_ask"),
                   pl.col("server_ms").is_not_null(), pl.col("recv_ms").is_not_null(),
                   (pl.col("server_ms") - pl.col("recv_ms")).abs() <= SKEW_MS)
    lf = lf.select("recv_ms", "server_ms", "slug", "best_bid", "best_ask", "bid_size", "ask_size",
                   b2=pl.col("bid_sz").list.get(1, null_on_oob=True),
                   b3=pl.col("bid_sz").list.get(2, null_on_oob=True),
                   a2=pl.col("ask_sz").list.get(1, null_on_oob=True),
                   a3=pl.col("ask_sz").list.get(2, null_on_oob=True))
    df = lf.collect().unique(subset=["slug", "recv_ms"], keep="first", maintain_order=True)
    return df.sort(["slug", "recv_ms"])


def load_prints(root: Path) -> pl.DataFrame:
    store = Store(root, PRODUCT, venue="us")
    lf = store.scan("trades", _epoch(DAYS[0] + "T00:00:00"), _epoch(DAYS[3] + "T23:59:59"))
    have = lf.collect_schema().names()
    cols = ["recv_ms", "trade_ms", "trade_ns", "trade_id", "slug", "price", "qty",
            "taker_buys_up", "taker_side", "maker_action", "taker_action"]
    df = lf.select([c for c in cols if c in have]).collect()
    for c in cols:
        if c not in df.columns:
            df = df.with_columns(pl.lit(None).alias(c))
    df = df.with_columns(
        taker_buys_up=pl.coalesce(
            pl.col("taker_buys_up").cast(pl.Boolean),
            pl.when(pl.col("taker_side") == "ORDER_SIDE_BUY").then(True)
            .when(pl.col("taker_side") == "ORDER_SIDE_SELL").then(False)),
        trade_ms=pl.col("trade_ms").cast(pl.Int64), trade_ns=pl.col("trade_ns").cast(pl.Int64),
        recv_ms=pl.col("recv_ms").cast(pl.Int64))
    df = df.filter(pl.col("trade_ms").is_not_null() & pl.col("taker_buys_up").is_not_null())
    has_id = pl.col("trade_id").is_not_null()
    by_id = df.filter(has_id).unique(subset=["trade_id"], keep="first", maintain_order=True)
    no_id = df.filter(~has_id).unique(maintain_order=True)
    return pl.concat([by_id, no_id], how="diagonal_relaxed")


def load_ticker(root: Path) -> tuple[np.ndarray, np.ndarray]:
    files = _day_dirs(root / "signals" / "coinbase" / "ticker")
    lf = pl.scan_parquet(files, extra_columns="ignore", missing_columns="insert")
    df = (lf.filter(pl.col("product") == "BTC-USD", pl.col("best_bid").is_not_null(),
                    pl.col("best_ask").is_not_null())
          .select("recv_ms", mid=(pl.col("best_bid") + pl.col("best_ask")) / 2)
          .collect().unique("recv_ms", keep="first", maintain_order=True).sort("recv_ms"))
    return df["recv_ms"].to_numpy().astype(np.int64), df["mid"].to_numpy().astype(float)


def load_index(root: Path) -> pl.DataFrame:
    files = _day_dirs(root / "index" / "btc-usd" / "brti_proxy_ws")
    lf = pl.scan_parquet(files, extra_columns="ignore", missing_columns="insert")
    df = (lf.select("calc_ms", "value").filter(pl.col("value").is_not_null())
          .collect().unique("calc_ms", keep="first", maintain_order=True).sort("calc_ms"))
    return df


def load_live(live_dir: Path) -> tuple[pl.DataFrame, dict]:
    """Maker fills of the live app (non-ghost, private-feed times). The window, strike and
    outcome come from the app's own records when the markets table lacks them."""
    fills, marks, exits, up_map = [], {}, set(), {}
    for f in sorted(live_dir.glob("fills_*.jsonl")):
        for line in f.read_text().splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("kind") == "fill":
                if r.get("exit"):
                    exits.add((r["run"], r["slug"]))
                else:
                    fills.append(r)
            elif r.get("kind") == "mark":
                marks.setdefault(r["id"], {})[str(r["h"])] = r.get("cents")
    for f in sorted(live_dir.glob("events_*.jsonl")):
        for line in f.read_text().splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("kind") == "window_result" and r.get("up_won") is not None:
                up_map[r["slug"]] = 1.0 if r["up_won"] else 0.0
    stats_ = {"fill_records": len(fills), "taker_exit_windows": len(exits), "ghost": 0,
              "estimated_time": 0, "flattened_window": 0}
    rows = []
    for r in fills:
        if r.get("ghost") or r.get("t_src") == "ghost":
            stats_["ghost"] += 1
            continue
        if r.get("liquidity") != "maker":
            continue
        if r.get("t_src") != "private":
            stats_["estimated_time"] += 1
            continue
        if (r["run"], r["slug"]) in exits:
            stats_["flattened_window"] += 1
            continue
        m = marks.get(r["fid"], {})
        rows.append({"fid": r["fid"], "run": r["run"], "slug": r["slug"],
                     "t_ms": int(round(float(r["t"]) * 1000)), "price": float(r["price"]),
                     "s": 1.0 if r["side"] == "bid" else -1.0, "qty": float(r["qty"]),
                     "ws_rec": None if r.get("window_start") is None else int(r["window_start"]),
                     "we_rec": None if r.get("window_end") is None else int(r["window_end"]),
                     "K_rec": r.get("k"), "up_app": up_map.get(r["slug"]),
                     "app_settle": m.get("settle"), "app_m30": m.get("30")})
    schema = {"fid": pl.Utf8, "run": pl.Utf8, "slug": pl.Utf8, "t_ms": pl.Int64,
              "price": pl.Float64, "s": pl.Float64, "qty": pl.Float64, "ws_rec": pl.Int64,
              "we_rec": pl.Int64, "K_rec": pl.Float64, "up_app": pl.Float64,
              "app_settle": pl.Float64, "app_m30": pl.Float64}
    stats_["maker_fills_used"] = len(rows)
    return pl.DataFrame(rows, schema=schema), stats_


# ---------------------------------------------------------------- per-slug arrays

def _group_arrays(df: pl.DataFrame, key: str, tcol: str, cols: list[str]) -> dict:
    out = {}
    if df.is_empty():
        return out
    for k, g in df.sort([key, tcol]).partition_by(key, as_dict=True, maintain_order=True).items():
        slug = k[0] if isinstance(k, tuple) else k
        d = {"t": g[tcol].to_numpy().astype(np.int64)}
        for c in cols:
            d[c] = g[c].to_numpy().astype(float)
        out[slug] = d
    return out


def prep_books(books: pl.DataFrame) -> dict:
    df = books.with_columns(
        mid=(pl.col("best_bid") + pl.col("best_ask")) / 2, bid=pl.col("best_bid"),
        ask=pl.col("best_ask"), bsz=pl.col("bid_size"), asz=pl.col("ask_size"))
    out = _group_arrays(df, "slug", "recv_ms", BOOK_KEYS)
    for d in out.values():
        t, mid = d["t"], d["mid"]
        j2 = np.searchsorted(t, t - JUMP_LAG_MS, side="right") - 1
        ok = j2 >= 0
        j2c = np.clip(j2, 0, None)
        jump = ok & (np.abs(mid - mid[j2c]) >= JUMP_C)
        d["lastjump"] = np.maximum.accumulate(np.where(jump, t, -1))
    return out


def prep_index(idx: pl.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    it = idx["calc_ms"].to_numpy().astype(np.int64)
    iv = idx["value"].to_numpy().astype(float)
    r = np.zeros(len(iv))
    if len(iv) > 1:
        r[1:] = 1e4 * (iv[1:] / iv[:-1] - 1.0)
        r[1:][np.diff(it) > 5_000] = 0.0
    s_ext = np.concatenate([[0.0], np.cumsum(r ** 2)])  # s_ext[k + 1] = sum of r_j^2, j <= k
    return it, iv, s_ext


def _look(ti: np.ndarray, vals: np.ndarray, q: np.ndarray, max_age: int):
    """Last value at or before q (ms), at most max_age old. Returns (values, index or -1)."""
    if ti.size == 0:
        return np.full(q.shape, np.nan), np.full(q.shape, -1, dtype=np.int64)
    i = np.searchsorted(ti, q, side="right") - 1
    ic = np.clip(i, 0, None)
    ok = (i >= 0) & ((q - ti[ic]) <= max_age)
    return np.where(ok, vals[ic], np.nan), np.where(ok, ic, -1)


def _at(arr: np.ndarray, ic: np.ndarray) -> np.ndarray:
    if arr.size == 0:
        return np.full(ic.shape, np.nan)
    return np.where(ic >= 0, arr[np.clip(ic, 0, None)], np.nan)


def _sum_between(t: np.ndarray, cs: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    if t.size == 0:
        return np.zeros(lo.shape)
    a = np.searchsorted(t, lo, side="right")
    b = np.searchsorted(t, hi, side="right")
    return cs[b] - cs[a]


# ---------------------------------------------------------------- features

def featurize(ev: pl.DataFrame, ctx: dict) -> pl.DataFrame:
    """ev: pos, slug, t_ms, s (+1 maker bought), price, ws, we (s), K, up (0/1/null).
    Returns ev with features and labels. Every feature reads only data received by c = t - 45 ms,
    except labels, which use the book at t + 30 s and the outcome."""
    n = ev.height
    names = FEATS + RAW
    out = {k: np.full(n, np.nan) for k in names}
    it, iv, s_ext = ctx["idx"]
    cbt, cbm = ctx["cb"]
    for key, g in ev.partition_by("slug", as_dict=True, maintain_order=True).items():
        slug = key[0] if isinstance(key, tuple) else key
        pos = g["pos"].to_numpy()
        t = g["t_ms"].to_numpy().astype(np.int64)
        c = t - LAG_MS
        s = g["s"].to_numpy().astype(float)
        price = g["price"].to_numpy().astype(float)
        we_ms = g["we"].to_numpy().astype(np.int64) * 1000
        K = g["K"].to_numpy().astype(float)
        up = g["up"].to_numpy().astype(float)
        bk = ctx["books"].get(slug, EMPTY)
        bt = bk["t"]
        mid, ic = _look(bt, bk["mid"], c, BOOK_AGE_MS)
        bid, asks = _at(bk["bid"], ic), _at(bk["ask"], ic)
        bsz, asz = _at(bk["bsz"], ic), _at(bk["asz"], ic)
        b2, b3, a2, a3 = _at(bk["b2"], ic), _at(bk["b3"], ic), _at(bk["a2"], ic), _at(bk["a3"], ic)
        feats = {}
        for h in (5, 15, 30, 60):
            ml, _ = _look(bt, bk["mid"], c - h * 1000, BOOK_AGE_MS)
            feats[f"trend{h}_al"] = s * (mid - ml) * 100.0
        # venue range over the last 30 s (cents)
        i0 = np.searchsorted(bt, c - 30_000, side="right") if bt.size else np.zeros(len(c), int)
        i1 = np.searchsorted(bt, c, side="right") if bt.size else np.zeros(len(c), int)
        rng30 = np.full(len(c), np.nan)
        for j in range(len(c)):
            if i1[j] > i0[j]:
                seg = bk["mid"][i0[j]:i1[j]]
                rng30[j] = (seg.max() - seg.min()) * 100.0
        feats["range30_c"] = rng30
        # seconds since the venue mid last moved 2 c within 2 s
        k = (np.searchsorted(bt, c, side="right") - 1) if bt.size else np.full(len(c), -1)
        lj = bk["lastjump"][np.clip(k, 0, None)] if bt.size else np.full(len(c), -1)
        since = np.where((k >= 0) & (lj > 0), (c - lj) / 1000.0, JUMP_CAP_S)
        feats["since_jump_log"] = np.log1p(np.minimum(since, JUMP_CAP_S))
        # book shape at the fill's feature time
        own_sz = np.where(s > 0, bsz, asz)
        opp_sz = np.where(s > 0, asz, bsz)
        feats["own_sz_log"] = np.log1p(own_sz)
        feats["opp_sz_log"] = np.log1p(opp_sz)
        feats["imb_al"] = s * (bsz - asz) / (bsz + asz)
        feats["own_d23_log"] = np.log1p(np.where(s > 0, b2 + b3, a2 + a3))
        feats["opp_d23_log"] = np.log1p(np.where(s > 0, a2 + a3, b2 + b3))
        feats["spread_c"] = (asks - bid) * 100.0
        feats["quote_behind_c"] = s * (mid - price) * 100.0
        feats["abs_dist"] = np.abs(mid - 0.5)
        feats["secs_left"] = (we_ms - c) / 1000.0
        feats["maker_buy"] = (s > 0).astype(float)
        # index vs K (bp, signed) and in units of recent index volatility
        iv_c, ii = _look(it, iv, c, 5_000)
        dist_bp = s * (iv_c - K) / K * 1e4
        ii_c = np.clip(ii, 0, None)
        ws_start = np.searchsorted(it, c - SIGMA_WIN_MS, side="right") - 1
        st_c = np.clip(ws_start, 0, None)
        sumsq = s_ext[ii_c + 1] - s_ext[np.clip(ws_start, -1, None) + 1]
        elapsed = np.maximum((it[ii_c] - it[st_c]) / 1000.0, 10.0)
        sig2 = sumsq / elapsed
        tleft = np.maximum((we_ms - c) / 1000.0, 1.0)
        zs = dist_bp / np.sqrt(np.where(sig2 > 0, sig2, np.nan) * tleft)
        feats["idx_k_bp_al"] = dist_bp
        feats["idx_k_z_al"] = zs
        # Coinbase spot move (bp, with us)
        cm, _ = _look(cbt, cbm, c, SPOT_AGE_MS)
        for h in (1, 5, 30):
            mh, _ = _look(cbt, cbm, c - h * 1000, SPOT_AGE_MS)
            feats[f"spot{h}_al_bp"] = s * (cm - mh) / cm * 1e4
        # signed stream flow (taker bought Up = +), with us
        pr = ctx["prints"].get(slug, EMPTY_SUM)
        for h in (1, 5, 30):
            f_h = _sum_between(pr["t"], pr["cs"], c - h * 1000, c)
            feats[f"flow{h}_al"] = np.arcsinh(s * f_h)
        # Time & Sales volume (all fills, unsigned), last 5 and 30 s
        tv = ctx["tns"].get(slug, EMPTY_SUM)
        for h in (5, 30):
            v_h = _sum_between(tv["t"], tv["cs"], c - h * 1000, c)
            feats[f"ts_vol{h}_log"] = np.log1p(v_h)
        # hour of day, Eastern (EST in December)
        hour = ((c / 1000.0 - 5 * 3600) % 86400) / 3600.0
        feats["hour_sin"] = np.sin(2 * np.pi * hour / 24.0)
        feats["hour_cos"] = np.cos(2 * np.pi * hour / 24.0)
        # labels
        settle = s * (up - price) * 100.0
        m30, _ = _look(bt, bk["mid"], t + 30_000, BOOK_AGE_MS)
        for name, arr in feats.items():
            out[name][pos] = arr
        out["settle_c"][pos] = settle
        out["m30_c"][pos] = s * (m30 - price) * 100.0
        out["mid_c"][pos] = mid
        out["win"][pos] = np.where(np.isfinite(settle), (settle > 0).astype(float), np.nan)
    return ev.with_columns([pl.Series(k, v) for k, v in out.items()])


def build_ctx(books: pl.DataFrame, ticker, idx: pl.DataFrame, prints: pl.DataFrame,
              tns: pl.DataFrame) -> dict:
    pr = prints.filter(pl.col("recv_ms").is_not_null()).with_columns(
        sq=pl.col("qty") * pl.when(pl.col("taker_buys_up")).then(1.0).otherwise(-1.0))
    pr_arr = _group_arrays(pr, "slug", "recv_ms", ["sq"])
    for d in pr_arr.values():
        d["cs"] = np.concatenate([[0.0], np.cumsum(d.pop("sq"))])
    tv = tns.with_columns(ts_ms=pl.col("ts_ns") // 1_000_000)
    tv_arr = _group_arrays(tv, "slug", "ts_ms", ["qty"])
    for d in tv_arr.values():
        d["cs"] = np.concatenate([[0.0], np.cumsum(d.pop("qty"))])
    return {"books": prep_books(books), "idx": prep_index(idx),
            "cb": ticker, "prints": pr_arr, "tns": tv_arr}


# ---------------------------------------------------------------- statistics

class AucBoot:
    """AUC of one score against 0/1 labels, with weights per row (for window bootstrap)."""

    def __init__(self, score: np.ndarray, y: np.ndarray, wid: np.ndarray):
        o = np.argsort(score, kind="mergesort")
        s = score[o]
        self.y = y[o].astype(float)
        self.wid = wid[o]
        self.gstart = np.flatnonzero(np.r_[True, s[1:] != s[:-1]])

    def auc(self, w: np.ndarray | None = None) -> float:
        w = np.ones(self.y.size) if w is None else w
        pos = w * self.y
        neg = w * (1.0 - self.y)
        gp = np.add.reduceat(pos, self.gstart)
        gn = np.add.reduceat(neg, self.gstart)
        cn = np.cumsum(gn) - gn
        P, N = gp.sum(), gn.sum()
        if P <= 0 or N <= 0:
            return float("nan")
        return float(np.sum(gp * (cn + 0.5 * gn)) / (P * N))


def auc_with_ci(score: np.ndarray, y: np.ndarray, wid: np.ndarray, B: int, rng) -> dict:
    ok = np.isfinite(score) & np.isfinite(y)
    score, y, wid = score[ok], y[ok], wid[ok]
    if y.size == 0 or y.min() == y.max():
        return {"auc": None, "lo": None, "hi": None, "n": int(y.size)}
    ab = AucBoot(score, y, wid)
    point = ab.auc()
    G = int(wid.max()) + 1
    draws = []
    for _ in range(B):
        m = np.bincount(rng.integers(0, G, G), minlength=G).astype(float)
        draws.append(ab.auc(m[ab.wid]))
    lo, hi = np.nanpercentile(draws, [2.5, 97.5])
    return {"auc": point, "lo": float(lo), "hi": float(hi), "n": int(y.size)}


def auc_point(score: np.ndarray, y: np.ndarray) -> float:
    ok = np.isfinite(score) & np.isfinite(y)
    if ok.sum() < 2 or y[ok].min() == y[ok].max():
        return float("nan")
    return AucBoot(score[ok], y[ok], np.zeros(ok.sum(), int)).auc()


def _relabel(wid: np.ndarray) -> np.ndarray:
    return np.unique(wid, return_inverse=True)[1].astype(np.int64)


def mean_ci(y: np.ndarray, wid: np.ndarray) -> dict:
    """Mean of per-fill values with a window-clustered interval (linearised, G - 1 df)."""
    wid = _relabel(wid)
    N, G = y.size, int(wid.max()) + 1
    m = float(y.mean())
    if G < 3:
        return {"mean": m, "lo": None, "hi": None, "windows": G}
    U = np.bincount(wid, weights=(y - m) / N, minlength=G)
    se = math.sqrt(G / (G - 1) * float(np.sum(U ** 2)))
    tc = stats.t.ppf(0.975, G - 1)
    return {"mean": m, "lo": m - tc * se, "hi": m + tc * se, "windows": G, "n": int(N)}


def cluster_t(x: np.ndarray) -> dict:
    G = x.size
    m = float(x.mean())
    if G < 3:
        return {"mean": m, "lo": None, "hi": None, "windows": G}
    se = float(x.std(ddof=1)) / math.sqrt(G)
    tc = stats.t.ppf(0.975, G - 1)
    return {"mean": m, "lo": m - tc * se, "hi": m + tc * se, "windows": G}


def econ(settle: np.ndarray, keep: np.ndarray, wid: np.ndarray) -> dict:
    """Skip the fills with keep == False. Settlement P&L in cents per contract."""
    wid = _relabel(wid)
    N, G = settle.size, int(wid.max()) + 1
    K = int(keep.sum())
    base = float(settle.mean())
    kept_mean = float((settle * keep).sum() / K) if K else float("nan")
    diff = kept_mean - base
    if G >= 3 and K:
        yk = (settle * keep).sum() / K
        u = (keep * settle - yk * keep) / K - (settle - base) / N
        U = np.bincount(wid, weights=u, minlength=G)
        se = math.sqrt(G / (G - 1) * float(np.sum(U ** 2)))
        tc = stats.t.ppf(0.975, G - 1)
        ci = [diff - tc * se, diff + tc * se]
    else:
        ci = [None, None]
    n_w = np.bincount(wid, minlength=G).astype(float)
    base_w = np.bincount(wid, weights=settle, minlength=G)
    kept_w = np.bincount(wid, weights=settle * keep, minlength=G)
    # per window at our live fill rate: a Bernoulli thinning of the population at that rate
    scale = LIVE_FILLS_PER_WINDOW / n_w
    per_w = cluster_t((kept_w - base_w) * scale)
    return {
        "skip_share": round(1.0 - K / N, 4), "fills_kept": K, "fills": N, "windows": G,
        "base_c_per_fill": round(base, 3), "kept_c_per_fill": round(kept_mean, 3),
        "diff_c_per_fill": round(diff, 3),
        "diff_c_per_fill_ci": [None if ci[0] is None else round(ci[0], 3),
                               None if ci[1] is None else round(ci[1], 3)],
        "base_c_per_window_at_live_rate": round(float((base_w * scale).mean()), 2),
        "diff_c_per_window": round(per_w["mean"], 2),
        "diff_c_per_window_ci": [None if per_w["lo"] is None else round(per_w["lo"], 2),
                                 None if per_w["hi"] is None else round(per_w["hi"], 2)],
    }


def logloss(p: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


# ---------------------------------------------------------------- models

def fit_logit(X: np.ndarray, y: np.ndarray, lam: float) -> dict:
    mu, sd = X.mean(0), X.std(0)
    sd = np.where(sd > 0, sd, 1.0)
    Z = np.c_[np.ones(len(X)), (X - mu) / sd]
    n = len(y)

    def fg(w):
        z = Z @ w
        loss = np.mean(np.logaddexp(0.0, z) - y * z) + 0.5 * lam * np.sum(w[1:] ** 2)
        p = 1.0 / (1.0 + np.exp(-z))
        grad = Z.T @ (p - y) / n
        grad[1:] += lam * w[1:]
        return loss, grad

    res = optimize.minimize(fg, np.zeros(Z.shape[1]), jac=True, method="L-BFGS-B",
                            options={"maxiter": 500})
    return {"mu": mu, "sd": sd, "w": res.x}


def pred_logit(m: dict, X: np.ndarray) -> np.ndarray:
    return m["w"][0] + ((X - m["mu"]) / m["sd"]) @ m["w"][1:]


def fit_ridge(X: np.ndarray, y: np.ndarray, lam: float) -> dict:
    mu, sd = X.mean(0), X.std(0)
    sd = np.where(sd > 0, sd, 1.0)
    Z = np.c_[np.ones(len(X)), (X - mu) / sd]
    n = len(y)
    A = Z.T @ Z / n + lam * np.eye(Z.shape[1])
    A[0, 0] -= lam
    w = np.linalg.solve(A, Z.T @ y / n)
    return {"mu": mu, "sd": sd, "w": w}


class Binner:
    def __init__(self, X: np.ndarray, nb: int):
        qs = np.linspace(0, 1, nb + 1)[1:-1]
        self.edges = [np.unique(np.quantile(X[:, f], qs)) for f in range(X.shape[1])]
        self.nb = max(len(e) for e in self.edges) + 1

    def transform(self, X: np.ndarray) -> np.ndarray:
        C = np.empty(X.shape, dtype=np.int64)
        for f, e in enumerate(self.edges):
            C[:, f] = np.searchsorted(e, X[:, f], side="right")
        return C


class Tree:
    def __init__(self):
        self.feat, self.thr, self.left, self.right, self.val = [], [], [], [], []

    def new(self) -> int:
        for lst in (self.feat, self.thr, self.left, self.right, self.val):
            lst.append(0)
        self.feat[-1], self.thr[-1], self.left[-1], self.right[-1] = -1, 0, -1, -1
        return len(self.feat) - 1

    def predict(self, C: np.ndarray, depth: int) -> np.ndarray:
        n = C.shape[0]
        node = np.zeros(n, dtype=np.int64)
        feat = np.asarray(self.feat)
        thr = np.asarray(self.thr)
        left = np.asarray(self.left)
        right = np.asarray(self.right)
        for _ in range(depth):
            f = feat[node]
            leaf = f < 0
            fc = np.where(leaf, 0, f)
            go = C[np.arange(n), fc] <= thr[node]
            nxt = np.where(go, left[node], right[node])
            node = np.where(leaf, node, nxt)
        return np.asarray(self.val)[node]


def _grow(C, g, h, idx, depth, NB, F, tree, min_leaf, lam):
    node = tree.new()
    G, H = g[idx].sum(), h[idx].sum()
    leaf = -G / (H + lam)
    if depth == 0 or idx.size < 2 * min_leaf:
        tree.val[node] = leaf
        return node
    sub = C[idx] + (np.arange(F) * NB)[None, :]
    kf = sub.ravel()
    gw = np.repeat(g[idx], F)
    hw = np.repeat(h[idx], F)
    Gh = np.bincount(kf, weights=gw, minlength=F * NB).reshape(F, NB)
    Hh = np.bincount(kf, weights=hw, minlength=F * NB).reshape(F, NB)
    Ch = np.bincount(kf, minlength=F * NB).reshape(F, NB).astype(float)
    GL = np.cumsum(Gh, 1)[:, :-1]
    HL = np.cumsum(Hh, 1)[:, :-1]
    CL = np.cumsum(Ch, 1)[:, :-1]
    GR, HR, CR = G - GL, H - HL, idx.size - CL
    gain = GL ** 2 / (HL + lam) + GR ** 2 / (HR + lam) - G ** 2 / (H + lam)
    gain[(min_leaf > CL) | (min_leaf > CR)] = -np.inf
    j = int(np.argmax(gain))
    f, b = divmod(j, gain.shape[1])
    if not np.isfinite(gain[f, b]) or gain[f, b] <= 1e-12:
        tree.val[node] = leaf
        return node
    go_left = C[idx, f] <= b
    tree.feat[node], tree.thr[node] = f, b
    tree.left[node] = _grow(C, g, h, idx[go_left], depth - 1, NB, F, tree, min_leaf, lam)
    tree.right[node] = _grow(C, g, h, idx[~go_left], depth - 1, NB, F, tree, min_leaf, lam)
    return node


def fit_gbm(X: np.ndarray, y: np.ndarray, kind: str, seed: int) -> dict:
    hp = HYPER
    binner = Binner(X, hp["gbm_bins"])
    C = binner.transform(X)
    n, F = X.shape
    base = float(y.mean())
    f0 = math.log(base / (1 - base)) if kind == "logit" else base
    Fp = np.full(n, f0)
    rng = np.random.default_rng(seed)
    trees = []
    m = max(2, int(hp["gbm_row_frac"] * n))
    for _ in range(hp["gbm_trees"]):
        if kind == "logit":
            p = 1.0 / (1.0 + np.exp(-Fp))
            g, h = p - y, p * (1 - p)
        else:
            g, h = Fp - y, np.ones(n)
        rows = rng.choice(n, size=m, replace=False)
        tree = Tree()
        _grow(C, g, h, rows, hp["gbm_depth"], binner.nb, F, tree, hp["gbm_min_leaf"],
              hp["gbm_lambda"])
        Fp += hp["gbm_lr"] * tree.predict(C, hp["gbm_depth"])
        trees.append(tree)
    return {"binner": binner, "f0": f0, "trees": trees, "kind": kind}


def pred_gbm(model: dict, X: np.ndarray) -> np.ndarray:
    C = model["binner"].transform(X)
    F = np.full(len(X), model["f0"])
    for tree in model["trees"]:
        F += HYPER["gbm_lr"] * tree.predict(C, HYPER["gbm_depth"])
    return F


# ---------------------------------------------------------------- evaluation

def _quantile_keep(train_scores: np.ndarray, test_scores: np.ndarray, q: float) -> np.ndarray:
    tau = np.quantile(train_scores, q)
    return test_scores >= tau


def run_blocks(D: dict, blocks: list[dict], rng, sets=("full", "live"), min_test=MIN_TEST) -> dict:
    """blocks: dicts with name, train_full, train_live, test (boolean masks over D rows).
    sets: feature sets to fit ("full" adds the Time & Sales volume features)."""
    scorers = ["trend", "trend_fixed", "price_rule", "index_z_rule"] + [
        f"{m}_{fs}" for fs in sets
        for m in ("logit_win", "gbm_win", "ridge_pnl", "gbm_pnl")]
    pool = {s: {"score": [], "keep": {q: [] for q in SKIP_RATES}} for s in scorers}
    pool["trend_fixed"]["keep"] = {"fixed": []}
    pool["price_rule"] = {"score": [], "keep": {q: [] for q in SKIP_RATES}}
    pool["index_z_rule"] = {"score": [], "keep": {q: [] for q in SKIP_RATES}}
    pool["random"] = {"score": [], "keep": {q: [] for q in SKIP_RATES}}
    common = {"settle": [], "win": [], "m30": [], "wid": [], "block": [], "base_p": [],
              "implied": []}
    per_block = []
    imp = {"logit_full": [], "logit_live": [], "gbm_full": [], "gbm_live": []}
    for bi, bl in enumerate(blocks):
        tr_f, tr_l, te = bl["train_full"], bl["train_live"], bl["test"]
        n_tr, n_te = int(tr_f.sum()), int(te.sum())
        wins_te = len(np.unique(D["ws"][te])) if n_te else 0
        if n_tr < MIN_TRAIN or n_te < min_test:
            per_block.append({"block": bl["name"], "train": n_tr, "test": n_te,
                              "used": False})
            continue
        row = {"block": bl["name"], "train": n_tr, "test": n_te, "test_windows": wins_te,
               "used": True, "block_auc_trend": None}
        settle_te, win_te, m30_te = D["settle"][te], D["win"][te], D["m30"][te]
        wid_te = D["ws"][te]
        base_p = float(D["win"][tr_f].mean())
        common["settle"].append(settle_te)
        common["win"].append(win_te)
        common["m30"].append(m30_te)
        common["wid"].append(wid_te)
        common["block"].append(np.full(n_te, bi))
        common["base_p"].append(np.full(n_te, base_p))
        imp_tr, imp_te = D["implied"][tr_f], D["implied"][te]
        common["implied"].append(imp_te)
        pool["price_rule"]["score"].append(imp_te)
        iz_all = D["X"][:, D["cols"]["idx_k_z_al"]]
        iz_tr, iz_te = iz_all[tr_f], iz_all[te]
        pool["index_z_rule"]["score"].append(iz_te)
        for q in SKIP_RATES:
            pool["index_z_rule"]["keep"][q].append(_quantile_keep(iz_tr, iz_te, q))
        for q in SKIP_RATES:
            pool["price_rule"]["keep"][q].append(_quantile_keep(imp_tr, imp_te, q))
        # trend guard as a score
        tr_score_tr = D["trend60"][tr_f]
        tr_score_te = D["trend60"][te]
        pool["trend"]["score"].append(tr_score_te)
        pool["trend_fixed"]["score"].append(tr_score_te)
        pool["trend_fixed"]["keep"]["fixed"].append(tr_score_te > -TREND_RULE_C)
        for q in SKIP_RATES:
            pool["trend"]["keep"][q].append(_quantile_keep(tr_score_tr, tr_score_te, q))
            pool["random"]["keep"][q].append(rng.random(n_te) >= q)
        pool["random"]["score"].append(np.zeros(n_te))
        row["trend_rule_keep_share"] = float(np.mean(tr_score_te > -TREND_RULE_C))
        for fs, tr in (("full", tr_f), ("live", tr_l)):
            if fs not in sets:
                continue
            cols = [D["cols"][c] for c in (FEATS if fs == "full" else CORE)]
            Xtr = D["X"][tr][:, cols]
            Xte = D["X"][te][:, cols]
            ytr_w = D["win"][tr]
            ytr_s = D["settle"][tr]
            jobs = {
                f"logit_win_{fs}": ("logit", ytr_w),
                f"gbm_win_{fs}": ("gbm_logit", ytr_w),
                f"ridge_pnl_{fs}": ("ridge", ytr_s),
                f"gbm_pnl_{fs}": ("gbm_sq", ytr_s),
            }
            for name, (kind, ytr) in jobs.items():
                if kind == "logit":
                    m = fit_logit(Xtr, ytr, HYPER["logit_lambda"])
                    s_tr, s_te = pred_logit(m, Xtr), pred_logit(m, Xte)
                    if name.startswith("logit"):
                        imp["logit_" + fs].append(m["w"][1:])
                elif kind == "ridge":
                    m = fit_ridge(Xtr, ytr, HYPER["ridge_lambda"])
                    s_tr = (Xtr - m["mu"]) / m["sd"] @ m["w"][1:] + m["w"][0]
                    s_te = (Xte - m["mu"]) / m["sd"] @ m["w"][1:] + m["w"][0]
                else:
                    m = fit_gbm(Xtr, ytr, "logit" if kind == "gbm_logit" else "sq",
                                seed=SEED + bi)
                    s_tr, s_te = pred_gbm(m, Xtr), pred_gbm(m, Xte)
                pool[name]["score"].append(s_te)
                for q in SKIP_RATES:
                    pool[name]["keep"][q].append(_quantile_keep(s_tr, s_te, q))
                if name.startswith("gbm_win"):
                    imp_fs = {}
                    sub = rng.choice(n_te, size=min(PERM_N, n_te), replace=False)
                    Xs = Xte[sub]
                    ys = win_te[sub]
                    base_auc = auc_point(pred_gbm(m, Xs), ys)
                    drops = []
                    for j in range(Xs.shape[1]):
                        Xp = Xs.copy()
                        Xp[:, j] = Xp[rng.permutation(len(Xp)), j]
                        drops.append(base_auc - auc_point(pred_gbm(m, Xp), ys))
                    imp_fs = np.asarray(drops)
                    imp["gbm_" + fs].append(imp_fs)
                    row[f"gbm_win_{fs}_auc_in_block"] = round(base_auc, 4)
                if name.startswith("logit_win"):
                    row[f"logit_win_{fs}_auc_in_block"] = round(
                        auc_point(s_te, win_te), 4)
                    row[f"logit_win_{fs}_logloss"] = round(
                        logloss(1 / (1 + np.exp(-s_te)), win_te), 5)
        row["trend_auc_in_block"] = round(auc_point(tr_score_te, win_te), 4)
        per_block.append(row)
    for s in pool:
        pool[s]["score"] = np.concatenate(pool[s]["score"]) if pool[s]["score"] else np.zeros(0)
        for q in list(pool[s]["keep"]):
            pool[s]["keep"][q] = (np.concatenate(pool[s]["keep"][q])
                                  if pool[s]["keep"][q] else np.zeros(0, bool))
    cat = {k: np.concatenate(v) if v else np.zeros(0) for k, v in common.items()}
    return {"pool": pool, "common": cat, "per_block": per_block, "imp": imp}


def paired_econ(settle: np.ndarray, ka: np.ndarray, kb: np.ndarray, wid: np.ndarray) -> dict:
    """Policy A minus policy B on the same fills: kept-fill P&L per fill and per window at the
    live fill rate, window-clustered (linearised ratio, G - 1 df)."""
    wid = _relabel(wid)
    G = int(wid.max()) + 1
    KA, KB = float(ka.sum()), float(kb.sum())
    if KA == 0 or KB == 0 or G < 3:
        return {"diff_c_per_fill": None}
    mA = float((settle * ka).sum() / KA)
    mB = float((settle * kb).sum() / KB)
    u = (ka * settle - mA * ka) / KA - (kb * settle - mB * kb) / KB
    U = np.bincount(wid, weights=u, minlength=G)
    se = math.sqrt(G / (G - 1) * float(np.sum(U ** 2)))
    tc = stats.t.ppf(0.975, G - 1)
    d = mA - mB
    n_w = np.bincount(wid, minlength=G).astype(float)
    scale = LIVE_FILLS_PER_WINDOW / n_w
    per_w = cluster_t((np.bincount(wid, weights=settle * ka, minlength=G)
                       - np.bincount(wid, weights=settle * kb, minlength=G)) * scale)
    return {"kept_a": int(KA), "kept_b": int(KB), "diff_c_per_fill": round(d, 3),
            "diff_c_per_fill_ci": [round(d - tc * se, 3), round(d + tc * se, 3)],
            "diff_c_per_window_live_rate": round(per_w["mean"], 2),
            "diff_c_per_window_ci": [round(per_w["lo"], 2), round(per_w["hi"], 2)]}


PAIRS = [("logit_win_full", "trend"), ("logit_win_full", "price_rule"),
         ("logit_win_full", "index_z_rule"), ("index_z_rule", "trend"),
         ("price_rule", "trend"), ("gbm_win_full", "trend"), ("ridge_pnl_full", "trend"),
         ("logit_win_live", "trend"), ("gbm_win_live", "trend")]


def summarize(res: dict, B: int, rng) -> dict:
    cm = res["common"]
    if cm["settle"].size == 0:
        return {"error": "no usable blocks"}
    settle, win, m30, wid = cm["settle"], cm["win"], cm["m30"], _relabel(cm["wid"])
    fin = np.isfinite(m30)
    imp = cm["implied"]
    edges = np.quantile(imp, [0, 0.2, 0.4, 0.6, 0.8, 1.0])
    strat = np.clip(np.searchsorted(edges, imp, side="right") - 1, 0, 4)
    by_q = []
    for k in range(5):
        m = strat == k
        ci = mean_ci(settle[m], wid[m]) if m.sum() > 0 else None
        by_q.append({"quintile": k + 1, "implied_range": [round(float(edges[k]), 3),
                     round(float(edges[k + 1]), 3)], "fills": int(m.sum()),
                     "win_rate": round(float(win[m].mean()), 4),
                     "mean_implied": round(float(imp[m].mean()), 4),
                     "settle_c": ci})
    paired = {}
    for a, b in PAIRS:
        pa, pb = res["pool"].get(a), res["pool"].get(b)
        if pa is None or pb is None or pa["score"].size == 0 or pb["score"].size == 0:
            continue
        paired[f"{a} minus {b}"] = {str(q): paired_econ(settle, pa["keep"][q], pb["keep"][q], wid)
                                    for q in SKIP_RATES}
    blocks_u = np.unique(cm["block"])
    out = {"test_fills": int(settle.size), "test_windows": int(wid.max() + 1),
           "paired": paired, "by_implied_quintile": by_q,
           "base_c_per_fill": mean_ci(settle, wid), "base_win_rate": float(win.mean()),
           "base_30s_c": mean_ci(m30[fin], wid[fin]) if fin.any() else None,
           "scorers": {}}
    sign30 = np.where(fin, (m30 > 0).astype(float), np.nan)
    for name, pool in res["pool"].items():
        if pool["score"].size == 0:
            continue
        keys = list(pool["keep"].keys())
        e = {"econ": {}}
        if name != "random":
            sc = pool["score"]
            e["auc_win"] = auc_with_ci(sc, win, wid, B, rng)
            within, weights = [], []
            for k in range(5):
                m = strat == k
                a_k = auc_point(sc[m], win[m])
                if np.isfinite(a_k):
                    within.append(a_k)
                    weights.append(m.sum())
            e["auc_within_price_quintiles"] = (float(np.average(within, weights=weights))
                                               if within else None)
            e["auc_30s_sign"] = auc_with_ci(sc, sign30, wid, B, rng)
            blk = []
            for bi in np.unique(cm["block"]):
                msk = cm["block"] == bi
                blk.append(auc_point(sc[msk], win[msk]))
            e["auc_by_block_min"] = float(np.nanmin(blk)) if blk else None
            e["auc_by_block_max"] = float(np.nanmax(blk)) if blk else None
            if name.startswith("logit_win") or name.startswith("gbm_win"):
                p = 1 / (1 + np.exp(-sc))
                e["logloss"] = round(logloss(p, win), 5)
                e["logloss_base_rate"] = round(logloss(cm["base_p"], win), 5)
        for k in keys:
            e["econ"][str(k)] = econ(settle, pool["keep"][k], wid)
        if name != "random" and 0.25 in pool["keep"]:
            kq = pool["keep"][0.25]
            per = []
            for bi in blocks_u:
                m = cm["block"] == bi
                if (m & kq).sum() == 0:
                    per.append({"block": int(bi), "diff_c_per_fill": None})
                    continue
                per.append({"block": int(bi), "fills": int(m.sum()),
                            "diff_c_per_fill": round(float(settle[m & kq].mean()
                                                           - settle[m].mean()), 3)})
            e["per_block_skip25"] = per
        out["scorers"][name] = e
    return out


def permutation_summary(lists: list[np.ndarray], names: list[str]) -> dict:
    if not lists:
        return {}
    M = np.vstack(lists)
    ranks = np.argsort(np.argsort(-np.abs(M), axis=1), axis=1)
    rows = []
    for j, nm in enumerate(names):
        rows.append({"feature": nm, "mean": float(M[:, j].mean()),
                     "share_positive": float(np.mean(M[:, j] > 0)),
                     "mean_rank": float(ranks[:, j].mean() + 1)})
    rows.sort(key=lambda r: r["mean_rank"])
    rho = []
    for a in range(len(M)):
        for b in range(a + 1, len(M)):
            r, _ = stats.spearmanr(M[a], M[b])
            rho.append(float(r))
    return {"blocks": len(M), "rank_agreement_spearman_mean": float(np.mean(rho)) if rho else None,
            "features": rows}


def logit_summary(lists: list[np.ndarray], names: list[str]) -> dict:
    if not lists:
        return {}
    M = np.vstack(lists)
    sgn = np.sign(M.mean(0))
    rows = []
    for j, nm in enumerate(names):
        rows.append({"feature": nm, "std_coef_mean": float(M[:, j].mean()),
                     "std_coef_min": float(M[:, j].min()), "std_coef_max": float(M[:, j].max()),
                     "share_blocks_same_sign": float(np.mean(np.sign(M[:, j]) == sgn[j]))})
    rows.sort(key=lambda r: -abs(r["std_coef_mean"]))
    return {"blocks": len(M), "features": rows}


# ---------------------------------------------------------------- main

def build_population(tns, prints, books, markets) -> tuple[pl.DataFrame, dict]:
    stats_ = {"tns_rows_dec6_dec7": tns.height}
    sided = infer_sides(tns.select("rid", "ts_ns", "slug", "price", "qty", "seq"), prints,
                        books)
    src = {k: int(v) for k, v in sided.with_columns(pl.col("side_source").fill_null("none"))
           .group_by("side_source").len().iter_rows()}
    stats_["side_source_rows_all"] = src
    kept = sided.filter(pl.col("side_source").is_in(["stream", "quote"])
                        & pl.col("taker_buys_up").is_not_null())
    stats_["side_stream_or_quote_rows"] = kept.height
    ev = kept.select("rid", "slug", "price", "taker_buys_up", "side_source",
                     t_ms=pl.col("ts_ns") // 1_000_000,
                     s=pl.when(pl.col("taker_buys_up")).then(-1.0).otherwise(1.0))
    ev = ev.join(markets, on="slug", how="inner")
    ev = ev.filter(pl.col("t_ms") >= pl.col("ws") * 1000,
                   pl.col("t_ms") < pl.col("we") * 1000 - LATE_MS)
    stats_["in_market_window_before_close_minus_60s"] = ev.height
    ev = ev.with_row_index("pos")
    return ev, stats_


def assemble(D_df: pl.DataFrame) -> dict:
    cols = {}
    for f in FEATS:
        cols[f] = D_df[f].to_numpy().astype(float)
    X_core = np.column_stack([cols[c] for c in CORE])
    X_full = np.column_stack([cols[c] for c in FEATS])
    ok_core = np.all(np.isfinite(X_core), axis=1)
    ok_full = np.all(np.isfinite(X_full), axis=1)
    mid = D_df["mid_c"].to_numpy().astype(float)
    dist = np.abs(mid - 0.5)
    implied = np.where(D_df["s"].to_numpy().astype(float) > 0, mid, 1.0 - mid)
    labs = np.isfinite(D_df["settle_c"].to_numpy()) & np.isfinite(D_df["win"].to_numpy())
    wsv = D_df["ws"].to_numpy().astype(np.int64)
    wsv_ms = wsv * 1000
    t_ms = D_df["t_ms"].to_numpy().astype(np.int64)
    we_ms = D_df["we"].to_numpy().astype(np.int64) * 1000
    D = {"X": X_full, "cols": {f: i for i, f in enumerate(FEATS)},
         "trend60": cols["trend60_al"], "win": D_df["win"].to_numpy().astype(float),
         "settle": D_df["settle_c"].to_numpy().astype(float),
         "m30": D_df["m30_c"].to_numpy().astype(float), "ws": wsv, "ws_ms": wsv_ms,
         "t_ms": t_ms, "we_ms": we_ms, "ok_core": ok_core, "ok_full": ok_full,
         "labs": labs, "mid": mid, "dist": dist, "implied": implied}
    return D


def band_mask(D: dict, lo: float, hi: float) -> np.ndarray:
    d = D["dist"]
    return np.isfinite(d) & (d >= lo - 1e-9) & (d <= hi + 1e-9)


def make_blocks(D: dict, band: np.ndarray) -> list[dict]:
    """Rolling 3-hour test blocks after a 4-hour warm-up. Training uses fills whose window had
    ended before the block began, so no label or outcome from the test period is used."""
    el_full = D["ok_full"] & D["labs"] & band
    el_core = D["ok_core"] & D["labs"] & band
    if not el_full.any():
        return []
    t0 = D["t_ms"][el_full].min()
    t1 = D["t_ms"][el_full].max()
    blocks = []
    start = t0 + WARMUP_MS
    while start <= t1:
        end = start + BLOCK_MS
        blocks.append({"name": f"{_iso(start)} to {_iso(end)}",
                       "train_full": el_full & (D["we_ms"] <= start),
                       "train_live": el_core & (D["we_ms"] <= start),
                       "test": el_full & (D["t_ms"] >= start) & (D["t_ms"] < end)})
        start = end
    return blocks


def make_static(D: dict, band: np.ndarray) -> list[dict]:
    """One static split: the first 60% of windows train, the rest test."""
    el_full = D["ok_full"] & D["labs"] & band
    el_core = D["ok_core"] & D["labs"] & band
    ws_u = np.sort(np.unique(D["ws"][el_full]))
    if ws_u.size < 10:
        return []
    cut = int(ws_u[int(0.6 * ws_u.size)]) * 1000
    return [{"name": f"static 60/40, test from {_iso(cut)}",
             "train_full": el_full & (D["we_ms"] <= cut),
             "train_live": el_core & (D["we_ms"] <= cut),
             "test": el_full & (D["ws_ms"] >= cut)}]


def live_block(live_raw: pl.DataFrame, live_stats: dict, markets: pl.DataFrame, ctx: dict,
               D: dict, B: int, rng) -> dict:
    """Final check: models frozen on population fills whose windows ended before the first live
    window, applied to the live maker fills with live-usable features only."""
    out: dict = {"stats": live_stats}
    if live_raw.height == 0:
        out["summary"] = {}
        return out
    mk = markets.rename({"ws": "ws_m", "we": "we_m", "up": "up_m", "K": "K_m"})
    ev = live_raw.join(mk, on="slug", how="left").with_columns(
        ws=pl.coalesce("ws_m", "ws_rec"), we=pl.coalesce("we_m", "we_rec"),
        up=pl.coalesce("up_m", "up_app"), K=pl.coalesce("K_m", "K_rec"))
    live_stats["fills_window_known"] = int(ev["we"].is_not_null().sum())
    live_stats["fills_outcome_known"] = int(ev["up"].is_not_null().sum())
    ev = ev.filter(pl.col("we").is_not_null(), pl.col("t_ms") < pl.col("we") * 1000 - LATE_MS)
    ev = ev.with_row_index("pos")
    live_stats["fills_before_close_minus_60s"] = ev.height
    cut = int(ev["ws"].min()) * 1000
    live_stats["first_live_window_utc"] = _iso(cut)
    feat = featurize(ev, ctx)
    DL = assemble(feat)
    band_l = band_mask(DL, *BANDS["primary"]) & DL["labs"] & DL["ok_core"]
    primary = band_mask(D, *BANDS["primary"]) & D["labs"]
    tr_full = primary & D["ok_full"] & (D["we_ms"] <= cut)
    tr_live = primary & D["ok_core"] & (D["we_ms"] <= cut)
    n_pop, n_l = D["X"].shape[0], DL["X"].shape[0]
    pad = np.zeros(n_l, bool)
    cat = np.concatenate
    Dc = {"X": np.vstack([D["X"], DL["X"]]), "cols": D["cols"],
          "trend60": cat([D["trend60"], DL["trend60"]]),
          "win": cat([D["win"], DL["win"]]), "settle": cat([D["settle"], DL["settle"]]),
          "m30": cat([D["m30"], DL["m30"]]), "ws": cat([D["ws"], DL["ws"]]),
          "implied": cat([D["implied"], DL["implied"]]),
          "ws_ms": cat([D["ws_ms"], DL["ws_ms"]]), "we_ms": cat([D["we_ms"], DL["we_ms"]]),
          "t_ms": cat([D["t_ms"], DL["t_ms"]])}
    blocks = [{"name": f"frozen before {_iso(cut)}",
               "train_full": np.r_[tr_full, pad], "train_live": np.r_[tr_live, pad],
               "test": np.r_[np.zeros(n_pop, bool), band_l]}]
    live_stats["train_population_fills_live"] = int(tr_live.sum())
    live_stats["test_fills_settled_in_band"] = int(band_l.sum())
    live_stats["test_windows"] = int(len(np.unique(DL["ws"][band_l]))) if band_l.any() else 0
    res = run_blocks(Dc, blocks, rng, sets=("live",), min_test=1)
    summ = summarize(res, B, rng)
    summ["per_block"] = res["per_block"]
    # the app's own settle and 30 s marks against ours, on the same fills
    sub = feat.filter(pl.Series(band_l)).filter(pl.col("app_settle").is_not_null())
    if sub.height:
        app_s = sub["app_settle"].cast(pl.Float64).to_numpy()
        our_s = sub["settle_c"].to_numpy()
        live_stats["app_settle_check"] = {
            "fills": int(sub.height),
            "same_sign_share": round(float(np.mean((app_s > 0) == (our_s > 0))), 4),
            "within_0_5c_share": round(float(np.mean(np.abs(app_s - our_s) <= 0.5)), 4)}
    sub30 = feat.filter(pl.Series(band_l)).filter(pl.col("app_m30").is_not_null())
    if sub30.height:
        a30 = sub30["app_m30"].cast(pl.Float64).to_numpy()
        o30 = sub30["m30_c"].to_numpy()
        ok30 = np.isfinite(o30)
        live_stats["app_30s_check"] = {
            "fills": int(ok30.sum()),
            "within_1c_share": round(float(np.mean(np.abs(a30[ok30] - o30[ok30]) <= 1.0)), 4)}
    out["summary"] = summ
    settled = DL["labs"] & DL["ok_core"]
    bins = [(0.0, 0.25), (0.25, 0.5), (0.5, 0.75), (0.75, 1.0001)]
    imp = DL["implied"]
    rows_bin = []
    for lo, hi in bins:
        m = settled & (imp >= lo) & (imp < hi)
        rows_bin.append({"implied_range": [lo, min(hi, 1.0)], "fills": int(m.sum()),
                         "settle_c": mean_ci(DL["settle"][m], DL["ws"][m]) if m.any() else None})
    out["by_implied_bin_all_settled"] = rows_bin
    return out


def run(args) -> dict:
    t0 = time.time()
    rng = np.random.default_rng(SEED)
    B = 100 if args.quick else 1000
    print("loading markets, tns, books, prints, signals, index, live fills ...", flush=True)
    markets = load_markets(DATA)
    tns = load_tns(DATA)
    books = load_books(DATA)
    prints = load_prints(DATA)
    ticker = load_ticker(DATA)
    idx = load_index(DATA)
    live_raw, live_stats = load_live(LIVE_DIR)
    print(f"  tns {tns.height} rows, books {books.height} rows in {books['slug'].n_unique()} "
          f"windows, prints {prints.height}, coinbase ticks {ticker[0].size}, index frames "
          f"{idx.height}, live maker fills {live_raw.height} ({time.time() - t0:.0f}s)",
          flush=True)
    ctx = build_ctx(books, ticker, idx, prints, tns)
    ev, pop_stats = build_population(tns, prints, books, markets)
    print(f"  population fills after side and window filters: {ev.height} "
          f"({time.time() - t0:.0f}s)", flush=True)
    feat = featurize(ev, ctx)
    D = assemble(feat)
    pop_stats["windows_with_complete_core_features"] = int(
        np.unique(D["ws"][D["ok_core"]]).size)
    pop_stats["fills_complete_core"] = int(D["ok_core"].sum())
    pop_stats["fills_complete_full"] = int(D["ok_full"].sum())
    pop_stats["fills_labelled"] = int(D["labs"].sum())
    lab_t = D["t_ms"][D["labs"]]
    pop_stats["period_utc"] = [_iso(lab_t.min()), _iso(lab_t.max())]
    print(f"  features: core {pop_stats['fills_complete_core']}, full "
          f"{pop_stats['fills_complete_full']}, labelled {pop_stats['fills_labelled']} "
          f"({time.time() - t0:.0f}s)", flush=True)
    results: dict = {"bands": {}}
    for bname, (lo, hi) in BANDS.items():
        band = band_mask(D, lo, hi) & D["labs"]
        blocks = make_blocks(D, band)
        if args.quick:
            blocks = blocks[:3]
        print(f"[{bname}] rolling blocks {len(blocks)}, band fills "
              f"{int((band & D['ok_full']).sum())}", flush=True)
        res = run_blocks(D, blocks, rng)
        summ = summarize(res, B, rng)
        summ["per_block"] = res["per_block"]
        summ["importance"] = {
            "logit_full": logit_summary(res["imp"]["logit_full"], FEATS),
            "logit_live": logit_summary(res["imp"]["logit_live"], CORE),
            "gbm_full_perm_auc_drop": permutation_summary(res["imp"]["gbm_full"], FEATS),
            "gbm_live_perm_auc_drop": permutation_summary(res["imp"]["gbm_live"], CORE),
        }
        print(f"  rolling done ({time.time() - t0:.0f}s)", flush=True)
        stat = make_static(D, band)
        if stat:
            sres = run_blocks(D, stat, rng)
            summ["static_60_40"] = summarize(sres, B, rng)
            summ["static_60_40"]["per_block"] = sres["per_block"]
            print(f"  static done ({time.time() - t0:.0f}s)", flush=True)
        results["bands"][bname] = summ
    results["population"] = pop_stats
    try:
        results["live_check"] = live_block(live_raw, live_stats, markets, ctx, D, B, rng)
    except Exception as exc:  # keep the population results if the final check fails
        results["live_check"] = {"stats": live_stats, "error": repr(exc)}
        print("  live check failed:", repr(exc), flush=True)
    print(f"  live check done ({time.time() - t0:.0f}s)", flush=True)
    results["population"] = pop_stats
    results["config"] = {"product": PRODUCT, "lag_ms": LAG_MS, "book_age_ms": BOOK_AGE_MS,
                         "trend_rule_c": TREND_RULE_C, "skip_rates": list(SKIP_RATES),
                         "warmup_h": WARMUP_MS / 3.6e6, "block_h": BLOCK_MS / 3.6e6,
                         "bands": {k: list(v) for k, v in BANDS.items()},
                         "features_core": CORE, "features_ts_extra": TS,
                         "hyper": HYPER, "bootstrap_draws": B, "seed": SEED,
                         "quick": bool(args.quick), "elapsed_s": round(time.time() - t0, 1)}
    return results


def _jsonable(o):
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, np.ndarray):
        return _jsonable(o.tolist())
    if isinstance(o, (np.floating, float)):
        f = float(o)
        return None if not math.isfinite(f) else round(f, 6)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", default=str(ROOT / "reports" / "fill_outcome_model.json"))
    ap.add_argument("--quick", action="store_true", help="3 blocks, 100 bootstrap draws")
    args = ap.parse_args(argv)
    res = run(args)
    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(_jsonable(res), indent=2))
    print(f"wrote {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
