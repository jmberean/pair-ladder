"""Round 8, Q1: K3 nowcast kill switch at 2.5 bp instead of 2.0 bp (read-only replay).

Residual series. The live nowcaster's residual for each print is logged in decision rows
(`nowcast_resid_bp`, last print only). Consecutive distinct values are successive prints, so the
live series is rebuilt from the decision rows. K3 is a pure function of the last three residuals
(strategy/live/app.py:_kill_switches), so the 2.5 bp what-if is exact on this series. The rebuilt
trips reproduce the logged K3 trips (validation below). The replay of the recorded books is not
used for the live what-if: it reproduces the residual with mean |diff| 0.19 bp and under-states the
tail at trip times.

Each observation holds until the next one (capped at 1.5 s). Shadow and real fills are scored at
the K3 state in force at their fill time. Clusters are 5-minute windows (census.stats t, G - 1 df).
Venue dropout and staleness are read from the recorded spot (brti_nowcast_ws venue count) and the
proxy's per-venue ages (brti_proxy_ws), for live time only.

Run: uv run python scripts/round8_replays/q1_k3_2p5.py
"""

# ruff: noqa: E501  (research replay: long report strings)
from __future__ import annotations

import glob
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import r8_common as C  # noqa: E402

from strategy.live import kpi  # noqa: E402

DAYS = ("2026-12-07", "2026-12-08")
HOLD_CAP_S = 1.5
LIMITS = (2.0, 2.5, 3.0)
BOOKS = C.ROOT / "data" / "us" / "btc-5m" / "books"
RUN_DIR = C.ROOT / "data" / "live_us" / "runs" / "live"


# ---- residual series -------------------------------------------------------------------------
def build_obs() -> dict[str, dict[str, np.ndarray]]:
    rows = []
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"decisions_{d}.jsonl"):
            if r.get("nowcast_resid_bp"):
                rows.append((r["t"], r["run"], r["nowcast_resid_bp"][-1]))
    rows.sort()
    seq: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    last: dict[str, float] = {}
    for t, run, v in rows:
        if last.get(run) == v:
            continue
        last[run] = v
        seq[run][0].append(t)
        seq[run][1].append(v)
    return {r: {"t": np.array(t), "e": np.array(e)} for r, (t, e) in seq.items()}


def worst3(e: np.ndarray) -> np.ndarray:
    a = np.abs(e)
    return np.array([a[max(0, i - 2) : i + 1].max() for i in range(a.size)])


def hold_weights(t: np.ndarray) -> np.ndarray:
    return np.minimum(np.diff(t, append=t[-1]), HOLD_CAP_S)


def episodes(mask: np.ndarray) -> list[tuple[int, int]]:
    out, i = [], 0
    while i < mask.size:
        if mask[i]:
            j = i
            while j + 1 < mask.size and mask[j + 1]:
                j += 1
            out.append((i, j))
            i = j + 1
        else:
            i += 1
    return out


def logged_k3_trips() -> dict[str, list[tuple[float, float]]]:
    ev: dict[str, list] = defaultdict(list)
    for d in DAYS:
        for x in C.read_jsonl(C.LIVE / f"events_{d}.jsonl"):
            if x.get("kind") == "kill_switch" and x.get("name") == "k3_nowcast":
                ev[x["run"]].append((x["t"], x["state"]))
    out = {}
    for run, xs in ev.items():
        xs.sort()
        trips, on = [], None
        for t, st in xs:
            if st == "tripped" and on is None:
                on = t
            elif st == "cleared" and on is not None:
                trips.append((on, t))
                on = None
        out[run] = trips
    return out


def live_s_by_run() -> dict[str, float]:
    out = {}
    for p in sorted(RUN_DIR.iterdir()):
        f = p / "report.json"
        if f.exists():
            out[p.name] = float(json.loads(f.read_text(encoding="utf-8")).get("live_s", 0.0))
    return out


