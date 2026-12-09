# ruff: noqa: E501
"""Explore 'flatten leftover with one taker order at T-x' and the session stop (Dec 9, 2026).

Sim (live config, optionally with reduce_outside_band) on Dec 6 to 8; each window's fills are kept
with the book, so a policy 'stop quoting and flatten at T-x' is replayed on the sim's own fills:
fills before T-x stand, the position at T-x is closed at the touch (minus slippage) and the taker
fee (banker's-rounded per order), and later fills are dropped.
"""
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import numpy as np

sys.path.insert(0, "scripts")
import sim_sweep_20261208 as sw  # noqa: E402

from backtest.sim import BacktestConfig, load_dec6_dataset, simulate_window  # noqa: E402
from strategy.live.risk import Risk  # noqa: E402

DAYS = ["2026-12-06", "2026-12-07", "2026-12-08"]


def run(args):
    day, rob = args
    params = sw.base_params()
    config = replace(BacktestConfig(params=params), reduce_outside_band=rob)
    ds = load_dec6_dataset(sw.ROOT / "data", day=day)
    i0, arr, gaps = sw.extend_index(*ds.index_prints)
    ds = replace(ds, index_prints=(i0, arr))
    risk = Risk(params)
    out = []
    for r in ds.windows.iter_rows(named=True):
        ws_, we_ = int(r["window_start"]), int(r["window_end"])
        if any(a < we_ and b > ws_ - 600 for a, b in gaps):
            continue
        slug = str(r["slug"])
        bk, fl = ds.books_by_slug.get(slug), ds.fills_by_slug.get(slug)
        if bk is None or fl is None:
            continue
        k = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        w = simulate_window(bk, fl, slug=slug, window_start=ws_, window_end=we_, k=k, up_won=bool(r["up_won"]),
                            index_prints=ds.index_prints, spot_updates=ds.spot_updates, config=config, risk=risk)
        b = bk.filter(bk["best_bid"].is_not_null() & bk["best_ask"].is_not_null()).sort("recv_ms")
        t = b["recv_ms"].to_numpy()
        bb, ba = b["best_bid"].to_numpy(), b["best_ask"].to_numpy()
        touch = {}
        for x in (120, 90, 60, 30, 10):
            j = int(np.searchsorted(t, (we_ - x) * 1000, side="right") - 1)
            touch[x] = (float(bb[j]), float(ba[j])) if j >= 0 else None
        fills = [(f.ts_ns // 1_000_000, 1 if f.maker_buys_up else -1, f.price, f.qty, f.fee_usd) for f in w.fills]
        out.append(dict(day=day, slug=slug, ws=ws_, we=we_, up=1.0 if r["up_won"] else 0.0,
                        pnl=w.net_settlement_pnl, fills=fills, touch=touch))
    return rob, out


def fee(theta, q, p):
    return round(theta * abs(q) * p * (1 - p) + 1e-12, 2)


def policy(w, x, theta=0.11, slip=0.0, only_losing=False):
    """P&L if we stop and flatten at T-x."""
    cut = (w["we"] - x) * 1000
    kept = [f for f in w["fills"] if f[0] < cut]
    q = sum(sg * qty for _, sg, _, qty, _ in kept)
    cash = sum(-sg * px * qty - fe for _, sg, px, qty, fe in kept)
    tp = w["touch"].get(x)
    if abs(q) < 1e-9 or tp is None:
        return cash + q * w["up"]
    bid, ask = tp
    mid = (bid + ask) / 2
    if only_losing and ((q > 0 and mid >= 0.5) or (q < 0 and mid <= 0.5)):
        return cash + q * w["up"]
    px = (bid - slip) if q > 0 else (ask + slip)
    px = min(0.99, max(0.01, px))
    return cash + q * px - fee(theta, q, px)


if __name__ == "__main__":
    with ProcessPoolExecutor(4) as ex:
        res = list(ex.map(run, [(d, rob) for d in DAYS for rob in (False, True)]))
    W = {False: [], True: []}
    for rob, out in res:
        W[rob] += out
    rng = np.random.default_rng(8)

    def stats(base, alt):
        b, a = np.array(base), np.array(alt)
        d = a - b
        m = rng.choice(d, (20000, d.size)).mean(1)
        return d.mean() * 100, np.percentile(m, 2.5) * 100, np.percentile(m, 97.5) * 100, b.std(), a.std(), np.mean(b < -1), np.mean(a < -1)

    for rob in (False, True):
        ws = W[rob]
        base = [w["pnl"] for w in ws]
        print(f"\n=== base: {'band exception' if rob else 'live'}  (n {len(ws)}, mean {np.mean(base)*100:+.1f}c, sd ${np.std(base):.2f})")
        for x in (120, 90, 60, 30, 10):
            for slip in (0.0, 0.01):
                for only in (False, True):
                    alt = [policy(w, x, 0.11, slip, only) for w in ws]
                    m, lo, hi, sb, sa, pb, pa = stats(base, alt)
                    print(f"flatten T-{x:<3d} slip {slip*100:.0f}c {'losing-only' if only else 'always     '}: paired {m:+5.1f}c [{lo:+.1f}, {hi:+.1f}]  sd {sb:.2f}->{sa:.2f}  P(<-1) {pb:.3f}->{pa:.3f}")
        print("per day, flatten T-60, touch, fee 0.11, always:")
        for d in DAYS:
            sub = [w for w in ws if w["day"] == d]
            m, lo, hi, sb, sa, pb, pa = stats([w["pnl"] for w in sub], [policy(w, 60) for w in sub])
            print(f"   {d}: n {len(sub)} paired {m:+.1f}c [{lo:+.1f}, {hi:+.1f}] sd {sb:.2f}->{sa:.2f}")
        # session stop: rolling sessions of L windows, every start offset
        for L in (12, 24, 36):
            for flat in (False, True):
                after, sess_sd_on, sess_sd_off, trig, n = [], [], [], 0, 0
                for d in DAYS:
                    seq = sorted((w for w in ws if w["day"] == d), key=lambda w: w["ws"])
                    p = [policy(w, 60) if flat else w["pnl"] for w in seq]
                    for s0 in range(0, max(1, len(p) - L + 1), 3):
                        blk = p[s0:s0 + L]
                        n += 1
                        c = np.cumsum(blk)
                        hit = int(np.argmax(c <= -3)) if (c <= -3).any() else None
                        sess_sd_off.append(sum(blk))
                        if hit is not None:
                            trig += 1
                            after += blk[hit + 1:]
                            sess_sd_on.append(sum(blk[:hit + 1]))
                        else:
                            sess_sd_on.append(sum(blk))
                a = np.array(after) if after else np.array([np.nan])
                print(f"session stop, {L} windows ({L*5//60} h) {'+flatten' if flat else '         '}: hit in {trig}/{n} rolling sessions; windows after the stop mean {np.nanmean(a)*100:+.1f}c (n {len(after)}); session P&L mean {np.mean(sess_sd_off):+.2f} -> {np.mean(sess_sd_on):+.2f} with the stop")
