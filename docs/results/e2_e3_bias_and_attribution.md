# E2 Side-Bias Measurement, E3 P&L Attribution & Sensitivity, and 15-Day Cuts (Dec 6, 2026)

Three follow-ups to `docs/results/e3_first_run_20261206.md` and `docs/results/us_census_btc_provisional.md` using recorded Polymarket US data through trading day Dec 6 (2026-11-21 22:00 to 2026-12-06 22:00 UTC), all inside the 70% API taker rebate regime. Implemented in [e3_analysis.py](file:///Users/john/Workspace/pair-ladder/census/e3_analysis.py) and tested in [test_e3_analysis.py](file:///Users/john/Workspace/pair-ladder/tests/unit/test_e3_analysis.py).

## Summary of findings

1. **E2 tick-rule bias is negative (downward), not upward.** On identical Dec 6 E2-target fills in book-covered windows, `tick_only` understates true maker settlement edge relative to `quote_rule` by **-1.13c [-2.12, -0.19]** on BTC 5m (27 windows; **-1.66c [-3.36, -0.30]** on 100% quote-covered fills) and **-2.30c [-3.82, -1.29]** on BTC 15m (9 windows; **-2.96c [-4.91, -1.90]** on 100% quote-covered fills). Against exact venue stream sides (`stream_exact`), `tick_only` is likewise biased downward (**-1.77c** settlement / **-0.89c [-1.67, -0.28]** 30 s markout on BTC 5m; **-2.73c [-5.06, -0.73]** settlement on BTC 15m), whereas `quote_only` tracks `stream_exact` closely. **Mechanism:** tick-rule errors concentrate on counter-trend fills right after a book shift (`+5.97c` true maker edge on BTC 5m, `+8.44c` on BTC 15m; peaking at `+7.76c` / `+9.90c` on zero-tick errors), flipping large maker gains into fake losses. Thus the provisional Nov 22–Dec 5 E2 census is likely a **downward-biased lower bound** on average-maker edge, though exact multi-week magnitude still requires full-day recorded books.
2. **E3 with an inventory cap (`q_max = 50`) exposes decisive losses for a passive back-of-queue touch-joiner.** Baseline uncapped `size = 1, 250 ms` reproduces `e3_first_run_20261206.md` (`+0.35c [-3.45, +3.44]` on BTC 5m, `+0.73c [-1.62, +3.41]` on BTC 15m) with exact accounting identity (`max |RT + leftover - settlement| < 1e-13`), but its ±3.4c CI is dominated by uncapped directional settlement variance (`max|q| = 106` at size 1, `1,051` at size 10). Adding the plan's `q_max = 50` cap collapses leftover share from 12–14% to 0.7–3.3% and tightens CIs 5–15x, revealing **statistically significant negative edge at every latency (50–500 ms)**: BTC 5m `size = 10, q_max = 50` earns **-0.93c [-1.54, -0.34]** (250 ms) to **-1.08c [-1.60, -0.61]** (150 ms), driven by **negative round-trip spread capture (-1.00c to -1.47c/pair)** and **74–84% losing leftovers** (leftover win rate 16–26%, markout `-16c` to `-18c`). Reducing order latency alone (500 ms → 50 ms) increases fill volume ~2.2x without improving edge, because `queue_sim` cancels only after the venue book frame has already shifted.
3. **15-day E2 cuts (Nov 22–Dec 6) & ETH 15m:** Adding Dec 6 leaves BTC 5m E2 target at **+0.26c [+0.10, +0.42]** (4,295 windows; flat across the Nov 25 21:45 ET fee-page boundary: `+0.24c` before vs `+0.26c` after) and BTC 15m at **+0.13c [-0.13, +0.38]** (1,433 windows), where the Nov 25 regime flip persists (**-0.60c [-1.14, -0.08]** before vs **+0.35c [+0.06, +0.63]** after, day-cluster `[+0.12, +0.61]`). **ETH 15m** clears the `$2.3k` notional floor in 73.9% of windows (median `$4,535`) but has **no maker edge** (**-0.14c [-0.47, +0.18]** E2 target over 1,350 windows; 5 s markout **-0.09c [-0.16, -0.02]**; also negative on Dec 6 under `quote_rule` and `stream_exact`). ETH 15m is out.

---

## 1. E2 Direct Measurement of Tick-Rule Bias vs Quote-Rule & Stream-Exact Sides (Dec 6)

All Dec 6 settled windows with recorded books (27 BTC 5m, 9 BTC 15m) and/or recorded stream prints (42 BTC 5m, 15 BTC 15m) were scored on the **exact same Time & Sales fill rows** (E2 target buckets: `|p - 0.5| < 0.30`, `> 15 s` left) under four side modes:
- `tick_only`: pure tick rule (identical to the Nov 22–Dec 5 provisional census).
- `quote_rule`: quote rule from recorded books (`<= 2 s` old) with `tick` fallback.
- `quote_only`: strictly fills with a fresh recorded book (`quote` non-null, 100% quote-sided, zero tick fallback).
- `stream_exact`: venue trade-stream taker side propagated across the nanosecond fill group (`group_stream`, zero conflicts).

Future markout prices (5 s, 30 s) are computed on the full trade price path per market before filtering to E2 target buckets, matching `census/us_census.py`. Paired biases `edge(candidate) - edge(reference)` are estimated by window-clustered bootstrap on per-window P&L differences `(P_cand - P_ref) / Q` over identical contracts.

### 1.1 All E2-target fills in Dec 6 book-covered windows (`tick_only` vs `quote_rule` / `quote_only`)

| Product & scope | Windows | Contracts | Quote cov. | `tick_only` settle | `quote` settle | **Paired bias (`tick - quote`) settle** | **Paired bias 5 s mo** | **Paired bias 30 s mo** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| BTC 5m, all book windows (`quote_rule`) | 27 | 1,445,120 | 67.8% | -0.34c [-2.95, +2.14] | +0.79c [-2.07, +3.39] | **-1.13c [-2.12, -0.19]** (t=-2.18) | +0.11c [-0.05, +0.29] | -0.26c [-0.73, +0.14] |
| BTC 5m, fresh-book only (`quote_only`) | 27 | 980,119 | 100.0% | +0.28c [-3.48, +3.51] | +1.94c [-1.88, +5.45] | **-1.66c [-3.36, -0.30]** (t=-2.17) | +0.16c [-0.08, +0.48] | -0.38c [-1.06, +0.24] |
| BTC 5m, full-book windows (`quote_rule`) | 18 | 1,076,193 | 80.6% | -0.12c [-3.51, +3.07] | +1.09c [-2.48, +4.54] | **-1.21c [-2.41, -0.05]** (t=-1.91) | +0.16c [-0.06, +0.42] | -0.29c [-0.89, +0.22] |
| BTC 15m, all book windows (`quote_rule`) | 9 | 410,653 | 77.8% | -1.71c [-4.01, -0.43] | +0.60c [-1.74, +2.46] | **-2.30c [-3.82, -1.29]** (t=-3.41) | +0.25c [-0.02, +0.72] | -0.26c [-0.84, +0.22] |
| BTC 15m, fresh-book only (`quote_only`) | 9 | 319,530 | 100.0% | -1.62c [-4.43, -0.02] | +1.34c [-1.19, +3.79] | **-2.96c [-4.91, -1.90]** (t=-3.81) | +0.32c [-0.03, +0.94] | -0.33c [-1.10, +0.32] |
| BTC 15m, full-book windows (`quote_rule`) | 5 | 198,444 | 97.7% | -2.96c [-7.01, -0.84] | +0.59c [-3.42, +4.42] | **-3.54c [-5.98, -2.04]** (t=-3.07) | +0.41c [-0.11, +1.40] | -0.46c [-1.53, +0.50] |

On all fills (not just E2 target), the same downward settlement bias appears: BTC 5m `-0.17c [-0.70, +0.36]` (`-0.26c` on `quote_only`), BTC 15m `-1.09c [-1.70, -0.61]` (`-1.43c [-2.05, -0.96]` on `quote_only`).

### 1.2 Three-way check on the exact stream-sided subset (`tick_only` vs `quote` vs `stream_exact`, E2 target)

Evaluating all three modes on the exact same stream-sided fills confirms both that `tick_only` is biased downward against venue ground truth and that `quote_only` has much smaller bias:

| Product & subset | Win. | Contracts | `tick_only` settle | `quote` settle | `stream_exact` settle | `tick - stream` settle | `tick - stream` 30 s mo | `quote - stream` settle | `quote - stream` 5 s mo |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| BTC 5m, `stream_and_quote` (100% quote) | 27 | 544,748 | +3.29c | +4.31c | +5.05c | -1.77c [-3.47, +0.24] | **-0.89c [-1.67, -0.28]** | -0.74c [-1.41, +0.06] | +0.06c [-0.17, +0.23] |
| BTC 5m, all print windows (`stream_subset`, 60.9% quote) | 42 | 894,066 | +1.38c | +2.00c | +2.48c | -1.10c [-2.59, +0.48] | -0.50c [-1.09, +0.07] | -0.48c [-1.39, +0.65] | +0.04c [-0.15, +0.22] |
| BTC 15m, `stream_and_quote` (100% quote) | 9 | 159,851 | +0.57c | +2.24c | +2.71c | -2.14c [-4.60, +0.58] | -0.31c [-1.32, +0.55] | -0.46c [-0.96, +0.19] | -0.00c [-0.04, +0.02] |
| BTC 15m, book windows (`stream_subset`, 89.0% quote) | 9 | 179,519 | -0.07c | +1.42c | +2.65c | **-2.73c [-5.06, -0.73]** | -0.36c [-1.52, +0.61] | **-1.23c [-2.07, -0.46]** | -0.09c [-0.21, +0.01] |
| BTC 15m, all print windows (`stream_subset`, 64.1% quote) | 15 | 249,338 | +0.49c | +1.56c | +2.18c | -1.70c [-3.78, +0.60] | -0.24c [-1.16, +0.49] | -0.62c [-1.99, +1.38] | -0.10c [-0.22, +0.02] |

Notice that on `stream_and_quote` (zero tick fallback), `quote_only` matches `stream_exact` to within `0.00c–0.06c` on 5 s markout and `-0.46c` to `-0.74c` on settlement (versus `-1.77c` to `-2.14c` for `tick_only`). When `quote_rule` falls back to `tick` on uncovered fills (e.g., 11% fallback in BTC 15m `stream_subset`), the fallback pulls `quote_rule` downward toward `tick_only` (`-1.23c`).

### 1.3 Why tick-rule errors are positively correlated with true maker P&L

Let $e_i = \mathbb{I}[\text{tick}_i \neq \text{ref}_i]$ and $p_{\text{err}}$ be the contract-weighted error rate. Because a misclassified fill flips the sign of its P&L, the exact bias is $\text{edge}(\text{tick}) - \text{edge}(\text{ref}) = -2 p_{\text{err}} \mu_{\text{wrong}}$. Under the uncorrelated-error null ($\mu_{\text{wrong}} = \mu_{\text{ok}}$), `tick_only` would merely attenuate toward zero: $(1 - 2 p_{\text{err}})\cdot\text{edge}(\text{ref})$. Instead, misclassified fills have **much higher true maker settlement edge** than correctly classified fills:

| Comparison (E2 target, settlement) | Agree (fills / ctr) | `err_q` | `ref` edge on correct (`ok`) | `ref` edge on errors (`wrong`) | `wrong - ok` (95% CI) | Naive `(1-2p)*ref` | Actual `tick_only` | Excess vs naive | Weighted corr `r` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| BTC 5m `tick` vs `quote_only` (27w) | 83.3% / 86.1% | 13.9% | +1.29c | **+5.97c** | +4.68c [-0.64, +10.60] | +1.40c | +0.28c | -1.12c | +0.0320 |
| BTC 5m `tick` vs `quote_rule` (27w) | 88.3% / 90.5% | 9.5% | +0.25c | **+5.97c** | **+5.72c [+0.79, +10.86]** | +0.64c | -0.34c | -0.98c | +0.0342 |
| BTC 5m `tick` vs `stream_exact` (27w, `stream_and_quote`) | 81.2% / 88.4% | 11.6% | +4.72c | **+7.63c** | +2.92c [-3.84, +10.18] | +3.88c | +3.29c | -0.60c | +0.0185 |
| BTC 15m `tick` vs `quote_only` (9w) | 82.5% / 82.4% | 17.6% | -0.17c | **+8.44c** | **+8.60c [+5.16, +15.64]** | +0.87c | -1.62c | -2.49c | +0.0786 |
| BTC 15m `tick` vs `stream_exact` (9w, `stream_and_quote`) | 78.6% / 85.9% | 14.1% | +1.91c | **+7.57c** | +5.66c [-6.03, +18.41] | +1.94c | +0.57c | -1.37c | +0.0487 |

**Microstructure anatomy** (100% quote-covered E2-target fills, Dec 6):

| Product | `err=False, non-zero tick` | `err=False, zero tick` | `err=True, non-zero tick` | `err=True, zero tick` |
|---|---:|---:|---:|---:|
| BTC 5m (share of ctr / true `quote` edge) | 67.0% / +1.48c | 19.0% / +0.61c | 7.4% / **+4.41c** | 6.5% / **+7.76c** |
| BTC 15m (share of ctr / true `quote` edge) | 55.7% / +0.44c | 26.8% / -1.44c | 6.5% / **+5.96c** | 11.0% / **+9.90c** |

Both error modes hit the same economic fill type: **counter-trend takers trading against a fresh book shift.**
1. **Zero-tick errors (`+7.76c` on 5m, `+9.90c` on 15m):** When a 1c-spread book shifts up 1 tick (e.g., `0.49/0.50 → 0.50/0.51` after a buy at `0.50`), the new bid (`0.50`) equals the previous ask (`0.50`). A taker who sells into the new `0.50` bid prints a zero tick, so the tick rule mislabels it as another buy. Because those takers are fading a fresh move, the maker earns large settlement gains, which the tick rule flips into fake losses.
2. **Non-zero-tick errors (`+4.41c` on 5m, `+5.96c` on 15m):** When the book jumps multiple ticks without intermediate prints (`0.49/0.50 → 0.52/0.53`), a taker selling into the new `0.52` bid prints above `0.50` (an uptick), so the tick rule again mislabels a counter-trend seller as a buyer.

Notice why 5 s markout bias is small (`+0.11c` to `+0.32c` on `all_fills`, `-0.01c` to `-0.15c` on `stream_subset`): at 5 s, immediate post-trade adverse selection dominates on both `ok` and `wrong` fills, whereas by 30 s and settlement the counter-trend drift fully materializes.

**Implication for Nov 22–Dec 5 provisional E2:** The provisional tick-rule census (`+0.25c` BTC 5m, `+0.14c` BTC 15m) is biased **downward**, not upward — true all-maker edge is almost certainly *higher* than reported there. However, this is only one trading day (27 / 9 windows), so do not apply a fixed additive correction to Nov 22–Dec 5; instead, re-run E2 with `quote_rule` once full-day books accumulate. More importantly, **average-maker edge does not settle our gate — E3 back-of-queue attribution does (Section 2).**

---

## 2. E3 Round-Trip Spread Capture vs Leftover Markout & Sensitivity Sweep (Dec 6)

On the Dec 6 full-book windows (18 BTC 5m, 5 BTC 15m; identical window set and `infer_sides` inputs as `pl us-e3`), we decompose each window's `SimFill` stream via FIFO pairing (`census.e3_analysis.attribute_window`) into:
- **Round-trip spread capture**: $\sum m_r (p_{s,r} - p_{b,r})$ across `round_trip_pairs` ($2 \times$ pairs = `round_trip_contracts` legs).
- **Leftover inventory markout**: $\sum l_j \cdot \text{pnl}_j$ over open lots carried to settlement (`leftover_contracts = |Q_B - Q_S|`), plus contract-weighted `leftover_win_rate`.
- **Exact identity**: `round_trip_pnl + leftover_pnl == settlement_pnl` per window (verified `< 7e-12` across all 48 sweep runs below).

We then sweep latencies `(50, 150, 250, 500 ms)`, quote sizes `(1, 10, 50)`, and inventory cap `q_max` (`None` uncapped vs `50` contracts, pulling the increasing side and capping order size at headroom so `|q| <= 50` at all times).

### 2.1 Baseline uncapped attribution (`size = 1, latency = 250 ms, q_max = None`)

| Metric (95% window bootstrap CI) | BTC 5m (18 windows) | BTC 15m (5 windows) |
|---|---:|---:|
| Contracts / window (peak `\|q\|`) | 164.1 (105.7) | 91.0 (13.6) |
| Round-trip share / Leftover share | 86.7% / 13.3% | 91.7% / 8.3% |
| RT spread capture per pair (`sell - buy`) | +0.34c [-2.40, +2.78] | -0.33c [-3.10, +2.66] |
| RT contribution per total contract | +0.15c [-1.03, +1.13] | -0.15c [-1.42, +1.18] |
| Leftover markout per leftover contract | +1.53c [-20.83, +26.40] | +10.62c [-21.90, +29.72] |
| Leftover contribution per total contract | +0.20c [-3.25, +3.20] | +0.88c [-1.23, +3.54] |
| Leftover win rate (v1 failed at 38% win / 62% loss) | 45.8% [18.5%, 73.2%] | 62.2% [0.0%, 96.0%] |
| **Total settlement edge** (matches `e3_first_run_20261206.md`) | **+0.35c [-3.45, +3.44]** | **+0.73c [-1.62, +3.41]** |
| Max accounting identity error | `7.2e-14` | `3.8e-15` |

### 2.2 BTC 5m sensitivity sweep (18 full-book windows)

| `q_max` | Size | Lat (ms) | Ctr/win | Peak `\|q\|` | RT % | RT/pair | RT contrib | LO % | LO win % | LO markout | LO contrib | **Total edge (95% CI)** |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| none | 1 | 50 | 270.1 | 170.7 | 88.0% | +0.39c | +0.17c | 12.0% | 39.3% | -2.15c | -0.26c | -0.08c [-3.75, +2.93] |
| none | 1 | 150 | 200.2 | 122.7 | 88.1% | -0.02c | -0.01c | 11.9% | 44.3% | +2.18c | +0.26c | +0.25c [-3.26, +3.09] |
| none | 1 | 250 | 164.1 | 105.7 | 86.7% | +0.34c | +0.15c | 13.3% | 45.8% | +1.53c | +0.20c | +0.35c [-3.45, +3.44] |
| none | 1 | 500 | 112.3 | 70.0 | 87.5% | +0.11c | +0.05c | 12.5% | 43.4% | +1.98c | +0.25c | +0.30c [-3.50, +3.31] |
| none | 10 | 50 | 2,619.3 | 1,710.7 | 88.2% | +0.37c | +0.16c | 11.8% | 39.3% | -2.36c | -0.28c | -0.12c [-3.76, +2.84] |
| none | 10 | 150 | 1,941.0 | 1,220.7 | 88.3% | +0.11c | +0.05c | 11.7% | 42.9% | -0.15c | -0.02c | +0.03c [-3.42, +2.87] |
| none | 10 | 250 | 1,597.4 | 1,050.7 | 86.7% | +0.42c | +0.18c | 13.3% | 46.0% | +1.15c | +0.15c | +0.33c [-3.52, +3.41] |
| none | 10 | 500 | 1,089.7 | 705.0 | 86.4% | -0.02c | -0.01c | 13.6% | 45.5% | +3.06c | +0.42c | +0.41c [-3.64, +3.68] |
| none | 50 | 50 | 12,299.2 | 8,652.0 | 88.5% | +0.08c | +0.04c | 11.5% | 35.5% | -5.53c | -0.64c | -0.60c [-4.15, +2.27] |
| none | 50 | 150 | 9,151.3 | 6,162.0 | 88.4% | -0.01c | -0.00c | 11.6% | 39.3% | -3.56c | -0.41c | -0.42c [-3.88, +2.42] |
| none | 50 | 250 | 7,560.8 | 5,250.7 | 86.9% | +0.33c | +0.14c | 13.1% | 43.7% | -0.93c | -0.12c | +0.02c [-3.82, +3.06] |
| none | 50 | 500 | 5,176.8 | 3,545.0 | 85.5% | -0.04c | -0.02c | 14.5% | 43.5% | +0.33c | +0.05c | +0.03c [-4.23, +3.44] |
| **50** | 1 | 50 | 246.4 | 50.0 | 90.7% | +0.07c | +0.03c | 9.3% | 35.3% | -9.69c | -0.90c | -0.87c [-3.43, +1.50] |
| **50** | 1 | 150 | 191.6 | 50.0 | 89.5% | +0.11c | +0.05c | 10.5% | 42.4% | -0.82c | -0.09c | -0.04c [-2.93, +2.78] |
| **50** | 1 | 250 | 159.2 | 50.0 | 88.9% | +0.02c | +0.01c | 11.1% | 41.1% | -1.72c | -0.19c | -0.18c [-3.27, +2.78] |
| **50** | 1 | 500 | 110.8 | 50.0 | 88.7% | -0.14c | -0.06c | 11.3% | 39.5% | -0.74c | -0.08c | -0.15c [-3.55, +2.82] |
| **50** | **10** | 50 | 1,737.9 | 50.0 | 98.1% | **-1.47c** | -0.72c | 1.9% | **16.4%** | -16.93c | -0.32c | **-1.05c [-1.49, -0.67]** |
| **50** | **10** | 150 | 1,344.6 | 50.0 | 97.9% | **-1.44c** | -0.71c | 2.1% | **25.9%** | -17.77c | -0.37c | **-1.08c [-1.60, -0.61]** |
| **50** | **10** | 250 | 1,122.1 | 50.0 | 97.2% | **-1.00c** | -0.48c | 2.8% | **25.6%** | -15.99c | -0.45c | **-0.93c [-1.54, -0.34]** |
| **50** | **10** | 500 | 798.1 | 50.0 | 96.7% | **-1.21c** | -0.58c | 3.3% | **25.6%** | -15.90c | -0.52c | **-1.11c [-1.91, -0.42]** |
| **50** | **50** | 50 | 5,429.4 | 50.0 | 99.2% | **-2.11c** | -1.05c | 0.8% | **6.5%** | -23.41c | -0.19c | **-1.23c [-1.41, -1.01]** |
| **50** | **50** | 150 | 4,196.1 | 50.0 | 99.3% | **-2.06c** | -1.02c | 0.7% | **0.0%** | -35.90c | -0.25c | **-1.28c [-1.49, -1.05]** |
| **50** | **50** | 250 | 3,573.0 | 50.0 | 99.2% | **-2.14c** | -1.06c | 0.8% | **18.6%** | -17.24c | -0.14c | **-1.21c [-1.42, -0.96]** |
| **50** | **50** | 500 | 2,491.0 | 50.0 | 98.6% | **-1.99c** | -0.98c | 1.4% | **8.1%** | -29.90c | -0.41c | **-1.39c [-1.70, -1.05]** |

### 2.3 BTC 15m sensitivity sweep (5 full-book windows; selected rows)

| `q_max` | Size | Lat (ms) | Ctr/win | Peak `\|q\|` | RT % | RT/pair | RT contrib | LO % | LO win % | LO markout | LO contrib | **Total edge (95% CI)** |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| none | 1 | 250 | 91.0 | 13.6 | 91.7% | -0.33c | -0.15c | 8.3% | 62.2% | +10.62c | +0.88c | +0.73c [-1.62, +3.41] |
| none | 10 | 250 | 852.2 | 157.9 | 91.6% | +0.03c | +0.01c | 8.4% | 62.9% | +10.25c | +0.87c | +0.88c [-2.18, +3.61] |
| none | 50 | 250 | 3,850.4 | 693.0 | 90.5% | -0.66c | -0.30c | 9.5% | 45.8% | +0.37c | +0.04c | -0.26c [-3.26, +2.41] |
| **50** | **10** | 50 | 1,092.4 | 50.0 | 96.3% | -0.82c | -0.40c | 3.7% | 50.0% | -0.15c | -0.01c | -0.40c [-1.18, +0.75] |
| **50** | **10** | 150 | 899.8 | 50.0 | 95.1% | -0.53c | -0.25c | 4.9% | 54.5% | +4.69c | +0.23c | -0.02c [-1.25, +1.38] |
| **50** | **10** | 250 | 742.5 | 50.0 | 95.5% | -1.07c | -0.51c | 4.5% | 40.5% | -6.09c | -0.28c | -0.79c [-1.81, +1.13] |
| **50** | **50** | 50 | 3,539.4 | 50.0 | 98.9% | **-1.53c** | -0.76c | 1.1% | 25.0% | -13.59c | -0.15c | **-0.91c [-1.14, -0.41]** |
| **50** | **50** | 150 | 2,879.9 | 50.0 | 98.6% | **-1.69c** | -0.83c | 1.4% | 25.0% | -11.59c | -0.16c | **-0.99c [-1.33, -0.45]** |
| **50** | **50** | 250 | 2,381.4 | 50.0 | 97.9% | **-1.75c** | -0.85c | 2.1% | 20.0% | -15.40c | -0.32c | **-1.18c [-1.60, -0.52]** |
| **50** | **50** | 500 | 1,884.4 | 50.0 | 97.9% | **-2.14c** | -1.05c | 2.1% | 48.9% | +3.44c | +0.07c | **-0.98c [-2.36, -0.18]** |

### 2.4 Reading the E3 sensitivity results

1. **Fill rate scales sharply with latency and nearly linearly with quote size up to 10.** Moving from 500 ms to 50 ms raises uncapped BTC 5m fill rate 2.4x (`112 → 270` ctr/win at `size = 1`, `1,090 → 2,619` at `size = 10`). Scaling quote size `1 → 10` multiplies uncapped volume by 9.7x (`164 → 1,597` at 250 ms); scaling `10 → 50` multiplies by 4.7x (`1,597 → 7,561`) because queue depth starts binding on partial fills. With `q_max = 50`, `size = 10` at 150 ms fills `1,345` ctr/win (~387k/day if all 288 windows looked like these 18 — well above the plan's capacity need if edge were positive).
2. **Why `q_max = 50` reveals negative edge so cleanly (even on 18 windows):** Uncapped touch-joining accumulates `1,000–8,650` contracts of directional inventory, burying adverse selection under ±3.5c of settlement coin-flip variance. Capping `|q| <= 50` cuts leftover volume to 0.7–3.3% and shrinks CIs to ±0.2c–0.6c, exposing what actually happens to a passive back-of-queue touch-joiner:
   - **Negative round-trip capture (`-1.0c` to `-2.1c/pair`):** Because back-of-queue fills happen disproportionately when informed flow sweeps through the touch, the maker buys high (or sells low), hits `q_max`, pulls the entry side, and then unwinds at the *worse* post-move touch — locking in a negative spread on the round trip itself.
   - **Severely adverse leftovers (`16–26%` win rate at `size = 10`, `0–19%` at `size = 50`):** The 1–3% of volume left unhedged at window close is overwhelmingly the side swept right before the market ran to 0 or 1 (`-16c` to `-36c` markout per leftover contract).
3. **Why faster latency alone does not fix `queue_sim`:** `queue_sim` only cancels *after* the venue book frame moves (~100 ms cadence); it has no spot/index nowcast cancel-first and no quote-widening or skew. Lower latency merely places the phantom order into the queue earlier ahead of the same toxic sweeps.
4. **Gate takeaway:** Under Section 11 E3's rule (*"back-of-queue edge below 0.3c, or expected round-trip capture minus leftover loss below 0.3c: stop"*), a **naive touch-joining back-of-queue maker fails decisively** on these 18 windows once realistic inventory caps are enforced (`t = -3.0` to `-5.0`). Before drawing a final project Stop, we need full-day books (hundreds of windows) AND must test E3 with **spot/nowcast cancel-first** (plan 7.4) and **off-50c quoting (`|p - 0.5| in [0.20, 0.40]`)** in Phase 3's backtester.

---

## 3. E2 15-Day Updated Cuts (Nov 22–Dec 6) & ETH 15m Check

All 15 trading days (`2026-11-21 22:00` to `2026-12-06 22:00 UTC`), single API fee program (`api-taker-rebate-70pct`). Sides are 99.6% `tick` rule (`0.3%` stream, `0.1%` quote on Dec 6), so Section 1's downward tick-rule bias caveat applies to every row below.

### 3.1 Full 15-day summary and Nov 25 regime split (open question 13: `Nov 26 02:45 UTC` = Nov 25 21:45 ET)

| Product & slice | Windows | Target ctr | **E2 target (window 95% CI)** | Day-cluster 95% CI | All fills | Target 5 s mo | Target 30 s mo |
|---|---:|---:|---:|---:|---:|---:|---:|
| **BTC 5m — Full 15d** | 4,295 | 370.9M | **+0.26c [+0.10, +0.42]** (t=+3.13) | [+0.07, +0.44] (16d) | +0.26c [+0.16, +0.36] | +0.13c [+0.09, +0.16] | +0.21c [+0.15, +0.28] |
| BTC 5m — Before Nov 26 02:45 | 1,195 | 91.4M | +0.24c [-0.11, +0.59] (t=+1.33) | [-0.12, +0.59] (6d) | +0.30c [+0.10, +0.50] | +0.16c [+0.09, +0.22] | +0.18c [+0.03, +0.32] |
| BTC 5m — After Nov 26 02:45 | 3,100 | 279.6M | +0.26c [+0.08, +0.45] (t=+2.87) | [+0.03, +0.48] (11d) | +0.25c [+0.15, +0.36] | +0.12c [+0.08, +0.16] | +0.23c [+0.15, +0.30] |
| BTC 5m — Dec 6 only | 288 | 19.7M | +0.47c [-0.14, +1.04] (t=+1.58) | n/a | +0.10c [-0.24, +0.44] | +0.07c [-0.06, +0.19] | +0.28c [+0.06, +0.50] |
| **BTC 15m — Full 15d** | 1,433 | 115.9M | **+0.13c [-0.13, +0.38]** (t=+0.96) | [-0.19, +0.41] (16d) | +0.27c [+0.10, +0.45] | +0.08c [+0.03, +0.12] | +0.18c [+0.10, +0.25] |
| BTC 15m — Before Nov 26 02:45 | 399 | 27.0M | **-0.60c [-1.14, -0.08]** (t=-2.12) | [-1.19, +0.16] (6d) | -0.21c [-0.55, +0.12] | -0.07c [-0.19, +0.03] | +0.06c [-0.10, +0.21] |
| BTC 15m — After Nov 26 02:45 | 1,034 | 88.9M | **+0.35c [+0.06, +0.63]** (t=+2.32) | [+0.12, +0.61] (11d) | +0.42c [+0.21, +0.61] | +0.12c [+0.08, +0.17] | +0.21c [+0.14, +0.29] |
| BTC 15m — Dec 6 only | 96 | 7.5M | -0.01c [-0.93, +0.92] (t=-0.03) | n/a | -0.02c [-0.64, +0.61] | -0.08c [-0.27, +0.08] | +0.06c [-0.22, +0.31] |
| **ETH 15m — Full 15d*** | 1,350 | 8.6M | **-0.14c [-0.47, +0.18]** (t=-0.81) | [-0.45, +0.18] (16d) | +0.00c [-0.22, +0.25] | **-0.09c [-0.16, -0.02]** | -0.09c [-0.23, +0.03] |
| ETH 15m — Before Nov 26 02:45 | 399 | 2.5M | -0.35c [-0.96, +0.22] (t=-1.17) | [-0.81, -0.04] (6d) | +0.06c [-0.40, +0.51] | +0.06c [-0.09, +0.21] | -0.00c [-0.26, +0.23] |
| ETH 15m — After Nov 26 02:45 | 951 | 6.1M | -0.05c [-0.46, +0.37] (t=-0.25) | [-0.48, +0.33] (11d) | -0.02c [-0.30, +0.25] | **-0.15c [-0.23, -0.08]** | -0.13c [-0.28, +0.03] |

*\*ETH 15m includes 1,337 windows from Nov 22–Dec 5 plus 13 settled windows on Dec 6 recorded by `pl us-record` (`pl us-settle` on Dec 6 was run only for BTC). Per-window taker notional: BTC 5m median `$81,186` (100% `>= $2.3k`), BTC 15m median `$63,917` (100% `>= $2.3k`), ETH 15m median `$4,535` (73.9% `>= $2.3k`).*

### 3.2 15-day edge by `|p - 0.5|` moneyness bucket (all fills, settlement / 5 s markout)

| `\|p - 0.5\|` bucket | BTC 5m (4,295w) | BTC 15m (1,433w) | ETH 15m (1,350w) |
|---|---:|---:|---:|
| `0.00–0.10` | +0.11c [-0.15, +0.36] / mo5 +0.05c | -0.01c [-0.41, +0.39] / mo5 -0.08c | -0.02c [-0.58, +0.54] / mo5 **-0.16c** |
| `0.10–0.20` | +0.21c [-0.05, +0.48] / mo5 +0.15c | -0.13c [-0.55, +0.33] / mo5 +0.14c | -0.27c [-0.90, +0.37] / mo5 -0.08c |
| `0.20–0.30` | **+0.54c [+0.27, +0.82]** / mo5 +0.23c | **+0.63c [+0.13, +1.12]** / mo5 +0.25c | -0.15c [-0.71, +0.45] / mo5 +0.01c |
| `0.30–0.40` | **+0.49c [+0.25, +0.74]** / mo5 +0.28c | **+0.91c [+0.46, +1.35]** / mo5 +0.39c | +0.24c [-0.26, +0.74] / mo5 +0.18c |
| `0.40+` | +0.17c [+0.04, +0.30] / mo5 +0.31c | +0.25c [+0.01, +0.49] / mo5 +0.27c | +0.16c [-0.15, +0.52] / mo5 +0.24c |

### 3.3 Takeaways from 15-day cuts & ETH 15m

- **BTC 5m:** Adding Dec 6 keeps the 15-day E2 target at `+0.26c [+0.10, +0.42]` with zero sign of a break at Nov 25 21:45 ET (`+0.24c` before vs `+0.26c` after; 5 s and 30 s markouts strongly positive in both halves). Edge remains concentrated in `|p - 0.5| in [0.20, 0.40]` (`+0.54c` and `+0.49c`).
- **BTC 15m:** The Nov 25 split remains striking (`-0.60c` before vs `+0.35c [+0.06, +0.63]` after, with day-cluster CI `[+0.12, +0.61]` and 5 s markout jumping from `-0.07c` to `+0.12c [+0.08, +0.17]`). Open question 13 remains worth clarifying with venue support before pooling pre- and post-Nov 26 BTC 15m data.
- **ETH 15m is not viable:** Even before queue-position losses, ETH 15m all-maker E2 target is `-0.14c [-0.47, +0.18]` with significantly negative 5 s markouts (`-0.09c [-0.16, -0.02]` overall, `-0.15c [-0.23, -0.08]` post-Nov 26), and no moneyness bucket clears `+0.25c`. On the 7 Dec 6 ETH 15m windows with recorded books, exact quote-rule and stream sides confirm negative edge (`quote_rule` `-8.07c`, `stream_exact` `-5.47c`, 5 s markout `-2.4c` to `-2.6c`), ruling out a hidden tick-rule artifact. Focus solely on BTC 5m (and post-Nov 26 BTC 15m once full-day books exist).
