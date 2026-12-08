"""Round 8, Q2: weighted nowcast spot composite versus the live median (read-only replay).

Spot variants. The live spot is the median of fresh venue mids (the recorded `nowcast` column,
checked against the mids). The composite is a non-negative weighted mean of the seven venue mids,
weights renormalised over the venues present at each second (a stale venue drops out).

Weights are NNLS, normalised to sum 1, fit in one of two targets:
  P (proxy):  1 s relative increments of the recorded proxy prints (scripts/audit_r8/
              w3_c_nowcast_composite.py's target);
  R (real):   60 s increments of the official settlement statistic, I(t) - I(t - 60) = 60 *
              (Off(t) - Off(t-1)), against 60 s mid changes.
Walk-forward by day: a fit on the earlier day(s) is tested on the next day.

Tests.
  (a) Live-equivalent gate: the nowcaster (model/nowcast.py) on the recorded proxy prints, with the
      live quantities: s_e, the share with s_e < 0.5, and |e| over the last three prints (K3).
  (b) Real index at 60 s: the official series is the 60-print average of BRTI prints, not an instant
      print, so it cannot drive the 1 s nowcast. Its 60 s change is an exact real-index change, and
      each spot variant's 60 s change is scored against it (beta fixed at 1, error in bp of price).

Validation first: the proxy's own 60-print mean against the official series.
Clusters: 5-minute windows (cluster-t, G - 1 df), as in census.stats.

Run: uv run python scripts/round8_replays/q2_composite.py [--cache-dir DIR] [--boot N]
"""

# ruff: noqa: E501  (research replay: long report strings)
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np
import polars as pl
from scipy.optimize import nnls

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r8_common as C  # noqa: E402

URL = "https://gateway.polymarket.us/v1/asset-prices/history"
SCRATCH = Path("/private/tmp/claude-501/s/983098007491/scratchpad/round8_cache/asset_prices/btc")
D6_EVE_END = 1796601600  # Dec 7 00:00 UTC
D7_END = 1796688000  # Dec 8 00:00 UTC
EXCH_SHORT = ("Coinbase", "Kraken", "Bitstamp", "Gemini", "Crypto.com", "Bullish", "LMAX")