# ---- venue state in live time -----------------------------------------------------------------
def venue_state(obs: dict) -> dict[str, dict]:
    """Per run: venues present in the recorded spot and the max venue age in the proxy, per second."""
    nc = C.load_nowcast()
    cms = nc["calc_ms"].to_numpy()
    present = np.isfinite(C.mids_matrix(nc)).sum(axis=1)
    px = pl.concat(
        [
            pl.read_parquet(f, columns=["calc_ms"] + [f"{e}_age_ms" for e in C.EXCH])
            for f in sorted(glob.glob(str(C.IDX / "brti_proxy_ws" / "date=*" / "*.parquet")))
        ]
    )
    px = px.filter(pl.col("calc_ms") % 1000 == 0).unique("calc_ms").sort("calc_ms")
    age = px.select(
        [pl.max_horizontal([pl.col(f"{e}_age_ms") for e in C.EXCH]).alias("age")]
    ).to_series()
    pms = px["calc_ms"].to_numpy()
    page = age.to_numpy().astype(float)
    out = {}
    for run, o in obs.items():
        t = o["t"]
        ts = (t * 1000).astype(np.int64)
        j = np.searchsorted(cms, ts, side="right") - 1
        n_v = np.where(j >= 0, present[np.clip(j, 0, None)], -1)
        k = np.searchsorted(pms, (np.floor(t) * 1000).astype(np.int64))
        k = np.clip(k, 0, pms.size - 1)
        ok = pms[k] == (np.floor(t) * 1000).astype(np.int64)
        a = np.where(ok, page[k], np.nan)
        out[run] = {"venues": n_v, "age_ms": a}
    return out


# ---- K3 what-if -------------------------------------------------------------------------------
def k3_whatif(obs: dict) -> dict:
    tot = {L: 0.0 for L in LIMITS}
    only20 = 0.0
    tot_t = 0.0
    only20_idx: dict[str, np.ndarray] = {}
    for run, o in obs.items():
        w = worst3(o["e"])
        wt = hold_weights(o["t"])
        tot_t += float(wt.sum())
        h = {L: w > L for L in LIMITS}
        for L in LIMITS:
            tot[L] += float((wt * h[L]).sum())
        m = h[2.0] & ~h[2.5]
        only20 += float((wt * m).sum())
        only20_idx[run] = m
    return {"tot": tot, "obs_t": tot_t, "only20": only20, "only20_idx": only20_idx}


def state_at(o: dict, w: np.ndarray, t: float) -> int | None:
    i = int(np.searchsorted(o["t"], t, side="right")) - 1
    if i < 0 or t - o["t"][i] > HOLD_CAP_S:
        return None
    return i


def shadow_rows() -> tuple[list[dict], dict[str, dict[str, float]]]:
    fills, marks = [], defaultdict(dict)
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"shadow_{d}.jsonl"):
            if r.get("kind") == "mark":
                if kpi.mark_timely(
                    r["h"], r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s")
                ):
                    marks[r["id"]][str(r["h"])] = r["cents"]
            elif r.get("kind") == "shadow_fill":
                fills.append(r)
    for f in fills:
        f["marks"] = marks.get(f["sid"], {})
    return fills, marks


def real_fill_marks() -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = defaultdict(dict)
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"events_{d}.jsonl"):
            if r.get("kind") == "markout" and r.get("at_h") and (r.get("mid_age_s") or 0) <= 1.0:
                out[r["fid"]][str(r["horizon"])] = r["cents"]
    return out


def decision_tags() -> dict[str, tuple[np.ndarray, list[dict]]]:
    rows: dict[str, list] = defaultdict(list)
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"decisions_{d}.jsonl"):
            rows[r["run"]].append(r)
    out = {}
    for run, rs in rows.items():
        rs.sort(key=lambda r: r["t"])
        out[run] = (np.array([r["t"] for r in rs]), rs)
    return out


