"""Shared loaders and the replay engine for the round 8 replays (read-only on project data).

Replay model (mirrors the live app, strategy/live/index_feed.py and model/nowcast.py):
  - the live nowcaster gets on_spot(t, median of fresh mids) at every nowcast tick and
    on_print(s, proxy value) once per second; its residual e (bp) is scored before the update.
  - K3 trips when max |e| over the last 3 residuals > kill_nowcast_bp (strategy/live/app.py:1399).
The replay drives IndexNowcaster with the recorded spot (brti_nowcast_ws) and prints
(brti_proxy_ws at whole seconds), so a spot variant (composite, one venue dropped) only changes
the spot column.

Clusters: a 5-minute window (t // 300, aligned to the Polymarket 5m windows). Intervals are
census.stats.cluster_t_ratio (t with G - 1 df), the same estimator as kpi.ratio_ci.
"""

from __future__ import annotations

import glob
import json
import math
import sys
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from census.stats import cluster_t_ratio  # noqa: E402
from model.nowcast import IndexNowcaster, NowcastParams  # noqa: E402

EXCH = ("coinbase", "kraken", "bitstamp", "gemini", "cryptocom", "bullish", "lmax")
IDX = ROOT / "data" / "index" / "btc-usd"
LIVE = ROOT / "data" / "live_us" / "live"
# Recorded proxy and nowcast overlap from Dec 6 22:09:39 (full seven-venue set) to Dec 8 15:39:19.
T_LO = 1796594979
T_HI = 1796744359
NOWCAST_MAX_AGE_S = 2.0
WIN_S = 300
DAYS = ("2026-12-06", "2026-12-07", "2026-12-08")


