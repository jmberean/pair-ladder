# ruff: noqa: E501, E702, B007, F841
"""Round-trip decomposition of the live posture (outside review, Dec 9, Q1 diagnostic).

Every FIFO round trip in the sim (Dec 7 and 8, live posture: band exception, T-90 flatten, lock 1c,
ramp 8c), split by opening side (favourite: bought Up above 0.50 or sold Up below 0.50; longshot:
the other way) x how it closed (maker inside the band, maker outside it = band exception, T-90
taker flatten). Per cell: count, total and mean P&L, and the counterfactual of holding the opening
contract to settlement. Then, with the lock off, the round trips the lock would have cut (opened
after the window first sat flat at +1c): their mean is what the lock forgoes.

    nice -n 19 uv run python scripts/roundtrip_decomp_20261209.py
"""
from __future__ import annotations

import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

sys.path.insert(0, "scripts")
import room_bench as rb  # noqa: E402

DAYS = ["2026-12-07", "2026-12-08"]


def windows(day: str, lock: bool):
    import sim_sweep_20261208 as sw

    from backtest.sim import BacktestConfig, load_dec6_dataset, simulate_window
    from strategy.live.risk import Risk
    p = replace(sw.base_params(), **rb.FEE)
    shared = {k: getattr(p, k) for k in rb.SHARED}
    if not lock:
        shared["lock_win_c"] = 0.0
    cfg = replace(BacktestConfig(params=p), **shared)
    ds = load_dec6_dataset(sw.ROOT / "data", day=day)
    i0, arr, gaps = sw.extend_index(*ds.index_prints)
    ds = replace(ds, index_prints=(i0, arr))
    risk, out = Risk(p), []
    for r in ds.windows.iter_rows(named=True):
        ws, we = int(r["window_start"]), int(r["window_end"])
        if any(a < we and b > ws - 600 for a, b in gaps):
            continue
        slug = str(r["slug"])
        bk, fl = ds.books_by_slug.get(slug), ds.fills_by_slug.get(slug)
        if bk is None or fl is None:
            continue
        k = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        w = simulate_window(bk, fl, slug=slug, window_start=ws, window_end=we, k=k,
                            up_won=bool(r["up_won"]), index_prints=ds.index_prints,
                            spot_updates=ds.spot_updates, config=cfg, risk=risk)
        out.append((slug, bool(r["up_won"]), [(f.ts_ns, f.maker_buys_up, f.price, f.qty, f.is_exit, f.fee_usd)
                                              for f in w.fills]))
    return out


def close_how(pc: float, exit_: bool, lo: float, hi: float) -> str:
    """How a round trip closed. The band is the live one: min/max_abs_moneyness are the distance
    of the close from 50c (quoter.py), read from LiveParams, not hard-coded (Gemini audit #14)."""
    if exit_:
        return "T-90 taker"
    return "maker in band" if lo <= round(abs(pc - 0.5), 9) <= hi else "maker outside band"


def trips(fills, up_won):
    """FIFO round trips: (open_buy, open_px, close_px, close_exit, fee, t_open, t_close)."""
    lots, out = [], []
    for ts, buy, px, qty, ex, fee in sorted(fills):
        rem = qty
        while rem > 1e-9 and lots and lots[0][1] != buy:
            lts, lbuy, lpx, lq = lots[0]
            m = min(rem, lq)
            out.append((lbuy, lpx, px, ex, fee * m / qty, lts, ts, m))
            rem -= m
            if lq - m <= 1e-9:
                lots.pop(0)
            else:
                lots[0] = (lts, lbuy, lpx, lq - m)
        if rem > 1e-9:
            lots.append((ts, buy, px, rem))
    left = [(lbuy, lpx, lq) for _, lbuy, lpx, lq in lots]
    return out, left


def job(a):
    return a, windows(*a)


def main():
    live, _ = rb.base()                       # the live posture (config/live_us.toml [live])
    lo, hi = live.min_abs_moneyness, live.max_abs_moneyness
    jobs = [(d, lk) for d in DAYS for lk in (True, False)]
    with ProcessPoolExecutor(4) as ex:
        res = dict(ex.map(job, jobs))
    cells = defaultdict(lambda: [0, 0.0, 0.0])          # n, pnl, hold-to-settle pnl
    for d in DAYS:
        for _slug, up, fills in res[(d, True)]:
            rts, _ = trips(fills, up)
            pay = 1.0 if up else 0.0
            for buy, po, pc, ex, fee, *_ , m in rts:
                fav = (buy and po > 0.5) or (not buy and po < 0.5)
                pnl = m * ((pc - po) if buy else (po - pc)) - fee
                hold = m * ((pay - po) if buy else (po - pay))
                how = close_how(pc, ex, lo, hi)
                c = cells[("favourite" if fav else "longshot", how)]
                c[0] += 1; c[1] += pnl; c[2] += hold
    tot = sum(c[1] for c in cells.values())
    print(f"Live posture, Dec 7-8: round trips by opening side x close (cents; band |p-0.5| in [{lo}, {hi}])")
    print(f"{'open':10} {'close':20} {'n':>5} {'total':>8} {'mean':>7} {'share of P&L':>13} {'hold-to-settle mean':>20}")
    for (side, how), (n, pnl, hold) in sorted(cells.items()):
        print(f"{side:10} {how:20} {n:5d} {100 * pnl:+8.0f} {100 * pnl / n:+7.2f} {100 * pnl / tot if tot else 0:12.0f}% {100 * hold / n:+20.2f}")
    for side in ("favourite", "longshot"):
        n = sum(c[0] for (s, _), c in cells.items() if s == side)
        p = sum(c[1] for (s, _), c in cells.items() if s == side)
        h = sum(c[2] for (s, _), c in cells.items() if s == side)
        print(f"{side:10} {'ALL':20} {n:5d} {100 * p:+8.0f} {100 * p / max(n, 1):+7.2f} {'':>13} {100 * h / max(n, 1):+20.2f}")
    [(side, how) for (side, how) in cells]
    # one-contract trips losing more than 30c: by side
    worst = defaultdict(int)
    for d in DAYS:
        for _slug, up, fills in res[(d, True)]:
            for buy, po, pc, ex, fee, *_ , m in trips(fills, up)[0]:
                pnl = m * ((pc - po) if buy else (po - pc)) - fee
                if pnl < -0.30:
                    worst["favourite" if ((buy and po > 0.5) or (not buy and po < 0.5)) else "longshot"] += 1
    print(f"\nround trips losing > 30c: {dict(worst)}")
    # what the lock forgoes: with the lock off, round trips opened after the window first sat flat at >= +1c
    after = []
    for d in DAYS:
        for _slug, up, fills in res[(d, False)]:
            cash, q, t_lock = 0.0, 0.0, None
            for ts, buy, px, qty, ex, fee in sorted(fills):
                cash += (-1 if buy else 1) * px * qty - fee
                q += qty if buy else -qty
                if t_lock is None and abs(q) < 1e-9 and cash >= 0.01 - 1e-9:
                    t_lock = ts
            if t_lock is None:
                continue
            for buy, po, pc, ex, fee, t_o, _t_c, m in trips(fills, up)[0]:
                if t_o > t_lock:
                    after.append(m * ((pc - po) if buy else (po - pc)) - fee)
    if after:
        import numpy as np
        a = np.array(after)
        print(f"lock off: round trips after the window first sat flat at +1c: n {len(a)}, mean {100 * a.mean():+.2f}c, "
              f"total {100 * a.sum():+.0f}c, share positive {100 * (a > 0).mean():.0f}%")


if __name__ == "__main__":
    main()
