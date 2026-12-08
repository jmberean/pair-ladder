"""Round 8, Q2 part 2: what quotes saw in the seconds the composite would open and the median would not.

Walk-forward composite (P1 weights for Dec 7, P2 for Dec 8, proxy-fit, as in q2_composite.py) and the
live median, both run through the nowcaster on the recorded proxy prints. nowcast_ok is the live rule
(strategy/live/app.py: last three |e| < nowcast_resid_bp = 1.0 and s_e < s_e_max_bp = 0.5).

Seconds are in live time (between each run's first and last decision row). Classes:
  E  extra: composite nowcast_ok, median not;
  B  base:  neither ok;
  both ok:  for reference.
Uptime (decision rows with reason "nowcast off near 50c"): the composite would lift that block where it
is ok and the other gates pass (band on the row's mid or fair, two-sided book; the delta rule is not
logged and is left out, so this is an upper bound).
Shadow fills (touch|k0 and fair|k1, fair|k2, one contract) and recorded Up-book moves by class.

Run: uv run python scripts/round8_replays/q2_extra_seconds.py
"""

# ruff: noqa: E501  (research replay: long report strings)
from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import q2_composite as Q  # noqa: E402
import r8_common as C  # noqa: E402

from strategy.live import kpi  # noqa: E402

DAYS = ("2026-12-07", "2026-12-08")
BOOKS = C.ROOT / "data" / "us" / "btc-5m" / "books"
BAND = (0.20, 0.40)
RESID_OK, SE_OK = 1.0, 0.5


def live_spans() -> dict[str, tuple[float, float]]:
    spans: dict[str, list[float]] = {}
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"decisions_{d}.jsonl"):
            a = spans.setdefault(r["run"], [r["t"], r["t"]])
            a[0] = min(a[0], r["t"])
            a[1] = max(a[1], r["t"])
    return {k: (v[0], v[1]) for k, v in spans.items()}


def diff_ci(
    fs_a: list, fs_b: list, horizon: str, reps: int = 2000, seed: int = 3
) -> tuple[float, float, float]:
    """Qty-weighted mean markout difference (A minus B, cents) with a window bootstrap: each group's
    windows are resampled with replacement, the interval is the 2.5 and 97.5 percentiles."""
    rng = np.random.default_rng(seed)

    def windows(fs: list) -> dict:
        out: dict = defaultdict(lambda: [0.0, 0.0])
        for f in fs:
            m = f["marks"].get(horizon)
            if m is None:
                continue
            out[f["slug"]][0] += f["qty"] * m
            out[f["slug"]][1] += f["qty"]
        return out

    wa, wb = windows(fs_a), windows(fs_b)
    if not wa or not wb:
        return float("nan"), float("nan"), float("nan")
    ka, kb = list(wa), list(wb)
    A = np.array([wa[k] for k in ka])
    B = np.array([wb[k] for k in kb])

    def est(M: np.ndarray) -> float:
        return M[:, 0].sum() / M[:, 1].sum()

    point = est(A) - est(B)
    draws = []
    for _ in range(reps):
        a = A[rng.integers(0, len(A), len(A))]
        b = B[rng.integers(0, len(B), len(B))]
        if a[:, 1].sum() > 0 and b[:, 1].sum() > 0:
            draws.append(est(a) - est(b))
    lo, hi = np.percentile(draws, [2.5, 97.5])
    return float(point), float(lo), float(hi)


