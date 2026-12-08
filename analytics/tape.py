"""Aligned recorded tape for BTC 5m Polymarket US studies (lead-lag, fair-value filters).

One loader, so every study reads the same clocks. Rules:
  - Every series is on LOCAL receive time in ms: book frames by `recv_ms`, Coinbase spot and
    the BIP future by ticker `recv_ms`, the 20 ms nowcast by `calc_ms` (computed locally as
    frames arrive). Venue `server_ms` is never mixed with local times (it would leak the
    venue's one-way transit delay as look-ahead).
  - Lookups are as-of: the last value received at or before t (`asof`).
  - The model's p and delta (`strategy/live/fair.py`, the live code) are on a whole-second
    grid. The value at second s uses index prints up to s, the nowcast at s and the EWMA
    volatility through s - 1, so it is known at s.
  - Index prints are the in-process BRTI proxy's whole-second values (`brti_proxy_ws`), as
    the live app uses. K is the venue's `priceToBeat`.
  - A window is clean when the venue book was OPEN for at least 95% of its frames, frames
    cover it from start + 5 s to end - 20 s with no gap over 5 s, and it does not start within
    15 minutes after a venue-wide book gap of more than 60 s (Dec 6 halt and restarts).

Sub-second studies must use the nowcast, Coinbase or BIP series, never the 200 ms proxy
grid (it is up to 200 ms stale).
"""

from __future__ import annotations

import glob
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import polars as pl

from model.blend_fit import ewma_sigma
from recorder.us_settle import load_markets
from strategy.live.fair import fair

OPEN = "MARKET_STATE_OPEN"


@dataclass(frozen=True)
class Series:
    """A causal time series on local receive time."""

    t_ms: np.ndarray   # int64, sorted
    v: np.ndarray      # float64

    def __post_init__(self) -> None:
        # float64 copy of the times, so a float query does not convert the int64 array on
        # every lookup (1.3 ms per call at 5M rows)
        object.__setattr__(self, "_tf", np.asarray(self.t_ms, dtype=np.float64))

    def asof(self, t_ms: np.ndarray | int | float, max_age_ms: float | None = None
             ) -> np.ndarray:
        """Last value at or before each t (NaN before the first, and NaN where the last value
        is older than `max_age_ms` when given: a feed gap must not pass for a fresh price)."""
        t = np.atleast_1d(np.asarray(t_ms, dtype=np.float64))
        i = np.searchsorted(self._tf, t, side="right") - 1
        out = np.full(t.shape, np.nan)
        ok = i >= 0
        if max_age_ms is not None:
            ok &= t - self._tf[np.clip(i, 0, None)] <= max_age_ms
        out[ok] = self.v[i[ok]]
        return out


@dataclass
class WindowTape:
    slug: str
    start: int                 # window start, unix s
    end: int
    k: float
    up_won: bool | None
    books: pl.DataFrame        # this window's OPEN frames, sorted by recv_ms (full levels)
    mid: Series                # (best_bid + best_ask) / 2 on recv_ms; two-sided frames only
    grid_s: np.ndarray         # whole seconds start .. end - 1
    p_model: np.ndarray        # model probability of Up at each grid second (NaN if unknown)
    delta_c_per_bp: np.ndarray  # cents of p per bp of the index, at each grid second

    def delta_at(self, t_ms: np.ndarray | float) -> np.ndarray:
        """Model delta known at t: the grid value at floor(t / 1000)."""
        s = np.floor(np.atleast_1d(np.asarray(t_ms, dtype=np.float64)) / 1000.0).astype(np.int64)
        i = s - self.start
        out = np.full(i.shape, np.nan)
        ok = (i >= 0) & (i < self.grid_s.size)
        out[ok] = self.delta_c_per_bp[i[ok]]
        return out


@dataclass
class Tape:
    windows: list[WindowTape]
    nowcast: Series            # 20 ms median-of-mids nowcast, USD
    cb_spot: Series            # Coinbase BTC-USD ticker mid, USD
    bip: Series                # Coinbase Derivatives BIP future ticker mid, USD (wide spread)
    dropped: dict[str, str] = field(default_factory=dict)   # slug -> why not clean


