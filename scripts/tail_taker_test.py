"""Tail taker test: calibrated selective taking in the last 60 s of Polymarket US BTC windows.

Research only. No network, no orders, reads data/ and writes reports/tail_taker_test.json.

Stage A (all settled windows with the official settlement series, Nov 21 to Dec 6 22:00 UTC):
  p_model is the blend_fit construction (discrete 60-print grid, K as stamped, EWMA sigma with
  5 s returns and a 300 s half-life, clipped to 0.3 to 5 bp, s_e = 0.3 bp) at every second with
  5 to 60 s left, using only prints up to that second. Two calibrators, both expanding-window
  walk-forward by UTC day (5 warm-up days, refit daily, scored on the next day):
    - Beta calibration: logit p = c + a ln p - b ln(1 - p), a, b >= 0, maximum likelihood.
    - Inductive Venn-Abers (isotonic on the calibration days, the test point added under each
      label): [p0, p1]. The conservative probability is p0 for Up and 1 - p1 for Down.

Stage B (BTC 5m books, Dec 6 18:50 to Dec 8): the Stage A Venn-Abers fitted on the days before
Dec 6 is applied to the live-style p_model from analytics/tape.load_tape (live proxy prints,
nowcast, the live fair function). At each second with 5 to 60 s left, a one-contract taker at
the touch fires when the price is $0.00 fee, inside the band, and the conservative probability
beats it by the edge. One attempt per window per side at the first trigger. The fill is
checked against the book frame at send + L: the price (or better) must still be there with
size at least 1. P&L at settlement, no fee.

Run from the repository root: uv run python scripts/tail_taker_test.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl
from scipy.optimize import isotonic_regression, minimize
from scipy.signal import lfilter
from scipy.special import expit
from scipy.stats import beta as beta_dist
from scipy.stats import norm
from scipy.stats import t as t_dist

from analytics.tape import load_tape
from ledger.fees import us_taker_fee
from model.blend_fit import ewma_sigma, load_index
from model.discrete import Grid, fair_value, moments
from model.index_recon import reconstruct
from recorder.us_settle import load_markets

UTC = dt.UTC
REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "data"
OUT_JSON = REPO / "reports" / "tail_taker_test.json"

THETA = "0.0695"                 # api_taker_theta, config/live_us.toml [live]
Z_CLIP = 8.5                     # |z| beyond this is certainty in float64; pinned here
PROB_EPS = 1e-12                 # log-loss clip, the same for every method
SIG_FLOOR_BP, SIG_CAP_BP, S_E_BP = 0.3, 5.0, 0.3   # blend_fit FitConfig
RET_S, HALFLIFE_S = 5, 300.0
# live streaming proxy, 1 s error sd (docs/results/brti_proxy_validation.md, run 3)
PROXY_ERR_BP = 0.297
PROXY_FAST_BP, PROXY_SLOW_BP, PROXY_SLOW_TAU_S = 0.20, 0.2195, 300.0  # slow+fast split, total 0.297
TAU_MIN, TAU_MAX = 5, 60
WARMUP_DAYS = 5
WINDOWS_PER_DAY_5M = 288
BINS = ((0.93, 0.97), (0.97, 0.99), (0.99, 0.995), (0.995, 1.0))
TRADE_LO, TRADE_HI = 0.93, 0.99  # buy band (ask), and the mirror sell band is [0.01, 0.07] at bid
BID_LO, BID_HI = 0.01, 0.07
EDGES = (0.005, 0.010, 0.015)
PRIMARY_EDGE = 0.010             # declared before Stage B results: the middle edge
LAGS_MS = (65, 150)
PRIMARY_LAG_MS = 65
MAX_FRAME_AGE_MS = 5000
BOOK_START = dt.datetime(2026, 12, 6, 18, 50, tzinfo=UTC)
BOOK_DAY = "2026-12-06"
THRESH_TAIL = 0.995
NC_MAX_AGE_MS = 2000             # nowcast staleness allowed at the decision second

# ---- helpers -------------------------------------------------------------------------------


def _utc_day(t: int) -> str:
    return dt.datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


def _clean(obj):
    """JSON-safe copy: numpy scalars to Python, NaN and inf to None."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    return obj


def clopper_pearson(k: int, n: int, alpha: float = 0.05) -> tuple[float | None, float | None]:
    if n == 0:
        return None, None
    lo = 0.0 if k == 0 else float(beta_dist.ppf(alpha / 2, k, n - k + 1))
    hi = 1.0 if k == n else float(beta_dist.ppf(1 - alpha / 2, k + 1, n - k))
    return lo, hi