def main() -> None:
    D = Q.per_second()
    sec, day, mids = D["sec"], D["day"], D["mids"]
    W = {
        1: Q.fit_proxy(D, (0,)),
        2: Q.fit_proxy(D, (0, 1)),
    }  # walk-forward: Dec7 uses Dec6eve, Dec8 uses Dec6eve+Dec7
    spot_c = np.full(sec.size, np.nan)
    for dd in (1, 2):
        m = day == dd
        spot_c[m] = Q.composite(mids[m], W[dd])
    prints = D["proxy"]
    res_med = C.replay(sec, prints, D["med"])
    res_c = C.replay(sec, prints, spot_c)

    def ok_of(res: dict) -> np.ndarray:
        se = res["s_e_bp"]
        w = res["worst3"]
        # nowcast_ok needs the last three |e| < 1 bp; worst3 is their max
        return (w < RESID_OK) & (se < SE_OK)

    ok_m = ok_of(res_med)
    ok_c = ok_of(res_c)
    spans = live_spans()
    live = np.zeros(sec.size, bool)
    for a, b in spans.values():
        live |= (sec >= a) & (sec <= b)
    fin = (
        np.isfinite(res_med["worst3"])
        & np.isfinite(res_c["worst3"])
        & np.isfinite(res_med["s_e_bp"])
        & np.isfinite(res_c["s_e_bp"])
    )
    live &= fin
    print(f"live seconds with both residuals: {live.sum()} in {len(spans)} runs")

    # validation: live logged s_e and nowcast_ok share vs replay median
    logged_se, logged_ok = [], []
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"decisions_{d}.jsonl"):
            if r.get("s_e_bp") is not None:
                logged_se.append(r["s_e_bp"])
            if r.get("nowcast_resid_bp") and r.get("s_e_bp") is not None:
                e_last = abs(r["nowcast_resid_bp"][-1])
                logged_ok.append(e_last < RESID_OK and r["s_e_bp"] < SE_OK)
    print(
        f"validation, live decision rows: s_e p50 {np.median(logged_se):.3f} (n {len(logged_se)}), "
        f"s_e<0.5 {100 * np.mean(np.array(logged_se) < SE_OK):.1f}% of rows"
    )
    rep_se = res_med["s_e_bp"][live]
    print(
        f"validation, replay median in live time: s_e p50 {np.nanmedian(rep_se):.3f}, "
        f"s_e<0.5 {100 * np.nanmean(rep_se < SE_OK):.1f}% of seconds"
    )

    cls = np.full(sec.size, "", dtype=object)
    cls[live & ok_c & ~ok_m] = "E extra"
    cls[live & ~ok_c & ~ok_m] = "B base"
    cls[live & ok_c & ok_m] = "both ok"
    cls[live & ~ok_c & ok_m] = "median ok only"
    for name in ("E extra", "B base", "both ok", "median ok only"):
        n = int(np.sum(cls == name))
        print(
            f"  {name:16s} seconds {n:6d} ({100 * n / max(int(live.sum()), 1):.1f}% of live seconds)"
        )
    print(
        "  composite vs median nowcast_ok agreement in live time: "
        f"{100 * np.mean(ok_c[live] == ok_m[live]):.1f}%"
    )

    # uptime: rows with reason nowcast off near 50c
    rows = []
    for d in DAYS:
        rows += C.read_jsonl(C.LIVE / f"decisions_{d}.jsonl")
    rows.sort(key=lambda r: r["t"])
    off_t = []
    for i, r in enumerate(rows):
        rs = r.get("reason") or ""
        if not rs.startswith("nowcast off near 50c"):
            continue
        dt = min(rows[i + 1]["t"] - r["t"], 5.0) if i + 1 < len(rows) else 0.0
        mid = None
        v = r.get("venue") or {}
        if v.get("bid") is not None and v.get("ask") is not None:
            mid = (v["bid"] + v["ask"]) / 2
        ref = mid if mid is not None else r.get("p_fair")
        band = ref is not None and BAND[0] <= round(abs(ref - 0.5), 9) <= BAND[1]
        two_sided = mid is not None
        off_t.append((r["t"], dt, band and two_sided, r["run"]))
    tot = sum(x[1] for x in off_t)
    band_t = sum(x[1] for x in off_t if x[2])
    # composite ok at those seconds
    ok_at = []
    for t, dt, bok, _run in off_t:
        if not bok:
            continue
        s = int(np.floor(t))
        i = np.searchsorted(sec, s)
        if i < sec.size and sec[i] == s and np.isfinite(res_c["worst3"][i]):
            ok_at.append((dt, bool(ok_c[i]), bool(ok_m[i])))
    ok_dt = sum(d for d, c, _ in ok_at if c)
    med_dt = sum(d for d, _, m in ok_at if m)
    gain = sum(d for d, c, m in ok_at if c and not m)
    print(
        f"\n[uptime] 'nowcast off near 50c' rows: {tot:.0f} s; with band and a two-sided book {band_t:.0f} s"
    )
    print(
        f"  of those seconds with a replay: composite nowcast_ok {ok_dt:.0f} s, median nowcast_ok {med_dt:.0f} s, "
        f"composite-only {gain:.0f} s (upper bound: delta rule not logged)"
    )
    live_s = float(live.sum())
    print(
        f"  composite-only seconds as a share of live time: {100 * gain / live_s:.2f}% (live seconds {live_s:.0f})"
    )

    # shadow fills by class at the fill second
    fills = []
    marks = defaultdict(dict)
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"shadow_{d}.jsonl"):
            if r.get("kind") == "mark":
                if kpi.mark_timely(
                    r["h"], r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s")
                ):
                    marks[r["id"]][str(r["h"])] = r["cents"]
            elif r.get("kind") == "shadow_fill":
                fills.append(r)
    per: dict[str, list] = defaultdict(list)
    for f in fills:
        s = int(np.floor(f["t"]))
        i = np.searchsorted(sec, s)
        if i >= sec.size or sec[i] != s or not live[i]:
            continue
        c = cls[i]
        key = f"{f['anchor']}|k{f['offset']}|size {float(f['size']):g}"
        if key not in ("touch|k0|size 1", "fair|k1|size 1", "fair|k2|size 1"):
            continue
        if f.get("blocked") not in ("quoting", "nowcast off near 50c, last 120 s"):
            continue
        f = {**f, "marks": marks.get(f["sid"], {})}
        per[(key, c)].append(f)
    print(
        "\n[shadow fills in live time, blocked tag quoting or nowcast off] markouts cents, + favourable,"
    )
    print("  cluster-t over windows")
    for key in ("touch|k0|size 1", "fair|k1|size 1", "fair|k2|size 1"):
        for c in ("E extra", "B base", "both ok", "median ok only"):
            fs = per.get((key, c), [])
            if not fs:
                print(f"  {key:16s} {c:15s} n 0")
                continue
            t = kpi.markout_table(fs, by=None, boot=0)
            print(
                f"  {key:16s} {c:15s} fills {len(fs):5d} windows {len({f['slug'] for f in fs}):3d}  "
                f"1 s {C.fmt_ci(t['1'])}  5 s {C.fmt_ci(t['5'])}"
            )

    for key in ("touch|k0|size 1", "fair|k1|size 1", "fair|k2|size 1"):
        for h in ("1", "5"):
            pt, lo, hi = diff_ci(per.get((key, "E extra"), []), per.get((key, "B base"), []), h)
            print(f"  {key:16s} horizon {h} s: extra minus base {pt:+.2f}c [{lo:+.2f}, {hi:+.2f}]")

    # recorded Up-book adverse moves per second by class
    files = sorted(BOOKS.glob("date=2026-12-0[78]/*.parquet"))
    bk = (
        pl.concat(
            [
                pl.read_parquet(f, columns=["recv_ms", "window_start", "best_bid", "best_ask"])
                for f in files
            ]
        )
        .filter(
            pl.col("best_bid").is_not_null()
            & pl.col("best_ask").is_not_null()
            & (pl.col("best_bid") < pl.col("best_ask"))
        )
        .with_columns(mid=(pl.col("best_bid") + pl.col("best_ask")) / 2)
        .sort(["window_start", "recv_ms"])
    )
    ws, rm, mid = bk["window_start"].to_numpy(), bk["recv_ms"].to_numpy(), bk["mid"].to_numpy()

    def mid_at(win: int, s: int) -> float:
        lo, hi = np.searchsorted(ws, win, "left"), np.searchsorted(ws, win, "right")
        if lo == hi:
            return np.nan
        k = int(np.searchsorted(rm[lo:hi], s * 1000, side="right")) - 1
        if k < 0 or s * 1000 - rm[lo + k] > 2000:
            return np.nan
        return float(mid[lo + k])

    print(
        "\n[recorded Up book] share of seconds with a >= 1c move in 5 s, by class (cluster-t over windows)"
    )
    for c in ("E extra", "B base", "both ok"):
        ss = np.where(cls == c)[0]
        vals_d, vals_u, sl = [], [], []
        for i in ss:
            s = int(sec[i])
            win = (s // 300) * 300
            m0, m5 = mid_at(win, s), mid_at(win, s + 5)
            if not (np.isfinite(m0) and np.isfinite(m5)):
                continue
            sl.append(s)
            vals_d.append(float(m5 - m0 <= -0.0099))
            vals_u.append(float(m5 - m0 >= 0.0099))
        if not sl:
            print(f"  {c}: no book coverage")
            continue
        sa = np.array(sl)
        rd = C.cluster_rate(np.array(vals_d), sa)
        ru = C.cluster_rate(np.array(vals_u), sa)
        print(
            f"  {c:9s} secs {len(sl):6d}: down {100 * rd['value']:.1f}% [{100 * rd['lo']:.1f}, {100 * rd['hi']:.1f}]  "
            f"up {100 * ru['value']:.1f}% [{100 * ru['lo']:.1f}, {100 * ru['hi']:.1f}]"
        )


if __name__ == "__main__":
    main()
