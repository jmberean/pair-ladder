# ruff: noqa: E501
"""Room leadsignal C4: in the last 5 min of each hour, BTC 5m and BTC 1h settle on the same close.
Does the 1h book's move (beyond what spot explains) lead the 5m mid?

250 ms grid over each hour-ending 5m window (T+20 s to T-10 s). Target: 5m mid change over the
next 250 ms and 1 s (cents). Regressors from the past 250 ms: nowcast change x delta (spot), 1h mid
change, 5m mid's own past change. OLS fit on Dec 8, scored on Dec 9 (and the reverse; Dec 7 has no clean hour-end pairs); R^2 gain of
adding the 1h move, and the 1h coefficient's sign stability. Kill: no held-out gain or lead < 100 ms.

    uv run python scripts/room_leadsignal_c4.py
"""
from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from analytics.tape import load_tape

DAYS = ("2026-12-07", "2026-12-08", "2026-12-09")


def ms(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp() * 1000)


def rows_for(day: str) -> dict[str, np.ndarray]:
    lo, hi = ms(day), ms(day) + 86_400_000
    t5 = load_tape("data", "btc-5m", start_ms=lo, end_ms=hi)
    t1 = load_tape("data", "btc-1h", start_ms=lo - 3_600_000, end_ms=hi, with_model=False)
    h1 = {w.end: w for w in t1.windows}
    out: dict[str, list] = {k: [] for k in ("y250", "y1000", "spot", "x1h", "own", "grp")}
    n = 0
    for w in t5.windows:
        if w.end not in h1:
            continue
        n += 1
        g = np.arange(w.start * 1000 + 20_000, w.end * 1000 - 10_000, 250, dtype=np.float64)
        m5 = w.mid.asof(g, max_age_ms=5000) * 100
        m5p = w.mid.asof(g - 250, max_age_ms=5000) * 100
        f250 = w.mid.asof(g + 250, max_age_ms=5000) * 100
        f1000 = w.mid.asof(g + 1000, max_age_ms=5000) * 100
        hm = h1[w.end].mid
        x1 = (hm.asof(g, max_age_ms=5000) - hm.asof(g - 250, max_age_ms=5000)) * 100
        s0, s1 = t5.nowcast.asof(g - 250, max_age_ms=2000), t5.nowcast.asof(g, max_age_ms=2000)
        sp = w.delta_at(g) * np.log(s1 / s0) * 1e4
        cols = (f250 - m5, f1000 - m5, sp, x1, m5 - m5p)
        ok = np.all([np.isfinite(c) for c in cols], axis=0)
        for k, c in zip(("y250", "y1000", "spot", "x1h", "own"), cols, strict=True):
            out[k].append(c[ok])
        out["grp"].append(np.full(ok.sum(), w.end))
    print(f"  {day}: hour-end windows {n}")
    return {k: np.concatenate(v) if v else np.array([]) for k, v in out.items()}


def r2(y, X, b):
    e = y - X @ b
    return 1 - np.sum(e * e) / np.sum((y - y.mean()) ** 2)


def main() -> None:
    D = {d: rows_for(d) for d in DAYS}
    for y in ("y250", "y1000"):
        print(f"\ntarget {y}:")
        for fit, test in (("2026-12-08", "2026-12-09"), ("2026-12-09", "2026-12-08")):
            A, B = D[fit], D[test]
            if not len(A[y]) or not len(B[y]):
                continue
            Xa0 = np.column_stack([np.ones_like(A["spot"]), A["spot"], A["own"]])
            Xa1 = np.column_stack([Xa0, A["x1h"]])
            Xb0 = np.column_stack([np.ones_like(B["spot"]), B["spot"], B["own"]])
            Xb1 = np.column_stack([Xb0, B["x1h"]])
            b0 = np.linalg.lstsq(Xa0, A[y], rcond=None)[0]
            b1 = np.linalg.lstsq(Xa1, A[y], rcond=None)[0]
            bt = np.linalg.lstsq(Xb1, B[y], rcond=None)[0]
            nz = np.mean(B["x1h"] != 0)
            print(f"  fit {fit[5:]} -> test {test[5:]}: held-out R2 spot+own {r2(B[y], Xb0, b0):.4f}, +1h {r2(B[y], Xb1, b1):.4f}; "
                  f"1h coef fit {b1[3]:+.3f} / test-day {bt[3]:+.3f}; n {len(B[y])}, 1h moved in {100 * nz:.1f}% of steps")


if __name__ == "__main__":
    main()