def cluster_mean_ci(values: np.ndarray, clusters: np.ndarray) -> dict:
    """Sample mean with a window-clustered standard error (cluster sums of deviations, G - 1 df)."""
    n = values.size
    if n == 0:
        return {"mean": None, "lo": None, "hi": None, "clusters": 0}
    m = float(values.mean())
    e = values - m
    sums = pl.DataFrame({"c": clusters, "e": e}).group_by("c").agg(pl.col("e").sum())["e"]
    sums = sums.to_numpy()
    g = sums.size
    if g < 2:
        return {"mean": m, "lo": None, "hi": None, "clusters": g}
    se = math.sqrt(g / (g - 1) * float((sums ** 2).sum())) / n
    half = float(t_dist.ppf(0.975, g - 1)) * se
    return {"mean": m, "lo": m - half, "hi": m + half, "clusters": g}


def log_loss(y: np.ndarray, p: np.ndarray) -> np.ndarray:
    p = np.clip(p, PROB_EPS, 1 - PROB_EPS)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def fee_zero(price: float) -> bool:
    """Exact one-contract taker fee from the live fee module is $0.00 at this price."""
    return us_taker_fee(THETA, 1, f"{price:.6f}") == Decimal("0.00")


def _max_zero_fee_contracts(price: float) -> int:
    n = 0
    while us_taker_fee(THETA, n + 1, f"{price:.6f}") == Decimal("0.00"):
        n += 1
    return n


def fee_facts() -> dict:
    th = float(THETA)
    p_star = (1 - math.sqrt(1 - 4 * 0.005 / th)) / 2   # fee reaches $0.01 above this price
    grid = np.round(np.arange(0.0001, 1.0, 0.0001), 4)
    zero = np.array([fee_zero(float(p)) for p in grid])
    lo_zero = grid[zero & (grid < 0.5)]
    hi_zero = grid[zero & (grid > 0.5)]
    return {
        "theta": th,
        "rounding": "half-even to the cent (ledger/fees.py)",
        "fee_1_contract_at": {str(p): str(us_taker_fee(THETA, 1, str(p)))
                              for p in (0.01, 0.07, 0.93, 0.99)},
        "zero_fee_band_low": [float(lo_zero.min()), float(lo_zero.max())],
        "zero_fee_band_high": [float(hi_zero.min()), float(hi_zero.max())],
        "analytic_boundary_low": p_star,
        "analytic_boundary_high": 1 - p_star,
        "zero_fee_contains_trade_bands": bool(fee_zero(0.93) and fee_zero(0.99)
                                              and fee_zero(0.01) and fee_zero(0.07)),
        "max_zero_fee_contracts_per_order": {
            str(p): _max_zero_fee_contracts(p) for p in (0.93, 0.95, 0.97, 0.98, 0.99)},
    }


# ---- settlement series and index ----------------------------------------------------------


def load_avg(root: Path) -> tuple[int, np.ndarray]:
    files = sorted((root / "us" / "asset_prices" / "btc").glob("*.parquet"))
    a = pl.concat([pl.read_parquet(f) for f in files]).unique("t").sort("t")
    return int(a["t"][0]), a["close"].to_numpy()


def noisy_index(x: np.ndarray, seed: int) -> np.ndarray:
    """Official-series prints plus the live proxy's error: a slow AR(1) part (300 s) and a fast
    iid part, 0.297 bp sd in total, relative to the level (proxy error is in bp)."""
    rng = np.random.default_rng(seed)
    phi = math.exp(-1.0 / PROXY_SLOW_TAU_S)
    slow = lfilter([math.sqrt(1 - phi * phi) * PROXY_SLOW_BP], [1.0, -phi],
                   rng.standard_normal(x.size))
    fast = PROXY_FAST_BP * rng.standard_normal(x.size)
    return x * (1.0 + 1e-4 * (slow + fast))


def iid_index(x: np.ndarray, seed: int) -> np.ndarray:
    """Stress: independent 0.297 bp noise each second (no slow component)."""
    rng = np.random.default_rng(seed)
    return x * (1.0 + 1e-4 * PROXY_ERR_BP * rng.standard_normal(x.size))


def _prints(x: np.ndarray, t0: int, now: float):
    def prints(u: float) -> float | None:
        return float(x[int(round(u)) - t0]) if u <= now else None
    return prints


# ---- Stage A: samples --------------------------------------------------------------------


