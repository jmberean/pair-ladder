# ruff: noqa: E501
"""Room infolag2 C5 reopened as a fade test (Dec 9): book moves the index doesn't explain revert
(-0.77c over 30 s on Dec 8). Would fading them pay a maker?

On our own live BTC 5m maker fills (Dec 7 to 9; exits and ghosts excluded): the 1 s venue mid
change just before the fill is split into the index-explained part (beta x delta x index change,
beta fitted on all seconds of the same days) and a residual. A fill is "with the fade" when it
sold after an unexplained rise or bought after an unexplained fall (|residual| >= 1c), "against"
the other way round. 30 s and 60 s markouts per contract, window-clustered bootstrap.
A taker fade is ruled out on cost before testing: the reversion (~0.8c) is below the half-spread
plus the taker fee (0.11 p(1-p): 1.8 to 2.75c in the band).

    uv run python scripts/residual_fade_test.py
"""
from __future__ import annotations

import glob
import json
from datetime import UTC, datetime

import numpy as np

from analytics.tape import load_tape

DAYS = ("2026-12-07", "2026-12-08", "2026-12-09")


def ms(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000)


def fills() -> list[dict]:
    out = []
    for f in sorted(glob.glob("data/live_us/live/fills_*.jsonl")):
        with open(f) as fh:
            for line in fh:
                d = json.loads(line)
                if d.get("kind") == "fill" and not d.get("exit") and not d.get("ghost"):
                    out.append(d)
    return out


def boot(vals: np.ndarray, groups: np.ndarray, reps: int = 2000, seed: int = 5):
    u = np.unique(groups)
    idx = {g: np.nonzero(groups == g)[0] for g in u}
    rng = np.random.default_rng(seed)
    est = float(np.mean(vals))
    bs = [np.mean(vals[np.concatenate([idx[g] for g in rng.choice(u, len(u))])]) for _ in range(reps)]
    return est, float(np.percentile(bs, 2.5)), float(np.percentile(bs, 97.5)), len(u)


def main() -> None:
    fl = fills()
    rows = []
    xs, ys = [], []
    for day in DAYS:
        lo = ms(day)
        tape = load_tape("data", "btc-5m", start_ms=lo, end_ms=lo + 86_400_000)
        wins = {w.slug: w for w in tape.windows}
        # beta: same-second regression of mid change on delta x index change, all seconds
        for w in tape.windows:
            g = np.arange(w.start + 20, w.end - 5, dtype=np.float64) * 1000
            mid = w.mid.asof(g, max_age_ms=5000) * 100
            s = tape.nowcast.asof(g, max_age_ms=2000)
            x = w.delta_at(g[1:]) * np.diff(np.log(s)) * 1e4
            y = np.diff(mid)
            m = np.isfinite(x) & np.isfinite(y)
            xs.append(x[m])
            ys.append(y[m])
        for d in fl:
            w = wins.get(d["slug"])
            if w is None:
                continue
            t = d["t"] * 1000
            m0, m1 = w.mid.asof(np.array([t - 1000, t]), max_age_ms=5000) * 100
            s0, s1 = tape.nowcast.asof(np.array([t - 1000, t]), max_age_ms=2000)
            dl = w.delta_at(t)[0]
            m30, m60 = w.mid.asof(np.array([t + 30_000, t + 60_000]), max_age_ms=5000)
            rows.append((d["slug"], d["side"], d["price"], m1 - m0, dl * (np.log(s1) - np.log(s0)) * 1e4, m30, m60))
    X, Y = np.concatenate(xs), np.concatenate(ys)
    beta = float(np.sum(X * Y) / np.sum(X * X))
    print(f"beta (same second) {beta:.2f}; fills matched to recorded windows: {len(rows)}")
    slug = np.array([r[0] for r in rows])
    sgn = np.array([1.0 if r[1] == "bid" else -1.0 for r in rows])
    px = np.array([r[2] for r in rows])
    resid = np.array([r[3] - beta * r[4] for r in rows])
    mo30 = sgn * (np.array([r[5] for r in rows]) - px) * 100
    mo60 = sgn * (np.array([r[6] for r in rows]) - px) * 100
    big = np.abs(resid) >= 1.0
    with_fade = big & (np.sign(resid) == -sgn)     # sold after a rise / bought after a fall
    against = big & (np.sign(resid) == sgn)
    for lab, m in (("with the fade", with_fade), ("against the fade", against), ("no residual move", ~big)):
        for h, mo in (("30 s", mo30), ("60 s", mo60)):
            ok = m & np.isfinite(mo)
            if ok.sum() < 5:
                print(f"  {lab:>17} {h}: n={ok.sum()} (too few)")
                continue
            e, lo_, hi, G = boot(mo[ok], slug[ok])
            print(f"  {lab:>17} {h}: {e:+.2f}c [{lo_:+.2f}, {hi:+.2f}]  n={ok.sum()} windows={G}")


if __name__ == "__main__":
    main()
