"""Student-t versus normal link for the fair-value probability (research only).

The model's expected settlement margin over its sd is z = mean / sd (model/discrete.py,
where p_model = Phi(z) exactly). The normal link is p = Phi(c z). The Student-t link is
p = F_t(z / c; nu): a t with nu degrees of freedom and scale c. With c = sqrt((nu - 2) / nu)
it is variance-matched to the standard normal.

Every fit minimises mean log loss with p clipped to [CLIP, 1 - CLIP]. The out-of-sample
comparison clips the same way, so both links are scored on one loss. Folds are whole UTC
days (leave-one-day-out). The window (slug) is the bootstrap unit.
"""

from __future__ import annotations

import numpy as np
import polars as pl
from scipy.optimize import minimize_scalar
from scipy.special import ndtr, stdtr

CLIP = 1e-6
NU_BOUNDS = (2.1, 200.0)
C_BOUNDS = (0.05, 5.0)
BOOT_SEED = 20261207
BOOT_REPS = 1000
BAND = (0.18, 0.42)          # |p_market - 0.5| range, inclusive
LATE_CUT_S = 60.0            # time to close: tau <= 60 s is "late"


# ---- links and loss ----------------------------------------------------------------------

def normal_prob(z, c: float) -> np.ndarray:
    """p = Phi(c z)."""
    return ndtr(c * np.asarray(z, dtype=float))


def t_prob(z, nu: float, c: float) -> np.ndarray:
    """p = F_t(z / c; nu)."""
    return stdtr(nu, np.asarray(z, dtype=float) / c)


def log_loss(y, p) -> np.ndarray:
    """Per-sample log loss with p clipped to [CLIP, 1 - CLIP]."""
    p = np.clip(np.asarray(p, dtype=float), CLIP, 1.0 - CLIP)
    y = np.asarray(y, dtype=float)
    return -(y * np.log(p) + (1.0 - y) * np.log1p(-p))


# ---- fits --------------------------------------------------------------------------------

def fit_normal(z, y) -> float:
    """c in p = Phi(c z) by minimum mean log loss."""
    z = np.asarray(z, dtype=float)
    y = np.asarray(y, dtype=float)
    res = minimize_scalar(lambda c: float(log_loss(y, normal_prob(z, c)).mean()),
                          bounds=C_BOUNDS, method="bounded", options={"xatol": 1e-7})
    return float(res.x)


def _fit_c(z: np.ndarray, y: np.ndarray, nu: float) -> tuple[float, float]:
    """(mean log loss, c) of the t link at fixed nu."""
    res = minimize_scalar(lambda c: float(log_loss(y, t_prob(z, nu, c)).mean()),
                          bounds=C_BOUNDS, method="bounded", options={"xatol": 1e-7})
    return float(res.fun), float(res.x)


def fit_t(z, y) -> tuple[float, float]:
    """(nu, c) in p = F_t(z / c; nu) by minimum mean log loss.

    The profile over nu is found on a log grid, then refined by a bounded search between
    the two grid neighbours of the best point. The best of all candidates is returned.
    """
    z = np.asarray(z, dtype=float)
    y = np.asarray(y, dtype=float)
    grid = np.geomspace(NU_BOUNDS[0], NU_BOUNDS[1], 14)
    losses = [_fit_c(z, y, float(nu))[0] for nu in grid]
    i = int(np.argmin(losses))
    lo, hi = grid[max(i - 1, 0)], grid[min(i + 1, grid.size - 1)]
    res = minimize_scalar(lambda nu: _fit_c(z, y, float(nu))[0], bounds=(lo, hi),
                          method="bounded", options={"xatol": 1e-4})
    cands = [(losses[i], float(grid[i]))]
    cands.append((_fit_c(z, y, float(res.x))[0], float(res.x)))
    _, nu = min(cands)
    _, c = _fit_c(z, y, nu)
    return nu, c


# ---- out of sample -----------------------------------------------------------------------

