"""Gemini round 7, section 1: two maker postures replayed on recorded Polymarket US books.

P1 "step inside a stale wide spread": spread >= 3c for >= AGE s and mid moved <= 1c over the
   last 3 s; post 1 tick inside (alone at the new best level, queue ahead 0). Variant AGE = 0
   (fresh widening) tests Gemini's claim that the age filter separates toxic from benign.
P2 "join after a fast maker reprices": 2 s after a >= 2c venue jump within 300 ms, mid flat
   (<= 0.5c) over the last 1 s; join the touch behind its displayed size.

Fills, 1 contract: a print strictly through our price, or prints at our price whose summed
quantity exceeds the queue ahead (P1: also a print at our price once the book shows someone
else there, i.e. behind us). Others' cancels never move us forward. Order live 35 ms after the
decision frame (receive time), cancel lands 65 ms after its trigger frame. Cancel triggers:
someone else's best price passes ours, mid moves 1c+ from the post, 10 s life, last 60 s.
After a fill the side pauses 15 s.

Prints: Time & Sales (every fill; trading days up to Dec 6 22:00 UTC) or the retail stream
(misses 32 to 85% of volume, likely the faster parties' fills, so optimistic).
Markouts on the venue mid 5 s and 30 s after the fill and at settlement, per contract, cents,
window-clustered t interval (G - 1 df).

  uv run python scripts/r7_maker_postures.py [--prints tns|stream]
"""

from __future__ import annotations

import argparse
import json

import numpy as np
import polars as pl
from scipy import stats

PRODUCTS = ["btc-5m", "eth-5m", "sol-5m", "xrp-5m", "btc-15m", "eth-15m", "sol-15m", "xrp-15m"]
OPEN = "MARKET_STATE_OPEN"
LIVE_MS, CANCEL_MS, LIFE_MS, PAUSE_MS, LATE_S = 35, 65, 10_000, 15_000, 60
EPS = 1e-9


def cluster_ci(x: np.ndarray, g: np.ndarray) -> tuple[float, float, float, int]:
    n = len(x)
    if n == 0:
        return np.nan, np.nan, np.nan, 0
    m = x.mean()
    ug = np.unique(g)
    G = len(ug)
    if G < 2:
        return m, np.nan, np.nan, G
    s = np.array([(x[g == k] - m).sum() for k in ug])
    se = np.sqrt((s**2).sum() * G / (G - 1)) / n
    q = stats.t.ppf(0.975, G - 1)
    return m, m - q * se, m + q * se, G


def asof(t: np.ndarray, v: np.ndarray, q) -> np.ndarray:
    i = np.searchsorted(t, q, side="right") - 1
    out = np.where(i >= 0, v[np.clip(i, 0, None)], np.nan)
    return out


