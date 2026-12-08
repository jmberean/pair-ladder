"""KPI math for live runs (plan 10, 12 Phase 5 and 13), shared by the app and pilot_report.

The app computes rolling and per-window KPIs with these functions from the records it holds,
and pilot_report rebuilds them from the files the app writes, so the two agree when both apply
the same three rules: a ghost fill (kill switch 9) is in no KPI (valid_marks, exit_share,
windows_ex_ghosts); an estimated-time fill has no 1 s or 5 s mark in a KPI (valid_marks); and a
mark counts only when it was taken at fill time + h (mark_timely). A fill without `ghost` or
`t_src` counts as before. An old-style mark without `lag_s` is taken as late (fail closed).

Conventions: money in USD; prices in Up terms (0 to 1); edges and markouts in cents per
contract. A markout is favourable to us when positive: a bid (we bought Up at p) marks at
mid_h - p, an ask (we sold Up at p) at p - mid_h. A settlement mark uses the outcome value
(1 if Up won). The window is the statistical unit: intervals are cluster-t over windows.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence

from census.stats import cluster_t_ratio

HORIZONS = (1, 5, 30, 60)
BOOT = 2000
SEED = 20261206
TTC_BUCKETS = ((60.0, "<60 s"), (150.0, "60-150 s"), (300.0, "150-300 s"), (900.0, "300-900 s"),
               (1800.0, "900-1800 s"), (math.inf, ">1800 s"))   # the last three: 15m and 1h windows
SHORT_HORIZONS = ("1", "5")  # an estimated-time fill's 1 s and 5 s marks are a blur (audit B3)
LATE_BASE_S = 0.25  # an old-style mark is late when lag_s > 0.25 + 0.1 * h
LATE_PER_H = 0.1
FRESH_BOOK_S = 1.0  # an exact mark needs a book frame at most this old at t + h


def mark_c(side: str, price: float, ref: float) -> float:
    """Markout in cents per contract in Up terms: positive is favourable."""
    return 100.0 * ((ref - price) if side == "bid" else (price - ref))


def pctl(xs: Sequence[float | None], p: float) -> float | None:
    """Linear-interpolation percentile (numpy's default); None when there is no data."""
    v = sorted(x for x in xs if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def ratio_ci(
    rows: Sequence[tuple[str, float, float]],
    *,
    boot: int = BOOT,
    seed: int = SEED,
    alpha: float = 0.05,
) -> dict:
    """sum(num) / sum(den) over rows, with a small-sample cluster-t interval.

    rows are (cluster, num, den); the cluster is the window. Rows of one window are summed
    first, so the interval reflects the number of windows, not of fills. The interval is
    census.stats.cluster_t_ratio: t with G - 1 degrees of freedom on the window-clustered
    delta-method SE. A pairs bootstrap under-covers with 3 to 15 windows, so none is used.
    `method` is "cluster_t"; `descriptive` is True below 10 windows (too few to judge). The
    interval is None with fewer than two clusters or no denominator.

    boot and seed are unused: they were the bootstrap's size and seed. They stay in the
    signature so existing callers keep working; passing boot=0 no longer drops the interval.
    """
    agg: dict[str, list[float]] = {}
    for c, n, d in rows:
        a = agg.setdefault(c, [0.0, 0.0])
        a[0] += n
        a[1] += d
    cl = [(n, d) for n, d in agg.values()]
    den = sum(d for _, d in cl)
    num = sum(n for n, _ in cl)
    out: dict = {
        "value": num / den if den > 0 else None,
        "lo": None,
        "hi": None,
        "n_clusters": len(cl),
        "den": den,
        "method": "cluster_t",
        "descriptive": len(cl) < 10,
    }
    if den <= 0 or len(cl) < 2:
        return out
    _, lo, hi, _ = cluster_t_ratio([n for n, _ in cl], [d for _, d in cl], alpha=alpha)
    out["lo"], out["hi"] = lo, hi
    return out


def ttc_bucket(seconds_to_close: float | None) -> str | None:
    if seconds_to_close is None:
        return None
    for limit, label in TTC_BUCKETS:
        if seconds_to_close < limit:
            return label
    return TTC_BUCKETS[-1][1]


def marks_of(f: dict) -> dict:
    return f.get("marks") or {}


def is_ghost(f: dict) -> bool:
    """A kill switch 9 fill: the venue showed a fill we did not see, booked at an assumed price."""
    return bool(f.get("ghost")) or f.get("t_src") == "ghost"


def valid_marks(f: dict) -> dict:
    """The marks of a fill that count in KPIs (audit B3, M14).

    A ghost fill has none. An estimated-time fill keeps its 30 s, 60 s and settlement marks: its
    time is only known to within a reconcile interval, so its 1 s and 5 s marks are shown apart
    (estimated_marks)."""
    if is_ghost(f):
        return {}
    if f.get("t_src") == "estimated":
        return {h: c for h, c in marks_of(f).items() if h not in SHORT_HORIZONS}
    return dict(marks_of(f))


def estimated_marks(f: dict) -> dict:
    """The 1 s and 5 s marks of an estimated-time fill: a table of its own, not comparable."""
    if is_ghost(f) or f.get("t_src") != "estimated":
        return {}
    return {h: c for h, c in marks_of(f).items() if h in SHORT_HORIZONS}


def mark_timely(
    h: str, lag_s: float | None = None, *, at_h: bool | None = None, mid_age_s: float | None = None
) -> bool:
    """Whether a mark was taken close enough to fill time + h to count (audit B3).

    An exact mark (at_h given) is the mid of the book at t + h, so it counts when that book frame
    is at most FRESH_BOOK_S old. An old-style mark (no at_h) was taken at detection, lag_s seconds
    past t + h, so it counts when lag_s <= 0.25 + 0.1 * h. settle is taken at settlement, not on a
    clock, and always counts. A non-numeric horizon is not judged here."""
    if h == "settle":
        return True
    if at_h is not None:
        return bool(at_h) and (mid_age_s is None or mid_age_s <= FRESH_BOOK_S)
    try:
        hs = float(h)
    except ValueError:
        return True
    return lag_s is not None and lag_s <= LATE_BASE_S + LATE_PER_H * hs


def windows_ex_ghosts(windows: Sequence[dict], fills: Sequence[dict]) -> list[dict]:
    """Window rows with each ghost fill's contracts and P&L taken out (M14).

    A window row counts every booked fill, ghosts included, at its assumed price. A ghost's P&L
    is taken at the window's outcome, as the app does, so per_contract_cents sees real fills
    only. A ghost whose window has no row (not settled) has nothing to take out."""
    up = {w["slug"]: 1.0 if w.get("up_won") else 0.0 for w in windows}
    took: dict[str, tuple[float, float]] = {}
    for f in fills:
        if not is_ghost(f) or f["slug"] not in up:
            continue
        qty, px, u = float(f["qty"]), float(f["price"]), up[f["slug"]]
        pnl = qty * ((u - px) if f["side"] == "bid" else (px - u))
        c, usd = took.get(f["slug"], (0.0, 0.0))
        took[f["slug"]] = (c + qty, usd + pnl)
    out = []
    for w in windows:
        c, usd = took.get(w["slug"], (0.0, 0.0))
        out.append(
            {
                **w,
                "contracts": float(w.get("contracts", 0.0)) - c,
                "net_usd": float(w.get("net_usd", 0.0)) - usd,
            }
        )
    return out


def markout_table(
    fills: Sequence[dict],
    by=None,
    boot: int = BOOT,
    marks: Callable[[dict], dict] | None = None,
) -> dict:
    """Qty-weighted markout per horizon (cents per contract), optionally split by `by(fill)`.

    Fills are dicts with slug, qty and marks {"1","5","30","60","settle": cents or None}. `marks`
    picks the marks that count (valid_marks by default; estimated_marks for the estimated table)."""
    pick = valid_marks if marks is None else marks
    groups: dict[str, list] = {}
    keys = [str(h) for h in HORIZONS] + ["settle"]

    def table(fs: Sequence[dict]) -> dict:
        picked = [(f, pick(f)) for f in fs]
        out = {}
        for h in keys:
            rows = [(f, m[h]) for f, m in picked if m.get(h) is not None]
            out[h] = {
                "n_fills": len(rows),
                **ratio_ci([(f["slug"], f["qty"] * c, f["qty"]) for f, c in rows], boot=boot),
            }
        return out

    if by is None:
        return table(fills)
    for f in fills:
        groups.setdefault(str(by(f)), []).append(f)
    return {g: table(fs) for g, fs in sorted(groups.items())}


def exit_share(fills: Sequence[dict], boot: int = BOOT) -> dict:
    """f_exit: contracts exited as taker over all contracts traded (plan target 10% or less).

    Ghost fills are left out, as in every KPI (M14)."""
    return ratio_ci(
        [
            (f["slug"], f["qty"] if f.get("exit") else 0.0, f["qty"])
            for f in fills
            if not is_ghost(f)
        ],
        boot=boot,
    )


def per_contract_cents(windows: Sequence[dict], boot: int = BOOT) -> dict:
    """Net P&L per contract traded, in cents, with the window-clustered interval.

    Every settled window counts (a window without fills adds to the cluster count, not to the
    sums), so the interval reflects the windows that were open to trade."""
    return ratio_ci(
        [
            (w["slug"], float(w.get("net_usd", 0.0)) * 100.0, float(w.get("contracts", 0.0)))
            for w in windows
        ],
        boot=boot,
    )


def score_prob(pairs: Sequence[tuple[str, float, int]], boot: int = BOOT) -> dict:
    """Brier and log loss of probabilities against outcomes; pairs are (window, p, outcome)."""

    def ll(p: float, y: int) -> float:
        p = min(max(p, 1e-6), 1 - 1e-6)
        return -(y * math.log(p) + (1 - y) * math.log(1 - p))

    brier = ratio_ci([(w, (p - y) ** 2, 1.0) for w, p, y in pairs], boot=boot)
    logl = ratio_ci([(w, ll(p, y), 1.0) for w, p, y in pairs], boot=boot)
    return {"brier": brier, "log_loss": logl}


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 10:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / math.sqrt(sxx * syy)


def lead_lag(
    series: Sequence[tuple[Sequence[float], Sequence[float]]], max_lag: int = 5
) -> dict[int, float | None]:
    """Correlation of 1 s changes of a with changes of b, k seconds later, pooled per window.

    Each series is one window's aligned 1 Hz values (a, b). Lag k > 0 means b moves k seconds
    after a; lag k < 0 means b moves first. Pairs never cross a window boundary."""
    diffs = [
        ([a[i] - a[i - 1] for i in range(1, len(a))], [b[i] - b[i - 1] for i in range(1, len(b))])
        for a, b in series
    ]
    out: dict[int, float | None] = {}
    for k in range(-max_lag, max_lag + 1):
        xs: list[float] = []
        ys: list[float] = []
        for da, db in diffs:
            for i in range(len(da)):
                j = i + k
                if 0 <= j < len(db):
                    xs.append(da[i])
                    ys.append(db[j])
        out[k] = pearson(xs, ys)
    return out


def status(value: float | None, n: int | None, min_n: int, passed: bool | None) -> str:
    """pass or fail when the sample is large enough; insufficient-n below it; no data if None."""
    if value is None or passed is None:
        return "no data"
    if min_n and (n or 0) < min_n:
        return "insufficient-n"
    return "pass" if passed else "fail"


def fill_rate(fills: int, quote_s: float, windows_quoted: int, windows_with_fill: int) -> dict:
    """Fills per minute with a quote resting, and the share of quoted windows with a fill."""
    return {
        "per_quote_minute": fills / (quote_s / 60.0) if quote_s > 0 else None,
        "windows_quoted": windows_quoted,
        "windows_with_fill": windows_with_fill,
        "share_windows_with_fill": (windows_with_fill / windows_quoted if windows_quoted else None),
    }


def time_weighted(samples: Sequence[tuple[float, float]]) -> dict:
    """(dt seconds, value) pairs: time-weighted mean and max of the value."""
    tot = sum(dt for dt, _ in samples)
    return {
        "mean": sum(dt * v for dt, v in samples) / tot if tot > 0 else None,
        "max": max((v for dt, v in samples if dt > 0), default=None),
    }
