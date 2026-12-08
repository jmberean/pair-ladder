"""W3.3 (own check): can a trimmed or weighted spot composite cut the live nowcast residual s_e?

Live (strategy/live/index_feed.py, model/nowcast.py): the Kalman nowcaster's spot input is the
UNWEIGHTED median of the fresh 7-venue mids (index/stream_recorder.py:108-130), and s_e is the
sample sd (ddof=1) of the last 60 one-print residuals e = I_print - I_hat (model/nowcast.py
s_e_bp). The quote rule needs s_e < 0.5 bp (plan 7.3), and the live median is about 0.7 bp.

This script evaluates composites S(t) built from the recorded 20 ms per-venue mids
(brti_nowcast_ws) against the 1 s proxy (brti_proxy_ws) with the SAME Kalman nowcaster and
the same residual definition (model/nowcast.py:evaluate_nowcast, calibrated=True).

Splits (no tuning on the test day):
  A  train Dec 6 22:10 to Dec 7 23:59, test Dec 8 00:00 to 15:39 (the forward split)
  B  train Dec 8, test Dec 6 22:10 to Dec 7 23:59 (the reverse split, same code)
Weighted composites: non-negative weights on the 7 venues, fit on the TRAIN split to 1-s
relative increments of the proxy (the quantity s_e measures), normalised to sum 1, applied to
the TEST split as they stand. Venues missing at a time are dropped and the weights renormalised.
Metrics per split: n, median and p95 of the rolling s_e (bp), share of seconds with s_e < 0.5,
sd of e, and the share with the quote rule open (last 3 |e| < 1 bp and s_e < 0.5).
Window clustering does not apply here (one residual per second); blocks are days, so the
split comparison is the honest interval.
"""

from __future__ import annotations

import glob
import sys
from pathlib import Path

import numpy as np
import polars as pl
from scipy.optimize import nnls

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model.nowcast import NowcastParams, evaluate_nowcast  # noqa: E402

EXCHANGES = ("coinbase", "kraken", "bitstamp", "gemini", "cryptocom", "bullish", "lmax")
DATA = ROOT / "data" / "index" / "btc-usd"
T_LO = 1796594979   # Dec 6 22:09:39 UTC: start of the recorded proxy with the full 7-venue set
T_HI = 1796744359   # Dec 8 15:39:19 UTC: end of the proxy file


def load_aligned() -> pl.DataFrame:
    px_files = sorted(glob.glob(str(DATA / "brti_proxy_ws/**/*.parquet"), recursive=True))
    nc_files = sorted(glob.glob(str(DATA / "brti_nowcast_ws/**/*.parquet"), recursive=True))
    px = (
        pl.concat([pl.read_parquet(f, columns=["calc_ms", "value"]) for f in px_files])
        .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null()
                & (pl.col("calc_ms") >= T_LO * 1000) & (pl.col("calc_ms") <= T_HI * 1000))
        .unique("calc_ms").sort("calc_ms")
    )
    cols = ["calc_ms", "nowcast", "n"] + [f"{ex}_mid" for ex in EXCHANGES]
    nc = (
        pl.concat([pl.read_parquet(f, columns=[c for c in cols]) for f in nc_files],
                  how="diagonal_relaxed")
        .filter(pl.col("nowcast").is_not_null()
                & (pl.col("calc_ms") >= (T_LO - 60) * 1000) & (pl.col("calc_ms") <= T_HI * 1000))
        .rename({"calc_ms": "nc_ms", **{f"{ex}_mid": f"nc_{ex}" for ex in EXCHANGES}})
        .unique("nc_ms").sort("nc_ms")
    )
    j = px.join_asof(nc, left_on="calc_ms", right_on="nc_ms", strategy="backward",
                     tolerance=2000)
    return j.filter(pl.col("nowcast").is_not_null() & (pl.col("n") >= 6))


def mids_matrix(df: pl.DataFrame) -> np.ndarray:
    return np.column_stack([df[f"nc_{ex}"].to_numpy().astype(float) for ex in EXCHANGES])


def median_composite(m: np.ndarray, keep: list[int] | None = None) -> np.ndarray:
    sub = m if keep is None else m[:, keep]
    return np.nanmedian(sub, axis=1)


def mean_composite(m: np.ndarray, keep: list[int] | None = None) -> np.ndarray:
    sub = m if keep is None else m[:, keep]
    return np.nanmean(sub, axis=1)


def trimmed_composite(m: np.ndarray) -> np.ndarray:
    out = np.full(m.shape[0], np.nan)
    for i in range(m.shape[0]):
        row = np.sort(m[i][np.isfinite(m[i])])
        if row.size >= 3:
            out[i] = row[1:-1].mean()
        elif row.size > 0:
            out[i] = np.median(row)
    return out