def _scan(pattern: str) -> pl.LazyFrame:
    files = sorted(glob.glob(pattern, recursive=True))
    if not files:
        raise FileNotFoundError(pattern)
    return pl.scan_parquet(files)


def _series(df: pl.DataFrame, t: str, v: str) -> Series:
    df = df.drop_nulls([t, v]).sort(t)
    return Series(df[t].to_numpy().astype(np.int64), df[v].to_numpy().astype(np.float64))


def load_feeds(root: Path, lo_ms: int, hi_ms: int) -> tuple[Series, Series, Series, Series]:
    """(nowcast, Coinbase spot mid, BIP mid, proxy whole-second prints keyed by second)."""
    nc = (_scan(f"{root}/index/btc-usd/brti_nowcast_ws/**/*.parquet")
          .filter(pl.col("calc_ms").is_between(lo_ms, hi_ms))
          .select("calc_ms", "nowcast").collect())
    tk = (_scan(f"{root}/signals/coinbase/ticker/**/*.parquet")
          .select("recv_ms", "product", "best_bid", "best_ask")
          .filter(pl.col("recv_ms").is_between(lo_ms, hi_ms))
          .filter((pl.col("best_bid") > 0) & (pl.col("best_ask") > 0))
          .with_columns(mid=(pl.col("best_bid") + pl.col("best_ask")) / 2)
          .collect())
    px = (_scan(f"{root}/index/btc-usd/brti_proxy_ws/**/*.parquet")
          .filter(pl.col("calc_ms").is_between(lo_ms - 3_600_000, hi_ms))
          .filter(pl.col("calc_ms") % 1000 == 0)
          .select((pl.col("calc_ms") // 1000).alias("s"), "value").collect())
    return (_series(nc, "calc_ms", "nowcast"),
            _series(tk.filter(pl.col("product") == "BTC-USD"), "recv_ms", "mid"),
            _series(tk.filter(pl.col("product").str.starts_with("BIP")), "recv_ms", "mid"),
            _series(px, "s", "value"))   # NB: keyed by whole SECONDS, not ms


NOWCAST_MAX_AGE_MS = 2000.0   # the live app halts on a nowcast older than ~2 s (index_stale_s)


def _model_grid(start: int, end: int, k: float, prints: Series, nowcast: Series,
                s_e_bp: float, ret_s: int, halflife_s: float
                ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    grid = np.arange(start, end, dtype=np.int64)
    pd = dict(zip(prints.t_ms.tolist(), prints.v.tolist(), strict=True))
    # causal EWMA vol on whole-second prints, warmed over the hour before the window
    lo = start - 3600
    secs = np.arange(lo, end, dtype=np.int64)
    x = np.array([pd.get(int(s), np.nan) for s in secs])
    if np.isnan(x).all():
        return grid, np.full(grid.size, np.nan), np.full(grid.size, np.nan)
    # forward-fill missing seconds (a flat second adds no variance), back-fill a leading gap
    idx = np.where(np.isnan(x), 0, np.arange(x.size))
    np.maximum.accumulate(idx, out=idx)
    x = x[idx]
    x[np.isnan(x)] = x[~np.isnan(x)][0]
    sig = ewma_sigma(x, ret_s, halflife_s)    # per root-second, log units, at each second
    p_model = np.full(grid.size, np.nan)
    delta = np.full(grid.size, np.nan)
    # a nowcast older than NOWCAST_MAX_AGE_MS is a feed gap: no p_model there (Dec 8 tail-taker
    # test: a stale index across the Dec 6 19:00 to 22:00 gap gave z of -37)
    i_hat_all = nowcast.asof(grid * 1000, max_age_ms=NOWCAST_MAX_AGE_MS)
    for j, s in enumerate(grid):
        v = sig[s - 1 - lo] if s - 1 - lo >= 0 else np.nan
        i_hat = i_hat_all[j]
        if not (np.isfinite(v) and v > 0 and np.isfinite(i_hat)):
            continue
        sigma = min(max(float(v), 0.3e-4), 20e-4)   # live floor and cap (bp)

        def print_at(t: float, _s=int(s)) -> float | None:
            ts = int(round(t))
            return pd.get(ts) if ts <= _s else None

        try:
            fv = fair(float(s), float(start), float(end), k, print_at, float(i_hat), sigma,
                      s_e_bp, None, 1.0)
        except ValueError:
            continue
        p_model[j] = fv.p_model
        delta[j] = fv.delta_c_per_bp
    return grid, p_model, delta


def load_tape(root: Path | str = "data", product: str = "btc-5m", *,
              start_ms: int | None = None, end_ms: int | None = None,
              s_e_bp: float = 0.7, ret_s: int = 5, halflife_s: float = 300.0,
              with_model: bool = True) -> Tape:
    """Clean recorded windows with aligned feeds. `with_model=False` skips p_model/delta
    (NaN), for studies that need only books and feeds."""
    root = Path(root)
    lf = _scan(f"{root}/us/{product}/books/**/*.parquet").select(
        "recv_ms", "slug", "state", "best_bid", "best_ask", "bid_size", "ask_size",
        "bid_px", "bid_sz", "ask_px", "ask_sz")
    if start_ms is not None:
        lf = lf.filter(pl.col("recv_ms") >= start_ms)
    if end_ms is not None:
        lf = lf.filter(pl.col("recv_ms") <= end_ms)
    books = lf.collect().sort("recv_ms")
    lo_ms, hi_ms = int(books["recv_ms"].min()), int(books["recv_ms"].max())

    # venue-wide gaps over 60 s (halts, recorder restarts)
    t_all = books["recv_ms"].unique().sort().to_numpy()
    gaps = np.nonzero(np.diff(t_all) > 60_000)[0]
    gap_ends = t_all[gaps + 1] // 1000

    nowcast, cb, bip, prints = load_feeds(root, lo_ms - 3_600_000, hi_ms)
    mk = load_markets(root, product)
    out: list[WindowTape] = []
    dropped: dict[str, str] = {}
    by_slug = books.partition_by("slug", as_dict=True)
    for r in mk.filter(pl.col("slug").is_in(list({k[0] for k in by_slug}))).iter_rows(
            named=True):
        slug, ws, we = r["slug"], int(r["window_start"]), int(r["window_end"])
        b = by_slug[(slug,)].filter(pl.col("recv_ms").is_between(ws * 1000, we * 1000))
        if b.height == 0:
            dropped[slug] = "no frames inside the window"
            continue
        if r["price_to_beat"] is None:
            dropped[slug] = "no K"
            continue
        open_share = (b["state"] == OPEN).mean()
        t = b["recv_ms"].to_numpy()
        if open_share < 0.95:
            dropped[slug] = f"open {open_share:.0%} of frames"
            continue
        if t[0] > ws * 1000 + 5000 or t[-1] < we * 1000 - 20000:
            dropped[slug] = "frames do not cover the window"
            continue
        if np.diff(t).max(initial=0) > 5000:
            dropped[slug] = "frame gap over 5 s"
            continue
        if np.any((ws >= gap_ends) & (ws < gap_ends + 900)):
            dropped[slug] = "within 15 min after a venue-wide gap"
            continue
        b = b.filter(pl.col("state") == OPEN)
        two = b.filter(pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null())
        mid = Series(two["recv_ms"].to_numpy().astype(np.int64),
                     ((two["best_bid"] + two["best_ask"]) / 2).to_numpy())
        k = float(r["price_to_beat"])
        if with_model:
            grid, p_model, delta = _model_grid(ws, we, k, prints, nowcast, s_e_bp, ret_s,
                                               halflife_s)
        else:
            grid = np.arange(ws, we, dtype=np.int64)
            p_model = delta = np.full(grid.size, np.nan)
        out.append(WindowTape(slug, ws, we, k, r["up_won"], b, mid, grid, p_model, delta))
    out.sort(key=lambda w: w.start)
    return Tape(out, nowcast, cb, bip, dropped)
