"""Fit the model-to-market blend (plan 7.3) on Polymarket US BTC Up/Down history.

    logit(p_fair) = a + b1 logit(p_model) + b2 logit(p_mkt)

Inputs, all from the venue's own public records:
  - index: one-second prints rebuilt from the rolling 60-print settlement average
    (model/index_recon.py; 0.185 bp sd against real BRTI prints on Nov 30)
  - p_model: the live engine's formula (model.discrete on the E5 grid, K as stamped),
    with the live EWMA volatility (5 s returns, 300 s half-life, clipped as in [live])
  - p_mkt: median of the last `mkt_n` Time & Sales fill prices (Up price) in the
    `mkt_lookback_s` before t. Fills sit at the bid or the ask, so this is a noisy mid;
    the live app blends with the book mid.
  - outcome: the settled record (Up wins ties)

One observation per window per time-left bucket. Validation follows the plan: the
window is the unit (cluster bootstrap over windows), folds are whole days
(leave-one-day-out), and the comparison is log loss against the market alone.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import polars as pl
from scipy.signal import lfilter
from scipy.special import expit
from scipy.stats import norm

from model.discrete import Grid, fair_value, moments
from model.index_recon import reconstruct

TAUS = (285, 270, 240, 210, 180, 150, 120, 90, 60, 45, 30, 20, 10)


@dataclass(frozen=True)
class FitConfig:
    ret_s: int = 5
    halflife_s: float = 300.0
    sigma_floor_bp: float = 0.3
    sigma_cap_bp: float = 5.0
    s_e_bp: float = 0.3
    mkt_lookback_s: float = 10.0
    mkt_n: int = 5
    p_clip: float = 1e-4
    band_lo: float = 0.20          # the live quoting band, |p_mkt - 0.5|
    band_hi: float = 0.40


# ---- data --------------------------------------------------------------------------------

def load_averages(root: Path, asset: str = "btc") -> tuple[int, np.ndarray]:
    """(t0, avg): the cached official rolling 60-print average for every second from t0."""
    files = sorted((Path(root) / "us" / "asset_prices" / asset).glob("*.parquet"))
    if not files:
        raise SystemExit("no settlement series cached: run scripts/e5_settlement_check.py")
    a = pl.concat([pl.read_parquet(f) for f in files]).unique("t").sort("t")
    t = a["t"].to_numpy()
    if np.any(np.diff(t) != 1):
        raise SystemExit("settlement series has gaps; refetch the missing hours")
    return int(t[0]), a["close"].to_numpy()


def causal_prints(avg: np.ndarray, i: int, lookback: int) -> np.ndarray:
    """Prints for seconds i - lookback + 1 .. i rebuilt from the averages up to second i only.
    `reconstruct` over the whole series also uses averages after i, which contain later
    prints: for a sample at second i that leaks the future (0.46 bp sd per print, Dec 8)."""
    lo = max(0, i - lookback + 1)
    return reconstruct(avg[lo:i + 1])


def load_index_span(root: Path, asset: str = "btc") -> tuple[int, np.ndarray, int]:
    """(t0, x, t_end): rebuilt prints for seconds t0 .. t_end - 1 from the cached settlement
    series, and t_end, the first second after the series. Every print here is two-sided
    (`reconstruct` uses later averages too), so none of them is causal (audit #22): a replay
    may use this index only for windows whose warm-up starts at or after t_end."""
    files = sorted((Path(root) / "us" / "asset_prices" / asset).glob("*.parquet"))
    if not files:
        raise SystemExit("no settlement series cached: run scripts/e5_settlement_check.py")
    a = pl.concat([pl.read_parquet(f) for f in files]).unique("t").sort("t")
    t = a["t"].to_numpy()
    if np.any(np.diff(t) != 1):
        raise SystemExit("settlement series has gaps; refetch the missing hours")
    x = reconstruct(a["close"].to_numpy())
    return int(t[0]), x, int(t[0]) + x.size


def load_index(root: Path, asset: str = "btc") -> tuple[int, np.ndarray]:
    """(t0, x): rebuilt prints for every second from t0, from the cached settlement series.
    Two-sided (uses later averages too): fine for settlement checks, not for causal samples;
    see `causal_prints` and build_samples(avg=...). `load_index_span` also returns the end."""
    t0, x, _ = load_index_span(root, asset)
    return t0, x


def ewma_sigma(x: np.ndarray, ret_s: int, halflife_s: float) -> np.ndarray:
    """Per-second log volatility at each second, as strategy/live/index_feed.py updates it
    on every print (NaN until the first return)."""
    r = np.full(x.size, np.nan)
    r[ret_s:] = np.log(x[ret_s:] / x[:-ret_s])
    obs = r * r / ret_s
    a = 1.0 - 0.5 ** (1.0 / halflife_s)
    v = np.full(x.size, np.nan)
    ok = ~np.isnan(obs)
    first = int(np.argmax(ok))
    seq = obs[first:]
    out, _ = lfilter([a], [1.0, -(1.0 - a)], seq[1:], zi=[(1.0 - a) * seq[0]])
    v[first] = seq[0]
    v[first + 1:] = out
    return np.sqrt(v)


def market_price(ts: np.ndarray, px: np.ndarray, t: float, lookback: float, n: int
                 ) -> tuple[float | None, int]:
    """Median of the last n fill prices in (t - lookback, t], and how many there were."""
    hi = np.searchsorted(ts, t, side="right")
    lo = np.searchsorted(ts, t - lookback, side="right")
    if hi <= lo:
        return None, 0
    return float(np.median(px[max(lo, hi - n):hi])), hi - lo


def build_samples(markets: pl.DataFrame, fills: pl.DataFrame, t0: int, x: np.ndarray,
                  cfg: FitConfig | None = None, taus: tuple[int, ...] = TAUS,
                  avg: np.ndarray | None = None, lookback: int = 3600) -> pl.DataFrame:
    """One sample per window and time left. With `avg` (the official averages, aligned to x),
    each sample's prints, current index and volatility come from `causal_prints`: only
    averages up to that second. Without it, from the two-sided x (the pre-Dec 8 behaviour)."""
    cfg = cfg or FitConfig()
    sig = ewma_sigma(x, cfg.ret_s, cfg.halflife_s)
    lo_s, hi_s = cfg.sigma_floor_bp * 1e-4, cfg.sigma_cap_bp * 1e-4
    by_slug = {s: (g["ts_ns"].to_numpy() / 1e9, g["price"].to_numpy())
               for (s,), g in fills.sort("ts_ns").group_by("slug")}
    t1 = t0 + x.size - 1
    rows = []
    for m in markets.iter_rows(named=True):
        start, end, k = int(m["window_start"]), int(m["window_end"]), m["price_to_beat"]
        if m["up_won"] is None or k is None or m["slug"] not in by_slug:
            continue
        if start - 1 - 59 - 3600 < t0 or end > t1:     # need an hour of warm-up for sigma
            continue
        fts, fpx = by_slug[m["slug"]]

        def prints(s: float, _t0=t0) -> float:
            return float(x[int(round(s)) - _t0])
        for tau in taus:
            t = end - tau
            if t <= start:
                continue
            pm, nf = market_price(fts, fpx, t, cfg.mkt_lookback_s, cfg.mkt_n)
            if pm is None:
                continue
            if avg is not None:
                seg = causal_prints(avg, t - t0, lookback)       # seconds t - len + 1 .. t
                seg_t0 = t - seg.size + 1
                i_hat = float(seg[-1])
                sv = ewma_sigma(seg, cfg.ret_s, cfg.halflife_s)[-1]
                s = float(np.clip(sv, lo_s, hi_s))

                def pr(u: float, _t=t, _seg=seg, _s0=seg_t0) -> float | None:
                    j = int(round(u)) - _s0
                    return float(_seg[j]) if u <= _t and 0 <= j < _seg.size else None
            else:
                i_hat = float(x[t - t0])
                s = float(np.clip(sig[t - t0], lo_s, hi_s))

                def pr(u: float, _t=t) -> float | None:
                    return prints(u) if u <= _t else None
            mo = moments(now=float(t), close=Grid(last=end - 1), open_=None, k=float(k),
                         prints=pr,
                         i_hat=i_hat, sigma=s, s_e=cfg.s_e_bp * 1e-4 * i_hat)
            fv = fair_value(mo, i_hat)
            rows.append({"slug": m["slug"], "window_start": start, "tau": tau,
                         "day": _utc_day(start), "y": int(bool(m["up_won"])),
                         "p_model": fv.p, "z": fv.z, "p_mkt": pm, "n_fills": nf,
                         "sigma_bp": s * 1e4, "dist_bp": (i_hat - k) / k * 1e4})
    return pl.DataFrame(rows)


def _utc_day(t: int) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%d")


# ---- fitting -----------------------------------------------------------------------------

def logit(p: np.ndarray, clip: float) -> np.ndarray:
    p = np.clip(p, clip, 1 - clip)
    return np.log(p / (1 - p))


def fit_logistic(X: np.ndarray, y: np.ndarray, iters: int = 50) -> np.ndarray:
    """Newton-Raphson maximum likelihood, with a tiny ridge for separable data."""
    b = np.zeros(X.shape[1])
    for _ in range(iters):
        p = expit(X @ b)
        g = X.T @ (y - p) - 1e-6 * b
        h = (X * (p * (1 - p))[:, None]).T @ X + 1e-6 * np.eye(X.shape[1])
        step = np.linalg.solve(h, g)
        b += step
        if np.max(np.abs(step)) < 1e-10:
            break
    return b


def fit_weight(lm: np.ndarray, lk: np.ndarray, y: np.ndarray) -> float:
    """The live form: expit(w lm + (1 - w) lk), one parameter."""
    from scipy.optimize import minimize_scalar
    d = lm - lk

    def nll(w: float) -> float:
        return float(log_loss(y, expit(lk + w * d)).mean())
    return float(minimize_scalar(nll, bounds=(-1.0, 2.0), method="bounded").x)


def log_loss(y: np.ndarray, p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-12, 1 - 1e-12)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def z_scale(z: np.ndarray, y: np.ndarray) -> float:
    """c in p = Phi(c z): below 1, the model is overconfident (sigma too small)."""
    from scipy.optimize import minimize_scalar
    z = np.clip(z, -12, 12)

    def nll(c: float) -> float:
        return float(log_loss(y, norm.cdf(c * z)).mean())
    return float(minimize_scalar(nll, bounds=(0.05, 5.0), method="bounded").x)


def _design(df: pl.DataFrame, cfg: FitConfig) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lm = logit(df["p_model"].to_numpy(), cfg.p_clip)
    lk = logit(df["p_mkt"].to_numpy(), 0.005)
    return lm, lk, df["y"].to_numpy().astype(float)


def two_piece(lm: np.ndarray, lk: np.ndarray, y: np.ndarray, tau: np.ndarray,
              cut: float) -> tuple[float, float]:
    """Weights for tau <= cut and tau > cut."""
    late = tau <= cut
    return fit_weight(lm[late], lk[late], y[late]), fit_weight(lm[~late], lk[~late], y[~late])


def predictions(train: pl.DataFrame, test: pl.DataFrame, cfg: FitConfig,
                cut: float = 60.0) -> dict[str, np.ndarray]:
    lm, lk, y = _design(train, cfg)
    tm, tk, _ = _design(test, cfg)
    b = fit_logistic(np.column_stack([np.ones_like(lm), lm, lk]), y)
    w = fit_weight(lm, lk, y)
    bm, bk, by = _design(in_band(train, cfg), cfg)
    wb = fit_weight(bm, bk, by)
    wl, we = two_piece(lm, lk, y, train["tau"].to_numpy(), cut)
    wt = np.where(test["tau"].to_numpy() <= cut, wl, we)
    return {"market": expit(tk), "model": expit(tm), "blend_50_50": expit(0.5 * tm + 0.5 * tk),
            "blend_w": expit(w * tm + (1 - w) * tk),
            "blend_w_band": expit(wb * tm + (1 - wb) * tk),
            "blend_two_piece": expit(wt * tm + (1 - wt) * tk),
            "blend_free": expit(b[0] + b[1] * tm + b[2] * tk)}


def cross_validate(df: pl.DataFrame, cfg: FitConfig) -> pl.DataFrame:
    """Leave-one-day-out predictions for every sample."""
    parts = []
    for day in sorted(df["day"].unique()):
        test = df.filter(pl.col("day") == day)
        pr = predictions(df.filter(pl.col("day") != day), test, cfg)
        parts.append(test.with_columns(**{f"p_{k}": v for k, v in pr.items()}))
    return pl.concat(parts)


def compare(cv: pl.DataFrame, base: str = "market") -> pl.DataFrame:
    """Mean log loss per method and its difference from `base`, with a window-clustered
    95% interval (mean of per-window differences)."""
    y = cv["y"].to_numpy().astype(float)
    methods = [c[2:] for c in cv.columns if c.startswith("p_") and c not in
               ("p_model", "p_mkt")]
    ll = {m: log_loss(y, cv[f"p_{m}"].to_numpy()) for m in methods}
    out = []
    slugs = cv["slug"].to_numpy()
    for m in methods:
        d = pl.DataFrame({"slug": slugs, "d": ll[m] - ll[base]}).group_by("slug").agg(
            pl.col("d").mean())["d"].to_numpy()
        se = d.std(ddof=1) / math.sqrt(d.size) if d.size > 1 else float("nan")
        out.append({"method": m, "log_loss": float(ll[m].mean()),
                    "brier": float(np.mean((cv[f"p_{m}"].to_numpy() - y) ** 2)),
                    "vs_market": float(d.mean()), "lo": float(d.mean() - 1.96 * se),
                    "hi": float(d.mean() + 1.96 * se)})
    return pl.DataFrame(out)


def bootstrap(df: pl.DataFrame, cfg: FitConfig, reps: int = 400, seed: int = 7) -> dict:
    """Window-clustered bootstrap of (a, b1, b2) and w."""
    rng = np.random.default_rng(seed)
    lm, lk, y = _design(df, cfg)
    X = np.column_stack([np.ones_like(lm), lm, lk])
    codes = df["slug"].cast(pl.Categorical).to_physical().to_numpy()
    groups = [np.flatnonzero(codes == c) for c in np.unique(codes)]
    est = fit_logistic(X, y)
    w_hat = fit_weight(lm, lk, y)
    bs, ws = [], []
    for _ in range(reps):
        pick = rng.integers(0, len(groups), len(groups))
        idx = np.concatenate([groups[i] for i in pick])
        bs.append(fit_logistic(X[idx], y[idx]))
        ws.append(fit_weight(lm[idx], lk[idx], y[idx]))
    bs, ws = np.array(bs), np.array(ws)
    ci = np.percentile(bs, [2.5, 97.5], axis=0)
    return {"a": est[0], "b1": est[1], "b2": est[2], "w": w_hat,
            "a_ci": tuple(ci[:, 0]), "b1_ci": tuple(ci[:, 1]), "b2_ci": tuple(ci[:, 2]),
            "w_ci": tuple(np.percentile(ws, [2.5, 97.5])), "windows": len(groups),
            "n": int(y.size)}


def in_band(df: pl.DataFrame, cfg: FitConfig) -> pl.DataFrame:
    d = (pl.col("p_mkt") - 0.5).abs()
    return df.filter((d >= cfg.band_lo) & (d <= cfg.band_hi))


def calibration(cv: pl.DataFrame, col: str, bins: int = 10) -> pl.DataFrame:
    return (cv.with_columns(bin=(pl.col(col) * bins).floor().clip(0, bins - 1))
            .group_by("bin").agg(n=pl.len(), predicted=pl.col(col).mean(),
                                 observed=pl.col("y").mean())
            .with_columns(gap_pp=100 * (pl.col("observed") - pl.col("predicted")))
            .sort("bin"))


def report(df: pl.DataFrame, cfg: FitConfig, reps: int = 400, cut: float = 60.0) -> dict:
    """Everything the results note needs, and the plan's decision for the live weight.

    Plan 7.3: "If b1 is not reliably above 0 out of sample, use the model only for the
    no-quote rules and center quotes on mid." The live app quotes only inside the band,
    so the rule is applied there: the weight is the band fit if b1's lower bound is above
    0 and the band blend beats the market out of sample; otherwise 0 (quotes on mid).
    """
    band = in_band(df, cfg)
    cv = cross_validate(df, cfg)
    cvb = in_band(cv, cfg)
    lm, lk, y = _design(df, cfg)
    bm, bk, by = _design(band, cfg)
    tau, btau = df["tau"].to_numpy(), band["tau"].to_numpy()
    b_all, b_band = bootstrap(df, cfg, reps), bootstrap(band, cfg, reps)
    oos_all, oos_band = compare(cv), compare(cvb)
    band_row = oos_band.filter(pl.col("method") == "blend_w_band").row(0, named=True)
    reliable = b_band["b1_ci"][0] > 0 and band_row["hi"] < 0
    calib = {}
    for name, (lo, hi) in {"tau<=60": (0, 60), "60<tau<=150": (60, 150),
                           "tau>150": (150, 10**9)}.items():
        part = cv.filter((pl.col("tau") > lo) & (pl.col("tau") <= hi))
        calib[name] = {m: _max_gap(calibration(part, f"p_{m}"))
                       for m in ("market", "model", "blend_50_50", "blend_w_band")}
    return {
        "samples": df.height, "windows": df["slug"].n_unique(),
        "days": sorted(df["day"].unique().to_list()),
        "band_samples": band.height, "band_windows": band["slug"].n_unique(),
        "z_scale": z_scale(df["z"].to_numpy(), df["y"].to_numpy().astype(float)),
        "fit_all": b_all, "fit_band": b_band,
        "two_piece_all": two_piece(lm, lk, y, tau, cut),
        "two_piece_band": two_piece(bm, bk, by, btau, cut),
        "oos_all": oos_all.to_dicts(), "oos_band": oos_band.to_dicts(),
        "calibration_max_gap_pp": calib,
        "b1_reliable_in_band": bool(reliable),
        "live_model_weight": round(float(b_band["w"]), 2) if reliable else 0.0,
    }


def _max_gap(cal: pl.DataFrame, min_n: int = 200) -> float:
    c = cal.filter(pl.col("n") >= min_n)
    return float(c["gap_pp"].abs().max()) if c.height else float("nan")