def load(product: str, prints: str):
    mk = (
        pl.read_parquet(f"data/us/{product}/markets/*/*.parquet")
        .select("slug", "window_start", "window_end", "up_won")
        .unique("slug")
    )
    bk = (
        pl.scan_parquet(f"data/us/{product}/books/**/*.parquet")
        .filter(
            (pl.col("state") == OPEN)
            & pl.col("best_bid").is_not_null()
            & pl.col("best_ask").is_not_null()
        )
        .select("recv_ms", "slug", "best_bid", "best_ask", "bid_size", "ask_size")
        .collect()
        .sort("recv_ms")
    )
    if prints == "tns":
        pr = (
            pl.scan_parquet(f"data/us/{product}/tns/**/*.parquet")
            .select((pl.col("ts_ns") // 1_000_000).alias("ts"), "slug", "price", "qty")
            .collect()
        )
    else:
        pr = (
            pl.scan_parquet(
                f"data/us/{product}/trades/**/*.parquet",
                extra_columns="ignore",
                missing_columns="insert",
            )
            .select(pl.col("trade_ms").alias("ts"), "slug", "price", "qty")
            .collect()
        )
    return mk, bk, pr.sort("ts")


def simulate(t, bb, ba, bsz, asz, pts, ppx, pqty, posts, side, inside, end_ms):
    """posts: frame indices where the posture wants to post on `side` (+1 bid, -1 ask).
    Returns list of (fill_ms, price, queue_ahead)."""
    fills = []
    busy_until = -1
    mid = (bb + ba) / 2
    for i in posts:
        if t[i] < busy_until:
            continue
        if side > 0:
            P = bb[i] + 0.01 if inside else bb[i]
            Q = 0.0 if inside else bsz[i]
        else:
            P = ba[i] - 0.01 if inside else ba[i]
            Q = 0.0 if inside else asz[i]
        live = t[i] + LIVE_MS
        # cancel trigger frame
        j = i + 1
        stop = min(t[i] + LIFE_MS, end_ms)
        while j < len(t) and t[j] < stop:
            other = bb[j] if side > 0 else ba[j]
            if (side > 0 and other > P + EPS) or (side < 0 and other < P - EPS):
                break
            if abs(mid[j] - mid[i]) >= 0.01 - EPS:
                break
            j += 1
        cancel_at = (t[j] if j < len(t) else stop) + CANCEL_MS
        cancel_at = min(cancel_at, stop + CANCEL_MS)
        a, b = np.searchsorted(pts, live), np.searchsorted(pts, cancel_at)
        filled = None
        cum = 0.0
        for k in range(a, b):
            px = ppx[k]
            through = px < P - EPS if side > 0 else px > P + EPS
            if through:
                filled = pts[k]
                break
            if abs(px - P) < EPS:
                if inside:
                    # someone else now quoting at P sits behind us
                    o = asof(t, bb if side > 0 else ba, pts[k])
                    if abs(o - P) < EPS:
                        filled = pts[k]
                        break
                else:
                    cum += pqty[k]
                    if cum > Q + EPS:
                        filled = pts[k]
                        break
        if filled is not None:
            fills.append((int(filled), float(P), float(Q)))
            busy_until = filled + PAUSE_MS
        else:
            busy_until = cancel_at
    return fills


def run(product: str, prints: str, posture: str, age_s: float):
    mk, bk, pr = load(product, prints)
    if prints == "tns":
        hi = int(pr["ts"].max()) if pr.height else 0
        bk = bk.filter(pl.col("recv_ms") <= hi)
    rows = []
    q_ahead = []
    by_b = bk.partition_by("slug", as_dict=True)
    by_p = pr.partition_by("slug", as_dict=True)
    for r in mk.filter(pl.col("slug").is_in([k[0] for k in by_b])).iter_rows(named=True):
        b = by_b[(r["slug"],)]
        p = by_p.get((r["slug"],))
        if b.height < 100 or p is None or r["up_won"] is None:
            continue
        ws, we = r["window_start"] * 1000, r["window_end"] * 1000
        b = b.filter(pl.col("recv_ms").is_between(ws, we))
        p = p.filter(pl.col("ts").is_between(ws, we))
        if b.height < 100:
            continue
        t = b["recv_ms"].to_numpy()
        bb, ba = b["best_bid"].to_numpy(), b["best_ask"].to_numpy()
        bsz, asz = b["bid_size"].to_numpy(), b["ask_size"].to_numpy()
        mid = (bb + ba) / 2
        end_ms = we - LATE_S * 1000
        ok_t = t < end_ms - CANCEL_MS
        if posture == "P1":
            wide = (ba - bb) >= 0.03 - EPS
            since = np.full(len(t), np.nan)
            start = np.nan
            for k in range(len(t)):
                if wide[k]:
                    if np.isnan(start):
                        start = t[k]
                    since[k] = t[k] - start
                else:
                    start = np.nan
            m3 = asof(t, mid, t - 3000)
            cond = wide & (since >= age_s * 1000) & (np.abs(mid - m3) <= 0.01 + EPS) & ok_t
            posts = np.nonzero(cond)[0]
            inside = True
        else:
            m03 = asof(t, mid, t - 300)
            jump = np.abs(mid - m03) >= 0.02 - EPS
            jt = t[jump]
            # first frame >= 2 s after each jump (10 s refractory between jumps)
            trig = []
            last = -(10**15)
            for x in jt:
                if x - last >= 10_000:
                    trig.append(x)
                    last = x
            posts_l = []
            for x in trig:
                k = np.searchsorted(t, x + 2000)
                if k < len(t) and ok_t[k]:
                    m1 = asof(t, mid, t[k] - 1000)[()]
                    if abs(mid[k] - m1) <= 0.005 + EPS:
                        posts_l.append(k)
            posts = np.array(posts_l, dtype=int)
            inside = False
        pts = p["ts"].to_numpy()
        ppx = p["price"].to_numpy()
        pq = p["qty"].to_numpy()
        y = float(r["up_won"])
        for side in (1, -1):
            for fm, P, Q in simulate(
                t, bb, ba, bsz, asz, pts, ppx, pq, posts, side, inside, end_ms
            ):
                m5 = asof(t, mid, fm + 5000)[()]
                m30 = asof(t, mid, fm + 30_000)[()]
                rows.append(
                    dict(
                        slug=r["slug"],
                        side=side,
                        P=P,
                        mo5=side * (m5 - P) * 100,
                        mo30=side * (m30 - P) * 100,
                        settle=side * (y - P) * 100,
                    )
                )
                q_ahead.append(Q)
        rows.append(
            dict(
                slug=r["slug"],
                side=0,
                P=np.nan,
                mo5=np.nan,
                mo30=np.nan,
                settle=np.nan,
                posts=len(posts),
            )
        )
    d = pl.DataFrame(rows)
    nwin = d.filter(pl.col("side") == 0).height
    f = d.filter(pl.col("side") != 0)
    out = dict(
        product=product,
        posture=posture,
        age_s=age_s,
        prints=prints,
        windows=nwin,
        fills=f.height,
        fills_per_window=round(f.height / max(nwin, 1), 2),
    )
    if f.height:
        g = f["slug"].to_numpy()
        for c in ("mo5", "mo30", "settle"):
            m, lo, hi, G = cluster_ci(f[c].to_numpy(), g)
            out[c] = [round(m, 2), round(lo, 2), round(hi, 2)]
        out["clusters"] = G
        if q_ahead:
            out["queue_ahead_p50"] = float(np.median(q_ahead))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prints", default="tns", choices=["tns", "stream"])
    ap.add_argument("--json")
    a = ap.parse_args()
    res = []
    for prod in PRODUCTS:
        for posture, age in (("P1", 3.0), ("P1", 0.0), ("P2", 0.0)):
            o = run(prod, a.prints, posture, age)
            res.append(o)
            print(json.dumps(o))
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(res, fh, indent=1)


if __name__ == "__main__":
    main()