def weighted_composite(m: np.ndarray, w: np.ndarray) -> np.ndarray:
    ok = np.isfinite(m)
    num = np.where(ok, m, 0.0) @ w
    den = ok.astype(float) @ w
    out = np.full(m.shape[0], np.nan)
    good = den > 0
    out[good] = num[good] / den[good]
    return out


def fit_weights(m: np.ndarray, idx: np.ndarray) -> np.ndarray:
    """Non-negative weights on relative 1 s increments: dI/I = sum_k w_k dm_k / I (no intercept),
    using only seconds where all seven venues are present at t and t-1."""
    ok = np.all(np.isfinite(m), axis=1)
    ok = ok[1:] & ok[:-1]
    dI = (idx[1:] - idx[:-1]) / idx[:-1]
    dM = (m[1:] - m[:-1]) / idx[:-1, None]
    X, y = dM[ok], dI[ok]
    w, _ = nnls(X, y)
    if w.sum() <= 0:
        return np.full(len(EXCHANGES), 1.0 / len(EXCHANGES))
    return w / w.sum()


def score(name: str, s: np.ndarray, df: pl.DataFrame) -> str:
    ok = np.isfinite(s)
    ts = (df["calc_ms"] // 1000).to_numpy().astype(float)[ok]
    idx = df["value"].to_numpy().astype(float)[ok]
    spot = s[ok]
    res = evaluate_nowcast(ts, idx, spot, params=NowcastParams(calibrated=True), warmup=60)
    r = res.residuals_df
    se = r["s_e_cal_bp"].drop_nans().to_numpy()
    e = r["e_cal_bp"].drop_nans().to_numpy()
    c = res.calibrated
    e_last3 = np.lib.stride_tricks.sliding_window_view(e, 3)
    se_full = r["s_e_cal_bp"].to_numpy()
    open_rule = np.zeros(len(r), bool)
    ev = r["e_cal_bp"].to_numpy()
    for i in range(2, len(ev)):
        if np.all(np.isfinite(ev[i - 2:i + 1])) and np.all(np.abs(ev[i - 2:i + 1]) < 1.0):
            open_rule[i] = np.isfinite(se_full[i]) and se_full[i] < 0.5
    valid_se = np.isfinite(se_full)
    _ = e_last3
    return (f"  {name:24s} n={se.size:6d} s_e p50={np.median(se):.3f} p95={np.percentile(se, 95):.3f} "
            f"share(s_e<0.5)={100 * np.mean(se < 0.5):5.1f}% sd(e)={c.sd_bp:.3f}bp "
            f"quote_rule_open={100 * np.mean(open_rule[valid_se]):5.1f}%")


def run_split(label: str, train: pl.DataFrame, test: pl.DataFrame) -> None:
    mt = mids_matrix(train)
    ms = mids_matrix(test)
    w = fit_weights(mt, train["value"].to_numpy().astype(float))
    print(f"\n=== split {label}: train n={train.height}, test n={test.height} ===")
    print("  NNLS weights (train, normalised): " + ", ".join(
        f"{ex}={wt:.3f}" for ex, wt in zip(EXCHANGES, w, strict=True)))
    no_lmax = [0, 1, 2, 3, 4, 5]
    cands = {
        "median7 (live)": lambda m: median_composite(m),
        "mean7": lambda m: mean_composite(m),
        "trimmed mean (drop hi, lo)": trimmed_composite,
        "median6 (no LMAX)": lambda m: median_composite(m, no_lmax),
        "mean6 (no LMAX)": lambda m: mean_composite(m, no_lmax),
        "NNLS weighted (train)": lambda m: weighted_composite(m, w),
    }
    print("  TEST split:")
    for name, fn in cands.items():
        print(score(name, fn(ms), test))


def main() -> None:
    df = load_aligned()
    dt = (df["calc_ms"] // 1000).to_numpy()
    a_train = df.filter(pl.Series(dt < 1796688000))   # before Dec 8 00:00 UTC (1796688000)
    a_test = df.filter(pl.Series(dt >= 1796688000))
    print(f"aligned seconds with all 6+ venues: {df.height}; Dec 6 22:10 to Dec 7 23:59: "
          f"{a_train.height}; Dec 8: {a_test.height}")
    run_split("A (train Dec 6-7, test Dec 8)", a_train, a_test)
    run_split("B (train Dec 8, test Dec 6-7)", a_test, a_train)


if __name__ == "__main__":
    main()
