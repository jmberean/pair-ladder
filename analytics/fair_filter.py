"""Complementary-filter fair value study on recorded BTC 5m Polymarket US windows.

The filter moves p with BTC spot at once (beta times the model delta, in price units per bp)
and pulls it toward the venue mid with time constant tau_s. For each (tau, beta, horizon H) the
study scores p against the spot-hedged venue mid

    m*(t, H) = mid(t + H) - delta(t) * bp(t -> t + H) / 100

and asks whether tau > 0 beats tau = 0 on the samples where the venue mid is dislocated from p.

Run from the repo root:

    uv run python -m analytics.fair_filter [--root data] [--json reports/fair_filter.json]
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from analytics.tape import Series, Tape, WindowTape, load_tape

TAUS: tuple[float, ...] = (0, 1, 2, 4, 8, 15, 30)
BETAS: tuple[float, ...] = (0.70, 0.85, 1.00)
NO_CLAMP_TAUS: tuple[float, ...] = (0, 4)
HORIZONS: tuple[int, ...] = (15, 30)
MAX_DEV = 0.03
P_MIN, P_MAX = 0.01, 0.99
BAND = (0.18, 0.42)          # sample when |mid(t) - 0.5| is in this range
DISLOCATION_C = 1.5          # cents
N_BOOT = 1000
SEED = 20261207
ADOPT_BETA = 0.85
ADOPT_HORIZON = 30
ADOPT_P = 0.01
ADOPT_GAMMA = 0.40


class Config(NamedTuple):
    """One filter setting. max_dev None means no clamp to the venue mid."""

    tau_s: float
    beta: float
    max_dev: float | None


CONFIGS: tuple[Config, ...] = tuple(
    [Config(tau, beta, MAX_DEV) for tau in TAUS for beta in BETAS]
    + [Config(tau, beta, None) for tau in NO_CLAMP_TAUS for beta in BETAS]
)

_STATS = ("n", "se", "sd", "nd", "sdd", "sx", "sy", "sxx", "sxy")
_K = len(_STATS)


@dataclass(frozen=True)
class _Events:
    """One window's causal event list in local time (nowcast before mid at equal times)."""

    t_ms: np.ndarray      # int64, sorted
    is_mid: np.ndarray    # bool: venue mid frame, else a nowcast update
    unit_inc: np.ndarray  # nowcast: delta * bp / 100 in price units (NaN if unusable)
    mid: np.ndarray       # venue mid frames (NaN for nowcast updates)
    dt_s: np.ndarray      # venue mid frames: seconds since the previous mid frame (NaN if none)


@dataclass(frozen=True)
class Samples:
    """Sampled whole seconds of one window at one horizon."""

    t_s: np.ndarray      # int64 whole seconds
    mid_t: np.ndarray    # venue mid as of t
    m_star: np.ndarray   # spot-hedged future venue mid, price units