def lodo(df: pl.DataFrame, link: str) -> np.ndarray:
    """Leave-one-UTC-day-out predictions, one per row of df in row order.

    `link` is "normal" or "t". Needs columns z, y and day.
    """
    if link not in ("normal", "t"):
        raise ValueError(f"link must be 'normal' or 't', not {link!r}")
    z = df["z"].to_numpy().astype(float)
    y = df["y"].to_numpy().astype(float)
    days = df["day"].to_numpy()
    out = np.full(z.size, np.nan)
    for day in np.unique(days):
        test = days == day
        train = ~test
        if link == "normal":
            out[test] = normal_prob(z[test], fit_normal(z[train], y[train]))
        else:
            nu, c = fit_t(z[train], y[train])
            out[test] = t_prob(z[test], nu, c)
    if np.isnan(out).any():
        raise RuntimeError("lodo left some rows without a prediction")
    return out


def band_mask(df: pl.DataFrame, lo: float = BAND[0], hi: float = BAND[1]) -> np.ndarray:
    """Inside the quoting band by |p_market - 0.5|; falls back to |p_model - 0.5|."""
    col = "p_mkt" if "p_mkt" in df.columns else "p_model"
    d = np.abs(df[col].to_numpy().astype(float) - 0.5)
    return (d >= lo) & (d <= hi)


def subsets(df: pl.DataFrame) -> dict[str, np.ndarray]:
    tau = df["tau"].to_numpy().astype(float)
    return {"all": np.ones(df.height, dtype=bool), "band": band_mask(df),
            "tau<=60s": tau <= LATE_CUT_S, "tau>60s": tau > LATE_CUT_S}


def paired_bootstrap(d: np.ndarray, cluster: np.ndarray, reps: int = BOOT_REPS,
                     seed: int = BOOT_SEED) -> tuple[float, float, float]:
    """Mean of d over samples, with whole clusters (windows) resampled with replacement.

    Returns (estimate, 2.5%, 97.5%) of the percentile interval.
    """
    d = np.asarray(d, dtype=float)
    _, codes = np.unique(np.asarray(cluster), return_inverse=True)
    codes = codes.ravel()
    g = int(codes.max()) + 1
    sums = np.bincount(codes, weights=d, minlength=g)
    counts = np.bincount(codes, minlength=g).astype(float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, g, size=(reps, g))
    stats = sums[idx].sum(axis=1) / counts[idx].sum(axis=1)
    lo, hi = np.percentile(stats, [2.5, 97.5])
    return float(d.mean()), float(lo), float(hi)


def compare(y, p_norm, p_t, slugs, mask: np.ndarray | None = None,
            reps: int = BOOT_REPS, seed: int = BOOT_SEED) -> dict:
    """Out-of-sample log loss and Brier per link, and the paired t-minus-normal difference
    with its window-clustered 95% interval."""
    y = np.asarray(y, dtype=float)
    p_norm = np.asarray(p_norm, dtype=float)
    p_t = np.asarray(p_t, dtype=float)
    slugs = np.asarray(slugs)
    if mask is None:
        mask = np.ones(y.size, dtype=bool)
    y, p_norm, p_t, slugs = y[mask], p_norm[mask], p_t[mask], slugs[mask]
    ln, lt = log_loss(y, p_norm), log_loss(y, p_t)
    est, lo, hi = paired_bootstrap(lt - ln, slugs, reps, seed)
    return {"n": int(y.size), "windows": int(np.unique(slugs).size),
            "normal_ll": float(ln.mean()), "t_ll": float(lt.mean()),
            "normal_brier": float(np.mean((p_norm - y) ** 2)),
            "t_brier": float(np.mean((p_t - y) ** 2)),
            "diff": est, "diff_lo": lo, "diff_hi": hi}


def reliability(p, y, bins: int = 10) -> list[dict]:
    """Predicted and observed frequency in equal-width bins of p."""
    p = np.asarray(p, dtype=float)
    y = np.asarray(y, dtype=float)
    b = np.minimum((p * bins).astype(int), bins - 1)
    rows = []
    for k in range(bins):
        m = b == k
        n = int(m.sum())
        rows.append({"lo": k / bins, "hi": (k + 1) / bins, "n": n,
                     "predicted": float(p[m].mean()) if n else None,
                     "observed": float(y[m].mean()) if n else None})
    return rows


def verdict(overall: dict) -> str:
    """'t-link better' only if the overall difference is negative with its whole 95%
    interval below 0."""
    if overall["diff"] < 0 and overall["diff_hi"] < 0:
        return "t-link better"
    return "no evidence the t-link helps"
