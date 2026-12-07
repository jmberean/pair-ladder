"""BRTI proxy: the CME CF Real Time Index calculation applied to public order books.

Source: "CME CF Cryptocurrency Real Time Indices Methodology Guide" v17.0 (21 Sep 2026),
sections 4 (methodology), 5 (contingency rules), 6 (parameters). Equation numbers below
refer to that document.

Where the document is ambiguous we choose an interpretation and mark it ASSUMPTION.
The proxy is validated against published BRTI (plan_v2.md B4, E5); a failing check
there is the signal to revisit these choices.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


@dataclass(frozen=True)
class BrtiParams:
    deviation_from_mid: float = 0.005  # D
    potentially_erroneous: float = 0.05
    retrieval_lag_s: float = 10.0
    lambda_factor: float = 0.3  # lambda = 1 / (lambda_factor * v_T)
    target_levels: int = 100  # tau
    cap_window: float = 0.05
    cap_min_levels: int = 50
    cap_sigmas: float = 5.0
    trim_frac: float = 0.01
    precision: float = 0.01

    @classmethod
    def from_config(cls, cfg: dict) -> BrtiParams:
        b = cfg["brti"]
        return cls(**{k: b[k] for k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class ExchangeBook:
    exchange: str
    retrieval_time: float  # our clock, seconds (methodology "Retrieval Time")
    bids: np.ndarray  # shape (n, 2) price, size; descending price
    asks: np.ndarray  # shape (m, 2) price, size; ascending price

    @property
    def mid(self) -> float:
        return 0.5 * (self.bids[0, 0] + self.asks[0, 0])


def clean_book(exchange: str, t: float, bids, asks) -> ExchangeBook | None:
    """Section 5.2. Drop non-positive or non-numeric entries (5.2.2); flag books with an
    empty side or a crossed top as erroneous (5.2.1), returning None."""

    def side(x, descending: bool) -> np.ndarray:
        a = np.asarray(x, dtype=float).reshape(-1, 2)
        a = a[np.isfinite(a).all(axis=1) & (a[:, 0] > 0) & (a[:, 1] > 0)]
        order = np.argsort(-a[:, 0] if descending else a[:, 0], kind="stable")
        return a[order]

    b, a = side(bids, True), side(asks, False)
    if not len(b) or not len(a) or b[0, 0] >= a[0, 0]:
        return None
    return ExchangeBook(exchange, t, b, a)


# ---- consolidation, cap, uncrossing -----------------------------------------------------


def consolidate(books: list[ExchangeBook]) -> tuple[np.ndarray, np.ndarray]:
    """Step 2. ASSUMPTION: levels at the same price on different exchanges are summed
    into one consolidated price level (the document says the joint list is "aggregated
    into one consolidated order book" and caps "the size at the bid or ask order price
    level")."""

    def agg(parts: list[np.ndarray], descending: bool) -> np.ndarray:
        x = np.concatenate(parts)
        prices, inv = np.unique(x[:, 0], return_inverse=True)
        sizes = np.bincount(inv, weights=x[:, 1])
        out = np.column_stack([prices, sizes])
        return out[::-1] if descending else out

    return agg([b.bids for b in books], True), agg([b.asks for b in books], False)


def winsorize_sorted(s: np.ndarray, k: int) -> np.ndarray:
    """Eq. 4f / 6d on an ascending array."""
    w = s.copy()
    if k > 0:
        w[:k] = s[k]
        w[-k:] = s[-k - 1]
    return w


def sample_counts(bids: np.ndarray, asks: np.ndarray, p: BrtiParams) -> tuple[int, int]:
    """Eq. 4a, 4b: levels within cap_window of the best price, at least min(n, 50)."""
    ac = int(np.sum(asks[:, 0] <= (1 + p.cap_window) * asks[0, 0]))
    bc = int(np.sum(bids[:, 0] >= (1 - p.cap_window) * bids[0, 0]))
    return (max(bc, min(len(bids), p.cap_min_levels)),
            max(ac, min(len(asks), p.cap_min_levels)))


def order_size_cap(bids: np.ndarray, asks: np.ndarray, p: BrtiParams) -> float:
    """Eq. 4a-4h and 5 on the uncapped consolidated book: trimmed mean + 5 x winsorized sd."""
    bc, ac = sample_counts(bids, asks, p)
    s = np.sort(np.concatenate([bids[:bc, 1], asks[:ac, 1]]))
    n = len(s)
    k = math.floor(p.trim_frac * n)
    trimmed_mean = float(s[k : n - k].mean())
    w = winsorize_sorted(s, k)
    sd = float(w.std(ddof=1)) if n > 1 else 0.0
    return trimmed_mean + p.cap_sigmas * sd


def apply_cap(side: np.ndarray, cap: float) -> np.ndarray:
    out = side.copy()
    out[:, 1] = np.minimum(out[:, 1], cap)
    return out


def uncross(bids: np.ndarray, asks: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Step 2a (added in v16.8): remove the lesser size from both tops while crossed."""
    bl, al = bids.tolist(), asks.tolist()
    i = j = 0
    while i < len(bl) and j < len(al) and bl[i][0] >= al[j][0]:
        q = min(bl[i][1], al[j][1])
        bl[i][1] -= q
        al[j][1] -= q
        if bl[i][1] <= 0:
            i += 1
        if al[j][1] <= 0:
            j += 1
    return np.array(bl[i:], dtype=float).reshape(-1, 2), np.array(al[j:], dtype=float).reshape(
        -1, 2)


# ---- dynamic spacing ---------------------------------------------------------------------


KDE_CUTOFF_H = 12.0


def kde_mode(x: np.ndarray, h: float, grid_points: int = 4096) -> float:
    """argmax of a Gaussian KDE (Eq. 6i, 6j).

    ASSUMPTION: the document does not say how the argmax is found. We search a uniform
    grid over [min, max] of the samples, then refine once on a finer grid around the best
    point. The mode of a Gaussian KDE lies within the sample range.
    """
    lo, hi = float(x.min()), float(x.max())
    if hi <= lo or h <= 0:
        return lo
    # Order sizes repeat a lot: each distinct value is evaluated once, weighted by count.
    xs, cnt = np.unique(x, return_counts=True)
    cnt = cnt.astype(float)
    reach = KDE_CUTOFF_H * h

    def dens(g: np.ndarray) -> np.ndarray:
        # Chunked to bound memory: (grid, distinct samples). Each chunk only sums samples
        # within KDE_CUTOFF_H bandwidths of it: farther terms are below exp(-72), under
        # float64 resolution relative to the density, so the argmax is unchanged (checked
        # on recorded books: identical index values, 2026-12-06).
        out = np.empty(len(g))
        for c in range(0, len(g), 256):
            gc = g[c : c + 256]
            i0, i1 = np.searchsorted(xs, [gc[0] - reach, gc[-1] + reach])
            if i1 <= i0:
                out[c : c + 256] = 0.0
                continue
            u = (gc[:, None] - xs[None, i0:i1]) / h
            out[c : c + 256] = np.exp(-0.5 * u * u) @ cnt[i0:i1]
        return out

    g = np.linspace(lo, hi, grid_points)
    best = g[int(np.argmax(dens(g)))]
    step = (hi - lo) / (grid_points - 1)
    g2 = np.linspace(max(lo, best - step), min(hi, best + step), 257)
    return float(g2[int(np.argmax(dens(g2)))])


def dynamic_spacing(bids: np.ndarray, asks: np.ndarray, p: BrtiParams) -> float:
    """Eq. 6a-6j and 7. ASSUMPTION: computed on the capped, uncrossed consolidated book
    (the document says "from the consolidated order book")."""
    s_lev = min(asks[:, 1].sum(), bids[:, 1].sum()) / p.target_levels
    bc, ac = sample_counts(bids, asks, p)
    side = bids[:bc, 1] if bids[:bc, 1].sum() < asks[:ac, 1].sum() else asks[:ac, 1]
    s = np.sort(side)
    n = len(s)
    if n < 4:
        s_kde = float(s[0])
    else:
        k = math.floor(p.trim_frac * n)
        w = winsorize_sorted(s, k)
        sd = float(w.std(ddof=1))
        h = 1.06 * sd * n ** (-0.2)
        s_kde = kde_mode(w, h)
    return float(min(s_lev, s_kde))


# ---- price-volume curves and the index ---------------------------------------------------


def pv_curve(side: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Eq. 1a/1b: price of the level at which cumulative size first reaches v.
    NaN where v exceeds the side's total size."""
    cum = np.cumsum(side[:, 1])
    idx = np.searchsorted(cum, v - 1e-12 * np.maximum(v, 1.0), side="left")
    out = np.full(len(v), np.nan)
    ok = idx < len(side)
    out[ok] = side[idx[ok], 0]
    return out


@dataclass
class IndexResult:
    value: float | None  # rounded to dissemination precision; None on calculation failure
    raw: float | None
    used: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    cap: float | None = None
    spacing: float | None = None
    utilized_depth: float | None = None
    n_points: int = 0


def index_from_books(books: list[ExchangeBook], p: BrtiParams) -> tuple[float, dict]:
    """Steps 1-6 on books that passed screening. Returns (raw value, diagnostics)."""
    bids, asks = consolidate(books)
    cap = order_size_cap(bids, asks, p)
    bids, asks = uncross(apply_cap(bids, cap), apply_cap(asks, cap))
    if not len(bids) or not len(asks):
        raise ValueError("consolidated book consumed by uncrossing")
    s = dynamic_spacing(bids, asks, p)
    if not s > 0:
        raise ValueError(f"non-positive spacing {s}")

    max_v = min(bids[:, 1].sum(), asks[:, 1].sum())
    n = int(math.floor(max_v / s + 1e-9))
    if n < 1:
        n = 1
    v = s * np.arange(1, n + 1)  # Eq. 1c/1d: curves evaluated on the spacing grid
    ask_pv, bid_pv = pv_curve(asks, v), pv_curve(bids, v)
    mid_pv = 0.5 * (ask_pv + bid_pv)  # Eq. 1e
    mid_sv = ask_pv / mid_pv - 1  # Eq. 1f
    ok = np.isfinite(mid_sv) & (mid_sv <= p.deviation_from_mid)
    # Eq. 2: last grid point before mid_sv first exceeds D; at least s.
    first_bad = int(np.argmin(ok)) if not ok.all() else len(ok)
    m = max(first_bad, 1)
    v_t = float(v[m - 1])
    lam = 1.0 / (p.lambda_factor * v_t)
    vv = v[:m]
    w = lam * np.exp(-lam * vv)
    w /= w.sum()  # 1/NF normalisation
    mp = mid_pv[:m]
    if not np.isfinite(mp).all():
        raise ValueError("mid price-volume curve undefined at the spacing parameter")
    raw = float(np.dot(mp, w))  # Eq. 3
    return raw, {"cap": cap, "spacing": s, "utilized_depth": v_t, "n_points": m}


class BrtiProxy:
    """Stateful screening (section 5) plus the calculation. One instance per index."""

    def __init__(self, p: BrtiParams) -> None:
        self.p = p
        self.suspended: set[str] = set()  # potentially-erroneous hysteresis (5.3 step 4)

    def compute(self, books: dict[str, ExchangeBook | None], calc_time: float) -> IndexResult:
        p = self.p
        res = IndexResult(None, None)
        fresh: list[ExchangeBook] = []
        for name, b in books.items():
            if b is None:
                res.excluded[name] = "erroneous or missing book"
            elif calc_time - b.retrieval_time > p.retrieval_lag_s:  # 5.1
                res.excluded[name] = f"stale {calc_time - b.retrieval_time:.1f}s"
            else:
                fresh.append(b)
        if fresh:
            med = float(np.median([b.mid for b in fresh]))
            keep = []
            for b in fresh:
                dev = abs(b.mid / med - 1)
                if b.exchange in self.suspended:
                    if dev < 0.5 * p.potentially_erroneous:
                        self.suspended.discard(b.exchange)
                    else:
                        res.excluded[b.exchange] = f"suspended, deviation {dev:.2%}"
                        continue
                if dev > p.potentially_erroneous:
                    self.suspended.add(b.exchange)
                    res.excluded[b.exchange] = f"potentially erroneous, deviation {dev:.2%}"
                    continue
                keep.append(b)
            fresh = keep
        if not fresh:
            return res  # calculation failure (5.5): not published
        try:
            raw, diag = index_from_books(fresh, p)
        except ValueError as e:
            res.excluded["_calc"] = str(e)
            return res
        res.raw = raw
        res.value = round(round(raw / p.precision) * p.precision, 10)
        res.used = sorted(b.exchange for b in fresh)
        res.cap = diag["cap"]
        res.spacing = diag["spacing"]
        res.utilized_depth = diag["utilized_depth"]
        res.n_points = diag["n_points"]
        return res
