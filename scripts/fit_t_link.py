"""Student-t versus normal link on settled BTC 5m windows (research only).

    uv run python scripts/fit_t_link.py [--env live_us] [--product btc-5m] [--json PATH]

Samples are built exactly as `pl fit-blend` builds them (model/blend_fit.py build_samples),
so the z column is the live model's z = mean / sd, and p_model = Phi(z).
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import polars as pl

from config import loader
from model.blend_fit import FitConfig, build_samples, load_index
from model.t_link import (
    BAND,
    LATE_CUT_S,
    compare,
    fit_normal,
    fit_t,
    lodo,
    log_loss,
    reliability,
    subsets,
    verdict,
)
from recorder import tns
from recorder.us_settle import load_markets
from strategy.live.params import LiveParams


def load_samples(env: str, product: str) -> pl.DataFrame:
    cfg = loader.load(env)
    root = Path(cfg["record"]["data_root"])
    lp = LiveParams.from_config(cfg)
    fc = FitConfig(sigma_floor_bp=lp.sigma_floor_bp, sigma_cap_bp=lp.sigma_cap_bp,
                   ret_s=lp.sigma_return_s, halflife_s=lp.sigma_halflife_s,
                   band_lo=lp.min_abs_moneyness, band_hi=lp.max_abs_moneyness)
    t0, x = load_index(root, product.split("-")[0])
    df = build_samples(load_markets(root, product), tns.load(root, product), t0, x, fc)
    if df.is_empty():
        raise SystemExit("no samples: need settled windows, Time & Sales and the series "
                         f"under {root} (run pl backfill / pl us-settle / pl us-tns)")
    return df


def _fmt_ci(lo: float, hi: float) -> str:
    return f"[{lo:+.5f}, {hi:+.5f}]"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default="live_us")
    ap.add_argument("--product", default="btc-5m")
    ap.add_argument("--json", help="also write the full results as JSON here")
    a = ap.parse_args(argv)

    t_start = time.perf_counter()
    df = load_samples(a.env, a.product)
    z = df["z"].to_numpy().astype(float)
    y = df["y"].to_numpy().astype(float)
    if not np.isfinite(z).all():
        raise SystemExit("non-finite z in the samples")
    slugs = df["slug"].to_numpy()
    days = sorted(df["day"].unique().to_list())
    n_win = df["slug"].n_unique()

    c_norm = fit_normal(z, y)
    nu_t, c_t = fit_t(z, y)
    p_norm = lodo(df, "normal")
    p_t = lodo(df, "t")
    p_live = df["p_model"].to_numpy().astype(float)

    subs = subsets(df)
    rows = {name: compare(y, p_norm, p_t, slugs, m) for name, m in subs.items()}
    live_ll = {name: float(log_loss(y[m], p_live[m]).mean()) for name, m in subs.items()}
    rel_n, rel_t = reliability(p_norm, y), reliability(p_t, y)
    v = verdict(rows["all"])
    runtime = time.perf_counter() - t_start

    print(f"{a.product}: {df.height} samples, {n_win} windows, {len(days)} days "
          f"({days[0]} to {days[-1]})")
    print(f"fit on all data: normal c = {c_norm:.3f};  t nu = {nu_t:.2f}, c = {c_t:.3f}")
    print(f"out-of-sample mean log loss (leave one day out), clip {1e-6:g}; "
          f"band |p_mkt - 0.5| in [{BAND[0]}, {BAND[1]}]; late = tau <= {LATE_CUT_S:.0f} s")
    print(f"{'subset':<10}{'samples':>9}{'windows':>9}{'normal':>10}{'t-link':>10}"
          f"{'t - n':>11}{'95% CI':>25}{'Brier n':>10}{'Brier t':>10}")
    for name, r in rows.items():
        print(f"{name:<10}{r['n']:>9}{r['windows']:>9}{r['normal_ll']:>10.5f}"
              f"{r['t_ll']:>10.5f}{r['diff']:>+11.5f}"
              f"{_fmt_ci(r['diff_lo'], r['diff_hi']):>25}"
              f"{r['normal_brier']:>10.5f}{r['t_brier']:>10.5f}")
    print("reference, live link Phi(z) with c = 1 (no fit): "
          + ", ".join(f"{k} {v_:.5f}" for k, v_ in live_ll.items()))
    print("reliability, out of sample (bins of p; n, predicted, observed):")
    print(f"{'bin':<11}{'n norm':>8}{'pred':>8}{'obs':>8}{'n t':>8}{'pred':>8}{'obs':>8}")
    for rn, rt in zip(rel_n, rel_t, strict=True):
        print(f"{rn['lo']:.1f}-{rn['hi']:.1f}  "
              f"{rn['n']:>8}{_f(rn['predicted']):>8}{_f(rn['observed']):>8}"
              f"{rt['n']:>8}{_f(rt['predicted']):>8}{_f(rt['observed']):>8}")
    print(f"verdict: {v}")
    print(f"runtime {runtime:.1f} s")

    if a.json:
        out = {"product": a.product, "samples": df.height, "windows": n_win, "days": days,
               "fit_normal_c": c_norm, "fit_t": {"nu": nu_t, "c": c_t},
               "out_of_sample": rows, "live_link_ll": live_ll,
               "reliability": {"normal": rel_n, "t": rel_t}, "verdict": v,
               "runtime_s": runtime}
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps(out, indent=2, default=float))
    return 0


def _f(v: float | None) -> str:
    return "-" if v is None else f"{v:.3f}"


if __name__ == "__main__":
    raise SystemExit(main())
