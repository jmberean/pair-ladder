# ruff: noqa: E501
"""Brainstorm room infolag2, candidates C4 and C5 (BTC 5m, explore Dec 7, confirm Dec 8).

C4: does the venue mid follow instantaneous spot (delta x index change) or the settlement-aware
model (change in p_model, which knows K and the close are 60-print averages)? Out-of-sample R^2 of
1 s mid changes on each, summed over t-1 .. t+2 s (the book leads our feeds, so a structural fit
needs the next seconds; nothing here trades on it).
C5: split each 1c+ one-second mid move into the spot-explained part (beta x delta x dS) and a
residual. Does the residual predict the next 30 s, raw and spot-hedged? Coefficients fitted on
Dec 7, reported on Dec 8 with window-clustered bootstrap CIs.

    uv run python scripts/room_infolag_c4c5.py
"""
from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from analytics.tape import load_tape

DAYS = {"Dec 7": ("2026-12-07", "2026-12-08"), "Dec 8": ("2026-12-08", "2026-12-09")}
H = 30


def ms(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000)


def frame(tape):
    rows = []
    for w in tape.windows:
        g = np.arange(w.start + 20, w.end - 5 - H, dtype=np.int64)
        if g.size < 60:
            continue
        t = g * 1000.0
        mid = w.mid.asof(t, max_age_ms=5000) * 100
        s = tape.nowcast.asof(t, max_age_ms=2000)
        i = g - w.start
        p = w.p_model[i] * 100
        dl = w.delta_c_per_bp[i]
        dmid = np.diff(mid)
        dsbp = np.diff(np.log(s)) * 1e4
        spot = dl[1:] * dsbp
        dp = np.diff(p)
        # sum over t-1 .. t+2 for the structural fit
        def win(x):
            k = np.convolve(np.nan_to_num(x), np.ones(4), "same")
            k[~np.isfinite(x)] = np.nan
            return k
        fut = (w.mid.asof(t[1:] + H * 1000, max_age_ms=5000) * 100) - mid[1:]
        futs = dl[1:] * (np.log(tape.nowcast.asof(t[1:] + H * 1000, max_age_ms=2000)) - np.log(s[1:])) * 1e4
        for k in range(dmid.size):
            rows.append((w.slug, dmid[k], spot[k], win(spot)[k], win(dp)[k], dp[k], fut[k], futs[k], w.end - g[k + 1]))
    a = np.array([r[1:] for r in rows], dtype=float)
    slugs = np.array([r[0] for r in rows])
    return slugs, a


def ols(y, X):
    X = np.column_stack([np.ones(len(y)), X])
    return np.linalg.lstsq(X, y, rcond=None)[0]


def r2(y, yhat):
    return 1 - np.sum((y - yhat) ** 2) / np.sum((y - y.mean()) ** 2)


def boot(slugs, f, reps=1000, seed=3):
    u = np.unique(slugs)
    idx = {s: np.nonzero(slugs == s)[0] for s in u}
    rng = np.random.default_rng(seed)
    est = f(np.arange(len(slugs)))
    bs = []
    for _ in range(reps):
        pick = np.concatenate([idx[s] for s in rng.choice(u, len(u))])
        bs.append(f(pick))
    return est, np.nanpercentile(bs, 2.5), np.nanpercentile(bs, 97.5)


def main():
    data = {}
    for name, (a, b) in DAYS.items():
        tape = load_tape("data", "btc-5m", start_ms=ms(a), end_ms=ms(b))
        sl, A = frame(tape)
        m = np.all(np.isfinite(A), axis=1)
        data[name] = (sl[m], A[m])
        print(f"{name}: {len(np.unique(sl[m]))} windows, {m.sum()} seconds")
    (_, tr), (sl, te) = data["Dec 7"], data["Dec 8"]
    # columns: 0 dmid, 1 spot, 2 spot_win, 3 dp_win, 4 dp, 5 fut, 6 fut_spot
    print("\nC4: out-of-sample R^2 on Dec 8 (fit Dec 7), 1 s mid change in cents")
    for part, keep in (("all seconds", lambda d: np.ones(len(d), bool)),
                       ("last 95 s (averaging matters)", lambda d: d[:, 7] <= 95)):
        ktr, kte = keep(tr), keep(te)
        print(f" {part}: {kte.sum()} test seconds")
        for lab, cols in (("spot, same second", [1]), ("model dp, same second", [4]), ("spot, t-1..t+2", [2]), ("model dp, t-1..t+2", [3]), ("both, t-1..t+2", [2, 3])):
            b = ols(tr[ktr, 0], tr[ktr][:, cols])

            def f(ix, b=b, cols=cols, kte=kte):
                ix = ix[kte[ix]]
                return r2(te[ix, 0], b[0] + te[ix][:, cols] @ b[1:])
            e, lo, hi = boot(sl, f)
            print(f"  {lab:>22}: {e:.3f} [{lo:.3f}, {hi:.3f}]")
    print("\nC5: residual of 1c+ second moves (fit beta on Dec 7), next 30 s on Dec 8, cents")
    beta = ols(tr[:, 0], tr[:, [2]])
    for nm, d in (("Dec 7", tr), ("Dec 8", te)):
        big = np.abs(d[:, 0]) >= 1.0 - 1e-9
        resid = d[:, 0] - (beta[0] + beta[1] * d[:, 2])
        if nm == "Dec 7":
            continue
        s = np.sign(resid)
        hedged = d[:, 5] - beta[1] * d[:, 6]
        for lab, y in (("raw", d[:, 5]), ("spot-hedged", hedged)):
            def f(ix, y=y, s=s, big=big):
                return float(np.nanmean((s * y)[ix][big[ix]]))
            e, lo, hi = boot(sl, f)
            print(f"  sign(residual) x next {H}s, {lab:>11}: {e:+.2f}c [{lo:+.2f}, {hi:+.2f}]  n={big.sum()}")
        expl = np.sign(d[:, 0] - resid)
        def g(ix, expl=expl, hedged=hedged, big=big):
            return float(np.nanmean((expl * hedged)[ix][big[ix]]))
        e, lo, hi = boot(sl, g)
        print(f"  sign(spot-explained) x next {H}s, hedged: {e:+.2f}c [{lo:+.2f}, {hi:+.2f}]")
    print(f"\nbeta (mid move per spot-implied cent, t-1..t+2): {beta[1]:.2f}")


if __name__ == "__main__":
    main()