def build_samples(markets: pl.DataFrame, t0: int, x: np.ndarray, sig: np.ndarray,
                  product: str) -> pl.DataFrame:
    """One row per (window, second with 5 to 60 s left): p_model at that second, causal."""
    t1 = t0 + x.size - 1
    lo_s, hi_s = SIG_FLOOR_BP * 1e-4, SIG_CAP_BP * 1e-4
    cols: dict[str, list] = {c: [] for c in ("product", "slug", "day", "ws", "we", "tau", "y",
                                             "z", "p_model", "i_hat", "sigma_bp", "dist_bp")}
    for m in markets.iter_rows(named=True):
        start, end, k = int(m["window_start"]), int(m["window_end"]), m["price_to_beat"]
        if m["up_won"] is None or k is None or end > t1 or start - 1 - 59 - 3600 < t0:
            continue
        day = _utc_day(start)
        for tau in range(TAU_MIN, TAU_MAX + 1):
            t = end - tau
            i_hat = float(x[t - t0])
            s = float(np.clip(sig[t - t0], lo_s, hi_s))
            mo = moments(now=float(t), close=Grid(last=end - 1), open_=None, k=float(k),
                         prints=_prints(x, t0, float(t)), i_hat=i_hat, sigma=s,
                         s_e=S_E_BP * 1e-4 * i_hat)
            fv = fair_value(mo, i_hat)
            z = float(np.clip(fv.z, -Z_CLIP, Z_CLIP))
            cols["product"].append(product)
            cols["slug"].append(m["slug"])
            cols["day"].append(day)
            cols["ws"].append(start)
            cols["we"].append(end)
            cols["tau"].append(tau)
            cols["y"].append(int(bool(m["up_won"])))
            cols["z"].append(z)
            cols["p_model"].append(float(fv.p))
            cols["i_hat"].append(i_hat)
            cols["sigma_bp"].append(s * 1e4)
            cols["dist_bp"].append((i_hat - float(k)) / float(k) * 1e4)
    return pl.DataFrame(cols)


def lookahead_check(markets: pl.DataFrame, t0: int, x: np.ndarray, avg: np.ndarray,
                    n_windows: int = 250, seed: int = 11) -> dict:
    """How far the official prints move when the reconstruction sees only averages up to the
    decision second (one hour of history, no future). The official-series p_model uses the
    two-sided reconstruction, so this bounds the look-ahead it carries."""
    rng = np.random.default_rng(seed)
    t1 = t0 + x.size - 1
    elig = [m for m in markets.iter_rows(named=True)
            if m["up_won"] is not None and m["price_to_beat"] is not None
            and int(m["window_end"]) <= t1 and int(m["window_start"]) - 1 - 59 - 3600 >= t0]
    pick = rng.choice(len(elig), size=min(n_windows, len(elig)), replace=False)
    d_i, d_avg = [], []
    for j in pick:
        end = int(elig[j]["window_end"])
        for tau in (60, 45, 30, 15, 5):
            k = end - tau - t0
            lo = max(0, k - 3600)
            xc = reconstruct(avg[lo:k + 1])
            d_i.append((xc[-1] - x[k]) / x[k] * 1e4)
            d_avg.append((xc[-60:].mean() - x[k - 59:k + 1].mean()) / x[k] * 1e4)
    d_i, d_avg = np.array(d_i), np.array(d_avg)
    return {"windows": int(pick.size), "points": int(d_i.size),
            "sd_i_hat_bp": float(d_i.std(ddof=1)), "mean_i_hat_bp": float(d_i.mean()),
            "sd_mean60_bp": float(d_avg.std(ddof=1)), "p95_abs_i_hat_bp":
            float(np.percentile(np.abs(d_i), 95))}


# ---- Stage A: calibrators ----------------------------------------------------------------


def fit_beta_cal(l1: np.ndarray, l2: np.ndarray, y: np.ndarray) -> np.ndarray:
    """logit q = c + a ln p - b ln(1 - p), a, b >= 0, by maximum likelihood."""

    def obj(th: np.ndarray) -> tuple[float, np.ndarray]:
        c, a, b = th
        eta = c + a * l1 - b * l2
        loss = -np.mean(y * -np.logaddexp(0.0, -eta) + (1 - y) * -np.logaddexp(0.0, eta))
        d = expit(eta) - y
        grad = np.array([d.mean(), (d * l1).mean(), -(d * l2).mean()])
        return float(loss), grad

    res = minimize(obj, x0=np.array([0.0, 1.0, 1.0]), jac=True, method="L-BFGS-B",
                   bounds=[(None, None), (0.0, None), (0.0, None)],
                   options={"maxiter": 1000})
    return res.x