def _events(w: WindowTape, nowcast: Series, t_from_ms: int, t_to_ms: int) -> _Events:
    """Nowcast updates and venue mid frames with local time in [t_from_ms, t_to_ms]."""
    lo = int(np.searchsorted(nowcast.t_ms, t_from_ms, side="left"))
    hi = int(np.searchsorted(nowcast.t_ms, t_to_ms, side="right"))
    nc_idx = np.arange(lo, hi)
    nc_t = nowcast.t_ms[lo:hi]
    s_now = nowcast.v[lo:hi]
    # the previous nowcast value is the one before this update in the whole series
    s_prev = np.where(nc_idx >= 1, nowcast.v[np.maximum(nc_idx - 1, 0)], np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        bp = (s_now - s_prev) / s_prev * 1e4
    nc_unit = w.delta_at(nc_t) * bp / 100.0

    lo_m = int(np.searchsorted(w.mid.t_ms, t_from_ms, side="left"))
    hi_m = int(np.searchsorted(w.mid.t_ms, t_to_ms, side="right"))
    m_idx = np.arange(lo_m, hi_m)
    m_t = w.mid.t_ms[lo_m:hi_m]
    m_v = w.mid.v[lo_m:hi_m]
    prev = m_idx - 1
    m_dt = np.where(prev >= 0, (m_t - w.mid.t_ms[np.maximum(prev, 0)]) / 1000.0, np.nan)

    nc_n, m_n = nc_t.size, m_t.size
    order = np.argsort(np.concatenate([nc_t, m_t]), kind="stable")
    return _Events(
        t_ms=np.concatenate([nc_t, m_t])[order],
        is_mid=np.concatenate([np.zeros(nc_n, bool), np.ones(m_n, bool)])[order],
        unit_inc=np.concatenate([nc_unit, np.full(m_n, np.nan)])[order],
        mid=np.concatenate([np.full(nc_n, np.nan), m_v])[order],
        dt_s=np.concatenate([np.full(nc_n, np.nan), m_dt])[order],
    )


def _replay(ev: _Events, tau_s: float, beta: float, max_dev: float | None) -> Series:
    """Run the filter over an event list for one setting. Empty if no venue frame is in range."""
    if tau_s < 0:
        raise ValueError("tau_s must be >= 0")
    if not ev.is_mid.any():
        return Series(np.empty(0, dtype=np.int64), np.empty(0))
    first = int(np.argmax(ev.is_mid))
    # state starts at the first venue mid; earlier nowcast updates have no state to move
    keep = (np.arange(ev.t_ms.size) >= first) & (ev.is_mid | np.isfinite(ev.unit_inc))
    t = ev.t_ms[keep]
    is_mid = ev.is_mid[keep]
    mid = ev.mid[keep]
    alpha = 1.0 - np.exp(-ev.dt_s[keep] / tau_s) if tau_s > 0 else np.ones(t.size)
    step = np.where(is_mid, mid, beta * ev.unit_inc[keep])   # mid level or price increment

    m0 = float(mid[0])
    p = min(max(m0, P_MIN), P_MAX)
    mid_now = m0
    out_t = [int(t[0])]
    out_p = [p]
    tau_zero = tau_s == 0
    for ti, mi, x, a in zip(
        t[1:].tolist(), is_mid[1:].tolist(), step[1:].tolist(), alpha[1:].tolist(), strict=True
    ):
        if mi:
            p = x if tau_zero else p + a * (x - p)
            mid_now = x
        else:
            p = p + x
        if p < P_MIN:
            p = P_MIN
        elif p > P_MAX:
            p = P_MAX
        if max_dev is not None:
            lo = mid_now - max_dev
            hi = mid_now + max_dev
            if p < lo:
                p = lo
            elif p > hi:
                p = hi
        out_t.append(ti)
        out_p.append(p)
    return Series(np.array(out_t, dtype=np.int64), np.array(out_p, dtype=np.float64))


def filter_path(
    w: WindowTape,
    nowcast: Series,
    *,
    tau_s: float,
    beta: float,
    max_dev: float | None = MAX_DEV,
    t_from_ms: int,
    t_to_ms: int,
) -> Series:
    """Filtered fair value p after every update in [t_from_ms, t_to_ms], as a (t_ms, p) Series.

    The state starts at the first venue mid at or after t_from_ms. Each nowcast update moves p by
    beta * delta(t) * bp / 100 (skipped if delta is NaN). Each venue mid frame moves p toward the
    mid with weight 1 - exp(-dt / tau_s) (p = mid when tau_s == 0). After each update p is
    clipped to [P_MIN, P_MAX] and, if max_dev is set, to the mid +/- max_dev.
    """
    return _replay(_events(w, nowcast, int(t_from_ms), int(t_to_ms)), tau_s, beta, max_dev)


def window_samples(w: WindowTape, nowcast: Series, horizon_s: int) -> Samples:
    """Whole seconds in [start + 20, end - 15] with t + H <= end - 1, mid in the band, and a
    finite target m*(t, H)."""
    t = np.arange(w.start + 20, w.end - 15 + 1, dtype=np.int64)
    t = t[t + horizon_s <= w.end - 1]
    t_ms = t * 1000
    h_ms = (t + horizon_s) * 1000
    mid_t = w.mid.asof(t_ms)
    mid_h = w.mid.asof(h_ms)
    s0 = nowcast.asof(t_ms)
    s1 = nowcast.asof(h_ms)
    delta = w.delta_at(t_ms)
    dist = np.round(np.abs(mid_t - 0.5), 9)
    bp = (s1 - s0) / s0 * 1e4
    m_star = mid_h - delta * bp / 100.0
    keep = (dist >= BAND[0]) & (dist <= BAND[1]) & np.isfinite(m_star)
    return Samples(t[keep], mid_t[keep], m_star[keep])


def _window_block(
    p_hat: np.ndarray, mid_t: np.ndarray, m_star: np.ndarray, ref: np.ndarray
) -> np.ndarray:
    """Sums over one window's samples for every config: shape (n_configs, len(_STATS)).

    p_hat is (n_configs, n). Paired d is against the reference config ref[c] on the same samples.
    """
    n = m_star.size
    c = p_hat.shape[0]
    err2 = ((p_hat - m_star) * 100.0) ** 2            # cents^2
    d = err2 - err2[ref]
    x = p_hat - mid_t                                 # price units
    y = m_star - mid_t
    disl = np.round(np.abs(p_hat - mid_t) * 100.0, 9) >= DISLOCATION_C
    out = np.zeros((c, _K))
    out[:, 0] = n
    out[:, 1] = err2.sum(axis=1)
    out[:, 2] = d.sum(axis=1)
    out[:, 3] = disl.sum(axis=1)
    out[:, 4] = (d * disl).sum(axis=1)
    out[:, 5] = x.sum(axis=1)
    out[:, 6] = y.sum()
    out[:, 7] = (x * x).sum(axis=1)
    out[:, 8] = (x * y).sum(axis=1)
    return out


def _metrics(s: np.ndarray) -> dict[str, np.ndarray]:
    """Ratio estimators from sums over windows; the last axis is _STATS."""
    n, se, sd, nd, sdd, sx, sy, sxx, sxy = (s[..., i] for i in range(_K))
    with np.errstate(divide="ignore", invalid="ignore"):
        var_x = sxx - sx * sx / n
        gamma = (sxy - sx * sy / n) / var_x
        # a regressor with sd below 1e-6 (price units) is constant: no slope
        gamma = np.where(var_x / n > 1e-12, gamma, np.nan)
        return {"mse": se / n, "d_all": sd / n, "d_disl": sdd / nd, "gamma": gamma}


def _ci(x: np.ndarray) -> list[float]:
    ok = x[np.isfinite(x)]
    if ok.size == 0:
        return [math.nan, math.nan]
    return [float(np.percentile(ok, 2.5)), float(np.percentile(ok, 97.5))]


def _share_ge0(x: np.ndarray) -> float:
    ok = x[np.isfinite(x)]
    return float(np.mean(ok >= 0)) if ok.size else math.nan


def run_sweep(tape: Tape) -> dict[str, Any]:
    """Every config at every horizon, window-clustered bootstrap, and the adoption decision."""
    windows = tape.windows
    n_win = len(windows)
    if n_win == 0:
        raise ValueError("no clean windows in the tape")
    n_cfg, n_h = len(CONFIGS), len(HORIZONS)
    ref = np.array([CONFIGS.index(Config(0, c.beta, c.max_dev)) for c in CONFIGS])

    acc = np.zeros((n_win, n_cfg, n_h, _K))
    n_samp = np.zeros(n_h, dtype=np.int64)
    for wi, w in enumerate(windows):
        ev = _events(w, tape.nowcast, w.start * 1000, w.end * 1000)
        paths = [_replay(ev, c.tau_s, c.beta, c.max_dev) for c in CONFIGS]
        for hi, h in enumerate(HORIZONS):
            smp = window_samples(w, tape.nowcast, h)
            if smp.t_s.size == 0:
                continue
            p_hat = np.stack([path.asof(smp.t_s * 1000) for path in paths])
            ok = np.isfinite(p_hat).all(axis=0)
            if not ok.any():
                continue
            acc[wi, :, hi, :] = _window_block(
                p_hat[:, ok], smp.mid_t[ok], smp.m_star[ok], ref
            )
            n_samp[hi] += int(ok.sum())

    rng = np.random.default_rng(SEED)
    rows: list[dict[str, Any]] = []
    for hi, h in enumerate(HORIZONS):
        s_all = acc[:, :, hi, :]
        tot = s_all.sum(axis=0)
        point = _metrics(tot)
        draws = rng.integers(0, n_win, size=(N_BOOT, n_win))
        counts = np.bincount(
            (np.arange(N_BOOT)[:, None] * n_win + draws).ravel(), minlength=N_BOOT * n_win
        ).reshape(N_BOOT, n_win).astype(np.float64)
        boot = _metrics((counts @ s_all.reshape(n_win, -1)).reshape(N_BOOT, n_cfg, _K))
        for ci, cfg in enumerate(CONFIGS):
            is_ref = cfg.tau_s == 0
            row: dict[str, Any] = {
                "tau_s": cfg.tau_s,
                "beta": cfg.beta,
                "max_dev": cfg.max_dev,
                "horizon_s": h,
                "reference": is_ref,
                "n_samples": int(tot[ci, 0]),
                "n_disl": int(tot[ci, 3]),
                "mse": float(point["mse"][ci]),
                "mse_ci": _ci(boot["mse"][:, ci]),
                "gamma": float(point["gamma"][ci]),
                "gamma_ci": _ci(boot["gamma"][:, ci]),
                "d_all": None,
                "d_all_ci": None,
                "p_all": None,
                "d_disl": None,
                "d_disl_ci": None,
                "p_disl": None,
            }
            if not is_ref:
                row.update(
                    d_all=float(point["d_all"][ci]),
                    d_all_ci=_ci(boot["d_all"][:, ci]),
                    p_all=_share_ge0(boot["d_all"][:, ci]),
                    d_disl=float(point["d_disl"][ci]),
                    d_disl_ci=_ci(boot["d_disl"][:, ci]),
                    p_disl=_share_ge0(boot["d_disl"][:, ci]),
                )
            rows.append(row)

    return {
        "n_windows": n_win,
        "n_samples": {h: int(n_samp[hi]) for hi, h in enumerate(HORIZONS)},
        "bootstrap": {"reps": N_BOOT, "seed": SEED, "resample": "window"},
        "rows": rows,
        "decision": decide(rows),
    }


def decide(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Adoption rule at H = 30 s, beta = 0.85, max_dev 0.03 over the tau grid.

    tau = 0 with the lowest MSE keeps the current filter. Otherwise tau* is adopted only if its
    paired d on dislocation samples is < 0 with one-sided p < 0.01 and gamma > 0.40.
    """
    cand = [
        r for r in rows
        if r["horizon_s"] == ADOPT_HORIZON and r["beta"] == ADOPT_BETA and r["max_dev"] == MAX_DEV
    ]
    best = min(cand, key=lambda r: r["mse"] if math.isfinite(r["mse"]) else math.inf)
    out: dict[str, Any] = {
        "horizon_s": ADOPT_HORIZON,
        "beta": ADOPT_BETA,
        "max_dev": MAX_DEV,
        "mse_by_tau": {r["tau_s"]: r["mse"] for r in cand},
        "tau_lowest_mse": best["tau_s"],
        "rule": {"d_disl_upper": 0.0, "p_disl_below": ADOPT_P, "gamma_above": ADOPT_GAMMA},
    }
    if best["tau_s"] == 0:
        out.update(tau_star=None, verdict="venue-only moves do not revert; keep tau = 0")
        return out
    d_ok = bool(best["d_disl"] < 0 and best["p_disl"] < ADOPT_P)
    g_ok = bool(best["gamma"] > ADOPT_GAMMA)
    out.update(
        tau_star=best["tau_s"],
        mse_star=best["mse"],
        d_disl=best["d_disl"],
        d_disl_ci=best["d_disl_ci"],
        p_disl=best["p_disl"],
        n_disl=best["n_disl"],
        gamma=best["gamma"],
        gamma_ci=best["gamma_ci"],
        dislocation_ok=d_ok,
        gamma_ok=g_ok,
    )
    if d_ok and g_ok:
        out["verdict"] = f"adopt tau = {best['tau_s']:g} s"
    else:
        out["verdict"] = (
            f"none adopted (tau = {best['tau_s']:g} s: dislocation test {d_ok}, "
            f"gamma test {g_ok}); keep tau = 0"
        )
    return out


def _plain(obj: Any) -> Any:
    """Convert numpy scalars and NaN to plain JSON-safe Python values."""
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, np.generic):
        obj = obj.item()
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return obj


def _cell(v: float | None, spec: str, width: int) -> str:
    if v is None or not math.isfinite(v):
        return "-".rjust(width)
    return f"{v:{spec}}".rjust(width)


def _block(lookup: dict[tuple, dict[str, Any]], h: int, dev: float | None,
           taus: tuple[float, ...]) -> list[str]:
    seg = 34   # width of one beta group
    title = "max_dev 0.03" if dev is not None else "no clamp (max_dev None)"
    lines = [f"{title}, H = {h} s", "tau  " + " | ".join(
        f"{f'beta {b:.2f}':^{seg}}" for b in BETAS)]
    lines.append("     " + " | ".join(
        f"{'MSE':>6} {'d_all':>6} {'d_disl':>6} {'(p)':>6} {'gamma':>6}" for _ in BETAS))
    for tau in taus:
        cells = []
        for b in BETAS:
            r = lookup[(h, tau, b, dev)]
            ref = r["reference"]
            p_txt = "-" if ref or r["p_disl"] is None else f"({r['p_disl']:.2f})"
            cells.append(" ".join([
                _cell(r["mse"], "6.2f", 6),
                _cell(None if ref else r["d_all"], "+6.2f", 6),
                _cell(None if ref else r["d_disl"], "+6.2f", 6),
                p_txt.rjust(6),
                _cell(r["gamma"], "+6.2f", 6),
            ]))
        lines.append(f"{tau:>4g} " + " | ".join(cells))
    return lines


def format_report(res: dict[str, Any]) -> str:
    """Compact text table of the sweep and the decision."""
    lookup = {(r["horizon_s"], r["tau_s"], r["beta"], r["max_dev"]): r for r in res["rows"]}
    lines = [
        f"clean windows: {res['n_windows']}   samples: "
        + "   ".join(f"H={h} s: {n}" for h, n in res["n_samples"].items()),
        "MSE in cents^2; d = paired (err_tau^2 - err_0^2) in cents^2 vs tau 0 with the same beta "
        "(reference rows show '-'); gamma = reversion slope.",
    ]
    for h in HORIZONS:
        lines.append("")
        lines += _block(lookup, h, MAX_DEV, TAUS)
        lines.append("")
        lines += _block(lookup, h, None, NO_CLAMP_TAUS)
    dec = res["decision"]
    lines.append("")
    lines.append(f"decision: {dec['verdict']}")
    mse_txt = ", ".join(f"tau {t:g}: {m:.2f}" for t, m in dec["mse_by_tau"].items())
    lines.append(f"  H=30 s, beta=0.85, max_dev 0.03 MSE: {mse_txt}")
    if dec["tau_star"] is not None:
        lines.append(
            f"  tau* = {dec['tau_star']:g}: d_disl = {dec['d_disl']:+.2f} "
            f"CI [{dec['d_disl_ci'][0]:+.2f}, {dec['d_disl_ci'][1]:+.2f}], "
            f"p = {dec['p_disl']:.3f}, n_disl = {dec['n_disl']}, gamma = {dec['gamma']:+.3f} "
            f"CI [{dec['gamma_ci'][0]:+.3f}, {dec['gamma_ci'][1]:+.3f}]"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", default="data", help="data root (default: data)")
    parser.add_argument("--json", type=Path, default=None, help="write all results here")
    args = parser.parse_args(argv)
    tape = load_tape(args.root)
    res = run_sweep(tape)
    print(format_report(res))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(_plain(res), indent=2) + "\n")
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
