# Phase 3 Event-Driven Backtester — First Run on Dec 6 Recorded Books & Spot Feeds

First apples-to-apples evaluation of the plan's maker strategy (`strategy/live/`) against a naive venue-reactive touch-joiner using the Phase 3 event-driven execution simulator (`docs/plan_v2.md` section 7.10). Implemented in [sim.py](file:///Users/john/Workspace/pair-ladder/backtest/sim.py) and tested in [test_backtest.py](file:///Users/john/Workspace/pair-ladder/tests/unit/test_backtest.py).

## Summary of findings

1. **Same production strategy code, realistic execution physics:** `backtest/sim.py` imports and calls `strategy/live/fair.py`, `strategy/live/quoter.py`, `strategy/live/exits.py`, `strategy/live/risk.py`, `strategy/live/params.py`, and `ledger/fees.py` (US banker's rounding to the cent) directly — only the execution gateway is simulated. Every run enforces separate `order_latency_ms` and `cancel_latency_ms`, an explicit **in-flight cancel race** (`[t_cancel, t_cancel + cancel_latency_ms)`), post-only crossing rejections on arrival, conservative queue depletion/shrinkage, and exact Section 4.1 FIFO P&L attribution (`max |RT + leftover - exit_fees - net| < 1e-12` across every run).
2. **Naive touch-joining fails cleanly at every latency; `plan_mid` flips round-trip capture positive but on tiny volume and wide CIs:** On the 16 Dec 6 BTC 5m windows with full recorded books and live Coinbase `BTC-USD` spot (`19:40–21:45 UTC`), the realistic cancel-race naive touch-joiner (`q_max=50, size=10`) loses **-1.08c [-1.43, -0.76]** (50 ms), **-0.96c [-1.56, -0.39]** (150 ms), and **-0.49c [-1.14, +0.16]** (250 ms) with negative round-trip capture (`-1.71c` to `-0.48c/pair`) and 25–33% leftover win rate. The plan strategy centered on mid (`model_weight=0.0`, `[0.20, 0.40]` band, skew, spot cancel-first, exit manager) flips round-trip capture positive (**+1.60c to +4.11c/pair**) and lifts leftover win rate to **38–52%**, earning **+0.42c [-2.68, +3.70]** at 50 ms, **-0.40c [-8.32, +3.96]** at 150 ms (E4 p95), and **+0.77c [-14.82, +12.07]** at 250 ms (p99) — with `$10` live params (`q_max=10, size=1`) at **+1.27c / +4.27c / +2.78c**, all with wide ±3c to ±15c CIs over only 16 windows.
3. **Band isolation and blend confirmation:** Restricting quoting to `[0.20, 0.40]` beats `[0.00, 0.40]` by **+4.36c** at 150 ms (`-0.40c` vs `-4.76c [-21.87, +0.69]`, where near-50c leftover win rate collapses to 0.0% and cancel-race fills lose `-6.20c`). Confirming `pl fit-blend` (`docs/results/blend_fit_btc5m.md`), `model_weight=0.0` outperforms `model_weight=0.5` at all three latencies (`+0.42c / -0.40c / +0.77c` vs `-1.33c / -1.72c / -1.54c`).
4. **Four concrete operational bottlenecks uncovered in `strategy/live/` before live scaling:**
   - **Post-only reject breaker (`risk.py` / `app.py`):** Routine post-only crossing rejects at 150 ms latency trip `reject_rate_max = 0.05` (`reject_min_orders = 10`), pausing trading for **25.8% of total time** in `plan_mid_q50_p95` and **54.7%** in `plan_blend_q50_p95`.
   - **Taker exit over-firing (`exits.py`):** `f_exit` reaches **23.7%** at p95 (more than 2x the plan's `<= 10%` target in Section 4.4) because `skew = h / q_max` uses widened `h` against the 70%-rebated `~0.36c` taker fee. Disabling aggressive exits (passive skewed unwind only) lifts `plan_mid_q50_p95` to `+6.31c [-5.63, +15.89]` (`RT/pair +3.75c`), and testing `taker_rebate = 0.0` drops `f_exit` to `15.4%` (`+2.92c`).
   - **Severe volume compression:** `plan_mid_q50_p95` fills only **22.9 ctr/window** (`11.6%` quoting uptime; `1.8 ctr/window` at `$10` live size) vs `1,180 ctr/window` for naive touch-joining, because widened `h` quotes 1–3 ticks behind a 1-tick spread (making ~80%+ of passive fills sweep trade-throughs).
   - **Stale-book exit hazard (fixed in gateway):** Evaluating `exit_decision()` with a spot-shifted fair value against a stale pre-move venue book triggered `48.3%` taker exit churn (`-1.53c [-2.15, -0.69]`). `exit_decision()` must compare against same-timestamp book fair value; spot innovation is strictly cancel-first for resting quotes (plan 7.4).
5. **Phase 3 gate status: NOT PASSED (sample-size limited).** Sixteen windows yield ±5c to ±14c 95% CIs — two orders of magnitude too small to evaluate Phase 3's gate (net > 0 at p95 in every weekly block, >= -0.1c at p99, deflated Sharpe > 0, PBO < 0.2). Re-run with weekly walk-forward and CPCV once 30 days (~8,640 windows) of continuous full-day books and 7-exchange `brti_nowcast_ws` accumulate.

---

## 1. Dec 6 Recorded Window Overlap & Causal Data Setup

Only Polymarket US recorded data (`data/us/btc-5m/`, `data/us/asset_prices/btc/`) and Coinbase public signals (`data/signals/coinbase/`) were used. No Kalshi data was read.

| Feed / Table | Coverage on Dec 6 (UTC) | Measured Arrival Lag (`recv - source`) | Role in Replay |
|---|---|---|---|
| PM-US `books` (`btc-5m`) | 27 book windows; **18 full-book** (`17:30–21:45`) | 46 ms p50 / 120 ms p95 / 184 ms p99 | Matching engine uses `server_ms`; strategy sees `recv_ms` (`0` rows with `recv < server`) |
| PM-US `tns` + `trades` | Complete day (288 windows) | Exchange `ts_ns` | Sided via `census.us_sides.infer_sides` (stream -> quote -> tick) |
| PM-US `asset_prices` (`btc`) | Full 15 days through `21:59:59` | 1 s grid | Reconstructed 1 s BRTI prints via `model/index_recon.py`; revealed causally at `s <= floor(now)` |
| Coinbase `BTC-USD` `ticker` + `trades` | `19:04:02` onward (**16/18** full-book windows) | Ticker: **11 ms p50 / 24 ms p95 / 49 ms p99**; trades: 87 ms p50 | Fast causal spot feed (`ticker` mid merged monotonically with `trades` at local `recv_ms`) |
| `brti_nowcast_ws` / `brti_proxy_ws` | Gap `19:07:30–22:09:38` (no overlap with `19:40–21:45`) | — | Unavailable during Dec 6 book windows; single-exchange Coinbase substitutes (1 s increment residual `s_e = 0.97 bp` vs `0.26 bp` for 7-exchange Kalman proxy) |

**Exact apples-to-apples cohort:** The **16 full-book + Coinbase spot windows** (`19:40, 19:45, 19:50, 19:55, 20:00, 20:05, 20:10, 20:15, 20:20, 20:25, 20:30, 20:35, 20:40, 20:45, 21:10, 21:45 UTC`). The two earlier full-book windows (`17:30, 17:35 UTC`) precede the Coinbase signal recorder start (`19:04 UTC`).

**E3 reproduction check on all 18 full-book windows:** Running `naive_touch_e3_q50_p95` (`order_latency_ms=150, cancel_latency_ms=0, use_recorded_recv_ms=False, naive_instant_cancel=True`) on all 18 full-book windows yields `1,136.1 ctr/win`, net **-0.88c [-1.54, -0.28]**, `RT/pair -1.29c`, `LO win 37.1%` (consistent with `census/e3_analysis.py`'s `-1.08c [-1.60, -0.61]` at `size=10, q_max=50, 150 ms`; the small difference reflects our matching engine enforcing `MARKET_STATE_OPEN` and post-only crossing rejection at arrival).

---

## 2. Apples-to-Apples Dec 6 Benchmark (16 Full-Book + Spot Windows)

Every row uses identical windows, books, sided fills, 1 s BRTI prints, and Coinbase spot feeds. CIs are 95% window-clustered bootstraps (2,000 reps, seed `20261130`). `our_reaction_p95_s = 0.15` is held fixed in `LiveParams` while execution/cancel wire latency is stressed at `50 ms` (p50), `150 ms` (E4 p95), and `250 ms` (p99).

| Strategy | Params (`q_max`/`sz`) | Lat (ms) | Fills | Ctr/win | Peak `\|q\|` | **Net edge (95% CI)** | RT/pair | LO % | LO win % | Exit % (`f_exit`) | Fee drag | Race % | Race edge | Quote up % | PO Rej |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `naive_touch_e3_q50_p95` | 50 / 10 | 150 / 0 | 2,082 | 1,051.3 | 50 | **-0.66c [-1.23, -0.04]** | -0.88c | 2.7% | 40.4% | 0.0% | 0.00c | 0.0% | — | 50.0% | 1,516 |
| `naive_touch_q50_p50` | 50 / 10 | 50 | 3,083 | 1,585.7 | 50 | **-1.08c [-1.43, -0.76]** | -1.71c | 2.0% | 24.8% | 0.0% | 0.00c | 12.2% | -2.82c | 50.0% | 1,312 |
| `naive_touch_q50_p95` | 50 / 10 | 150 | 2,249 | 1,180.4 | 50 | **-0.96c [-1.56, -0.39]** | -1.30c | 2.8% | 25.9% | 0.0% | 0.00c | 22.0% | +1.31c | 50.0% | 1,555 |
| `naive_touch_q50_p99` | 50 / 10 | 250 | 1,786 | 932.0 | 50 | **-0.49c [-1.14, +0.16]** | -0.48c | 3.2% | 33.2% | 0.0% | 0.00c | 24.1% | +2.03c | 50.0% | 1,458 |
| **`plan_mid_q50_p50`** | 50 / 10 | 50 | 134 | 29.3 | 20 | **+0.42c [-2.68, +3.70]** | +1.60c | 12.8% | 51.6% | 24.8% | 0.07c | 29.3% | +8.33c | 12.4% | 17 |
| **`plan_mid_q50_p95`** | 50 / 10 | 150 | 76 | 22.9 | 30 | **-0.40c [-8.32, +3.96]** | +2.29c | 17.7% | 44.6% | 23.7% | 0.06c | 49.0% | +9.89c | 11.6% | 25 |
| **`plan_mid_q50_p99`** | 50 / 10 | 250 | 61 | 13.2 | 23 | **+0.77c [-14.82, +12.07]** | +4.11c | 15.1% | 37.5% | 24.5% | 0.07c | 56.6% | +14.75c | 7.9% | 21 |
| `plan_mid_q10_p50` ($10) | 10 / 1 | 50 | 49 | 3.1 | 4 | **+1.27c [-4.26, +6.48]** | +3.05c | 20.0% | 50.0% | 20.0% | 0.05c | 30.0% | +15.87c | 13.0% | 19 |
| `plan_mid_q10_p95` ($10) | 10 / 1 | 150 | 28 | 1.8 | 3 | **+4.27c [-7.60, +12.38]** | +10.07c | 21.4% | 50.0% | 28.6% | 0.04c | 50.0% | +21.57c | 8.9% | 16 |
| `plan_mid_q10_p99` ($10) | 10 / 1 | 250 | 23 | 1.4 | 4 | **+2.78c [-13.31, +18.68]** | +5.00c | 18.2% | 50.0% | 18.2% | 0.04c | 63.6% | +13.00c | 8.0% | 21 |
| `plan_blend_q50_p50` | 50 / 10 | 50 | 124 | 46.7 | 50 | **-1.33c [-6.10, +1.05]** | -0.48c | 5.6% | 4.8% | 26.0% | 0.09c | 17.7% | +6.14c | 9.5% | 17 |
| `plan_blend_q50_p95` | 50 / 10 | 150 | 57 | 24.7 | 31 | **-1.72c [-11.18, +11.38]** | +2.39c | 27.1% | 18.7% | 23.8% | 0.09c | 23.0% | +3.97c | 6.0% | 24 |
| `plan_blend_q50_p99` | 50 / 10 | 250 | 43 | 22.3 | 31 | **-1.54c [-7.87, +7.49]** | +0.57c | 18.8% | 14.9% | 29.4% | 0.09c | 37.0% | -18.34c | 5.3% | 22 |

### 2.1 Mechanism isolations & ablations at E4 p95 latency (`150 ms`, `q_max=50, size=10`)

| Variant (delta vs `plan_mid_q50_p95`) | Fills | Ctr/win | **Net edge (95% CI)** | RT/pair | LO % | LO win % | Exit % | Fee drag | Race % | Race edge | Quote up % |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `plan_mid_q50_p95` (baseline) | 76 | 22.9 | -0.40c [-8.32, +3.96] | +2.29c | 17.7% | 44.6% | 23.7% | 0.06c | 49.0% | +9.89c | 11.6% |
| `plan_mid_fullband_q50_p95` (`[0.00, 0.40]`) | 81 | 25.1 | **-4.76c [-21.87, +0.69]** | +1.26c | 12.7% | **0.0%** | 27.4% | 0.11c | 45.1% | **-6.20c** | 13.0% |
| `plan_mid_nospotcancel_q50_p95` (`spot_cancel=False`) | 75 | 21.5 | +2.78c [-5.99, +12.39] | +4.93c | 14.5% | 56.0% | 27.3% | 0.07c | 49.4% | +20.41c | 9.0% |
| `plan_mid_proxy_se_q50_p95` (`s_e=0.26 bp`) | 78 | 28.9 | -3.59c [-14.51, +1.61] | +3.89c | 18.9% | 16.0% | 17.7% | 0.03c | 58.5% | +0.99c | 6.8% |
| `plan_blend_proxy_se_q50_p95` (`w=0.5, s_e=0.26`) | 56 | 23.5 | +6.35c [-6.42, +31.36] | +1.64c | 31.1% | 42.7% | 14.2% | 0.05c | 28.3% | +1.29c | 1.8% |
| `no_reject_breaker` (`reject_rate_max=1.0`) | 153 | 38.8 | -1.77c [-6.36, +1.06] | +0.90c | 7.1% | 27.3% | 30.6% | 0.08c | 48.4% | +1.70c | 17.0% |
| `no_exit_mgr` (`use_exit_manager=False`) | 30 | 18.1 | **+6.31c [-5.63, +15.89]** | +3.75c | 44.8% | 69.2% | **0.0%** | 0.00c | 72.4% | +9.20c | 11.7% |
| `no_exit_no_rej` (both off) | 48 | 29.4 | -0.15c [-12.10, +9.20] | +3.60c | 36.2% | 52.9% | 0.0% | 0.00c | 70.2% | +1.20c | 17.0% |
| `no_taker_rebate` (`taker_rebate=0.0`) | 67 | 20.7 | +2.92c [-5.78, +10.56] | +3.40c | 23.9% | 57.0% | 15.4% | 0.07c | 57.4% | +11.10c | 12.0% |

*Exact accounting identity check: `max_w |round_trip_pnl + leftover_pnl - exit_fees - net_settlement_pnl| < 1e-12` across all 21 configurations above.*

---

## 3. Cancel-Race Statistics & No-Quote Reason Breakdown

### 3.1 In-flight cancel race (`[t_cancel, t_cancel + cancel_latency_ms)`)

- On `naive_touch_q50`, cancel-race fill share grows monotonically with cancel latency: **12.2%** at 50 ms (`Race edge = -2.82c`, severely adverse), **22.0%** at 150 ms, and **24.1%** at 250 ms.
- On `plan_mid_q50`, cancel-race fill share is even higher as a fraction of total fills (**29.3%** at 50 ms -> **49.0%** at 150 ms -> **56.6%** at 250 ms), because widened `h` places quotes behind a 1-tick spread where quotes rarely fill in quiet conditions and disproportionately get swept during fast repricings while a cancel is in flight.
- Near 50c (`plan_mid_fullband_q50_p95`), those cancel-race sweeps are toxic (**-6.20c**), and under `plan_blend_q50_p99` at 250 ms they lose **-18.34c**. Inside `[0.20, 0.40]` on these 16 windows, cancel-race fills happened to revert (`+8.33c` to `+14.75c`), which is noisy over only ~15–20 fill events and should NOT be relied upon until tested over hundreds of windows.

### 3.2 Time-weighted no-quote reason breakdown (16 windows, 150 ms)

| State / No-quote reason | `plan_mid_q50_p95` | `plan_blend_q50_p95` | `plan_mid_proxy_se_q50_p95` |
|---|---:|---:|---:|
| **`quoting` (allowed to quote)** | **11.62%** | **6.01%** | **6.84%** |
| `outside moneyness band` (`[0.20, 0.40]`) | 24.34% | 14.84% | 19.21% |
| `breaker: reject rate` (combined post-only rejects) | **25.81%** | **54.71%** | **31.04%** |
| `venue book stale` (`> 1.0 s`, Q14 book stalls) | 15.45% | 11.75% | 7.25% |
| `one-sided book` | 10.79% | 6.77% | 10.42% |
| `breaker: markout breaker` (`< -1.0c` over 20 fills) | 4.64% | 4.70% | 21.11% |
| `nowcast off near 50c, last 120 s` | 3.85% | 2.91% | 0.00% |
| `last seconds` / `delta/latency` / `spot shock` / other | 3.50% | 4.31% | 4.13% |

---

## 4. Key Takeaways & Engineering Actions

1. **The backtester already paid for itself by catching four real `strategy/live/` issues:**
   - **Kill-switch #6 (`reject_rate_max = 0.05`, `reject_min_orders = 10`) misfires on normal post-only crosses:** At 150 ms latency, 1 post-only crossing rejection in 10 orders = 10% > 5%, triggering a 5-minute halt and erasing **26%–55% of quoting time**. In `strategy/live/app.py`, distinguish benign post-only crossing rejects from transport/API/auth errors before calling `risk.on_order(now, False)`.
   - **`strategy/live/exits.py` over-exits (`f_exit = 23.7%` vs `<= 10%` target):** Using `skew = h / q_max` where `h` includes `widen = delta * s_e` causes aggressive taker exits at `q = 10–20` whenever `h` widens, locking in spread + taker fee. Revisit whether `exits.py` should use base `h` (without transient `widen`) or an explicit exit buffer before Phase 4/5.
   - **Never pair spot-shifted fair value with a stale book inside `exit_decision()`:** Spot innovation is strictly for cancel-first on resting maker quotes (plan 7.4); feeding a spot-shifted `p_fair` into `exit_decision()` against a stale venue touch triggered `48.3%` taker exit churn and `-1.53c [-2.15, -0.69]` loss.
   - **Low fill rate (`22.9 ctr/win` at `size=10, q_max=50`):** Even with `reject_rate_max` disabled (`38.8 ctr/win`, `17.0%` quoting uptime), wide `h` quotes behind the 1-tick touch (~80%+ trade-through fills). At 288 windows/day, `23–39 ctr/win` is only `6.6k–11.2k` contracts/day — at the low end of the plan's `10k–30k` capacity expectation (Section 4.5). Tuning `c0`, `c1`, and `[min, max]` moneyness requires 30 days of books (never fit parameters on 16 windows).
2. **Evidence supports keeping `model_weight = 0.0` and `[0.20, 0.40]` band:** Across 50 / 150 / 250 ms, `model_weight = 0.0` beats `model_weight = 0.5`, and `[0.20, 0.40]` beats `[0.00, 0.40]` by `+4.36c`.
3. **Honest Phase 3 gate verdict:** **Cannot pass or fail on 16 windows (1.5 hours of Dec 6).** With only 28–134 fills per strategy config, 95% CIs span `±3c` to `±15c`. Passing Phase 3 (`docs/plan_v2.md` Section 12) requires:
   - Continuous 30-day recording (~8,640 BTC 5m windows) of full-day PM-US books + `brti_nowcast_ws`/`brti_proxy_ws` (resolving Q14 book stalls and keeping the streaming proxy alive without gaps).
   - Weekly walk-forward validation + CPCV with 1-window embargo, checking net P&L > 0 at p95 latency in every weekly block, >= -0.1c at p99, deflated Sharpe > 0, and PBO < 0.2 across any parameter search.


## Dec 6 rerun with live rules (2026-12-06)

**Scope: one day (Dec 6), 16 windows, 150 ms latency, in-sample.** Same windows, books, spot feed and bootstrap (seed `20261130`) as the first run above. Nothing here is a Phase 3 gate result: the gate needs 30 days of walk-forward and CPCV. Every sweep row is chosen and scored on the same 16 windows.

The "before" rows come from the pre-change `backtest/sim.py`. That code is replaced, so "before" cannot be regenerated from the committed code. The pre-change runner reproduces the first run exactly for `plan_mid_q50_p95` (-0.40c [-8.32, +3.96], f_exit 23.7%, reject breaker 25.8%, 76 fills).

### Commands

```
uv run python -m backtest.rerun            # 17-config comparison + exit-guard sweep (markdown)
uv run python -m backtest.rerun --sweep    # exit-guard sweep only
uv run pytest tests/unit/test_backtest.py  # 12 tests, incl. the three live-rule tests
uv run ruff check backtest tests/unit/test_backtest.py
uv run python -c "
from dataclasses import replace; from pathlib import Path
from backtest.sim import BacktestConfig, LatencyModel, _phase5_params, load_dec6_dataset, run_dataset
ds = load_dec6_dataset(Path('data'))
cfg = BacktestConfig(params=_phase5_params(model_weight=0.0), latency=LatencyModel(order_latency_ms=150, cancel_latency_ms=150), spot_cancel_first=True)
[print(f'{v:7.2%}  {k}') for k, v in run_dataset(ds, cfg).reason_time_share.items()]"
```

The last command gives the no-quote breakdown below. The book-age check was the same command with `exit_book_max_age_s=1e9` added to the params: f_exit 28.2% and 141 exits, identical to the 0.5 s guard.

### What changed in `backtest/sim.py`

- A post-only order that crosses the touch on arrival is reported as `Risk.on_order(..., postonly=True)` and counted in `post_only_rejects`, as in `app.py _is_postonly_reject`.
- A venue that is not open on arrival is a genuine error (`on_order(False)`), not a post-only reject. ASSUMPTION: the live venue's refusal text is not known.
- `exit_decision` gets `buffer`, `min_qty`, `fee_unrebated`, `book_age_s` and `max_book_age_s` from `LiveParams`. Book age is `max(0, feed.now_t - seen_book.recv)`, as in `app.py _exit`.
- `Risk.blocked_sides` gets `resting_bid` and `resting_ask` (sum of leaves of our pending or open orders) and `size=p.size`.
- `backtest/rerun.py` (new) prints the tables above.

### Before and after (150 ms)

Phase 5 rows are `q_max=50, size=10`. `($10)` rows are `q_max=10, size=1`. The "after" rows use the preset defaults (`exit_buffer=0`, `exit_min_qty=0`), which is what the first run used. The configured exit values are in the sweep. Naive-touch rows are unchanged, as expected.

| Config | Run | Fills | Net edge (95% CI) | RT/pair | LO win % | f_exit | Reject breaker time | Any breaker time | Quote up % | PO rej |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| `plan_mid_q50_p50` | before | 134 | **+0.42c [-2.68, +3.70]** | +1.60c | 51.6% | 24.8% | 12.4% | 31.1% | 12.4% | 17 |
| `plan_mid_q50_p50` | after | 183 | **-3.95c [-13.48, +0.78]** | +0.12c | 24.2% | 28.8% | 0.0% | 23.7% | 16.2% | 34 |
| `plan_mid_q50_p95` | before | 76 | **-0.40c [-8.32, +3.96]** | +2.29c | 44.6% | 23.7% | 25.8% | 30.5% | 11.6% | 25 |
| `plan_mid_q50_p95` | after | 138 | **-1.38c [-5.51, +1.84]** | -0.61c | 44.7% | 28.2% | 0.0% | 18.7% | 14.7% | 31 |
| `plan_mid_q50_p99` | before | 61 | **+0.77c [-14.82, +12.07]** | +4.11c | 37.5% | 24.5% | 38.3% | 38.3% | 7.9% | 21 |
| `plan_mid_q50_p99` | after | 124 | **+1.59c [-2.64, +8.42]** | +5.92c | 32.6% | 26.1% | 0.0% | 18.8% | 16.5% | 30 |
| `plan_blend_q50_p95` | before | 57 | **-1.72c [-11.18, +11.38]** | +2.39c | 18.7% | 23.8% | 51.3% | 56.0% | 6.0% | 24 |
| `plan_blend_q50_p95` | after | 144 | **-1.51c [-4.28, +0.09]** | -0.68c | 0.0% | 34.2% | 0.0% | 18.7% | 16.2% | 40 |
| `plan_mid_q10_p95 ($10)` | before | 28 | **+4.27c [-7.60, +12.38]** | +10.07c | 50.0% | 28.6% | 31.0% | 35.1% | 8.9% | 16 |
| `plan_mid_q10_p95 ($10)` | after | 48 | **+2.20c [-7.10, +8.75]** | +6.85c | 55.6% | 16.3% | 0.0% | 20.8% | 14.9% | 36 |

Blend note: the first run's section 3.2 gave `plan_blend_q50_p95` a 54.71% reject-breaker share, and that column sums to 106%. The pre-change code gives 51.3% for the reject breaker and 56.0% for any breaker. The 54.7% does not reproduce.

### No-quote time, `plan_mid_q50_p95` (150 ms)

| State | Before (first run, section 3.2) | After (defaults) |
|---|---:|---:|
| quoting | 11.62% | 14.75% |
| outside moneyness band | 24.34% | 26.91% |
| breaker: reject rate / post-only | 25.81% | 0.00% |
| breaker: markout | 4.64% | 18.75% |
| venue book stale | 15.45% | 15.15% |
| one-sided book | 10.79% | 15.97% |
| nowcast off near 50c, last 120 s | 3.85% | 3.47% |
| other (delta/latency, last seconds, spot shock and stale, no book, too early, late zone, exits) | 3.50% | 5.02% |

The "other" line is the first run's grouping. Its categories are not exactly the same as the after breakdown.

### Exit sweep (after the change, 150 ms)

`exit_buffer` x `exit_min_qty`. Configured values are `buf=0.010 minq=3.0`. The before code ignored these knobs, and its sweep rows were all identical.

### $10 live (q_max=10, size=1), 150 ms

| Strategy | Fills | Ctr/win | Peak abs q | Net edge (95% CI) | RT/pair | LO % | LO win % | Exit % (f_exit) | Fee drag | Race % | Race edge | Quote up % | Reject-breaker time | Any-breaker time | PO Rej |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `buf=0.000 minq=0` | 48 | 3.1 | 3 | **+2.20c [-7.10, +8.75]** | +6.85c | 18.4% | 55.6% | 16.3% | 0.02c | 57.1% | +10.43c | 14.9% | 0.0% | 20.8% | 36 |
| `buf=0.000 minq=3` | 43 | 2.8 | 3 | **+1.38c [-9.51, +14.69]** | +0.81c | 28.9% | 61.5% | 8.9% | 0.04c | 62.2% | +10.39c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.000 minq=5` | 42 | 2.6 | 3 | **+4.60c [-8.27, +16.62]** | +4.08c | 38.1% | 68.8% | 0.0% | 0.00c | 69.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.005 minq=0` | 46 | 3.0 | 3 | **+2.67c [-8.26, +12.50]** | +12.26c | 20.8% | 50.0% | 12.5% | 0.02c | 60.4% | +9.14c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.005 minq=3` | 43 | 2.7 | 3 | **+3.52c [-8.36, +15.58]** | +3.00c | 34.9% | 66.7% | 2.3% | 0.01c | 67.4% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.005 minq=5` | 42 | 2.6 | 3 | **+4.60c [-8.27, +16.62]** | +4.08c | 38.1% | 68.8% | 0.0% | 0.00c | 69.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.010 minq=0` | 45 | 2.9 | 3 | **+3.23c [-8.20, +13.66]** | +8.41c | 26.1% | 58.3% | 8.7% | 0.01c | 63.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.010 minq=3` | 43 | 2.7 | 3 | **+3.52c [-8.36, +15.58]** | +3.00c | 34.9% | 66.7% | 2.3% | 0.01c | 67.4% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.010 minq=5` | 42 | 2.6 | 3 | **+4.60c [-8.27, +16.62]** | +4.08c | 38.1% | 68.8% | 0.0% | 0.00c | 69.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.020 minq=0` | 42 | 2.6 | 3 | **+4.60c [-8.27, +16.62]** | +4.08c | 38.1% | 68.8% | 0.0% | 0.00c | 69.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.020 minq=3` | 42 | 2.6 | 3 | **+4.60c [-8.27, +16.62]** | +4.08c | 38.1% | 68.8% | 0.0% | 0.00c | 69.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |
| `buf=0.020 minq=5` | 42 | 2.6 | 3 | **+4.60c [-8.27, +16.62]** | +4.08c | 38.1% | 68.8% | 0.0% | 0.00c | 69.0% | +9.17c | 14.9% | 0.0% | 18.8% | 39 |

### Phase 5 (q_max=50, size=10), 150 ms

| Strategy | Fills | Ctr/win | Peak abs q | Net edge (95% CI) | RT/pair | LO % | LO win % | Exit % (f_exit) | Fee drag | Race % | Race edge | Quote up % | Reject-breaker time | Any-breaker time | PO Rej |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `buf=0.000 minq=0` | 138 | 32.2 | 21 | **-1.38c [-5.51, +1.84]** | -0.61c | 9.1% | 44.7% | 28.2% | 0.08c | 48.5% | +8.12c | 14.7% | 0.0% | 18.7% | 31 |
| `buf=0.000 minq=3` | 138 | 32.2 | 21 | **-1.38c [-5.51, +1.84]** | -0.61c | 9.1% | 44.7% | 28.2% | 0.08c | 48.5% | +8.12c | 14.7% | 0.0% | 18.7% | 31 |
| `buf=0.000 minq=5` | 138 | 32.2 | 21 | **-1.38c [-5.51, +1.84]** | -0.61c | 9.1% | 44.7% | 28.2% | 0.08c | 48.5% | +8.12c | 14.7% | 0.0% | 18.7% | 31 |
| `buf=0.005 minq=0` | 107 | 31.6 | 24 | **-0.56c [-7.09, +6.23]** | +3.25c | 13.7% | 43.5% | 20.8% | 0.06c | 49.5% | +1.68c | 16.2% | 0.0% | 18.7% | 33 |
| `buf=0.005 minq=3` | 107 | 31.6 | 24 | **-0.56c [-7.09, +6.23]** | +3.25c | 13.7% | 43.5% | 20.8% | 0.06c | 49.5% | +1.68c | 16.2% | 0.0% | 18.7% | 33 |
| `buf=0.005 minq=5` | 107 | 31.6 | 24 | **-0.56c [-7.09, +6.23]** | +3.25c | 13.7% | 43.5% | 20.8% | 0.06c | 49.5% | +1.68c | 16.2% | 0.0% | 18.7% | 33 |
| `buf=0.010 minq=0` | 68 | 28.3 | 30 | **+0.28c [-8.98, +7.98]** | +2.37c | 19.2% | 49.4% | 9.5% | 0.02c | 57.4% | +0.19c | 15.1% | 0.0% | 20.8% | 33 |
| `buf=0.010 minq=3` | 68 | 28.3 | 30 | **+0.28c [-8.98, +7.98]** | +2.37c | 19.2% | 49.4% | 9.5% | 0.02c | 57.4% | +0.19c | 15.1% | 0.0% | 20.8% | 33 |
| `buf=0.010 minq=5` | 68 | 28.3 | 30 | **+0.28c [-8.98, +7.98]** | +2.37c | 19.2% | 49.4% | 9.5% | 0.02c | 57.4% | +0.19c | 15.1% | 0.0% | 20.8% | 33 |
| `buf=0.020 minq=0` | 53 | 26.3 | 30 | **-0.20c [-12.43, +9.88]** | +2.25c | 28.3% | 55.5% | 2.6% | 0.01c | 61.8% | +0.19c | 15.1% | 0.0% | 20.8% | 33 |
| `buf=0.020 minq=3` | 53 | 26.3 | 30 | **-0.20c [-12.43, +9.88]** | +2.25c | 28.3% | 55.5% | 2.6% | 0.01c | 61.8% | +0.19c | 15.1% | 0.0% | 20.8% | 33 |
| `buf=0.020 minq=5` | 53 | 26.3 | 30 | **-0.20c [-12.43, +9.88]** | +2.25c | 28.3% | 55.5% | 2.6% | 0.01c | 61.8% | +0.19c | 15.1% | 0.0% | 20.8% | 33 |

### Findings

1. **The reject breaker's false trip is gone.** Its share of time falls from 25.8% to 0.0% on `plan_mid_q50_p95`. Post-only rejects are 31 of 3,441 orders (0.9%), far under the 50% limit.
2. **Unblocking exposes adverse selection, not edge.** On `plan_mid_q50_p95`, fills rise from 76 to 138, round-trip capture falls from +2.29c to -0.61c per pair, and net edge moves from -0.40c to -1.38c. Both CIs span zero. The markout breaker now pauses 18.8% of the time (was 4.6%), and leftover P&L is -11.2c per contract. The first run's reading that the breaker was erasing edge does not hold.
3. **The configured exits meet the f_exit target.** With `exit_buffer=0.01` and `exit_min_qty=3`, f_exit is 9.5% at the Phase 5 scale (target 10% or less) and 2.3% at $10. The book-age guard blocked no exits on this day, so the rise in f_exit to 28.2% at defaults comes from the extra fills. At the Phase 5 scale, buffer is what moves f_exit: 28.2% at 0, 20.8% at 0.005, 9.5% at 0.01, 2.6% at 0.02. `exit_min_qty` has no effect at that scale, since positions are multiples of 10. At $10, peak positions are 3 contracts, so `min_qty=5` means no aggressive exits at all.

### Recommendation

- Keep `exit_buffer = 0.01` and `exit_min_qty = 3.0` in `config/live_us.toml`. These are the smallest buffer tested that meets f_exit of 10% or less at the Phase 5 scale, and `min_qty=3` cuts $10 f_exit from 8.7% to 2.3%. No config change. The P&L differences across the sweep fall inside the CIs, so the choice rests on the f_exit target, not on P&L.
- The markout breaker is now the binding constraint. It is not an exit knob, and it needs a look before any size or cap change.
- Phase 3 gate: unchanged, NOT PASSED.