# ---- official index ----------------------------------------------------------------------------
def official_series(cache_dir: Path) -> np.ndarray:
    """Official 1 s series over [T_LO, T_HI] (nan where missing). The project cache is read first;
    hours it lacks are fetched once (1.1 s apart) and written to cache_dir, outside the project."""
    import httpx

    n = C.T_HI - C.T_LO + 1
    out = np.full(n, np.nan)
    cache_dir.mkdir(parents=True, exist_ok=True)
    project = C.ROOT / "data" / "us" / "asset_prices" / "btc"
    fetched = 0
    with httpx.Client(timeout=20, headers={"User-Agent": "client/1.0"}) as client:
        for h0 in range(C.T_LO // 3600 * 3600, C.T_HI + 1, 3600):
            df = None
            for p in (project / f"{h0}.parquet", cache_dir / f"{h0}.parquet"):
                if p.exists():
                    df = pl.read_parquet(p)
                    break
            if df is None:
                r = None
                for attempt in range(3):
                    r = client.get(
                        URL,
                        params={
                            "assets": "crypto:btc",
                            "bucket": "ASSET_PRICE_BUCKET_1S",
                            "from": str(h0),
                            "to": str(h0 + 3599),
                        },
                    )
                    if r.status_code == 200:
                        break
                    time.sleep(2 * (attempt + 1))
                r.raise_for_status()
                rows = [
                    (int(c["timestamp"]), float(c["close"]), int(c.get("tickCount", 0)))
                    for s in r.json().get("series", [])
                    for c in s.get("candles", [])
                ]
                df = pl.DataFrame(rows, schema=["t", "close", "ticks"], orient="row")
                df.write_parquet(cache_dir / f"{h0}.parquet")
                fetched += 1
                time.sleep(1.1)
            t = df["t"].to_numpy()
            v = df["close"].to_numpy()
            ok = (t >= C.T_LO) & (t <= C.T_HI)
            out[t[ok] - C.T_LO] = v[ok]
    print(f"official series: {np.isfinite(out).sum()} of {n} seconds; hourly calls made {fetched}")
    return out


# ---- per-second arrays -------------------------------------------------------------------------
def per_second() -> dict:
    sec = np.arange(C.T_LO, C.T_HI + 1, dtype=np.int64)
    p = C.load_proxy()
    pmap = dict(zip((p["calc_ms"] // 1000).to_numpy(), p["value"].to_numpy(), strict=True))
    proxy = np.array([pmap.get(int(s), np.nan) for s in sec])
    nc = C.load_nowcast()
    cms = nc["calc_ms"].to_numpy()
    j = np.searchsorted(cms, sec * 1000, side="right") - 1
    ok = j >= 0
    fresh = np.zeros(sec.size, bool)
    fresh[ok] = (sec[ok] * 1000 - cms[j[ok]]) <= C.NOWCAST_MAX_AGE_S * 1000
    mids = np.full((sec.size, len(C.EXCH)), np.nan)
    mids[fresh] = C.mids_matrix(nc)[j[fresh]]
    med = np.full(sec.size, np.nan)
    med[fresh] = nc["nowcast"].to_numpy()[j[fresh]]
    day = np.where(sec < D6_EVE_END, 0, np.where(sec < D7_END, 1, 2))
    return {"sec": sec, "proxy": proxy, "mids": mids, "med": med, "day": day}


# ---- weights -----------------------------------------------------------------------------------
def nnls_norm(X: np.ndarray, y: np.ndarray) -> np.ndarray:
    w, _ = nnls(X, y)
    return w / w.sum() if w.sum() > 0 else np.full(X.shape[1], 1 / X.shape[1])


def fit_proxy(D: dict, days: tuple[int, ...], rows: np.ndarray | None = None) -> np.ndarray:
    """P target: NNLS on 1 s relative increments; all seven venues at t and t-1."""
    m = np.isin(D["day"], days) if rows is None else rows
    mm = D["mids"]
    idx = D["proxy"]
    sel = m.copy()
    sel[1:] &= m[:-1] | m[1:]  # keep the previous second for the increment
    ok = np.all(np.isfinite(mm), axis=1) & np.isfinite(idx)
    ok = ok[1:] & ok[:-1] & m[1:]
    dI = (idx[1:] - idx[:-1]) / idx[:-1]
    dM = (mm[1:] - mm[:-1]) / idx[:-1, None]
    return nnls_norm(dM[ok], dI[ok]) if np.any(ok) else np.full(7, 1 / 7)


def fit_real60(D: dict, days: tuple[int, ...], rows: np.ndarray | None = None) -> np.ndarray:
    """R target: NNLS on 60 s changes: I60(t) = 60 (Off(t) - Off(t-1)) against mid changes over 60 s."""
    m = np.isin(D["day"], days) if rows is None else rows
    off, mm = D["official"], D["mids"]
    n = off.size
    t = np.arange(60, n)
    I60 = 60 * (off[t] - off[t - 1])
    dM = mm[t] - mm[t - 60]
    ok = (
        m[t]
        & np.isfinite(I60)
        & np.all(np.isfinite(mm[t]), axis=1)
        & np.all(np.isfinite(mm[t - 60]), axis=1)
    )
    X = dM[ok] / off[t][ok, None]
    y = I60[ok] / off[t][ok]
    return nnls_norm(X, y)


def composite(mids: np.ndarray, w: np.ndarray) -> np.ndarray:
    ok = np.isfinite(mids)
    num = np.where(ok, mids, 0.0) @ w
    den = ok.astype(float) @ w
    out = np.full(mids.shape[0], np.nan)
    good = den > 0
    out[good] = num[good] / den[good]
    return out


def median_of(mids: np.ndarray, drop: int | None = None) -> np.ndarray:
    m = mids.copy()
    if drop is not None:
        m[:, drop] = np.nan
    with np.errstate(all="ignore"):
        return np.nanmedian(m, axis=1)


# ---- metrics -----------------------------------------------------------------------------------
def gate_metrics(sec: np.ndarray, spot: np.ndarray, prints: np.ndarray, mask: np.ndarray) -> dict:
    r = C.replay(sec, prints, spot)
    se, w = r["s_e_bp"], r["worst3"]
    ok = mask & np.isfinite(w) & np.isfinite(se)
    out = {"n": int(ok.sum())}
    if out["n"] == 0:
        return out
    out["se_p50"] = float(np.median(se[ok]))
    out["gate"] = C.cluster_rate((se < 0.5).astype(float), sec, ok)
    out["w2"] = C.cluster_rate((w > 2.0).astype(float), sec, ok)
    out["w25"] = C.cluster_rate((w > 2.5).astype(float), sec, ok)
    return out


def fmt_gate(label: str, m: dict) -> str:
    if "gate" not in m:
        return f"    {label:22s} no residuals"
    g, w2, w25 = m["gate"], m["w2"], m["w25"]
    return (
        f"    {label:22s} n {m['n']:6d}  s_e p50 {m['se_p50']:.3f}  s_e<0.5 {100 * g['value']:5.1f}% "
        f"[{100 * g['lo']:.1f}, {100 * g['hi']:.1f}]  |e|>2.0 {100 * w2['value']:5.2f}% "
        f"[{100 * w2['lo']:.2f}, {100 * w2['hi']:.2f}]  >2.5 {100 * w25['value']:5.2f}%"
    )


def track60(D: dict, spot: np.ndarray) -> np.ndarray:
    """60 s error in bp of price, full length: (I60 - (S(t) - S(t-60))) / I, I60 from the official series.
    nan where a value is missing."""
    off = D["official"]
    n = off.size
    e = np.full(n, np.nan)
    t = np.arange(60, n)
    I60 = 60 * (off[t] - off[t - 1])
    e[t] = (I60 - (spot[t] - spot[t - 60])) / off[t] * 1e4
    return e


def track_summary(
    label: str, e: np.ndarray, sec: np.ndarray, ref_sq: np.ndarray | None, mask: np.ndarray
) -> str:
    ok = mask & np.isfinite(e)
    if ok.sum() < 10:
        return f"    {label:24s} too few seconds"
    ee = e[ok]
    ss = sec[ok]
    sq = ee * ee
    m = C.cluster_mean(sq, ss)
    rmse = np.sqrt(m["value"])
    out = (
        f"    {label:24s} n {ee.size:6d}  60 s RMSE {rmse:.3f} bp (mean e^2 "
        f"[{m['lo']:.3f}, {m['hi']:.3f}])  |e|>2 bp {100 * np.mean(np.abs(ee) > 2):.2f}%"
    )
    if ref_sq is not None:
        d = sq - ref_sq[ok]
        dm = C.cluster_mean(d, ss)
        out += f"  | e^2 minus median: {dm['value']:+.3f} [{dm['lo']:+.3f}, {dm['hi']:+.3f}]"
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache-dir", type=Path, default=SCRATCH)
    ap.add_argument("--boot", type=int, default=60)
    args = ap.parse_args()
    D = per_second()
    D["official"] = official_series(args.cache_dir)
    sec, day, off = D["sec"], D["day"], D["official"]
    mids = D["mids"]

    both = np.isfinite(D["med"]) & np.all(np.isfinite(mids), axis=1)
    print(
        f"median check: max |nowcast column - median of mids| "
        f"{np.max(np.abs(np.nanmedian(mids[both], axis=1) - D['med'][both])):.1e}"
    )
    po = np.isfinite(D["proxy"]) & np.isfinite(off)
    # proxy 60-print mean against the official 60-print average, both need 60 prints
    cs = np.concatenate([[0.0], np.cumsum(np.where(np.isfinite(D["proxy"]), D["proxy"], 0.0))])
    cn = np.concatenate([[0], np.cumsum(np.isfinite(D["proxy"]).astype(int))])
    t = np.arange(59, sec.size)
    full = (cn[t + 1] - cn[t - 59]) == 60
    m60 = np.full(sec.size, np.nan)
    m60[t[full]] = (cs[t[full] + 1] - cs[t[full] - 59]) / 60
    ok60 = np.isfinite(m60) & np.isfinite(off)
    d60 = (m60[ok60] - off[ok60]) / off[ok60] * 1e4
    print(
        f"validation: proxy 60-print mean vs official 60-print average: n {ok60.sum()}, "
        f"median |diff| {np.median(np.abs(d60)):.3f} bp, sd {d60.std():.3f} bp, mean {d60.mean():+.3f} bp"
    )
    _ = po

    # weights
    W = {
        "P1 (fit Dec6eve)": fit_proxy(D, (0,)),
        "P2 (fit Dec6eve+Dec7)": fit_proxy(D, (0, 1)),
        "P5 (fit Dec7)": fit_proxy(D, (1,)),
        "P4 (fit Dec8)": fit_proxy(D, (2,)),
        "R1 (fit Dec6eve)": fit_real60(D, (0,)),
        "R2 (fit Dec6eve+Dec7)": fit_real60(D, (0, 1)),
        "R5 (fit Dec7)": fit_real60(D, (1,)),
        "R4 (fit Dec8)": fit_real60(D, (2,)),
    }
    print("\n[weights] Coinbase Kraken Bitstamp Gemini Crypto.com Bullish LMAX")
    for k, w in W.items():
        print(f"  {k:24s} " + " ".join(f"{x:.3f}" for x in w))
    rng = np.random.default_rng(1)
    for target, fitter in (("P", fit_proxy), ("R", fit_real60)):
        for day_i, name in ((1, "Dec7"), (2, "Dec8")):
            rows_day = np.where(day == day_i)[0]
            blocks = np.unique(sec[rows_day] // 600)
            reps = []
            for _ in range(args.boot):
                pick = rng.choice(blocks, size=blocks.size, replace=True)
                mm = np.zeros(sec.size, bool)
                for b in pick:
                    mm[np.searchsorted(sec, b * 600) : np.searchsorted(sec, (b + 1) * 600)] = True
                mm &= day == day_i
                reps.append(fitter(D, (day_i,), rows=mm))
            reps = np.array(reps)
            lo, hi = np.percentile(reps, 2.5, axis=0), np.percentile(reps, 97.5, axis=0)
            med_w = np.median(reps, axis=0)
            print(
                f"  {target} bootstrap fit {name} ({args.boot} reps, 10-min blocks): "
                + " ".join(
                    f"{a:.2f}[{b:.2f},{c:.2f}]" for a, b, c in zip(med_w, lo, hi, strict=True)
                )
            )

    splits = [
        ("test Dec7", 1, "P1 (fit Dec6eve)", "R1 (fit Dec6eve)"),
        ("test Dec8", 2, "P2 (fit Dec6eve+Dec7)", "R2 (fit Dec6eve+Dec7)"),
        ("test Dec7, reverse", 1, "P4 (fit Dec8)", "R4 (fit Dec8)"),
        ("test Dec8, reverse", 2, "P5 (fit Dec7)", "R5 (fit Dec7)"),
    ]
    print("\n== (a) live-equivalent gate: proxy prints, walk-forward weights")
    for label, td, pk, _ in splits:
        tm = day == td
        print(f"  {label} [{pk}]")
        spot_c = composite(mids, W[pk])
        print(fmt_gate("median (live)", gate_metrics(sec, D["med"], D["proxy"], tm & po)))
        print(fmt_gate("composite", gate_metrics(sec, spot_c, D["proxy"], tm & po)))

    print("\n== (b) real index, 60 s change: median vs composite (walk-forward), beta 1")
    for label, td, pk, rk in splits:
        tm = day == td
        e_med = track60(D, D["med"])
        e_p = track60(D, composite(mids, W[pk]))
        e_r = track60(D, composite(mids, W[rk]))
        common = tm & np.isfinite(e_med) & np.isfinite(e_p) & np.isfinite(e_r)
        ref = e_med * e_med
        print(f"  {label} (common seconds {int(common.sum())})")
        print(track_summary("median (live)", e_med, sec, None, common))
        print(track_summary(f"composite P ({pk[:2]})", e_p, sec, ref, common))
        print(track_summary(f"composite R ({rk[:2]})", e_r, sec, ref, common))

    # drop one venue, F2 (P2 and R2) weights, test Dec8
    print(
        "\n== drop one venue (weights P2 and R2, test Dec8): gate on proxy prints, 60 s real-index RMSE"
    )
    tm = day == 2
    base_c = composite(mids, W["P2 (fit Dec6eve+Dec7)"])
    print(fmt_gate("baseline composite", gate_metrics(sec, base_c, D["proxy"], tm & po)))
    print(fmt_gate("baseline median", gate_metrics(sec, D["med"], D["proxy"], tm & po)))
    e_base = track60(D, composite(mids, W["R2 (fit Dec6eve+Dec7)"]))
    e_med_base = track60(D, D["med"])
    cm = tm & np.isfinite(e_base) & np.isfinite(e_med_base)
    print(track_summary("baseline composite R2", e_base, sec, e_med_base * e_med_base, cm))
    for k, name in enumerate(EXCH_SHORT):
        mm = mids.copy()
        mm[:, k] = np.nan
        wp = W["P2 (fit Dec6eve+Dec7)"].copy()
        wp[k] = 0.0
        wp = wp / wp.sum()
        wr = W["R2 (fit Dec6eve+Dec7)"].copy()
        wr[k] = 0.0
        wr = wr / wr.sum() if wr.sum() > 0 else wr
        print(
            f"  dropping {name} (P2 weight {W['P2 (fit Dec6eve+Dec7)'][k]:.2f}, R2 weight "
            f"{W['R2 (fit Dec6eve+Dec7)'][k]:.2f})"
        )
        print(fmt_gate("composite", gate_metrics(sec, composite(mm, wp), D["proxy"], tm & po)))
        print(fmt_gate("median", gate_metrics(sec, median_of(mids, drop=k), D["proxy"], tm & po)))
        e_k = track60(D, composite(mm, wr))
        e_mk = track60(D, median_of(mids, drop=k))
        ck = tm & np.isfinite(e_k) & np.isfinite(e_mk)
        print(track_summary("composite R2, dropped (60 s)", e_k, sec, e_mk * e_mk, ck))

    # frozen venue, 60 s episodes (proxy prints): low power, reported as is
    print("\n== frozen venue, 60 s episodes on Dec8 (100 starts; gate on proxy prints; low power)")
    rng2 = np.random.default_rng(7)
    cand = np.where(tm & po)[0]
    cand = cand[cand < sec.size - 61]
    starts = rng2.choice(cand, size=100, replace=False)
    for k, name in enumerate(EXCH_SHORT):
        mm = mids.copy()
        epi = np.zeros(sec.size, bool)
        for s0 in starts:
            v = mm[s0, k]
            if not np.isfinite(v):
                continue
            mm[s0 : s0 + 60, k] = v
            epi[s0 : s0 + 60] = True
        m_epi = epi & tm & po
        mc = gate_metrics(sec, composite(mm, W["P2 (fit Dec6eve+Dec7)"]), D["proxy"], m_epi)
        md = gate_metrics(sec, median_of(mm), D["proxy"], m_epi)
        if "w2" not in mc or "w2" not in md:
            print(f"  frozen {name}: no residuals")
            continue
        cc, cm = mc["w2"], md["w2"]
        print(
            f"  frozen {name:11s} (P2 weight {W['P2 (fit Dec6eve+Dec7)'][k]:.2f}): |e|>2.0 composite "
            f"{100 * cc['value']:5.1f}% [{100 * cc['lo']:.1f}, {100 * cc['hi']:.1f}] vs median "
            f"{100 * cm['value']:5.1f}% [{100 * cm['lo']:.1f}, {100 * cm['hi']:.1f}]  (n secs {mc['n']})"
        )


if __name__ == "__main__":
    main()
