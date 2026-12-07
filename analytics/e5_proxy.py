"""Experiment E5 Part 2: BRTI proxy K/close reproduction and Section 7.3 nowcast study.

Evaluates all local recorded BRTI proxy and nowcast data against:
  - Polymarket US official 1s rolling 60-print settlement series (`data/us/asset_prices/btc`)
  - Settled Polymarket US BTC 5m and 15m market records (`data/us/btc-{5m,15m}/markets`)
  - Published 1s CF Benchmarks BRTI prints (`data/index/btc-usd/brti_reference`)

Run from repo root:
    uv run python -m analytics.e5_proxy
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import norm

from model.nowcast import NowcastComparison, NowcastParams, evaluate_nowcast

EXCHANGE_MID_COLS = (
    "coinbase_mid",
    "kraken_mid",
    "bitstamp_mid",
    "gemini_mid",
    "cryptocom_mid",
    "bullish_mid",
    "lmax_mid",
)


@dataclass(frozen=True)
class ErrorSummary:
    """Error distribution of estimate minus reference in both USD and basis points."""

    n: int
    bias_usd: float
    sd_usd: float
    mae_usd: float
    p95_abs_usd: float
    p99_abs_usd: float
    max_abs_usd: float
    bias_bp: float
    sd_bp: float
    mae_bp: float
    p95_abs_bp: float
    p99_abs_bp: float
    max_abs_bp: float


@dataclass(frozen=True)
class AlignmentResult:
    """Sub-second alignment score against 1s BRTI prints and 60-print rolling averages."""

    label: str
    method: str
    sub_ms: int | None
    offset_s: int
    vs_reference_1s: ErrorSummary | None
    vs_asset_prices_60s: ErrorSummary | None


@dataclass(frozen=True)
class WindowReproSummary:
    """Window-by-window K, close, and binary outcome reproduction summary."""

    label: str
    product: str
    n_windows: int
    n_with_stamped_k: int
    n_with_official_close: int
    k_error: ErrorSummary | None
    close_error: ErrorSummary | None
    diff_error: ErrorSummary | None
    outcome_match_proxy_both: int
    outcome_match_stamped_k: int
    min_abs_margin_usd: float | None
    window_rows: pl.DataFrame


@dataclass(frozen=True)
class NearKBand:
    """Historical frequency of windows closing within a margin threshold of K."""

    threshold_label: str
    threshold_usd: float | None
    threshold_bp: float | None
    btc_5m_count: int
    btc_5m_pct: float
    btc_15m_count: int
    btc_15m_pct: float
    total_count: int
    total_pct: float


@dataclass(frozen=True)
class NearKSensitivity:
    """Near-K sensitivity analysis across all settled historical BTC windows."""

    n_5m: int
    n_15m: int
    proxy_60s_bias_bp: float
    proxy_60s_sd_bp: float
    proxy_60s_max_abs_bp: float
    diff_sd_bp: float
    expected_flip_rate_stamped_k_pct: float
    expected_flip_rate_proxy_both_pct: float
    bands: tuple[NearKBand, ...]


@dataclass(frozen=True)
class CoverageSegment:
    """Contiguous coverage interval for a local dataset."""

    start_ts: int
    end_ts: int
    span_s: int
    unique_s: int


@dataclass(frozen=True)
class E5Datasets:
    """All local recorded datasets used by Experiment E5 Part 2."""

    proxy_ws: pl.DataFrame
    proxy_ws_live: pl.DataFrame
    proxy_rest: pl.DataFrame
    nowcast_ws: pl.DataFrame
    nowcast_ws_live: pl.DataFrame
    reference: pl.DataFrame
    asset_prices: pl.DataFrame
    markets_5m: pl.DataFrame
    markets_15m: pl.DataFrame


def error_summary(estimate: np.ndarray, reference: np.ndarray) -> ErrorSummary:
    """Compute USD and bp error statistics for estimate minus reference."""
    est = np.asarray(estimate, dtype=float)
    ref = np.asarray(reference, dtype=float)
    mask = np.isfinite(est) & np.isfinite(ref) & (ref > 0.0)
    est, ref = est[mask], ref[mask]
    if est.size == 0:
        raise ValueError("no finite observations for error summary")
    diff_usd = est - ref
    diff_bp = (est / ref - 1.0) * 1e4
    abs_usd = np.abs(diff_usd)
    abs_bp = np.abs(diff_bp)
    ddof = 1 if est.size > 1 else 0
    return ErrorSummary(
        n=int(est.size),
        bias_usd=float(diff_usd.mean()),
        sd_usd=float(diff_usd.std(ddof=ddof)),
        mae_usd=float(abs_usd.mean()),
        p95_abs_usd=float(np.percentile(abs_usd, 95)),
        p99_abs_usd=float(np.percentile(abs_usd, 99)),
        max_abs_usd=float(abs_usd.max()),
        bias_bp=float(diff_bp.mean()),
        sd_bp=float(diff_bp.std(ddof=ddof)),
        mae_bp=float(abs_bp.mean()),
        p95_abs_bp=float(np.percentile(abs_bp, 95)),
        p99_abs_bp=float(np.percentile(abs_bp, 99)),
        max_abs_bp=float(abs_bp.max()),
    )


def load_parquet_tree(path: Path) -> pl.DataFrame:
    """Load all Parquet files under a directory using relaxed diagonal concatenation."""
    if not path.exists():
        return pl.DataFrame()
    files = sorted(path.rglob("*.parquet"))
    if not files:
        return pl.DataFrame()
    return pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")


def load_e5_data(data_root: Path | str = Path("data")) -> E5Datasets:
    """Load all local E5 datasets without making any network requests."""
    root = Path(data_root)
    ref = load_parquet_tree(root / "index" / "btc-usd" / "brti_reference")
    if ref.height > 0:
        ref = ref.unique("ts", keep="last").sort("ts")
    ap = load_parquet_tree(root / "us" / "asset_prices" / "btc")
    if ap.height > 0:
        ap = ap.unique("t", keep="last").sort("t")
    m5 = load_parquet_tree(root / "us" / "btc-5m" / "markets")
    if m5.height > 0:
        m5 = m5.unique("slug", keep="last").sort("window_start")
    m15 = load_parquet_tree(root / "us" / "btc-15m" / "markets")
    if m15.height > 0:
        m15 = m15.unique("slug", keep="last").sort("window_start")

    return E5Datasets(
        proxy_ws=load_parquet_tree(root / "index" / "btc-usd" / "brti_proxy_ws"),
        proxy_ws_live=load_parquet_tree(root / "index" / "btc-usd-live" / "brti_proxy_ws"),
        proxy_rest=load_parquet_tree(root / "index" / "btc-usd" / "brti_proxy"),
        nowcast_ws=load_parquet_tree(root / "index" / "btc-usd" / "brti_nowcast_ws"),
        nowcast_ws_live=load_parquet_tree(root / "index" / "btc-usd-live" / "brti_nowcast_ws"),
        reference=ref,
        asset_prices=ap,
        markets_5m=m5,
        markets_15m=m15,
    )


def find_segments(ts_seconds: np.ndarray, *, max_gap_s: int = 60) -> list[CoverageSegment]:
    """Split sorted unique integer epoch seconds into contiguous coverage segments."""
    if ts_seconds.size == 0:
        return []
    u = np.unique(np.asarray(ts_seconds, dtype=np.int64))
    segs: list[CoverageSegment] = []
    start_idx = 0
    for i in range(1, u.size):
        if u[i] - u[i - 1] > max_gap_s:
            s0, s1 = int(u[start_idx]), int(u[i - 1])
            segs.append(CoverageSegment(s0, s1, s1 - s0 + 1, i - start_idx))
            start_idx = i
    s0, s1 = int(u[start_idx]), int(u[-1])
    segs.append(CoverageSegment(s0, s1, s1 - s0 + 1, u.size - start_idx))
    return segs


def resample_proxy_1s(
    proxy: pl.DataFrame,
    *,
    method: str = "grid",
    sub_ms: int = 0,
    col: str = "raw",
) -> pl.DataFrame:
    """Resample streaming (200 ms) or REST-polled BRTI proxy rows onto a 1-second grid.

    Methods:
      - "grid": snap calc_ms to nearest 100 ms and keep rows with (grid_ms % 1000) == sub_ms.
      - "mean": arithmetic mean of valid ticks inside [t.000, t.999] for each second t.
      - "last_le": last valid tick with snapped grid_ms <= t * 1000 (within [t-1, t]).
      - "rest": request-time rounding `round((calc_ms - min(*_lag_ms)) / 1000)` for REST runs.
    """
    if proxy.height == 0:
        return pl.DataFrame(schema={"ts": pl.Int64, "price": pl.Float64})

    p = proxy.filter(pl.col(col).is_not_null())
    if method == "rest":
        lag_cols = [c for c in p.columns if c.endswith("_lag_ms")]
        if not lag_cols:
            raise ValueError("rest method requires *_lag_ms columns")
        return (
            p.with_columns(req_ms=pl.col("calc_ms") - pl.min_horizontal(lag_cols))
            .select(
                ts=(pl.col("req_ms") / 1000.0).round(0).cast(pl.Int64),
                price=pl.col(col).cast(pl.Float64),
            )
            .unique("ts", keep="last")
            .sort("ts")
        )

    snapped = p.with_columns(grid_ms=((pl.col("calc_ms") + 50) // 100 * 100))
    if method == "grid":
        return (
            snapped.filter(pl.col("grid_ms") % 1000 == sub_ms)
            .select(
                ts=(pl.col("grid_ms") // 1000).cast(pl.Int64),
                price=pl.col(col).cast(pl.Float64),
            )
            .unique("ts", keep="last")
            .sort("ts")
        )
    if method == "mean":
        return (
            snapped.with_columns(ts=(pl.col("grid_ms") // 1000).cast(pl.Int64))
            .group_by("ts")
            .agg(price=pl.col(col).mean().cast(pl.Float64))
            .sort("ts")
        )
    if method == "last_le":
        # Last tick at or before exact whole second t.000: map t.000 -> t, (t-1).800 -> t, etc.
        # Equivalently ceil(grid_ms / 1000) keeps the tick closest to and <= t.000.
        return (
            snapped.sort("grid_ms")
            .with_columns(ts=((pl.col("grid_ms") + 999) // 1000).cast(pl.Int64))
            .group_by("ts")
            .agg(price=pl.col(col).last().cast(pl.Float64))
            .sort("ts")
        )
    raise ValueError(f"unknown resample method: {method}")


def rolling_60_average(
    series_1s: pl.DataFrame,
    *,
    n: int = 60,
    ts_col: str = "ts",
    value_col: str = "price",
    max_fill_gap_s: int = 0,
) -> pl.DataFrame:
    """Compute exact n-print rolling average on a contiguous 1-second grid.

    Any missing second within the n-second window produces null unless `max_fill_gap_s > 0`.
    """
    if series_1s.height == 0:
        return pl.DataFrame(
            schema={ts_col: pl.Int64, value_col: pl.Float64, "avg60": pl.Float64,
                    "avg60_cent": pl.Float64}
        )
    df = (
        series_1s.select(pl.col(ts_col).cast(pl.Int64), pl.col(value_col).cast(pl.Float64))
        .unique(ts_col, keep="last")
        .sort(ts_col)
        .upsample(ts_col, every="1i")
    )
    src = pl.col(value_col)
    if max_fill_gap_s > 0:
        src = src.fill_null(strategy="forward", limit=max_fill_gap_s)
    return df.with_columns(avg60=src.rolling_mean(n)).with_columns(
        avg60_cent=pl.col("avg60").round(2)
    )


def compare_60s_average(
    avg_df: pl.DataFrame,
    asset_prices: pl.DataFrame,
    *,
    offset_s: int = 0,
    avg_col: str = "avg60",
) -> ErrorSummary | None:
    """Compare a 60-print rolling average series against official `asset_prices`."""
    if avg_df.height == 0 or asset_prices.height == 0:
        return None
    j = (
        avg_df.drop_nulls(avg_col)
        .with_columns(t=pl.col("ts") + offset_s)
        .join(asset_prices.select("t", "close"), on="t", how="inner")
    )
    if j.height == 0:
        return None
    return error_summary(j[avg_col].to_numpy(), j["close"].to_numpy())


def subsecond_alignment_study(
    proxy_ws: pl.DataFrame,
    *,
    reference: pl.DataFrame | None = None,
    asset_prices: pl.DataFrame | None = None,
    col: str = "raw",
) -> list[AlignmentResult]:
    """Compare candidate 200ms -> 1s resampling alignments against BRTI reference & asset_prices."""
    candidates: list[tuple[str, str, int | None, int]] = [
        ("t.000 (exact whole second)", "grid", 0, 0),
        ("(t-1).800 (200 ms before t)", "grid", 800, 1),
        ("t.200 (200 ms after t)", "grid", 200, 0),
        ("t.400 (400 ms after t)", "grid", 400, 0),
        ("t.600 (600 ms after t)", "grid", 600, 0),
        ("t.800 (800 ms after t)", "grid", 800, 0),
        ("last tick <= t.000", "last_le", None, 0),
        ("mean over [t.000, t.800]", "mean", None, 0),
        ("mean over [t-1.000, t-1.800]", "mean", None, 1),
    ]
    out: list[AlignmentResult] = []
    for label, method, sub_ms, offset_s in candidates:
        s1 = resample_proxy_1s(proxy_ws, method=method, sub_ms=sub_ms or 0, col=col)
        ref_stat: ErrorSummary | None = None
        if reference is not None and reference.height > 0:
            jr = (
                s1.with_columns(ts=pl.col("ts") + offset_s)
                .join(reference.select("ts", "brti"), on="ts", how="inner")
                .drop_nulls()
            )
            if jr.height >= 2:
                ref_stat = error_summary(jr["price"].to_numpy(), jr["brti"].to_numpy())
        ap_stat: ErrorSummary | None = None
        if asset_prices is not None and asset_prices.height > 0:
            avg = rolling_60_average(s1)
            ap_stat = compare_60s_average(avg, asset_prices, offset_s=offset_s)
        out.append(AlignmentResult(label, method, sub_ms, offset_s, ref_stat, ap_stat))
    return out


def evaluate_windows(
    avg_df: pl.DataFrame,
    markets: pl.DataFrame,
    *,
    label: str,
    product: str,
    asset_prices: pl.DataFrame | None = None,
    offset_s: int = 0,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> WindowReproSummary:
    """Reproduce K (`window_start - 1`), close (`window_end - 1`), and outcomes from proxy avg60."""
    mk = markets.filter(pl.col("up_won").is_not_null()).select(
        "product", "window_start", "window_end", "price_to_beat", "up_won"
    )
    if start_ts is not None:
        mk = mk.filter(pl.col("window_start") >= start_ts)
    if end_ts is not None:
        mk = mk.filter(pl.col("window_end") <= end_ts)

    avg_shifted = avg_df.drop_nulls("avg60").select(
        t=(pl.col("ts") + offset_s).cast(pl.Int64),
        avg60=pl.col("avg60"),
        avg60_cent=pl.col("avg60_cent"),
    )

    df = (
        mk.with_columns(k_ts=pl.col("window_start") - 1, c_ts=pl.col("window_end") - 1)
        .join(
            avg_shifted.rename({"t": "k_ts", "avg60": "k_proxy", "avg60_cent": "k_proxy_cent"}),
            on="k_ts",
            how="left",
        )
        .join(
            avg_shifted.rename({"t": "c_ts", "avg60": "c_proxy", "avg60_cent": "c_proxy_cent"}),
            on="c_ts",
            how="left",
        )
    )
    if asset_prices is not None and asset_prices.height > 0:
        ap_sel = asset_prices.select("t", "close")
        df = df.join(ap_sel.rename({"t": "k_ts", "close": "k_official"}), on="k_ts", how="left")
        df = df.join(ap_sel.rename({"t": "c_ts", "close": "c_official"}), on="c_ts", how="left")
    else:
        df = df.with_columns(
            k_official=pl.lit(None, dtype=pl.Float64),
            c_official=pl.lit(None, dtype=pl.Float64),
        )

    both = df.filter(pl.col("k_proxy").is_not_null() & pl.col("c_proxy").is_not_null())
    if both.height == 0:
        return WindowReproSummary(label, product, 0, 0, 0, None, None, None, 0, 0, None, both)

    both = both.with_columns(
        proxy_diff=pl.col("c_proxy") - pl.col("k_proxy"),
        pred_up_proxy_both=pl.col("c_proxy_cent") >= pl.col("k_proxy_cent"),
        pred_up_stamped_k=pl.when(pl.col("price_to_beat").is_not_null())
        .then(pl.col("c_proxy_cent") >= pl.col("price_to_beat"))
        .otherwise(None),
    )

    with_k = both.filter(pl.col("price_to_beat").is_not_null())
    k_err = (
        error_summary(with_k["k_proxy"].to_numpy(), with_k["price_to_beat"].to_numpy())
        if with_k.height > 0
        else None
    )

    with_c = both.filter(pl.col("c_official").is_not_null())
    c_err = (
        error_summary(with_c["c_proxy"].to_numpy(), with_c["c_official"].to_numpy())
        if with_c.height > 0
        else None
    )

    with_both_off = both.filter(
        pl.col("k_official").is_not_null() & pl.col("c_official").is_not_null()
    )
    if with_both_off.height > 0:
        p_diff = (with_both_off["c_proxy"] - with_both_off["k_proxy"]).to_numpy()
        o_diff = (with_both_off["c_official"] - with_both_off["k_official"]).to_numpy()
        err_usd = p_diff - o_diff
        k_ref = with_both_off["k_official"].to_numpy()
        err_bp = err_usd / k_ref * 1e4
        abs_usd = np.abs(err_usd)
        abs_bp = np.abs(err_bp)
        ddof = 1 if err_usd.size > 1 else 0
        diff_err: ErrorSummary | None = ErrorSummary(
            n=int(err_usd.size),
            bias_usd=float(err_usd.mean()),
            sd_usd=float(err_usd.std(ddof=ddof)),
            mae_usd=float(abs_usd.mean()),
            p95_abs_usd=float(np.percentile(abs_usd, 95)),
            p99_abs_usd=float(np.percentile(abs_usd, 99)),
            max_abs_usd=float(abs_usd.max()),
            bias_bp=float(err_bp.mean()),
            sd_bp=float(err_bp.std(ddof=ddof)),
            mae_bp=float(abs_bp.mean()),
            p95_abs_bp=float(np.percentile(abs_bp, 95)),
            p99_abs_bp=float(np.percentile(abs_bp, 99)),
            max_abs_bp=float(abs_bp.max()),
        )
    else:
        diff_err = None

    match_both = int((both["pred_up_proxy_both"] == both["up_won"]).sum())
    match_sk = (
        int((with_k["pred_up_stamped_k"] == with_k["up_won"]).sum()) if with_k.height > 0 else 0
    )
    min_margin = float(both["proxy_diff"].abs().min())

    return WindowReproSummary(
        label=label,
        product=product,
        n_windows=both.height,
        n_with_stamped_k=with_k.height,
        n_with_official_close=with_c.height,
        k_error=k_err,
        close_error=c_err,
        diff_error=diff_err,
        outcome_match_proxy_both=match_both,
        outcome_match_stamped_k=match_sk,
        min_abs_margin_usd=min_margin,
        window_rows=both,
    )


def near_k_sensitivity(
    markets_5m: pl.DataFrame,
    markets_15m: pl.DataFrame,
    asset_prices: pl.DataFrame,
    *,
    proxy_60s_err: ErrorSummary,
    diff_sd_bp: float | None = None,
) -> NearKSensitivity:
    """Measure how many historical windows close near K and estimate proxy outcome flip rates."""
    ap_sel = asset_prices.select("t", "close")

    def margins_for(mk: pl.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        df = (
            mk.filter(pl.col("up_won").is_not_null() & pl.col("price_to_beat").is_not_null())
            .with_columns(c_ts=pl.col("window_end") - 1)
            .join(ap_sel.rename({"t": "c_ts", "close": "c_off"}), on="c_ts", how="inner")
        )
        diff_usd = (df["c_off"] - df["price_to_beat"]).to_numpy()
        diff_bp = (df["c_off"] / df["price_to_beat"] - 1.0) * 1e4
        return diff_usd, diff_bp.to_numpy()

    m5_usd, m5_bp = margins_for(markets_5m)
    m15_usd, m15_bp = margins_for(markets_15m)
    all_bp = np.concatenate([m5_bp, m15_bp])

    # Analytical flip probability under Gaussian proxy error:
    # - Stamped K known: proxy close error ~ N(bias, sd^2); flip prob for signed margin m
    #   is P(m + err < 0) if m >= 0 else P(m + err >= 0).
    bias = proxy_60s_err.bias_bp
    sd_c = max(proxy_60s_err.sd_bp, 1e-6)
    p_flip_sk = np.where(
        all_bp >= 0.0,
        norm.cdf((-all_bp - bias) / sd_c),
        1.0 - norm.cdf((-all_bp - bias) / sd_c),
    )
    # - Proxy K and proxy close: constant bias cancels, difference error ~ N(0, diff_sd^2).
    sd_d = max(diff_sd_bp if diff_sd_bp is not None else np.sqrt(2.0) * sd_c, 1e-6)
    p_flip_both = norm.cdf(-np.abs(all_bp) / sd_d)

    thresholds: list[tuple[str, float | None, float | None]] = [
        ("|C - K| < $0.50", 0.50, None),
        ("|C - K| < $1.00", 1.00, None),
        ("|C - K| < $2.00", 2.00, None),
        ("|C - K| < $5.00", 5.00, None),
        ("|C - K| < 0.10 bp", None, 0.10),
        ("|C - K| < 0.25 bp", None, 0.25),
        ("|C - K| < 0.50 bp", None, 0.50),
        ("|C - K| < 1.00 bp", None, 1.00),
    ]
    bands: list[NearKBand] = []
    n5, n15 = int(m5_bp.size), int(m15_bp.size)
    ntot = n5 + n15
    for label, t_usd, t_bp in thresholds:
        if t_usd is not None:
            c5 = int((np.abs(m5_usd) < t_usd).sum())
            c15 = int((np.abs(m15_usd) < t_usd).sum())
        else:
            assert t_bp is not None
            c5 = int((np.abs(m5_bp) < t_bp).sum())
            c15 = int((np.abs(m15_bp) < t_bp).sum())
        ctot = c5 + c15
        bands.append(
            NearKBand(
                threshold_label=label,
                threshold_usd=t_usd,
                threshold_bp=t_bp,
                btc_5m_count=c5,
                btc_5m_pct=100.0 * c5 / max(n5, 1),
                btc_15m_count=c15,
                btc_15m_pct=100.0 * c15 / max(n15, 1),
                total_count=ctot,
                total_pct=100.0 * ctot / max(ntot, 1),
            )
        )

    return NearKSensitivity(
        n_5m=n5,
        n_15m=n15,
        proxy_60s_bias_bp=proxy_60s_err.bias_bp,
        proxy_60s_sd_bp=proxy_60s_err.sd_bp,
        proxy_60s_max_abs_bp=proxy_60s_err.max_abs_bp,
        diff_sd_bp=float(sd_d),
        expected_flip_rate_stamped_k_pct=float(100.0 * p_flip_sk.mean()),
        expected_flip_rate_proxy_both_pct=float(100.0 * p_flip_both.mean()),
        bands=tuple(bands),
    )


def align_nowcast_to_proxy_1s(
    proxy_ws: pl.DataFrame,
    nowcast_ws: pl.DataFrame,
    *,
    min_calc_ms: int | None = None,
    max_lag_ms: int = 2_000,
) -> pl.DataFrame:
    """Strictly causally align latest 20 ms `brti_nowcast_ws` row strictly before each 1s print."""
    p = proxy_ws.filter(pl.col("raw").is_not_null())
    n = nowcast_ws.filter(pl.col("nowcast").is_not_null())
    if min_calc_ms is not None:
        p = p.filter(pl.col("calc_ms") >= min_calc_ms)
        n = n.filter(pl.col("calc_ms") >= min_calc_ms)

    p1 = (
        p.with_columns(grid_ms=((pl.col("calc_ms") + 50) // 100 * 100))
        .filter(pl.col("grid_ms") % 1000 == 0)
        .select(
            ts=(pl.col("grid_ms") // 1000).cast(pl.Int64),
            calc_ms=pl.col("grid_ms").cast(pl.Int64),
            index=pl.col("raw").cast(pl.Float64),
        )
        .unique("ts", keep="last")
        .sort("calc_ms")
    )
    n1 = n.select(
        s_ms=pl.col("calc_ms").cast(pl.Int64),
        spot=pl.col("nowcast").cast(pl.Float64),
    ).sort("s_ms")

    joined = (
        p1.with_columns(key=pl.col("calc_ms") - 1)
        .join_asof(n1, left_on="key", right_on="s_ms", strategy="backward")
        .drop_nulls(["index", "spot"])
        .with_columns(lag_ms=pl.col("calc_ms") - pl.col("s_ms"))
        .filter(pl.col("lag_ms") <= max_lag_ms)
        .sort("ts")
    )
    return joined.select("ts", "index", "spot", "lag_ms")


def median_of_exchange_mids(proxy_ws: pl.DataFrame) -> pl.Series:
    """Compute row-wise median across available constituent exchange mids."""
    cols = [c for c in EXCHANGE_MID_COLS if c in proxy_ws.columns]
    arr = proxy_ws.select(cols).to_numpy()
    return pl.Series("spot", np.nanmedian(arr, axis=1))


def align_proxy_mids_to_reference(
    proxy_ws: pl.DataFrame,
    reference: pl.DataFrame,
    *,
    sub_ms: int = 0,
    shift_s: int = 0,
    use_kde_proxy: bool = False,
) -> pl.DataFrame:
    """Align Nov 30 streaming proxy (median-of-mids or full KDE proxy) to 1s `brti_reference`."""
    p = proxy_ws.filter(pl.col("raw").is_not_null()).with_columns(
        grid_ms=((pl.col("calc_ms") + 50) // 100 * 100)
    )
    p = p.filter(pl.col("grid_ms") % 1000 == sub_ms)
    if use_kde_proxy:
        p = p.with_columns(spot=pl.col("raw").cast(pl.Float64))
    else:
        p = p.with_columns(spot=median_of_exchange_mids(p))
    s_df = (
        p.select(ts=(pl.col("grid_ms") // 1000).cast(pl.Int64) + shift_s, spot=pl.col("spot"))
        .unique("ts", keep="last")
        .sort("ts")
    )
    return (
        s_df.join(reference.select("ts", index=pl.col("brti")), on="ts", how="inner")
        .drop_nulls(["index", "spot"])
        .sort("ts")
    )


def _fmt_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def run_e5_analysis(
    data_root: Path | str = Path("data"),
    *,
    nowcast_params: NowcastParams | None = None,
    warmup: int = 60,
) -> dict:
    """Run the full Experiment E5 Part 2 analysis on local recorded data."""
    ds = load_e5_data(data_root)
    params = nowcast_params or NowcastParams()

    # 1. Coverage segments
    pws_1s = resample_proxy_1s(ds.proxy_ws, method="grid", sub_ms=0)
    pws_live_1s = resample_proxy_1s(ds.proxy_ws_live, method="grid", sub_ms=0)
    prest_1s = resample_proxy_1s(ds.proxy_rest, method="rest") if ds.proxy_rest.height else None

    coverage = {
        "proxy_ws": find_segments(pws_1s["ts"].to_numpy()) if pws_1s.height else [],
        "proxy_ws_live": find_segments(pws_live_1s["ts"].to_numpy()) if pws_live_1s.height else [],
        "proxy_rest": (
            find_segments(prest_1s["ts"].to_numpy())
            if prest_1s is not None and prest_1s.height
            else []
        ),
        "reference": find_segments(ds.reference["ts"].to_numpy()) if ds.reference.height else [],
        "asset_prices": (
            find_segments(ds.asset_prices["t"].to_numpy()) if ds.asset_prices.height else []
        ),
    }

    # 2. Sub-second alignment study (Nov 30 streaming WS vs reference & asset_prices)
    nov30_ws = ds.proxy_ws.filter(pl.col("calc_ms") < 1_796_100_000_000)
    alignment = subsecond_alignment_study(
        nov30_ws, reference=ds.reference, asset_prices=ds.asset_prices
    )

    # 3. Official brti_reference 60-print avg vs asset_prices (ground-truth verification)
    ref_60 = rolling_60_average(ds.reference, value_col="brti")
    ref_60_vs_ap = compare_60s_average(ref_60, ds.asset_prices, offset_s=0)

    # 4. Proxy 60-print rolling average vs official asset_prices
    pws_60 = rolling_60_average(pws_1s)
    pws_60_vs_ap = compare_60s_average(pws_60, ds.asset_prices, offset_s=0)

    # REST Run 1 (Bullish BTCUSDC) & Run 2 (Bullish BTCUSD) vs asset_prices
    rest_r1_vs_ap = None
    rest_r2_vs_ap = None
    if prest_1s is not None and prest_1s.height > 0:
        r1 = rolling_60_average(
            prest_1s.filter(pl.col("ts") < 1_796_070_550), max_fill_gap_s=2
        )
        r2 = rolling_60_average(
            prest_1s.filter(pl.col("ts") >= 1_796_070_600), max_fill_gap_s=2
        )
        rest_r1_vs_ap = compare_60s_average(r1, ds.asset_prices, offset_s=-1)
        rest_r2_vs_ap = compare_60s_average(r2, ds.asset_prices, offset_s=-1)

    # Live vs research WS cross-check on Dec 6
    live_vs_research_1s = None
    live_vs_research_60s = None
    if pws_live_1s.height > 0 and pws_1s.height > 0:
        jl = pws_1s.join(
            pws_live_1s.rename({"price": "price_live"}), on="ts", how="inner"
        ).drop_nulls()
        if jl.height > 1:
            live_vs_research_1s = error_summary(
                jl["price_live"].to_numpy(), jl["price"].to_numpy()
            )
        live_60 = rolling_60_average(pws_live_1s)
        jl60 = pws_60.drop_nulls("avg60").join(
            live_60.drop_nulls("avg60").rename({"avg60": "avg60_live"}), on="ts", how="inner"
        )
        if jl60.height > 1:
            live_vs_research_60s = error_summary(
                jl60["avg60_live"].to_numpy(), jl60["avg60"].to_numpy()
            )

    # 5. Window-by-window K, close, and outcome reproduction
    window_results: list[WindowReproSummary] = []
    for prod, mk in (("btc-5m", ds.markets_5m), ("btc-15m", ds.markets_15m)):
        window_results.append(
            evaluate_windows(
                pws_60, mk, label="Nov 30 WS", product=prod,
                asset_prices=ds.asset_prices, end_ts=1_796_100_000,
            )
        )
        window_results.append(
            evaluate_windows(
                pws_60, mk, label="Dec 6 WS", product=prod,
                asset_prices=ds.asset_prices, start_ts=1_796_500_000,
            )
        )
        window_results.append(
            evaluate_windows(
                pws_60, mk, label="All WS", product=prod,
                asset_prices=ds.asset_prices,
            )
        )
        if prest_1s is not None and prest_1s.height > 0:
            r2 = rolling_60_average(
                prest_1s.filter(pl.col("ts") >= 1_796_070_600), max_fill_gap_s=2
            )
            window_results.append(
                evaluate_windows(
                    r2, mk, label="Nov 30 REST Run 2 (BTCUSD)", product=prod,
                    asset_prices=ds.asset_prices, offset_s=-1,
                )
            )

    # 6. Near-K sensitivity across all historical settled windows
    sensitivity: NearKSensitivity | None = None
    if pws_60_vs_ap is not None:
        # Empirical diff sd from Nov 30 WS 5m+15m if available, else sqrt(2) * sd
        nov30_5m = next(
            (w for w in window_results if w.label == "Nov 30 WS" and w.product == "btc-5m"), None
        )
        diff_sd = (
            nov30_5m.diff_error.sd_bp
            if nov30_5m is not None and nov30_5m.diff_error is not None
            else None
        )
        sensitivity = near_k_sensitivity(
            ds.markets_5m, ds.markets_15m, ds.asset_prices,
            proxy_60s_err=pws_60_vs_ap, diff_sd_bp=diff_sd,
        )

    # 7. Causal nowcast evaluations
    nowcast_studies: dict[str, NowcastComparison] = {}
    dec6_aligned = align_nowcast_to_proxy_1s(
        ds.proxy_ws, ds.nowcast_ws, min_calc_ms=1_796_594_978_000
    )
    if dec6_aligned.height > warmup + 10:
        nowcast_studies["dec6_nowcast_vs_proxy_1s"] = evaluate_nowcast(
            dec6_aligned["ts"].to_numpy(),
            dec6_aligned["index"].to_numpy(),
            dec6_aligned["spot"].to_numpy(),
            params=params,
            warmup=warmup,
        )
    dec6_live_aligned = align_nowcast_to_proxy_1s(ds.proxy_ws_live, ds.nowcast_ws_live)
    if dec6_live_aligned.height > warmup + 10:
        nowcast_studies["dec6_live_nowcast_vs_proxy_1s"] = evaluate_nowcast(
            dec6_live_aligned["ts"].to_numpy(),
            dec6_live_aligned["index"].to_numpy(),
            dec6_live_aligned["spot"].to_numpy(),
            params=params,
            warmup=warmup,
        )
    nov30_mids_0 = align_proxy_mids_to_reference(nov30_ws, ds.reference, sub_ms=0, shift_s=0)
    if nov30_mids_0.height > warmup + 10:
        nowcast_studies["nov30_mids_t000_vs_brti_ref"] = evaluate_nowcast(
            nov30_mids_0["ts"].to_numpy(),
            nov30_mids_0["index"].to_numpy(),
            nov30_mids_0["spot"].to_numpy(),
            params=params,
            warmup=warmup,
        )
    nov30_mids_800 = align_proxy_mids_to_reference(nov30_ws, ds.reference, sub_ms=800, shift_s=1)
    if nov30_mids_800.height > warmup + 10:
        nowcast_studies["nov30_mids_t_minus_200ms_vs_brti_ref"] = evaluate_nowcast(
            nov30_mids_800["ts"].to_numpy(),
            nov30_mids_800["index"].to_numpy(),
            nov30_mids_800["spot"].to_numpy(),
            params=params,
            warmup=warmup,
        )
    nov30_kde = align_proxy_mids_to_reference(
        nov30_ws, ds.reference, sub_ms=0, shift_s=0, use_kde_proxy=True
    )
    if nov30_kde.height > warmup + 10:
        nowcast_studies["nov30_kde_proxy_vs_brti_ref"] = evaluate_nowcast(
            nov30_kde["ts"].to_numpy(),
            nov30_kde["index"].to_numpy(),
            nov30_kde["spot"].to_numpy(),
            params=params,
            warmup=warmup,
        )

    return {
        "coverage": coverage,
        "alignment": alignment,
        "ref_60_vs_ap": ref_60_vs_ap,
        "pws_60_vs_ap": pws_60_vs_ap,
        "rest_r1_vs_ap": rest_r1_vs_ap,
        "rest_r2_vs_ap": rest_r2_vs_ap,
        "live_vs_research_1s": live_vs_research_1s,
        "live_vs_research_60s": live_vs_research_60s,
        "window_results": window_results,
        "sensitivity": sensitivity,
        "nowcast_studies": nowcast_studies,
    }


def format_report(res: dict) -> str:
    """Format the full E5 Part 2 analysis as readable console text."""
    lines: list[str] = ["=== E5 Part 2: BRTI Proxy Reproduction & Nowcast Study ==="]

    lines.append("\n1. Local Data Coverage:")
    for name, segs in res["coverage"].items():
        lines.append(f"  {name}:")
        for s in segs:
            lines.append(
                f"    {_fmt_utc(s.start_ts)} -> {_fmt_utc(s.end_ts)} "
                f"(span {s.span_s:,}s, unique {s.unique_s:,}s)"
            )

    lines.append("\n2. Sub-second Alignment (Nov 30 Streaming Proxy):")
    lines.append(
        "  alignment                      | 1s vs BRTI ref (bias/sd)  | 60s vs AP (bias/sd)"
    )
    for a in res["alignment"]:
        r_s = (
            f"{a.vs_reference_1s.bias_bp:+.3f}/{a.vs_reference_1s.sd_bp:.3f} "
            f"(n={a.vs_reference_1s.n})"
            if a.vs_reference_1s
            else "n/a"
        )
        ap_s = (
            f"{a.vs_asset_prices_60s.bias_bp:+.3f} / {a.vs_asset_prices_60s.sd_bp:.3f} "
            f"(n={a.vs_asset_prices_60s.n})"
            if a.vs_asset_prices_60s
            else "n/a"
        )
        lines.append(f"  {a.label:30s} | {r_s:27s} | {ap_s}")

    lines.append("\n3. 60-Print Rolling Average vs Official asset_prices:")
    for name, key in (
        ("Official brti_reference 60s", "ref_60_vs_ap"),
        ("Streaming WS proxy 60s (Nov 30)", "pws_60_vs_ap"),
        ("REST Run 1 (BTCUSDC, off -1s)", "rest_r1_vs_ap"),
        ("REST Run 2 (BTCUSD, off -1s)", "rest_r2_vs_ap"),
        ("Live vs Research WS 1s (Dec 6)", "live_vs_research_1s"),
        ("Live vs Research WS 60s (Dec 6)", "live_vs_research_60s"),
    ):
        st: ErrorSummary | None = res[key]
        if st is None:
            continue
        lines.append(
            f"  {name:32s} n={st.n:5d}: "
            f"bias={st.bias_bp:+.4f}bp ({st.bias_usd:+.4f}$), "
            f"sd={st.sd_bp:.4f}bp ({st.sd_usd:.4f}$), "
            f"p95={st.p95_abs_bp:.3f}bp, p99={st.p99_abs_bp:.3f}bp, "
            f"max={st.max_abs_bp:.3f}bp ({st.max_abs_usd:.4f}$)"
        )

    lines.append("\n4. Window-by-Window K, Close, and Outcome Reproduction:")
    for w in res["window_results"]:
        if w.n_windows == 0:
            continue
        k_s = (
            f"K err (n={w.n_with_stamped_k}): {w.k_error.bias_bp:+.3f} +/- {w.k_error.sd_bp:.3f}bp "
            f"(max {w.k_error.max_abs_bp:.3f}bp / ${w.k_error.max_abs_usd:.2f})"
            if w.k_error
            else "K err: n/a"
        )
        c_s = (
            f"Close err (n={w.n_with_official_close}): "
            f"{w.close_error.bias_bp:+.3f} +/- {w.close_error.sd_bp:.3f}bp"
            if w.close_error
            else "Close err: n/a"
        )
        d_s = (
            f"Diff err: {w.diff_error.bias_bp:+.3f} +/- {w.diff_error.sd_bp:.3f}bp"
            if w.diff_error
            else ""
        )
        lines.append(
            f"  [{w.product:7s} | {w.label:26s}] n={w.n_windows:2d} | "
            f"match(proxy K&C)={w.outcome_match_proxy_both}/{w.n_windows}, "
            f"match(stamped K)={w.outcome_match_stamped_k}/{w.n_with_stamped_k} | "
            f"{k_s} | {c_s} {d_s}"
        )

    sens: NearKSensitivity | None = res["sensitivity"]
    if sens is not None:
        lines.append(
            f"\n5. Near-K Sensitivity (all {sens.n_5m + sens.n_15m:,} settled BTC windows: "
            f"{sens.n_5m:,} 5m + {sens.n_15m:,} 15m):"
        )
        lines.append(
            f"  Expected flip rate: stamped K + proxy close = "
            f"{sens.expected_flip_rate_stamped_k_pct:.3f}%, "
            f"proxy K & close (diff sd={sens.diff_sd_bp:.3f} bp) = "
            f"{sens.expected_flip_rate_proxy_both_pct:.3f}%"
        )
        for b in sens.bands:
            lines.append(
                f"  {b.threshold_label:20s}: 5m={b.btc_5m_count:4d} ({b.btc_5m_pct:5.2f}%), "
                f"15m={b.btc_15m_count:4d} ({b.btc_15m_pct:5.2f}%), "
                f"total={b.total_count:4d} ({b.total_pct:5.2f}%)"
            )

    lines.append("\n6. Causal Nowcast Residual Study:")
    for key, comp in res["nowcast_studies"].items():
        lines.append(f"  -- {key} --")
        for s in (comp.raw_spot, comp.uncalibrated, comp.calibrated):
            lines.append(
                f"    {s.name:13s} n={s.n:5d}: bias={s.bias_bp:+.3f}bp sd={s.sd_bp:.3f}bp "
                f"rmse={s.rmse_bp:.3f}bp p95={s.p95_abs_bp:.3f} p99={s.p99_abs_bp:.3f} | "
                f"s_e(p50/p95)={s.s_e_median_bp:.3f}/{s.s_e_p95_bp:.3f}bp | "
                f"KS3={s.ks3_trigger_pct:5.1f}% (se={s.ks3_se_breach_pct:5.1f}% "
                f"r3={s.ks3_resid_breach_pct:5.1f}%) cancel>2bp={s.ks3_cancel_all_pct:4.1f}% | "
                f"E5<=1bp:{s.passes_e5_1bp} B4<=0.5bp:{s.passes_b4_05bp}"
            )
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Experiment E5 Part 2 proxy & nowcast evaluation")
    ap.add_argument("--data", type=Path, default=Path("data"), help="Root data directory")
    ap.add_argument("--warmup", type=int, default=60, help="Nowcast warmup prints")
    args = ap.parse_args()
    res = run_e5_analysis(args.data, warmup=args.warmup)
    print(format_report(res))


if __name__ == "__main__":
    main()
