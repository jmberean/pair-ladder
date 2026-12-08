"""W1 Part 4: Redo tail-taker economics with true feeCoefficient = 0.11 (ledger/fees.py).

Read-only on data/. Reuses Stage A/B helpers from scripts/tail_taker_test.py.
Checks:
  1) Exact 0.0001 grid & 0.01 tick-grid zero-fee boundaries under theta=0.11 vs 0.0695.
  2) Stage A calibration bins split into [0.93, 0.952), [0.952, 0.99), [0.99, 0.995), [0.995, 1.0].
  3) Stage B replay under:
     - fee=0.11 zero-fee filter only (ticks <=0.04 or >=0.96, i.e. p<=0.0477 or >=0.9523)
     - fee=0.11 with 1c fee charged on [0.93, 0.952) and (0.048, 0.07]
     - split by price bucket: [0.952, 0.99) vs 0.99+ (and <=0.95).
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analytics.tape import load_tape  # noqa: E402
from ledger.fees import us_taker_fee  # noqa: E402
from model.blend_fit import ewma_sigma, load_index  # noqa: E402
from recorder.us_settle import load_markets  # noqa: E402
from scripts import tail_taker_test as ttt  # noqa: E402

THETA_TRUE = "0.11"


def fee_grid_check() -> dict:
    grid = np.round(np.arange(0.0001, 1.0, 0.0001), 4)
    zero_11 = np.array([us_taker_fee(THETA_TRUE, 1, f"{p:.4f}") == Decimal("0.00") for p in grid])
    zero_0695 = np.array([us_taker_fee("0.0695", 1, f"{p:.4f}") == Decimal("0.00") for p in grid])
    lo_11 = grid[zero_11 & (grid < 0.5)]
    hi_11 = grid[zero_11 & (grid > 0.5)]
    lo_06 = grid[zero_0695 & (grid < 0.5)]
    hi_06 = grid[zero_0695 & (grid > 0.5)]
    max_qty = {}
    for p in (0.93, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99):
        n = 0
        while us_taker_fee(THETA_TRUE, n + 1, f"{p:.2f}") == Decimal("0.00"):
            n += 1
        max_qty[f"{p:.2f}"] = (n, str(us_taker_fee(THETA_TRUE, 1, f"{p:.2f}")))
    return {
        "theta_0.11_zero_band": ([float(lo_11.min()), float(lo_11.max())], [float(hi_11.min()), float(hi_11.max())]),
        "theta_0.0695_zero_band": ([float(lo_06.min()), float(lo_06.max())], [float(hi_06.min()), float(hi_06.max())]),
        "by_tick_1c": max_qty,
    }


def stage_a_bins_011(oos: pl.DataFrame):
    st = ttt.side_table(oos)
    bins = [
        (0.930, 0.952, 0.01),  # pays $0.01 taker fee on 0.93..0.95 ticks
        (0.952, 0.970, 0.00),  # 0.96 is zero-fee
        (0.952, 0.990, 0.00),  # full zero-fee sub-0.99 range
        (0.970, 0.990, 0.00),
        (0.990, 0.995, 0.00),
        (0.995, 1.000, 0.00),
    ]
    print("\n=== STAGE A BINS UNDER TRUE feeCoefficient=0.11 (Venn-Abers conservative bound) ===")
    print(f"{'Bin':<18} {'Fee':>5} {'Cap+Fee':>8} {'Windows':>8} {'WinRate':>8} {'95% CP':>17} {'MeanCons':>9} {'LB > Cap+Fee':>13}")
    print("-" * 94)
    for lo, hi, fee in bins:
        sub = st.filter(ttt._in_bin("cons", lo, hi))
        first = sub.sort("tau", descending=True).unique(subset=["slug", "side"], keep="first", maintain_order=True)
        nf = first.height
        wf = int(first["win"].sum()) if nf else 0
        f_lo, f_hi = ttt.clopper_pearson(wf, nf)
        pay = min(0.99, hi - 0.005)
        eff_cap = pay + fee
        pass_str = "YES" if (f_lo is not None and f_lo > eff_cap) else "NO"
        print(
            f"[{lo:.3f}, {hi:.3f}{')' if hi<1 else ']':<2} {fee:>5.2f} {eff_cap:>8.3f} {nf:>8} "
            f"{(wf/nf if nf else 0):>8.4f} [{f_lo:.4f}, {f_hi:.4f}] {float(first['cons'].mean()):>9.4f} {pass_str:>13}"
        )


def replay_011(windows: list, va: ttt.VennAbers, *, nc_t_ms: np.ndarray, mode: str) -> tuple[list[dict], list[str]]:
    """Mode:
      'zero_fee_only': require us_taker_fee("0.11", 1, px) == 0.00 (i.e. >=0.96 / <=0.04 on 1c ticks)
      'charge_fee': allow [0.93, 0.99] / [0.01, 0.07] when (cons - px - fee) >= edge, deduct fee from pnl
    """
    recs: list[dict] = []
    eligible: list[str] = []
    for w in windows:
        if w.up_won is None:
            continue
        b = w.books
        recv = b["recv_ms"].to_numpy().astype(np.int64)
        bid = b["best_bid"].to_numpy()
        ask = b["best_ask"].to_numpy()
        bsz = b["bid_size"].to_numpy()
        asz = b["ask_size"].to_numpy()
        secs = np.arange(w.end - ttt.TAU_MAX, w.end - ttt.TAU_MIN + 1)
        pm = w.p_model[secs - w.start]
        z = np.clip(norm.ppf(np.clip(pm, 1e-300, 1.0)), -ttt.Z_CLIP, ttt.Z_CLIP)
        j_nc = np.searchsorted(nc_t_ms, secs * 1000, side="right") - 1
        fresh_nc = (j_nc >= 0) & (secs * 1000 - nc_t_ms[np.maximum(j_nc, 0)] <= ttt.NC_MAX_AGE_MS)
        z = np.where(fresh_nc, z, np.nan)
        if np.isfinite(z).any():
            eligible.append(w.slug)
        ok_z = np.isfinite(z)
        p0 = np.full(secs.shape, np.nan)
        p1 = np.full(secs.shape, np.nan)
        if ok_z.any():
            a0, a1 = va.predict(z[ok_z])
            p0[ok_z], p1[ok_z] = a0, a1
        send = secs * 1000
        i_s = ttt._asof(recv, send)
        fresh = (i_s >= 0) & (send - recv[np.maximum(i_s, 0)] <= ttt.MAX_FRAME_AGE_MS)
        ask_s = np.where(fresh, ttt._value_at(ask, i_s), np.nan)
        bid_s = np.where(fresh, ttt._value_at(bid, i_s), np.nan)
        up_cand = (ask_s >= ttt.TRADE_LO) & (ask_s <= ttt.TRADE_HI)
        dn_cand = (bid_s >= ttt.BID_LO) & (bid_s <= ttt.BID_HI)
        for side in ("Up", "Down"):
            for edge in ttt.EDGES:
                cand = up_cand if side == "Up" else dn_cand
                px_arr = ask_s if side == "Up" else bid_s
                cons_arr = p0 if side == "Up" else (1.0 - p1)
                j = None
                fee_j = 0.0
                for i in np.flatnonzero(cand):
                    # price paid for 1 contract on the bought outcome
                    px_paid = float(px_arr[i]) if side == "Up" else 1.0 - float(px_arr[i])
                    f_usd = float(us_taker_fee(THETA_TRUE, 1, f"{float(px_arr[i]):.4f}"))
                    if mode == "zero_fee_only" and f_usd > 0.0:
                        continue
                    net_edge = float(cons_arr[i]) - px_paid - f_usd
                    if net_edge >= edge:
                        j = int(i)
                        fee_j = f_usd
                        break
                if j is None:
                    continue
                for lag in ttt.LAGS_MS:
                    send_l = int(send[j]) + lag
                    iL = int(ttt._asof(recv, np.array([send_l]))[0])
                    fill = False
                    if iL >= 0 and send_l - recv[iL] <= ttt.MAX_FRAME_AGE_MS:
                        if side == "Up":
                            fill = bool(ask[iL] <= px_arr[j] + 1e-9 and asz[iL] >= 1.0)
                        else:
                            fill = bool(bid[iL] >= px_arr[j] - 1e-9 and bsz[iL] >= 1.0)
                    y = int(bool(w.up_won))
                    price = float(px_arr[j]) if side == "Up" else 1.0 - float(px_arr[j])
                    win = y if side == "Up" else 1 - y
                    pnl = (win - price - fee_j) if fill else 0.0
                    recs.append({
                        "slug": w.slug, "side": side, "edge": edge, "lag_ms": lag,
                        "price": price, "fee": fee_j, "cons": float(cons_arr[j]),
                        "fill": fill, "pnl": pnl, "win": win,
                    })
    return recs, eligible


def print_stage_b(label: str, recs: list[dict], eligible: list[str]):
    print(f"\n=== STAGE B: {label} (eligible={len(eligible)} windows) ===")
    if not recs:
        print("  NO ATTEMPTS")
        return
    df = pl.DataFrame(recs)
    summ = ttt.stage_b_summary(df, eligible)
    for k, v in summ.items():
        pc = v["pnl_per_contract"]
        pw = v["pnl_per_window"]
        mean_c = f"{pc['mean']*100:+.2f}c" if pc["mean"] is not None else "n/a"
        ci_c = f"[{pc['lo']*100:+.2f}, {pc['hi']*100:+.2f}]" if pc["lo"] is not None else "[n/a]"
        pw_c = f"{pw['mean']*100:+.2f}c" if pw["mean"] is not None else "n/a"
        print(
            f"  {k:<24} att={v['attempts']:>3} fills={v['fills']:>3} ({(v['fill_rate'] or 0)*100:>4.1f}%) | "
            f"per_c={mean_c} {ci_c} | per_win={pw_c} (${v['dollars_per_day_1_contract'] or 0:.2f}/d) | "
            f"losses={v['losses']} mean_px={v['mean_price_filled'] or 0:.3f} CP={v['win_rate_filled_cp']}"
        )
    # Split primary edge=0.010, lag=65ms by price bucket: <0.952 vs [0.952, 0.99) vs >=0.99
    prim = df.filter((pl.col("edge") == 0.010) & (pl.col("lag_ms") == 65) & pl.col("fill"))
    if prim.height > 0:
        print("  Primary (edge=0.010, lag=65ms) price-bucket breakdown:")
        for bname, cond in [
            ("[0.930, 0.952)", pl.col("price") < 0.952),
            ("[0.952, 0.990)", (pl.col("price") >= 0.952) & (pl.col("price") < 0.990 - 1e-9)),
            ("[0.990, 1.000]", pl.col("price") >= 0.990 - 1e-9),
        ]:
            sub = prim.filter(cond)
            if sub.height == 0:
                print(f"    {bname}: 0 fills")
                continue
            wins = int(sub["win"].sum())
            lo_cp, hi_cp = ttt.clopper_pearson(wins, sub.height)
            print(
                f"    {bname}: fills={sub.height}, wins={wins}/{sub.height} CP=[{lo_cp:.3f},{hi_cp:.3f}], "
                f"mean_px={sub['price'].mean():.4f}, mean_fee={sub['fee'].mean()*100:.2f}c, mean_pnl={sub['pnl'].mean()*100:+.2f}c"
            )


def main():
    fg = fee_grid_check()
    print("=== FEE GRID CHECK (ledger/fees.py:us_taker_fee) ===")
    print(f"  theta=0.0695 1c zero-fee band: {fg['theta_0.0695_zero_band']}")
    print(f"  theta=0.11   1c zero-fee band: {fg['theta_0.11_zero_band']}")
    print(f"  max zero-fee contracts per order @ theta=0.11 (tick -> (max_qty, 1c_fee)): {fg['by_tick_1c']}")

    t0, x = load_index(ttt.ROOT, "btc")
    sig = ewma_sigma(x, ttt.RET_S, ttt.HALFLIFE_S)
    mk5 = load_markets(ttt.ROOT, "btc-5m")
    df5 = ttt.build_samples(mk5, t0, x, sig, "btc-5m")
    oos5, _ = ttt.walk_forward(df5)
    stage_a_bins_011(oos5)

    pre = df5.filter(pl.col("day") < ttt.BOOK_DAY)
    va_pre = ttt.VennAbers(pre["z"].to_numpy(), pre["y"].to_numpy().astype(float))
    tape = load_tape(ttt.ROOT, "btc-5m", start_ms=int(ttt.BOOK_START.timestamp() * 1000))
    clean = [w for w in tape.windows if w.up_won is not None]
    nc_t = tape.nowcast.t_ms

    for mode, lbl in [
        ("zero_fee_only", "fee=0.11 ZERO-FEE ONLY (p<=0.0477 or >=0.9523 -> 1c ticks >=0.96 / <=0.04)"),
        ("charge_fee", "fee=0.11 NET OF FEE across [0.93, 0.99] (deducting $0.01 fee on 0.93..0.95)"),
    ]:
        recs, elig = replay_011(clean, va_pre, nc_t_ms=nc_t, mode=mode)
        print_stage_b(lbl, recs, elig)


if __name__ == "__main__":
    main()
