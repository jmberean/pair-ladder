"""Lead-lag between Polymarket US BTC 5m mid moves and the external BTC feeds.

For every sharp venue mid move (a jump) in a clean window, this traces the venue mid and the
three feeds (20 ms nowcast, Coinbase spot, Coinbase BIP future) around the jump. Paths are
sign-adjusted and in cents. Two questions follow: does a feed move before the venue (pre), or
only after it (catch-up)? And do venue-only jumps, those no feed backs at the jump, follow
through or revert?

Run: uv run python -m analytics.leadlag [--root data] [--json PATH]
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from analytics.tape import Series, Tape, WindowTape, load_tape

LAGS_MS = np.arange(-500, 501, 20)
SEED = 20261207
FEEDS = ("nowcast", "cb_spot", "bip")
TABLE_LAGS = (-500, -300, -200, -100, 0, 100, 200, 300, 500)
SPOT_FLAT_C = 0.5            # a feed is flat at the jump if |implied move at 0| is below this
HORIZONS_S = (5, 30)


@dataclass(frozen=True)
class Jump:
    """A sharp venue mid move in one window."""

    slug: str
    t0_ms: int
    sign: int        # +1 up, -1 down
    size_c: float    # |mid change| in cents
    delta: float     # model delta at t0, cents of probability per bp


def find_jumps(w: WindowTape, *, jump_c: float = 2.0, within_ms: int = 300,
               band: tuple[float, float] = (0.18, 0.42), t_lo_s: float = 20,
               t_hi_s: float = 285, refractory_s: float = 10) -> list[Jump]:
    """Venue mid moves of at least `jump_c` cents within `within_ms`.

    The pre-jump mid must have |mid - 0.5| inside `band` (inclusive, at 9 decimals), and the
    jump must fall between start + t_lo_s and start + t_hi_s. After a candidate, later frames
    are skipped for `refractory_s`; a candidate starts the refractory even if it is dropped.
    Jumps whose model delta is NaN are dropped.
    """
    t = w.mid.t_ms
    if t.size == 0:
        return []
    pre = w.mid.asof(t - within_ms)
    dm = w.mid.v - pre
    size_c = np.abs(dm) * 100.0
    dist = np.round(np.abs(pre - 0.5), 9)
    ok = (
        np.isfinite(dm)
        & (np.round(size_c, 9) >= jump_c)
        & (dist >= round(band[0], 9))
        & (dist <= round(band[1], 9))
        & (t >= (w.start + t_lo_s) * 1000)
        & (t <= (w.start + t_hi_s) * 1000)
    )
    out: list[Jump] = []
    next_ok = -math.inf
    for i in np.flatnonzero(ok):
        ti = int(t[i])
        if ti < next_ok:
            continue
        next_ok = ti + refractory_s * 1000
        delta = float(w.delta_at(ti)[0])
        if not np.isfinite(delta):
            continue
        out.append(Jump(w.slug, ti, 1 if dm[i] > 0 else -1, float(size_c[i]), delta))
    return out


def feed_path(feed: Series, j: Jump, lags_ms: Sequence[int] | np.ndarray = LAGS_MS
              ) -> np.ndarray:
    """Implied move in cents at each lag: sign * delta * bp, bp measured from t0 - 500 ms."""
    lags = np.asarray(lags_ms, dtype=np.float64)
    base = feed.asof(j.t0_ms - 500)[0]
    bp = (feed.asof(j.t0_ms + lags) - base) / base * 1e4
    return j.sign * j.delta * bp


def venue_path(w: WindowTape, j: Jump, lags_ms: Sequence[int] | np.ndarray = LAGS_MS
               ) -> np.ndarray:
    """Venue mid move in cents at each lag, sign-adjusted, from t0 - 500 ms."""
    lags = np.asarray(lags_ms, dtype=np.float64)
    base = w.mid.asof(j.t0_ms - 500)[0]
    return j.sign * (w.mid.asof(j.t0_ms + lags) - base) * 100.0


def cluster_boot(values_by_window: dict[str, np.ndarray], reps: int = 2000,
                 seed: int = SEED) -> tuple[float, float, float]:
    """Mean over all finite events, with a 95% CI from a window-clustered bootstrap.

    Windows are resampled with replacement and the mean is taken over every event in the
    resampled windows. Returns (mean, lo95, hi95); NaN if there are no finite events.
    """
    keys = list(values_by_window)
    nan = math.nan
    if not keys:
        return nan, nan, nan
    arrs = [np.asarray(values_by_window[k], dtype=np.float64) for k in keys]
    fin = [a[np.isfinite(a)] for a in arrs]
    sums = np.array([a.sum() for a in fin], dtype=np.float64)
    cnts = np.array([a.size for a in fin], dtype=np.float64)
    total = cnts.sum()
    if total == 0:
        return nan, nan, nan
    point = float(sums.sum() / total)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(keys), size=(reps, len(keys)))
    s = sums[idx].sum(axis=1)
    c = cnts[idx].sum(axis=1)
    means = s[c > 0] / c[c > 0]
    if means.size == 0:
        return point, nan, nan
    lo, hi = np.percentile(means, [2.5, 97.5])
    return point, float(lo), float(hi)


def _float_t(s: Series) -> Series:
    """Same series with float64 times. Series.asof searches int64 times as float64, which
    copies the whole array on every call, so repeated lookups into a large feed would be O(n)."""
    return Series(np.asarray(s.t_ms, dtype=np.float64), s.v)


def _by_window(values: np.ndarray, wi: np.ndarray, slugs: list[str], mask: np.ndarray
               ) -> dict[str, np.ndarray]:
    """Per-window events for the bootstrap. Every window is a cluster, empty ones included."""
    return {s: values[mask & (wi == k)] for k, s in enumerate(slugs)}


def _div(a: float, b: float) -> float:
    return a / b if b and math.isfinite(b) else math.nan


def _best_feed(catch: dict[str, dict[str, float]]) -> str:
    """The feed with the largest spot-flat catch-up (NaN ranks last)."""
    return max(FEEDS, key=lambda f: -math.inf if math.isnan(catch[f]["est"])
               else catch[f]["est"])


def _verdict(best_catch: float, hedged30: float) -> str:
    if best_catch >= 0.5:
        return "Polymarket leads our feeds; venue-only moves are mostly a blind spot"
    if best_catch <= 0.2 and hedged30 < 0:
        return "venue-only jumps look like overshoots"
    return "inconclusive"


def run(tape: Tape, *, lags_ms: Sequence[int] | np.ndarray = LAGS_MS, reps: int = 2000,
        seed: int = SEED, jump_c: float = 2.0, within_ms: int = 300,
        band: tuple[float, float] = (0.18, 0.42), refractory_s: float = 10) -> dict[str, Any]:
    """Lead-lag summary over every jump in `tape`. Every mean has a window-clustered CI.

    Fractions are divided by a mean jump size over the same events. That size is treated as
    fixed, so their CIs leave out its sampling error.
    """
    lags = np.asarray(lags_ms, dtype=np.int64)
    feeds = {"nowcast": _float_t(tape.nowcast), "cb_spot": _float_t(tape.cb_spot),
             "bip": _float_t(tape.bip)}
    slugs = [w.slug for w in tape.windows]
    events = [(wi, w, j) for wi, w in enumerate(tape.windows)
              for j in find_jumps(w, jump_c=jump_c, within_ms=within_ms, band=band,
                                  refractory_s=refractory_s)]
    n = len(events)
    wi = np.array([e[0] for e in events], dtype=np.int64)
    size = np.array([e[2].size_c for e in events], dtype=np.float64)
    everyone = np.ones(n, dtype=bool)

    venue = np.full((n, lags.size), math.nan)
    paths = {f: np.full((n, lags.size), math.nan) for f in FEEDS}
    pts = {f: np.full((n, 2), math.nan) for f in FEEDS}     # feed at 0 and +500, for leads
    follow = {h: {"valid": np.zeros(n, dtype=bool), "raw": np.full(n, math.nan),
                  "hedged": np.full(n, math.nan)} for h in HORIZONS_S}
    for i, (_, w, j) in enumerate(events):
        venue[i] = venue_path(w, j, lags)
        for f in FEEDS:
            paths[f][i] = feed_path(feeds[f], j, lags)
            pts[f][i] = feed_path(feeds[f], j, (0, 500))
        for h in HORIZONS_S:
            ok, raw, hedged = _follow(w, j, feeds["nowcast"], h)
            follow[h]["valid"][i] = ok
            follow[h]["raw"][i] = raw
            follow[h]["hedged"][i] = hedged

    at0 = {f: pts[f][:, 0] for f in FEEDS}
    catch = {f: pts[f][:, 1] - pts[f][:, 0] for f in FEEDS}
    spot = np.ones(n, dtype=bool)
    for f in FEEDS:
        spot &= np.abs(at0[f]) < SPOT_FLAT_C

    def mean_ci(values: np.ndarray, mask: np.ndarray) -> dict[str, float]:
        m = mask & np.isfinite(values)
        est, lo, hi = cluster_boot(_by_window(values, wi, slugs, m), reps=reps, seed=seed)
        return {"est": est, "lo": lo, "hi": hi, "n": int(m.sum())}

    def fraction(values: np.ndarray, mask: np.ndarray) -> dict[str, float]:
        m = mask & np.isfinite(values)
        denom = float(size[m].mean()) if m.any() else math.nan
        s = mean_ci(values, mask)
        return {"est": _div(s["est"], denom), "lo": _div(s["lo"], denom),
                "hi": _div(s["hi"], denom), "n": s["n"], "denom_c": denom}

    def path_stats(mat: np.ndarray) -> dict[str, list[float]]:
        cols = [mean_ci(mat[:, k], everyone) for k in range(mat.shape[1])]
        return {"est": [c["est"] for c in cols], "lo": [c["lo"] for c in cols],
                "hi": [c["hi"] for c in cols]}

    lead = {f: {"pre": fraction(at0[f], everyone), "catch_up": fraction(catch[f], everyone)}
            for f in FEEDS}
    spot_catch = {f: fraction(catch[f], spot) for f in FEEDS}
    best = _best_feed(spot_catch)
    ft: dict[str, dict[str, Any]] = {"spot_flat": {}, "other": {}}
    for h in HORIZONS_S:
        valid = follow[h]["valid"]
        for group, mask in (("spot_flat", spot & valid), ("other", ~spot & valid)):
            ft[group][f"{h}s"] = {
                "n": int(mask.sum()),
                "raw": mean_ci(follow[h]["raw"], mask),
                "hedged": mean_ci(follow[h]["hedged"], mask),
            }
    verdict = _verdict(spot_catch[best]["est"], ft["spot_flat"]["30s"]["hedged"]["est"])

    return {
        "n_windows": len(tape.windows),
        "n_jumps": n,
        "mean_jump_c": float(size.mean()) if n else math.nan,
        "lags_ms": lags.tolist(),
        "paths_c": {"venue": path_stats(venue), **{f: path_stats(paths[f]) for f in FEEDS}},
        "lead": lead,
        "spot_flat": {"n": int(spot.sum()),
                      "mean_jump_c": float(size[spot].mean()) if spot.any() else math.nan,
                      "catch_up": spot_catch, "best_feed": best},
        "follow_through_c": ft,
        "verdict": verdict,
    }


def _follow(w: WindowTape, j: Jump, nowcast: Series, h_s: int) -> tuple[bool, float, float]:
    """(valid, raw, hedged) venue follow-through in cents over h_s seconds from t0.

    Hedged removes the nowcast move from t0 + 2 s to t0 + h_s at the model delta.
    """
    t0 = j.t0_ms
    th = t0 + h_s * 1000
    if th > w.end * 1000:
        return False, math.nan, math.nan
    raw = j.sign * (w.mid.asof(th)[0] - w.mid.asof(t0)[0]) * 100.0
    n2 = nowcast.asof(t0 + 2000)[0]
    nh = nowcast.asof(th)[0]
    bp = (nh - n2) / n2 * 1e4
    return True, raw, raw - j.sign * j.delta * bp


def _plain(x: Any) -> Any:
    """JSON-ready copy: numpy to Python scalars and lists, NaN and inf to None."""
    if isinstance(x, dict):
        return {str(k): _plain(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_plain(v) for v in x]
    if isinstance(x, np.ndarray):
        return _plain(x.tolist())
    if isinstance(x, np.generic):
        x = x.item()
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    return x


def _ci(d: dict[str, float]) -> str:
    return f"{d['est']:.2f} [{d['lo']:.2f},{d['hi']:.2f}]"


def _format(res: dict[str, Any]) -> str:
    lags = res["lags_ms"]
    cols = [lags.index(lag) for lag in TABLE_LAGS]
    lines = [
        f"windows {res['n_windows']}   jumps {res['n_jumps']}   "
        f"mean jump {res['mean_jump_c']:.2f}c",
        "",
        "mean path, cents, sign-adjusted (lag ms across)",
        "lag      " + "".join(f"{lag:>+8d}" for lag in TABLE_LAGS),
    ]
    for name, p in res["paths_c"].items():
        lines.append(f"{name:<9}" + "".join(f"{p['est'][c]:>8.2f}" for c in cols))
    lines += ["", "lead, fraction of mean jump size: est [95% CI]",
              f"{'feed':<9}{'pre':>26}{'catch_up (0 to +500)':>26}"]
    for f, d in res["lead"].items():
        lines.append(f"{f:<9}{_ci(d['pre']):>26}{_ci(d['catch_up']):>26}")
    sf = res["spot_flat"]
    lines += ["",
              f"spot-flat (all feeds |move at 0| < {SPOT_FLAT_C}c): n={sf['n']}, "
              f"mean jump {sf['mean_jump_c']:.2f}c",
              f"{'feed':<9}{'catch_up':>26}"]
    for f, d in sf["catch_up"].items():
        lines.append(f"{f:<9}{_ci(d):>26}")
    lines += ["", "venue follow-through, cents: est [95% CI]",
              f"{'group':<11}{'H':>5}{'n':>7}{'raw':>26}{'hedged':>26}"]
    for group, by_h in res["follow_through_c"].items():
        for h, d in by_h.items():
            lines.append(f"{group:<11}{h:>5}{d['n']:>7}{_ci(d['raw']):>26}"
                         f"{_ci(d['hedged']):>26}")
    lines += ["", f"best feed (spot-flat catch_up): {sf['best_feed']}",
              f"verdict: {res['verdict']}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="E-lead-lag: venue vs feed jump timing.")
    ap.add_argument("--root", default="data", help="data root (default: data)")
    ap.add_argument("--json", dest="json_path", default=None, help="write the full result here")
    args = ap.parse_args(argv)
    res = run(load_tape(args.root))
    print(_format(res))
    if args.json_path:
        path = Path(args.json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_plain(res), indent=2) + "\n")
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
