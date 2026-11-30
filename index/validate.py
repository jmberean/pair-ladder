"""Compare the recorded BRTI proxy with published one-second BRTI prints (plan B4).

Reference prints come from the CF Benchmarks public BRTI page, which embeds roughly the
last hour of one-second values ("rtis"). This is a validation aid only: it is not a
licensed feed, so nothing live may depend on it. Fetch it rarely.

Alignment: a BRTI print stamped t is calculated at about t from books retrieved just
before t. A proxy tick is stamped by its request time (calc time minus the smallest
exchange lag). We report the error at offsets -2..+2 s; the best offset shows any
systematic lead or lag of our clock or fetch.

B4 rule: proxy error sd above 0.5 bp at 1 s means no quoting in the last 120 s (or stop).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx
import numpy as np
import polars as pl

BRTI_PAGE = "https://www.cfbenchmarks.com/data/indices/BRTI"
_RTIS = re.compile(r'"rtis":\[(.*?)\]', re.S)
_POINT = re.compile(r'"value":"([0-9.]+)","time":(\d+)')


def parse_rtis(html: str) -> pl.DataFrame:
    m = _RTIS.search(html)
    if not m:
        raise ValueError("no rtis series on the page (layout changed?)")
    pts = [(int(t) // 1000, float(v)) for v, t in _POINT.findall(m.group(1))]
    if not pts:
        raise ValueError("empty rtis series")
    return pl.DataFrame(pts, schema={"ts": pl.Int64, "brti": pl.Float64}, orient="row").unique(
        "ts", keep="last").sort("ts")


def fetch_rtis(user_agent: str, timeout: float = 30.0) -> pl.DataFrame:
    r = httpx.get(BRTI_PAGE, headers={"User-Agent": user_agent}, timeout=timeout,
                  follow_redirects=True)
    r.raise_for_status()
    return parse_rtis(r.text)


def proxy_seconds(proxy: pl.DataFrame) -> pl.DataFrame:
    """One proxy value per second.

    REST-polled rows (with *_lag_ms columns) are stamped by request time. Streaming rows
    are computed on a fixed clock grid; we keep the one on each second. Grid stamps are
    snapped to the nearest 100 ms first: recordings made before the integer-ms clock fix
    drifted to ...001.
    """
    lag_cols = [c for c in proxy.columns if c.endswith("_lag_ms")]
    if not lag_cols:
        grid = (pl.col("calc_ms") + 50) // 100 * 100
        p = proxy.filter(pl.col("raw").is_not_null() & (grid % 1000 == 0))
        return p.select(ts=(grid // 1000).cast(pl.Int64), proxy=pl.col("raw"),
                        n_used=pl.col("n_used")).unique("ts", keep="last").sort("ts")
    p = proxy.filter(pl.col("raw").is_not_null()).with_columns(
        req_ms=pl.col("calc_ms") - pl.min_horizontal(lag_cols))
    return p.select(ts=(pl.col("req_ms") / 1000).round(0).cast(pl.Int64), proxy=pl.col("raw"),
                    n_used=pl.col("n_used")).unique("ts", keep="last").sort("ts")


@dataclass(frozen=True)
class ErrorStat:
    offset_s: int
    n: int
    bias_bp: float
    sd_bp: float
    mae_bp: float
    p95_abs_bp: float
    p99_abs_bp: float
    max_abs_bp: float


def compare(proxy: pl.DataFrame, rtis: pl.DataFrame,
            offsets: tuple[int, ...] = (-2, -1, 0, 1, 2)) -> list[ErrorStat]:
    ps = proxy_seconds(proxy)
    out = []
    for off in offsets:
        j = ps.with_columns(ts=pl.col("ts") + off).join(rtis, on="ts", how="inner")
        if j.height < 2:
            continue
        e = ((j["proxy"] / j["brti"] - 1) * 1e4).to_numpy()
        a = np.abs(e)
        out.append(ErrorStat(off, len(e), float(e.mean()), float(e.std(ddof=1)),
                             float(a.mean()), float(np.percentile(a, 95)),
                             float(np.percentile(a, 99)), float(a.max())))
    return out


def format_stats(stats: list[ErrorStat], sd_limit_bp: float = 0.5) -> str:
    if not stats:
        return "no overlapping seconds between proxy and BRTI series"
    lines = ["offset    n   bias bp   sd bp  mae bp  p95|e|  p99|e|  max|e|"]
    for s in stats:
        lines.append(f"{s.offset_s:+4d} {s.n:6d} {s.bias_bp:+8.3f} {s.sd_bp:7.3f} "
                     f"{s.mae_bp:7.3f} {s.p95_abs_bp:7.3f} {s.p99_abs_bp:7.3f} "
                     f"{s.max_abs_bp:7.3f}")
    best = min(stats, key=lambda s: s.sd_bp)
    verdict = "PASS" if best.sd_bp <= sd_limit_bp else "FAIL"
    lines.append(f"Best offset {best.offset_s:+d} s: sd {best.sd_bp:.3f} bp vs B4 limit "
                 f"{sd_limit_bp} bp -> {verdict}")
    return "\n".join(lines)


@dataclass(frozen=True)
class Diagnosis:
    """Splits proxy error into timing noise and a slow (methodological) part."""

    offset_s: int
    n: int
    corr_next_move: float  # error vs the next one-second BRTI move
    corr_prev_move: float
    timing_adjusted_sd_bp: float  # residual after regressing on prev and next move
    quiet_n: int
    quiet_sd_bp: float  # seconds where BRTI moved < quiet_bp on both sides
    quiet_bias_bp: float
    ma_sd_bp: dict[int, float]  # sd of the error's k-second moving average


def diagnose(proxy: pl.DataFrame, rtis: pl.DataFrame, offset_s: int,
             quiet_bp: float = 0.3, windows: tuple[int, ...] = (5, 30, 60)) -> Diagnosis:
    ref = rtis.sort("ts").with_columns(
        r_prev=(pl.col("brti") / pl.col("brti").shift(1) - 1) * 1e4,
        r_next=(pl.col("brti").shift(-1) / pl.col("brti") - 1) * 1e4,
    )
    j = (proxy_seconds(proxy).with_columns(ts=pl.col("ts") + offset_s)
         .join(ref, on="ts").drop_nulls().sort("ts"))
    if j.height < 10:
        raise ValueError(f"only {j.height} aligned seconds")
    e = ((j["proxy"] / j["brti"] - 1) * 1e4).to_numpy()
    rp, rn = j["r_prev"].to_numpy(), j["r_next"].to_numpy()
    X = np.column_stack([np.ones_like(e), rp, rn])
    coef, *_ = np.linalg.lstsq(X, e, rcond=None)
    resid = e - X @ coef
    quiet = (np.abs(rp) < quiet_bp) & (np.abs(rn) < quiet_bp)
    # Moving averages over consecutive seconds only.
    es = pl.DataFrame({"ts": j["ts"], "e": e}).upsample("ts", every="1i").with_columns(
        pl.col("e"))
    ma = {}
    for k in windows:
        m = es.with_columns(m=pl.col("e").rolling_mean(k))["m"].drop_nulls().to_numpy()
        ma[k] = float(m.std()) if len(m) > 1 else float("nan")
    return Diagnosis(
        offset_s, len(e), float(np.corrcoef(e, rn)[0, 1]), float(np.corrcoef(e, rp)[0, 1]),
        float(resid.std(ddof=3)), int(quiet.sum()),
        float(e[quiet].std(ddof=1)) if quiet.sum() > 1 else float("nan"),
        float(e[quiet].mean()) if quiet.sum() else float("nan"), ma)


def format_diagnosis(d: Diagnosis) -> str:
    ma = ", ".join(f"{k}s {v:.3f}" for k, v in d.ma_sd_bp.items())
    return (
        f"Diagnosis at offset {d.offset_s:+d} s (n {d.n}):\n"
        f"  corr(error, next 1 s move) {d.corr_next_move:+.2f}, "
        f"corr(error, previous move) {d.corr_prev_move:+.2f}\n"
        f"  sd after removing timing effect {d.timing_adjusted_sd_bp:.3f} bp\n"
        f"  quiet seconds (n {d.quiet_n}): sd {d.quiet_sd_bp:.3f} bp, bias "
        f"{d.quiet_bias_bp:+.3f} bp\n"
        f"  sd of moving-average error: {ma} bp\n"
        "  Reading: high correlation with moves = sampling-time noise (fix with streaming "
        "books);\n  bias and slow error that survive averaging = inputs or methodology."
    )