def read_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    with p.open(encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def load_proxy(t_lo: int = T_LO, t_hi: int = T_HI) -> pl.DataFrame:
    """Recorded proxy prints at whole seconds: calc_ms, value."""
    files = sorted(glob.glob(str(IDX / "brti_proxy_ws" / "date=*" / "*.parquet")))
    df = pl.concat([pl.read_parquet(f, columns=["calc_ms", "value"]) for f in files])
    return (
        df.filter(
            (pl.col("calc_ms") % 1000 == 0)
            & pl.col("value").is_not_null()
            & (pl.col("calc_ms") >= t_lo * 1000)
            & (pl.col("calc_ms") <= t_hi * 1000)
        )
        .unique("calc_ms")
        .sort("calc_ms")
    )


def load_nowcast(t_lo: int = T_LO - 60, t_hi: int = T_HI) -> pl.DataFrame:
    """Recorded spot rows (20 ms cadence when a book changed): calc_ms, nowcast (median), mids."""
    files = sorted(glob.glob(str(IDX / "brti_nowcast_ws" / "date=*" / "*.parquet")))
    cols = ["calc_ms", "nowcast", "n"] + [f"{e}_mid" for e in EXCH]
    df = pl.concat([pl.read_parquet(f, columns=cols) for f in files], how="diagonal_relaxed")
    return (
        df.filter(
            pl.col("nowcast").is_not_null()
            & (pl.col("calc_ms") >= t_lo * 1000)
            & (pl.col("calc_ms") <= t_hi * 1000)
        )
        .unique("calc_ms")
        .sort("calc_ms")
    )


def mids_matrix(nc: pl.DataFrame) -> np.ndarray:
    return np.column_stack([nc[f"{e}_mid"].to_numpy().astype(float) for e in EXCH])


def composite_rows(mids: np.ndarray, w: np.ndarray) -> np.ndarray:
    """Weighted mean over the venues present in each row, weights renormalised per row."""
    ok = np.isfinite(mids)
    num = np.where(ok, mids, 0.0) @ w
    den = ok.astype(float) @ w
    out = np.full(mids.shape[0], np.nan)
    good = den > 0
    out[good] = num[good] / den[good]
    return out


def median_rows(mids: np.ndarray, drop: int | None = None) -> np.ndarray:
    m = mids.copy()
    if drop is not None:
        m[:, drop] = np.nan
    with np.errstate(all="ignore"):
        return np.nanmedian(m, axis=1)


def sample_spot(nc: pl.DataFrame, row_spot: np.ndarray, sec: np.ndarray) -> np.ndarray:
    """Spot at each second: the latest row at or before it, NaN when that row is older than 2 s."""
    cms = nc["calc_ms"].to_numpy()
    j = np.searchsorted(cms, sec * 1000, side="right") - 1
    out = np.full(sec.shape[0], np.nan)
    ok = j >= 0
    age_ok = ok.copy()
    age_ok[ok] = (sec[ok] * 1000 - cms[j[ok]]) <= NOWCAST_MAX_AGE_S * 1000
    out[age_ok] = row_spot[j[age_ok]]
    return out


def replay(sec: np.ndarray, index: np.ndarray, spot: np.ndarray) -> dict[str, np.ndarray]:
    """Drive IndexNowcaster second by second. Returns per-second e_bp, worst3 (max |e| of the
    last three residuals, 0 when none) and s_e_bp (NaN before 10 residuals). Seconds with no
    index or no spot are skipped (NaN outputs, no state change), as a recorder gap would be."""
    n = sec.shape[0]
    e = np.full(n, np.nan)
    worst = np.full(n, np.nan)
    se = np.full(n, np.nan)
    nc = IndexNowcaster(NowcastParams(calibrated=True))
    for i in range(n):
        v, s = index[i], spot[i]
        if not (math.isfinite(v) and math.isfinite(s)):
            continue
        t = float(sec[i])
        nc.on_spot(t, float(s))
        res = nc.on_print(t, float(v))
        if res.e_bp is not None:
            e[i] = res.e_bp
        last3 = nc.last_residuals_bp(3)
        worst[i] = max((abs(x) for x in last3), default=0.0)
        se[i] = res.s_e_bp if res.s_e_bp is not None else np.nan
    return {"e_bp": e, "worst3": worst, "s_e_bp": se}


def windows(sec: np.ndarray) -> np.ndarray:
    return (sec // WIN_S).astype(np.int64)


def cluster_rate(indicator: np.ndarray, sec: np.ndarray, mask: np.ndarray | None = None) -> dict:
    """Share of seconds with indicator == 1, window-clustered cluster-t interval."""
    m = np.ones(sec.shape[0], bool) if mask is None else mask
    ind = np.where(m, indicator.astype(float), 0.0)
    den = m.astype(float)
    return _ratio(ind, den, windows(sec))


def _ratio(num: np.ndarray, den: np.ndarray, cl: np.ndarray) -> dict:
    keys, inv = np.unique(cl, return_inverse=True)
    n_w = np.bincount(inv, weights=num)
    d_w = np.bincount(inv, weights=den)
    keep = d_w > 0
    n_w, d_w = n_w[keep], d_w[keep]
    out = {"n": int(den.sum()), "windows": int(keep.sum()), "value": None, "lo": None, "hi": None}
    if d_w.size < 2 or d_w.sum() <= 0:
        out["value"] = float(n_w.sum() / d_w.sum()) if d_w.sum() > 0 else None
        return out
    theta, lo, hi, _ = cluster_t_ratio(n_w, d_w)
    out.update(value=theta, lo=lo, hi=hi)
    return out


def cluster_mean(values: np.ndarray, sec: np.ndarray, mask: np.ndarray | None = None) -> dict:
    """Mean of values over seconds (finite only), window-clustered cluster-t interval."""
    m = np.isfinite(values) if mask is None else (mask & np.isfinite(values))
    num = np.where(m, values, 0.0)
    return _ratio(num, m.astype(float), windows(sec))


def fmt_ci(d: dict, scale: float = 1.0, nd: int = 3) -> str:
    if d.get("value") is None:
        return "-"
    v = d["value"] * scale
    if d.get("lo") is None:
        return f"{v:.{nd}f}"
    return f"{v:.{nd}f} [{d['lo'] * scale:.{nd}f}, {d['hi'] * scale:.{nd}f}]"


def runs_of(mask: np.ndarray, sec: np.ndarray) -> list[tuple[int, int]]:
    """Contiguous True runs as (first second, last second)."""
    out, start, prev = [], None, None
    for m, s in zip(mask, sec, strict=True):
        if m and start is None:
            start = s
        if not m and start is not None:
            out.append((int(start), int(prev)))
            start = None
        if m:
            prev = s
    if start is not None:
        out.append((int(start), int(prev)))
    return out