def quotable_gain(obs: dict, obs_w: dict, tags: dict, live_s: dict) -> None:
    """Uptime gain from 2.5 bp: 2.0-only time, split by the state of the nearest non-halted decision row
    (within 5 s, same run). Window-clustered interval on the share of live time."""
    lt = sum(live_s.values())
    rows_cl, rows_num, rows_den = [], [], []
    tot_only = tot_quot = 0.0
    for run, o in obs.items():
        w = obs_w[run]
        wt = hold_weights(o["t"])
        tt, rs = tags.get(run, (np.array([]), []))
        for i in range(o["t"].size):
            only = w[i] > 2.0 and not w[i] > 2.5
            quot = 0.0
            if only and tt.size:
                j = int(np.searchsorted(tt, o["t"][i]))
                cand = [
                    k
                    for k in range(max(0, j - 6), min(tt.size, j + 6))
                    if not rs[k].get("halt") and abs(tt[k] - o["t"][i]) <= 5
                ]
                if cand:
                    k = min(cand, key=lambda k: abs(tt[k] - o["t"][i]))
                    quot = 1.0 if rs[k].get("quoting") or rs[k].get("key") == "quoting" else 0.0
            ow = float(wt[i])
            tot_only += ow * float(only)
            tot_quot += ow * quot
            rows_cl.append(int(o["t"][i]) // 300)
            rows_num.append(ow * quot)
            rows_den.append(ow)
    ratio = C._ratio(np.array(rows_num), np.array(rows_den), np.array(rows_cl))
    print(
        "\n[uptime gain] 2.0-only time that other gates would allow (nearest non-halted state = quoting)"
    )
    print(
        f"  2.0-only time {tot_only:.1f} s = {100 * tot_only / lt:.2f}% of live time; "
        f"quotable {tot_quot:.1f} s = {100 * tot_quot / max(tot_only, 1e-9):.1f}% of it"
    )
    print(
        f"  quotable share of live time {100 * ratio['value']:.2f}% "
        f"[{100 * ratio['lo']:.2f}, {100 * ratio['hi']:.2f}] over {ratio['windows']} windows"
    )


# ---- report -----------------------------------------------------------------------------------
def main() -> None:
    obs = build_obs()
    logged = logged_k3_trips()
    live_s = live_s_by_run()
    lt = sum(live_s.values())
    print(f"runs with residual observations: {len(obs)}; live time {lt:.0f} s (report.json live_s)")

    # validation
    n_log = n_rec = n_match = 0
    for run, o in obs.items():
        w = worst3(o["e"])
        h = w > 2.0
        starts = [o["t"][i] for i in range(h.size) if h[i] and (i == 0 or not h[i - 1])]
        lg = [a for a, _ in logged.get(run, [])]
        n_log += len(lg)
        n_rec += len(starts)
        n_match += sum(1 for a in lg if any(abs(b - a) <= 1.5 for b in starts))
    print(
        f"[validation] logged K3 trips at 2.0 bp {n_log}; rebuilt {n_rec}; logged trips matched "
        f"by a rebuilt trip within 1.5 s {n_match}/{n_log}"
    )

    wi = k3_whatif(obs)
    print("\n[K3 what-if] halted time on the rebuilt series (each observation held <= 1.5 s)")
    for L in LIMITS:
        print(
            f"  limit {L:.1f} bp: {wi['tot'][L]:7.1f} s = {100 * wi['tot'][L] / lt:5.2f}% of live time"
        )
    print(
        f"  halted at 2.0 but not at 2.5: {wi['only20']:.1f} s = {100 * wi['only20'] / lt:.2f}% of live time"
        f" ({100 * wi['only20'] / wi['tot'][2.0]:.1f}% of the 2.0 halt time)"
    )

    # episodes at 2.0 bp and venue state
    vs = venue_state(obs)
    print("\n[episodes] K3 halt episodes at 2.0 bp (rebuilt), classified by recorded venue state")
    rows = []
    for run, o in obs.items():
        w = worst3(o["e"])
        wt = hold_weights(o["t"])
        v = vs[run]
        for i0, i1 in episodes(w > 2.0):
            seg = slice(max(0, i0 - 2), min(o["t"].size, i1 + 3))
            vmin = (
                int(np.min(v["venues"][seg][v["venues"][seg] >= 0]))
                if np.any(v["venues"][seg] >= 0)
                else -1
            )
            amax = (
                float(np.nanmax(v["age_ms"][seg]))
                if np.any(np.isfinite(v["age_ms"][seg]))
                else np.nan
            )
            rows.append(
                {
                    "run": run,
                    "t": float(o["t"][i0]),
                    "max": float(w[i0 : i1 + 1].max()),
                    "dur": float(wt[i0 : i1 + 1].sum()),
                    "vmin": vmin,
                    "age": amax,
                }
            )
    mx = np.array([r["max"] for r in rows])
    print(
        f"  episodes {len(rows)}; peak |e| per episode p50 {np.median(mx):.2f}, p90 {np.percentile(mx, 90):.2f} bp"
    )
    print(
        f"  peak <= 2.5 bp (2.5 would not have halted): {int((mx <= 2.5).sum())} of {len(rows)} "
        f"({100 * (mx <= 2.5).mean():.1f}%), halt time {sum(r['dur'] for r in rows if r['max'] <= 2.5):.1f} s"
    )
    print(f"  peak > 3.0 bp: {int((mx > 3.0).sum())}")
    for name, cond in (
        ("venue dropout (fewer than 7 venues in recorded spot)", lambda r: 0 <= r["vmin"] < 7),
        ("stale venue (proxy age > 1000 ms)", lambda r: np.isfinite(r["age"]) and r["age"] > 1000),
        (
            "neither (7 venues, fresh)",
            lambda r: (r["vmin"] == 7 or r["vmin"] < 0)
            and not (np.isfinite(r["age"]) and r["age"] > 1000),
        ),
    ):
        sub = [r for r in rows if cond(r)]
        if not sub:
            print(f"  {name}: 0 episodes")
            continue
        m = np.array([r["max"] for r in sub])
        print(
            f"  {name}: {len(sub)} episodes, peak p50 {np.median(m):.2f} bp, "
            f"peak in (2.0, 2.5] {int(((m > 2.0) & (m <= 2.5)).sum())}, peak > 2.5 {int((m > 2.5).sum())}"
        )
    print("  peak > 2.5 bp episodes that are dropouts or stale (caught by 2.5 too):")
    for r in rows:
        if r["max"] > 2.5 and (0 <= r["vmin"] < 7 or (np.isfinite(r["age"]) and r["age"] > 1000)):
            print(
                f"    {r['run']} at {r['t']:.0f}: peak {r['max']:.2f} bp, venues {r['vmin']}, max age {r['age']:.0f} ms, {r['dur']:.1f} s"
            )
    print("  dropout or stale episodes with a peak in (2.0, 2.5] bp (2.5 would have missed them):")
    for r in rows:
        if 2.0 < r["max"] <= 2.5 and (
            0 <= r["vmin"] < 7 or (np.isfinite(r["age"]) and r["age"] > 1000)
        ):
            print(
                f"    {r['run']} at {r['t']:.0f}: peak {r['max']:.2f} bp, venues {r['vmin']}, max age {r['age']:.0f} ms, {r['dur']:.1f} s"
            )

    # shadow touch fills by K3 state at fill time
    fills, _ = shadow_rows()
    tags = decision_tags()
    cls: dict[str, list] = defaultdict(list)
    obs_w = {run: worst3(o["e"]) for run, o in obs.items()}
    for f in fills:
        if (
            f.get("anchor") != "touch"
            or int(f.get("offset", -1)) != 0
            or float(f.get("size", 0)) != 1.0
        ):
            continue
        run = f["run"]
        if run not in obs:
            continue
        o = obs[run]
        i = state_at(o, obs_w[run], f["t"])
        if i is None:
            continue
        w = obs_w[run][i]
        if w > 2.5:
            c = "K3 halt at 2.5 too"
        elif w > 2.0:
            c = "K3 2.0-only"
        else:
            c = "not K3-halted"
        tt, rs = tags.get(run, (np.array([]), []))
        other = "none"
        if tt.size:
            j = int(np.searchsorted(tt, f["t"]))
            cand = [
                k
                for k in range(max(0, j - 6), min(tt.size, j + 6))
                if not rs[k].get("halt") and abs(tt[k] - f["t"]) <= 5
            ]
            if cand:
                k = min(cand, key=lambda k: abs(tt[k] - f["t"]))
                other = "quoting" if rs[k].get("quoting") else str(rs[k].get("key"))
        cls[c].append({**f, "other": other})
    print("\n[shadow touch|k0|size 1 fills by K3 state at fill time] markouts, cents per contract,")
    print("  + favourable; cluster-t 95% over windows (fills n, windows)")
    rep_quote = [f for f in cls.get("not K3-halted", []) if f.get("blocked") == "quoting"]
    for name, fs in (
        ("K3 2.0-only", cls.get("K3 2.0-only", [])),
        ("not K3-halted", cls.get("not K3-halted", [])),
        ("quoting tag", rep_quote),
        ("K3 halt at 2.5 too", cls.get("K3 halt at 2.5 too", [])),
    ):
        if not fs:
            print(f"  {name:20s} n 0")
            continue
        t = kpi.markout_table(fs, by=None, boot=0)
        print(
            f"  {name:20s} fills {len(fs):5d} windows {len({f['slug'] for f in fs}):4d}  "
            f"1 s {C.fmt_ci(t['1'])} (n {t['1']['n_fills']})  5 s {C.fmt_ci(t['5'])} (n {t['5']['n_fills']})"
        )
    k20 = cls.get("K3 2.0-only", [])
    if k20:
        print(
            f"  2.0-only fills by the nearest non-halted state (other gates): {dict(Counter(f['other'] for f in k20))}"
        )

    # real fills inside 2.0-only observations
    rmarks = real_fill_marks()
    real = []
    for d in DAYS:
        for r in C.read_jsonl(C.LIVE / f"fills_{d}.jsonl"):
            if r.get("kind") == "fill" and r.get("run") in obs:
                real.append(r)
    rc: dict[str, list] = defaultdict(list)
    for r in real:
        o = obs[r["run"]]
        i = state_at(o, obs_w[r["run"]], r["t"])
        if i is None:
            continue
        w = obs_w[r["run"]][i]
        if w > 2.0 and not w > 2.5:
            c = "K3 2.0-only"
        elif w > 2.5:
            c = "K3 halt at 2.5 too"
        else:
            c = "not K3-halted"
        rc[c].append(
            {
                "slug": r["slug"],
                "qty": float(r["qty"]),
                "marks": rmarks.get(r["fid"], {}),
                "t": r["t"],
                "side": r["side"],
                "run": r["run"],
                "fid": r["fid"],
            }
        )
    print("\n[real fills by K3 state at fill time] (fills with venue-marked markouts)")
    for c in ("K3 2.0-only", "not K3-halted", "K3 halt at 2.5 too"):
        fs = rc.get(c, [])
        if not fs:
            print(f"  {c:20s} n 0")
            continue
        t = kpi.markout_table(fs, by=None, boot=0)
        print(
            f"  {c:20s} fills {len(fs):4d} windows {len({f['slug'] for f in fs}):3d}  "
            f"1 s {C.fmt_ci(t['1'])} (n {t['1']['n_fills']})  5 s {C.fmt_ci(t['5'])} (n {t['5']['n_fills']})"
        )
    for f in rc.get("K3 2.0-only", []):
        print(f"    2.0-only real fill {f['side']} {f['qty']:g} at {f['t']:.1f} run {f['run']}")

    quotable_gain(obs, obs_w, tags, live_s)
    books_moves(obs, obs_w, tags, live_s)
    print(
        f"\nlogged 2.0 bp trips {n_log}, logged halted time {sum(b - a for v in logged.values() for a, b in v):.1f} s"
    )


# ---- books -------------------------------------------------------------------------------------
def books_moves(obs, obs_w, tags, live_s) -> None:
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
    print(f"\n[books] two-sided Up book frames {bk.height}; per-second Up mid, moves of >= 1c")

    def mid_at(win: int, sec: int) -> float:
        lo, hi = np.searchsorted(ws, win, "left"), np.searchsorted(ws, win, "right")
        if lo == hi:
            return np.nan
        k = int(np.searchsorted(rm[lo:hi], sec * 1000, side="right")) - 1
        if k < 0 or sec * 1000 - rm[lo + k] > 2000:
            return np.nan
        return float(mid[lo + k])

    sets: dict[str, list[tuple[str, int]]] = {"K3 2.0-only": [], "quoting tag": [], "all live": []}
    for run, o in obs.items():
        w = obs_w[run]
        wt = hold_weights(o["t"])
        for i in range(o["t"].size):
            if w[i] > 2.0 and not w[i] > 2.5:
                sets["K3 2.0-only"] += [
                    (run, s) for s in range(int(o["t"][i]), int(o["t"][i] + wt[i]))
                ]
    for run, (tt, rs) in tags.items():
        for k, r in enumerate(rs):
            if r.get("quoting"):
                nxt = tt[k + 1] if k + 1 < len(tt) else tt[k] + 1
                sets["quoting tag"] += [
                    (run, s) for s in range(int(tt[k]), int(min(nxt, tt[k] + 5)))
                ]
    for run, o in obs.items():
        sets["all live"] += [(run, s) for s in range(int(o["t"][0]), int(o["t"][-1]))]
    for name, pts in sets.items():
        d1, u1, d5, u5, secs, wins = [], [], [], [], [], []
        for _, s in pts:
            win = (s // 300) * 300
            m0, m1, m5 = mid_at(win, s), mid_at(win, s + 1), mid_at(win, s + 5)
            if not (np.isfinite(m0) and np.isfinite(m1) and np.isfinite(m5)):
                continue
            secs.append(s)
            wins.append(win)
            d1.append(float(m1 - m0 <= -0.0099))
            u1.append(float(m1 - m0 >= 0.0099))
            d5.append(float(m5 - m0 <= -0.0099))
            u5.append(float(m5 - m0 >= 0.0099))
        if not secs:
            print(f"  {name}: no book coverage")
            continue
        sa = np.array(secs)
        parts = []
        for lab, arr in (("down 1 s", d1), ("up 1 s", u1), ("down 5 s", d5), ("up 5 s", u5)):
            r_ = C.cluster_rate(np.array(arr), sa)
            parts.append(
                f"{lab} {100 * r_['value']:.1f}% [{100 * r_['lo']:.1f}, {100 * r_['hi']:.1f}]"
            )
        print(f"  {name:13s} secs {len(secs):6d} windows {len(set(wins)):3d}: " + "; ".join(parts))


if __name__ == "__main__":
    main()
