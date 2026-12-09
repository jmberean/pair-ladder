# ruff: noqa: E501, E741, SIM115, B905
"""Crypto RFQ combo trades: realised maker P&L and edge vs a leg-mid fair value (Gaussian copula)."""

import collections
import glob
import json
import re
from datetime import datetime
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import norm

from backtest.sim import load_markets
from recorder.store import Store

ROOT = Path("data")
f = sorted(glob.glob("data/us/rfq/ws_*.jsonl"))[-1]
legs_of, trades = {}, []
for l in open(f):
    r = json.loads(l)
    if "raw" not in r:
        continue
    e = json.loads(r["raw"]).get("rfqEvent") or {}
    c = e.get("rfqCreated")
    if c:
        q = c.get("rfq", {})
        L = q.get("comboLegs") or []
        if L and all("updown" in x.get("symbol", "") for x in L):
            legs_of[q["symbol"]] = L
    t = e.get("rfqTrade")
    if t:
        trades.append(t["trade"])
ct = [t for t in trades if t["symbol"] in legs_of]
print(
    f"log {f}: {len(legs_of)} crypto combo symbols, {len(trades)} RFQ trades, {len(ct)} on crypto combos"
)


def product(slug):
    m = re.match(r"[a-z]*-(btc|eth|sol|xrp)-updown-(5m|15m|1h|1d)", slug)
    return f"{m.group(1)}-{m.group(2)}" if m else None


prods = {product(x["symbol"]) for t in ct for x in legs_of[t["symbol"]]}
outcome, wstart = {}, {}
for p in prods:
    try:
        m = load_markets(ROOT, p)
    except Exception as ex:
        print("no markets for", p, ex)
        continue
    for r in m.select("slug", "up_won", "window_start").iter_rows(named=True):
        outcome[r["slug"]] = r["up_won"]
        wstart[r["slug"]] = r["window_start"]
books = {}


def mid_at(slug, ts):
    p = product(slug)
    if p not in books:
        lo = int(min(datetime.fromisoformat(t["executedTime"][:26]).timestamp() for t in ct)) - 7200
        hi = lo + 4 * 3600
        try:
            b = (
                Store(ROOT, p, venue="us")
                .scan("books", lo, hi)
                .select("slug", "recv_ms", "best_bid", "best_ask")
                .collect()
            )
        except Exception:
            b = pl.DataFrame()
        books[p] = (
            {
                s: (
                    g.sort("recv_ms")["recv_ms"].to_numpy(),
                    (
                        (g.sort("recv_ms")["best_bid"] + g.sort("recv_ms")["best_ask"]) / 2
                    ).to_numpy(),
                )
                for (s,), g in b.drop_nulls().group_by("slug")
            }
            if len(b)
            else {}
        )
    d = books[p].get(slug)
    if d is None:
        return None
    j = np.searchsorted(d[0], ts * 1000, side="right") - 1
    return float(d[1][j]) if j >= 0 else None


rng = np.random.default_rng(5)
Z0 = rng.standard_normal((200_000, 1))
E = rng.standard_normal((200_000, 6))


def fair(legs, mids, rho):
    # one common factor for legs in the same window; legs in different windows independent
    groups = collections.defaultdict(list)
    for i, x in enumerate(legs):
        groups[wstart.get(x["symbol"], i)].append(i)
    win = np.ones(Z0.shape[0], bool)
    for gi, (_, idx) in enumerate(groups.items()):
        z = rng.standard_normal((Z0.shape[0], 1)) if gi else Z0
        for k, i in enumerate(idx):
            X = np.sqrt(rho) * z[:, 0] + np.sqrt(1 - rho) * E[:, k % 6]
            a = norm.ppf(1 - mids[i])  # Up if X > a, so P(Up) = mid
            win &= (a < X) if legs[i]["side"] == "SIDE_BUY" else (a >= X)
        E[:] = rng.standard_normal(E.shape)
    return win.mean()


rows = []
for t in ct:
    L = legs_of[t["symbol"]]
    ts = datetime.fromisoformat(t["executedTime"][:26]).timestamp()
    p = float(t["price"])
    qty = float(t["qtyDecimal"])
    sgn = -1 if t["aggressorSide"] == "SIDE_BUY" else 1  # maker is the other side
    outs = [outcome.get(x["symbol"]) for x in L]
    won = (
        None
        if any(o is None for o in outs)
        else all((o if x["side"] == "SIDE_BUY" else not o) for o, x in zip(outs, L))
    )
    mids = [mid_at(x["symbol"], ts) for x in L]
    fr = {
        rho: (fair(L, mids, rho) if all(m is not None for m in mids) else None)
        for rho in (0.0, 0.5, 0.8)
    }
    rows.append(
        dict(
            p=p,
            qty=qty,
            sgn=sgn,
            n=len(L),
            won=won,
            fair=fr,
            maker_real=None if won is None else sgn * (float(won) - p),
        )
    )
print(
    f"trades with outcomes: {sum(r['won'] is not None for r in rows)}; with all leg mids: {sum(r['fair'][0.0] is not None for r in rows)}"
)
print(
    "aggressor side:",
    collections.Counter("taker BUY" if r["sgn"] < 0 else "taker SELL" for r in rows),
    " legs:",
    collections.Counter(r["n"] for r in rows),
)
R = [r for r in rows if r["won"] is not None]
if R:
    w = np.array([r["qty"] for r in R])
    x = np.array([r["maker_real"] for r in R])
    print(
        f"realised maker P&L: {100 * np.average(x, weights=w):+.1f}c/contract (qty-weighted, {w.sum():.0f} contracts), "
        f"{100 * x.mean():+.1f}c per trade unweighted; combos won {sum(r['won'] for r in R)}/{len(R)}; mean price {np.mean([r['p'] for r in R]):.3f}"
    )
for rho in (0.0, 0.5, 0.8):
    F = [r for r in rows if r["fair"][rho] is not None]
    if not F:
        continue
    e = np.array([r["sgn"] * (r["fair"][rho] - r["p"]) for r in F])
    w = np.array([r["qty"] for r in F])
    print(
        f"maker edge vs fair (rho {rho}): {100 * np.average(e, weights=w):+.2f}c/contract qty-weighted, median {100 * np.median(e):+.2f}c, n {len(F)}"
    )