class VennAbers:
    """Inductive Venn-Abers on the score z. Isotonic regression on the calibration set with
    the test point inserted under each label. Calibration points are binned at 0.01 in z
    (count-weighted means), which moves the fitted probabilities by far less than their sampling
    error at these sizes. The fit depends only on the insertion position, so each position is
    fitted once."""

    def __init__(self, z: np.ndarray, y: np.ndarray, width: float = 0.01):
        bins = np.floor(z / width).astype(np.int64)
        _, inv, cnt = np.unique(bins, return_inverse=True, return_counts=True)
        self.w = cnt.astype(float)
        self.yb = np.bincount(inv, weights=y.astype(float)) / cnt
        self.zb = np.bincount(inv, weights=z) / cnt
        self._memo: dict[tuple[int, int], float] = {}

    def _value(self, k: int, label: int) -> float:
        key = (k, label)
        if key not in self._memo:
            ys = np.insert(self.yb, k, float(label))
            ws = np.insert(self.w, k, 1.0)
            self._memo[key] = float(isotonic_regression(ys, weights=ws).x[k])
        return self._memo[key]

    def predict(self, z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        k = np.searchsorted(self.zb, np.asarray(z, float), side="left")
        p0 = np.array([self._value(int(i), 0) for i in k])
        p1 = np.array([self._value(int(i), 1) for i in k])
        return p0, p1


def fit_predict(tr: pl.DataFrame, te: pl.DataFrame) -> tuple[pl.DataFrame, dict]:
    z_tr = tr["z"].to_numpy()
    y_tr = tr["y"].to_numpy().astype(float)
    th = fit_beta_cal(norm.logcdf(z_tr), norm.logcdf(-z_tr), y_tr)
    va = VennAbers(z_tr, y_tr)
    z_te = te["z"].to_numpy()
    p0, p1 = va.predict(z_te)
    eta = th[0] + th[1] * norm.logcdf(z_te) - th[2] * norm.logcdf(-z_te)
    out = te.select("slug", "day", "tau", "y", "z").with_columns(
        p_raw=pl.Series(norm.cdf(z_te)),
        p_beta=pl.Series(expit(eta)),
        p0=pl.Series(p0),
        p1=pl.Series(p1),
        p_va=pl.Series(p1 / (1 - p0 + p1)),
    )
    return out, {"c": float(th[0]), "a": float(th[1]), "b": float(th[2]),
                 "n_train": int(tr.height), "va_bins": int(va.zb.size)}


def walk_forward(df: pl.DataFrame) -> tuple[pl.DataFrame, list[dict]]:
    days = sorted(df["day"].unique().to_list())
    parts, folds = [], []
    for d in days[WARMUP_DAYS:]:
        tr = df.filter(pl.col("day") < d)
        te = df.filter(pl.col("day") == d)
        pred, th = fit_predict(tr, te)
        parts.append(pred)
        folds.append({"test_day": d, **th})
    return pl.concat(parts), folds


# ---- Stage A: reporting ------------------------------------------------------------------


def side_table(oos: pl.DataFrame) -> pl.DataFrame:
    base = oos.select("slug", "day", "tau", "y", "p_raw", "p_beta", "p0", "p1")
    up = base.select(
        "slug", "day", "tau", pl.lit("Up").alias("side"), pl.col("y").alias("win"),
        pl.col("p0").alias("cons"), pl.col("p_raw").alias("raw"), pl.col("p_beta").alias("beta"))
    dn = base.select(
        "slug", "day", "tau", pl.lit("Down").alias("side"), (1 - pl.col("y")).alias("win"),
        (1 - pl.col("p1")).alias("cons"), (1 - pl.col("p_raw")).alias("raw"),
        (1 - pl.col("p_beta")).alias("beta"))
    return pl.concat([up, dn])


def _in_bin(col: str, lo: float, hi: float) -> pl.Expr:
    c = pl.col(col)
    upper = (c <= 1.0) if hi >= 1.0 else (c < hi)
    return (c >= lo) & upper


def bin_report(st: pl.DataFrame, col: str) -> list[dict]:
    """Win rates in predicted bins. Samples are seconds; first hits are one per window and side
    (the earliest second in the bin), which is the statistical unit. The price cap is the highest
    ask the rule would pay for a bin: min(0.99, upper - 0.005)."""
    rows = []
    for lo, hi in BINS:
        sub = st.filter(_in_bin(col, lo, hi))
        n = sub.height
        w = int(sub["win"].sum()) if n else 0
        lo_cp, hi_cp = clopper_pearson(w, n)
        first = sub.sort("tau", descending=True).unique(subset=["slug", "side"], keep="first",
                                                        maintain_order=True)
        nf = first.height
        wf = int(first["win"].sum()) if nf else 0
        f_lo, f_hi = clopper_pearson(wf, nf)
        pay = min(TRADE_HI, hi - 0.005)
        gap = cluster_mean_ci((first["win"] - first[col]).to_numpy().astype(float),
                              first["slug"].to_numpy()) if nf > 1 else None
        rows.append({
            "bin": f"[{lo:.3f}, {hi:.3f}{')' if hi < 1.0 else ']'}", "price_paid_cap": pay,
            "samples": n, "sample_win_rate": (w / n) if n else None,
            "sample_cp": [lo_cp, hi_cp], "windows_first_hit": nf,
            "win_rate_first_hit": (wf / nf) if nf else None,
            "first_hit_cp": [f_lo, f_hi],
            "first_hit_lb_above_price": f_lo is not None and f_lo > pay,
            "mean_pred_first_hit": float(first[col].mean()) if nf else None,
            "win_minus_pred_first_hit": gap,
        })
    return rows


def tail_loss(st: pl.DataFrame, col: str, thr: float) -> dict:
    h = st.filter(pl.col(col) >= thr).sort("tau", descending=True).unique(
        subset=["slug"], keep="first", maintain_order=True)
    n = h.height
    losses = n - int(h["win"].sum()) if n else 0
    lo, hi = clopper_pearson(losses, n)
    return {"windows": n, "losses": losses, "loss_rate": (losses / n) if n else None,
            "loss_cp": [lo, hi]}


def stage_a_summary(df: pl.DataFrame, oos: pl.DataFrame, folds: list[dict]) -> dict:
    y = oos["y"].to_numpy().astype(float)
    slugs = oos["slug"].to_numpy()
    ll = {m: log_loss(y, oos[c].to_numpy()) for m, c in
          (("raw", "p_raw"), ("beta", "p_beta"), ("va", "p_va"))}
    diffs = {m: cluster_mean_ci(ll[m] - ll["raw"], slugs) for m in ("beta", "va")}
    st = side_table(oos)
    bins_va = bin_report(st, "cons")
    return {
        "train_windows": int(df["slug"].n_unique()), "samples_all": int(df.height),
        "oos_days": sorted(oos["day"].unique().to_list()),
        "oos_windows": int(oos["slug"].n_unique()),
        "oos_samples": int(oos.height), "folds": folds,
        "log_loss": {m: float(v.mean()) for m, v in ll.items()},
        "log_loss_diff_vs_raw_window_ci": diffs,
        "bins_va_conservative": bins_va,
        "bins_raw": bin_report(st, "raw"),
        "bins_beta": bin_report(st, "beta"),
        "tail_995_raw": tail_loss(st, "raw", THRESH_TAIL),
        "tail_995_va_conservative": tail_loss(st, "cons", THRESH_TAIL),
        "traded_triggers_va": int(sum(b["windows_first_hit"] for b in bins_va)),
    }


# ---- Stage B: replay ---------------------------------------------------------------------


def _asof(recv: np.ndarray, ms: np.ndarray) -> np.ndarray:
    return np.searchsorted(recv, ms, side="right") - 1


def _value_at(arr: np.ndarray, idx: np.ndarray) -> np.ndarray:
    out = np.full(idx.shape, np.nan)
    ok = idx >= 0
    out[ok] = arr[idx[ok]]
    return out


def replay(windows: list, va: VennAbers, *, nc_t_ms: np.ndarray) -> tuple[list[dict], list[str]]:
    """Attempts for every clean window: first trigger per side and edge, then the fill check
    at send + L for each latency. A second counts only if the live p_model is finite and the
    nowcast it used is at most NC_MAX_AGE_MS old: load_tape takes the last nowcast with no age
    limit, so a feed gap (Dec 6 19:00 to 22:00, Dec 7 06:00 to 14:00) would otherwise feed a
    stale index into the model. Returns (attempts, windows with at least one valid second)."""
    recs: list[dict] = []
    eligible: list[str] = []
    for w in windows:
        if w.up_won is None:
            continue
        b = w.books
        recv = b["recv_ms"].to_numpy().astype(np.int64)
        bid = b["best_bid"].to_numpy()
        ask = b["best_ask"].to_numpy()
        bsz = b["bid_size"].to_numpy()
        asz = b["ask_size"].to_numpy()
        secs = np.arange(w.end - TAU_MAX, w.end - TAU_MIN + 1)     # tau 60 .. 5
        taus = w.end - secs
        pm = w.p_model[secs - w.start]
        z = np.clip(norm.ppf(np.clip(pm, 1e-300, 1.0)), -Z_CLIP, Z_CLIP)
        j_nc = np.searchsorted(nc_t_ms, secs * 1000, side="right") - 1
        fresh_nc = (j_nc >= 0) & (secs * 1000 - nc_t_ms[np.maximum(j_nc, 0)] <= NC_MAX_AGE_MS)
        z = np.where(fresh_nc, z, np.nan)
        if np.isfinite(z).any():
            eligible.append(w.slug)
        ok_z = np.isfinite(z)
        p0 = np.full(secs.shape, np.nan)
        p1 = np.full(secs.shape, np.nan)
        if ok_z.any():
            a0, a1 = va.predict(z[ok_z])
            p0[ok_z], p1[ok_z] = a0, a1
        send = secs * 1000
        i_s = _asof(recv, send)
        fresh = (i_s >= 0) & (send - recv[np.maximum(i_s, 0)] <= MAX_FRAME_AGE_MS)
        ask_s = np.where(fresh, _value_at(ask, i_s), np.nan)
        bid_s = np.where(fresh, _value_at(bid, i_s), np.nan)
        up_cand = (ask_s >= TRADE_LO) & (ask_s <= TRADE_HI)
        dn_cand = (bid_s >= BID_LO) & (bid_s <= BID_HI)
        for side in ("Up", "Down"):
            for edge in EDGES:
                if side == "Up":
                    cond = up_cand & (p0 - ask_s >= edge)
                    px = ask_s
                    cons = p0
                else:
                    cond = dn_cand & (bid_s - p1 >= edge)
                    px = bid_s
                    cons = 1 - p1
                j = None
                for i in np.flatnonzero(cond):
                    if fee_zero(float(px[i])):
                        j = int(i)
                        break
                if j is None:
                    continue
                for lag in LAGS_MS:
                    send_l = int(send[j]) + lag
                    iL = int(_asof(recv, np.array([send_l]))[0])
                    fill = False
                    if iL >= 0 and send_l - recv[iL] <= MAX_FRAME_AGE_MS:
                        if side == "Up":
                            fill = bool(ask[iL] <= px[j] + 1e-9 and asz[iL] >= 1.0)
                        else:
                            fill = bool(bid[iL] >= px[j] - 1e-9 and bsz[iL] >= 1.0)
                    y = int(bool(w.up_won))
                    price = float(px[j]) if side == "Up" else 1.0 - float(px[j])
                    win = y if side == "Up" else 1 - y
                    pnl = (win - price) if fill else 0.0
                    recs.append({
                        "slug": w.slug, "window_start": w.start, "side": side, "edge": edge,
                        "lag_ms": lag, "tau_trigger": int(taus[j]), "price": price,
                        "cons": float(cons[j]), "fill": fill, "pnl": pnl, "win": win,
                    })
    return recs, eligible


def stage_b_summary(recs: pl.DataFrame, windows: list[str]) -> dict:
    """`windows` is the eligible population (windows with at least one valid second)."""
    G = len(windows)
    idx = {s: i for i, s in enumerate(windows)}
    out = {}
    for edge in EDGES:
        for lag in LAGS_MS:
            att = recs.filter((pl.col("edge") == edge) & (pl.col("lag_ms") == lag))
            n_att = att.height
            fl = att.filter(pl.col("fill"))
            n_fill = fl.height
            n_w = np.zeros(G)
            s_w = np.zeros(G)
            for slug, n_i, s_i in fl.group_by("slug").agg(
                    pl.len().alias("n"), pl.col("pnl").sum().alias("s")).iter_rows():
                n_w[idx[slug]] = n_i
                s_w[idx[slug]] = s_i
            n_tot = float(n_w.sum())
            if n_tot > 0 and G > 1:
                r = float(s_w.sum()) / n_tot
                d = s_w - r * n_w
                se = math.sqrt(G / (G - 1) * float((d ** 2).sum())) / n_tot
                tq = float(t_dist.ppf(0.975, G - 1))
                per_c = {"mean": r, "lo": r - tq * se, "hi": r + tq * se}
            else:
                per_c = {"mean": None, "lo": None, "hi": None}
            # Per window: total P&L in the window over all eligible windows (zeros included).
            vm = float(s_w.mean()) if G else None
            vse = float(s_w.std(ddof=1)) / math.sqrt(G) if G > 1 else None
            tq = float(t_dist.ppf(0.975, G - 1)) if G > 1 else None
            per_w = {"mean": vm, "lo": (vm - tq * vse) if vse is not None else None,
                     "hi": (vm + tq * vse) if vse is not None else None}
            pnls = fl["pnl"].to_numpy() if n_fill else np.zeros(0)
            wins = int((pnls > 0).sum()) if n_fill else 0
            wlo, whi = clopper_pearson(int(fl["win"].sum()) if n_fill else 0, n_fill)
            mean_price = float(fl["price"].mean()) if n_fill else None
            out[f"edge_{edge:.3f}_lag_{lag}ms"] = {
                "attempts": n_att,
                "windows_with_attempt": int(att["slug"].n_unique()) if n_att else 0,
                "fills": n_fill, "fill_rate": (n_fill / n_att) if n_att else None,
                "pnl_per_contract": per_c, "pnl_per_window": per_w,
                "dollars_per_day_1_contract": (per_w["mean"] * WINDOWS_PER_DAY_5M
                                               if per_w["mean"] is not None else None),
                "losses": int((pnls < 0).sum()) if n_fill else 0,
                "worst_loss": float(pnls.min()) if n_fill else None,
                "wins": wins,
                "eligible_windows": G,
                "mean_price_filled": mean_price,
                "mean_cons_filled": float(fl["cons"].mean()) if n_fill else None,
                "win_rate_filled": (wins / n_fill) if n_fill else None,
                "win_rate_filled_cp": [wlo, whi],
                "cp_lb_win_rate_minus_mean_price": (wlo - mean_price)
                if n_fill and mean_price is not None else None,
            }
    return out


def verdict(res: dict) -> dict:
    """The pre-declared pass rule. Stage A: every traded bin's Clopper-Pearson lower bound on the
    conservative win rate sits above its price cap, at least 500 triggers, and the Venn-Abers
    calibrator beats raw p_model out of sample (window-clustered 95% interval below zero).
    Stage B: at the primary edge and 65 ms, mean P&L at least +0.25c per contract, window-clustered
    lower bound above +0.05c, fill rate at least 25%."""
    a = res["stage_a_5m"]
    bins = a["bins_va_conservative"]
    bins_ok = {b["bin"]: bool(b["first_hit_lb_above_price"]) for b in bins}
    triggers = int(sum(b["windows_first_hit"] for b in bins))
    beats_va = a["log_loss_diff_vs_raw_window_ci"]["va"]["hi"] < 0
    beats_beta = a["log_loss_diff_vs_raw_window_ci"]["beta"]["hi"] < 0
    stage_a = {
        "bins_lb_above_price_cap": bins_ok,
        "all_bins_pass": all(bins_ok.values()),
        "triggers": triggers, "triggers_ge_500": triggers >= 500,
        "va_beats_raw_95ci": beats_va, "beta_beats_raw_95ci": beats_beta,
        "pass": all(bins_ok.values()) and triggers >= 500 and beats_va,
    }
    key = f"edge_{PRIMARY_EDGE:.3f}_lag_{PRIMARY_LAG_MS}ms"
    b = res.get("stage_b_live", {}).get(key)
    if b is None or b["pnl_per_contract"]["mean"] is None:
        stage_b = {"pass": False, "reason": "no fills"}
    else:
        mean_ok = b["pnl_per_contract"]["mean"] >= 0.0025
        lb_ok = b["pnl_per_contract"]["lo"] > 0.0005
        fill_ok = (b["fill_rate"] or 0) >= 0.25
        stage_b = {"key": key, "mean_ge_0_25c": mean_ok, "lb_gt_0_05c": lb_ok,
                   "fill_ge_25pct": fill_ok, "pass": mean_ok and lb_ok and fill_ok,
                   "cp_lb_win_rate_minus_price_positive":
                       (b["cp_lb_win_rate_minus_mean_price"] or 0) > 0,
                   "fills": b["fills"]}
    return {"stage_a": stage_a, "stage_b": stage_b,
            "overall_pass": bool(stage_a["pass"] and stage_b["pass"])}


# ---- main ---------------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", default=str(OUT_JSON))
    ap.add_argument("--skip-15m", action="store_true", help="skip the 15 min replication")
    args = ap.parse_args()
    res: dict = {"fee": fee_facts()}

    t0, x = load_index(ROOT, "btc")
    sig = ewma_sigma(x, RET_S, HALFLIFE_S)
    avg_t0, avg = load_avg(ROOT)
    assert avg_t0 == t0
    res["series"] = {"t0": t0, "seconds": int(x.size),
                     "t0_utc": _utc_day(t0),
                     "t1_utc": dt.datetime.fromtimestamp(t0 + x.size, UTC).isoformat()}

    mk5 = load_markets(ROOT, "btc-5m")
    df5 = build_samples(mk5, t0, x, sig, "btc-5m")
    res["stage_a_5m_samples"] = {"rows": df5.height, "windows": int(df5["slug"].n_unique()),
                                 "days": sorted(df5["day"].unique().to_list())}
    print(f"5m samples {df5.height} rows, {df5['slug'].n_unique()} windows", flush=True)

    res["lookahead_check"] = lookahead_check(mk5, t0, x, avg)
    print("look-ahead", res["lookahead_check"], flush=True)

    oos5, folds5 = walk_forward(df5)
    res["stage_a_5m"] = stage_a_summary(df5, oos5, folds5)
    print("5m OOS", res["stage_a_5m"]["log_loss"], res["stage_a_5m"]["oos_windows"], flush=True)

    # Sensitivity: the live proxy's error on the index input, end to end (fit and test).
    sens = {}
    for name, xn in (("proxy_slow_plus_fast_0.297bp", noisy_index(x, 20261208)),
                     ("proxy_iid_0.297bp_stress", iid_index(x, 20261209))):
        sn = ewma_sigma(xn, RET_S, HALFLIFE_S)
        dfn = build_samples(mk5, t0, xn, sn, "btc-5m")
        oosn, foldsn = walk_forward(dfn)
        sens[name] = stage_a_summary(dfn, oosn, foldsn)
        print("sens", name, sens[name]["log_loss"], flush=True)
    res["stage_a_5m_proxy_noise"] = sens

    if not args.skip_15m:
        mk15 = load_markets(ROOT, "btc-15m")
        df15 = build_samples(mk15, t0, x, sig, "btc-15m")
        oos15, folds15 = walk_forward(df15)
        res["stage_a_15m"] = stage_a_summary(df15, oos15, folds15)
        print("15m OOS", res["stage_a_15m"]["log_loss"], flush=True)

    # Stage B: calibrator on days before the book period, applied to the live-style p_model.
    pre = df5.filter(pl.col("day") < BOOK_DAY)
    va_pre = VennAbers(pre["z"].to_numpy(), pre["y"].to_numpy().astype(float))
    res["stage_b_calibrator"] = {"train_days": sorted(pre["day"].unique().to_list()),
                                 "train_samples": pre.height,
                                 "train_windows": int(pre["slug"].n_unique())}
    tape = load_tape(ROOT, "btc-5m", start_ms=int(BOOK_START.timestamp() * 1000))
    clean = [w for w in tape.windows if w.up_won is not None]
    nc_t = tape.nowcast.t_ms
    elig_set = set()
    recs, eligible = replay(clean, va_pre, nc_t_ms=nc_t)
    elig_set.update(eligible)
    fresh_share = []
    for w in clean:
        secs = np.arange(w.end - TAU_MAX, w.end - TAU_MIN + 1)
        j = np.searchsorted(nc_t, secs * 1000, side="right") - 1
        fresh = (j >= 0) & (secs * 1000 - nc_t[np.maximum(j, 0)] <= NC_MAX_AGE_MS)
        fin = np.isfinite(w.p_model[secs - w.start])
        fresh_share.append(float((fresh & fin).mean()))
    res["stage_b_tape"] = {
        "book_start_utc": BOOK_START.isoformat(),
        "clean_windows": len(clean), "dropped": len(tape.dropped),
        "dropped_reasons": sorted({v for v in tape.dropped.values()})[:10],
        "eligible_windows": len(eligible),
        "mean_valid_second_share_all_clean": float(np.mean(fresh_share)) if fresh_share else None,
        "first_window_utc": dt.datetime.fromtimestamp(clean[0].start, UTC).isoformat()
        if clean else None,
        "last_window_utc": dt.datetime.fromtimestamp(clean[-1].start, UTC).isoformat()
        if clean else None,
        "eligible_by_day": {d: sum(1 for w in clean
                                   if w.slug in elig_set and _utc_day(w.start) == d)
                            for d in sorted({_utc_day(w.start) for w in clean})},
    }
    print("tape", res["stage_b_tape"], flush=True)
    res["stage_b_live"] = stage_b_summary(pl.DataFrame(recs), eligible) if recs else {}
    res["stage_b_live_attempts_by_side"] = (
        pl.DataFrame(recs).group_by(["side", "edge", "lag_ms", "fill"]).agg(pl.len().alias("n"))
        .sort(["edge", "lag_ms", "side", "fill"]).to_dicts() if recs else [])

    res["verdict"] = verdict(res)
    print("verdict", res["verdict"], flush=True)
    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(_clean(res), indent=2))
    print(f"wrote {out}", flush=True)


if __name__ == "__main__":
    main()
