# E7 first run: toxicity signals on Polymarket US (Dec 6, 2026)

**One short overlap (20 BTC 5m windows, 7 BTC 15m windows): this establishes the causal E7
pipeline and power budget, not a gate pass.** No signal reliably clears the E7 decision
rule (`>= +0.10c/contract` out-of-sample markout improvement) across sensitivity checks,
so `[live]` toxicity weight `c2` stays **0** until multi-day full-day book recording is in
place.

## Data and overlap

Data sources (strictly Polymarket US + Coinbase public feeds; no third-party exchange data
with venue-restricted terms):

- **Coinbase Advanced Trade** (`data/signals/coinbase/`): `BTC-USD` spot (380,590 trades,
  105,054 ticker frames) and `BIP-20DEC30-CDE` US perpetual-style BTC future (12,903
  trades, 31,452 ticker frames), `2026-12-06 19:04:02` to `23:55:44 UTC`.
  - **Maker-side inversion verified on the wire:** Coinbase `market_trades.side` is the
    resting (maker) order's side on *both* products. Against the preceding ticker:
    - `BTC-USD`: `BUY` hit the bid 165,960 times vs ask 21,272; `SELL` lifted the ask
      162,985 vs bid 19,882.
    - `BIP-20DEC30-CDE`: `BUY` hit the bid 4,440 vs ask 826; `SELL` lifted the ask 5,308
      vs bid 526; 100 `UNKNOWN_ORDER_SIDE` rows are dropped.
    - Therefore `side == "SELL"` is signed `+1` (taker bought, bullish) and `side == "BUY"`
      is signed `-1` (taker sold, bearish).
- **Polymarket US** (`data/us/btc-5m/`, `data/us/btc-15m/`, `data/us/raw_ws/`): Dec 6
  Time & Sales (through `22:00 UTC`), settled market outcomes (`up_won`), stream `trades`,
  recorded `books`, and `raw_ws` frames for hidden-fill `stats.sharesTraded` steps.
  Book frames stopped intermittently after `21:05 UTC` and halted broadly after `21:16 UTC`
  (open question 14), limiting complete-overlap windows.

### Overlap sample (E2 target bucket: `|mid - 0.5| < 0.30`, `> 15s` left, fresh causal book `<= 2s`)

| Measure | BTC 5m (primary) | BTC 15m | BTC 5m (stream-only check) |
|---|---|---|---|
| Overlap window (UTC) | `19:36:14` – `21:49:25` | `19:36:15` – `21:03:27` | `19:36:14` – `22:41:37` |
| Windows | **20** | **7** | **21** |
| Fills / contracts | 29,333 / 766,473 | 50,715 / 282,250 | 20,437 / 353,902 |
| Side sources (% contracts) | stream 52.6%, quote 46.4%, tick 1.1% | stream 46.7%, quote 52.0%, tick 1.3% | stream 100.0% |
| Valid 5s book-mid markouts | 28,470 (97.1%) | 50,475 (99.5%) | 19,992 (97.8%) |
| Baseline 1s markout | −0.105c [−0.451, +0.313] | −0.520c [−0.810, −0.278] | +0.806c [+0.605, +1.080] |
| Baseline **5s markout** | **−0.644c** [−0.992, −0.203] | **−0.564c** [−1.534, −0.068] | +0.392c [−0.198, +1.152] |
| Baseline 30s markout | +0.813c [−0.191, +1.981] | +0.093c [−1.165, +1.030] | +3.397c [+1.922, +5.195] |
| Baseline **to-settlement** | **+0.880c** [−2.828, +4.682] | **+0.214c** [−2.828, +2.092] | +4.111c [−0.387, +9.281] |

Because recorded books are present for every fill in this overlap, **98.9%** (5m) and
**98.7%** (15m) of contracts use exact stream sides or 95–99%-accurate quote-rule sides
rather than the noisy tick rule. Notice also the stark baseline split: all-maker 5s
markout is **−0.644c** (clear short-horizon adverse selection), whereas stream-only
(retail-facing) fills average **+0.392c** at 5s and **+4.111c** to settlement.

## Method

Pipeline: [analytics/toxicity.py](file:///Users/john/Workspace/pair-ladder/analytics/toxicity.py).

1. **Strict causality:** Every signal uses only messages with local receive timestamp
   `recv_ms < fill_ms - lead_ms` (primary `lead_ms = 0`, sensitivity `lead_ms = 50` ms for
   cancel-ack latency). Same-venue PM-US signals (stream prints, book frames, hidden-fill
   steps) additionally require exchange timestamp strictly earlier than the fill's `ts_ns`,
   preventing a fill's own print or book delta from leaking.
2. **Direction alignment:** Every directional signal is multiplied by `taker_sign` (`+1` if
   `taker_buys_up` / maker sold Up, `-1` if maker bought Up) so **positive values always
   predict negative maker markout**. Signed volume signals (`*_vol_*`) use the monotonic odd
   compression `sign(v) * log1p(|v|)` so quantile filters are invariant while single block
   prints cannot hijack linear slopes (on raw `cb_perp_vol_5s`, one 7,588-contract print in
   a single window collapsed the Liang-Zeger sandwich SE by 12x; univariate SEs additionally
   take `max(se_sandwich, se_cluster_bootstrap)`). `book_spread` is undirected and learns
   its adverse tail strictly inside each training fold.
3. **Out-of-sample evaluation:** 5-fold contiguous chronological window blocks (with
   leave-one-window-out `n_folds = 20` as a sensitivity check). Inside each fold, skip
   thresholds (10%, 20%, 30% contract-weighted quantiles) and combined model weights
   (`combined_ridge` weighted L2 regression; `combined_equal` zero-weight standardized
   composite) are fitted on training windows only and evaluated on held-out windows.
   Markout lift (`kept_edge - base_edge`, in cents/contract) uses a **paired
   window-clustered bootstrap** (2,000 replicates) so shared window-outcome variance cancels
   properly inside each resampled window.

## BTC 5m results (20 windows, 5-fold chronological CV, `lead_ms = 0`)

### All 5 signal families: univariate predictability and OOS 20% skip-filter lift

Under direction alignment, a useful toxicity signal has **negative** `b_1sd` (cents/contract
markout change per +1 SD of adverse signal) and **positive** OOS filter lift (`>= +0.10c`
with 95% CI above 0).

| Family | Signal | 5s `b_1sd` (`t`) | 5s OOS lift @ 20% skip [95% CI] | Settle `b_1sd` (`t`) | Settle OOS lift @ 20% skip [95% CI] | E7 (>= +0.1c) |
|---|---|---:|---:|---:|---:|---|
| 1. CB Spot | `cb_spot_flow_1s` | −0.495c (−1.45) | +0.122c [−0.331, +0.564] | +1.139c (+0.30) | +0.070c [−2.908, +2.880] | no |
| 1. CB Spot | `cb_spot_flow_5s` | +0.060c (+0.10) | +0.070c [−0.302, +0.467] | +1.320c (+0.30) | +0.361c [−3.035, +4.356] | no |
| 1. CB Spot | **`cb_spot_vol_1s`** | **−1.426c (−2.18)** | **+0.503c [+0.047, +0.927]** | −0.808c (−0.34) | −0.104c [−2.188, +1.675] | 5s only* |
| 1. CB Spot | `cb_spot_vol_5s` | −0.905c (−1.23) | +0.267c [−0.403, +0.976] | −2.791c (−1.08) | +0.975c [−0.918, +3.461] | no |
| 2. CB Perp | `cb_perp_flow_1s` | −0.105c (−0.33) | −0.006c [−0.199, +0.197] | +0.766c (+0.32) | −0.357c [−1.630, +0.802] | no |
| 2. CB Perp | `cb_perp_flow_5s` | −0.389c (−0.77) | +0.158c [−0.165, +0.489] | +1.008c (+0.41) | +0.349c [−0.728, +1.423] | no |
| 2. CB Perp | `cb_perp_vol_5s` | −0.210c (−0.35) | −0.188c [−0.587, +0.190] | +0.371c (+0.11) | −1.407c [−3.578, +0.584] | no |
| 2. CB Perp | `perp_spot_basis_chg_5s` | −0.738c (−1.29) | +0.200c [−0.145, +0.581] | +0.474c (+0.33) | +0.235c [−1.321, +1.477] | no |
| 3. PM Flow | `pm_trade_imb_1s` | −0.091c (−0.24) | +0.282c [−0.114, +0.671] | +4.104c (+2.12) | −1.150c [−2.729, +0.144] | no |
| 3. PM Flow | `pm_trade_imb_5s` | −0.027c (−0.07) | −0.026c [−0.336, +0.257] | +3.746c (+1.32) | −1.329c [−3.551, +0.499] | no |
| 4. Book | `book_spread` | −0.034c (−0.16) | −0.146c [−0.391, +0.045] | −0.064c (−0.11) | −0.700c [−1.835, +0.389] | no |
| 4. Book | `book_touch_imb` | +0.079c (+0.43) | +0.029c [−0.150, +0.226] | +1.563c (+0.70) | +0.013c [−1.684, +1.384] | no |
| 5. Hidden | `hidden_fill_5s` | −0.622c (−1.47) | +0.155c [−0.110, +0.422] | −0.452c (−0.11) | +0.687c [−2.125, +4.055] | no |
| 5. Hidden | `hidden_fill_vol_5s` | −0.526c (−0.99) | +0.109c [−0.253, +0.504] | +0.676c (+0.16) | +0.337c [−3.484, +4.318] | no |
| Combined | `combined_equal` | — | +0.186c [−0.301, +0.681] | — | −1.200c [−3.150, +0.608] | no |
| Combined | `combined_ridge` | — | +0.080c [−0.203, +0.412] | — | −2.687c [−4.470, −0.387] | no |

\* `cb_spot_vol_1s` passes on 5s markout at `lead_ms = 0` under 5-fold CV, but does not
retain a lower bound above 0 under `lead_ms = 50` ms, LOWO, BTC 15m, or settlement (below).

### Diagnostic horizons (1s and 30s) and skip-rate sweep (BTC 5m)

- **Diagnostic 1s and 30s markouts (univariate `b_1sd`):** `cb_spot_vol_1s` is consistently
  adverse across every short horizon: **−0.763c** (`t = −2.07`) at 1s, **−1.426c**
  (`t = −2.18`) at 5s, and **−2.910c** (`t = −2.57`) at 30s. `cb_spot_vol_5s` shows
  **−0.681c** (`t = −3.09`) at 1s and **−2.298c** (`t = −1.74`) at 30s. `hidden_fill_5s`
  shows **−0.335c** (`t = −1.99`) at 1s.
- **10% and 30% skip rates (5s markout, BTC 5m):**
  - At **10% skip**: `cb_spot_vol_5s` lifts **+0.443c [+0.035, +0.940]** (skipped 10% tail
    averaged **−4.61c** at 5s), `pm_trade_imb_1s` +0.270c [−0.088, +0.665], `cb_spot_flow_5s`
    +0.159c [−0.029, +0.405], `perp_spot_basis_chg_5s` +0.135c [−0.082, +0.399],
    `hidden_fill_vol_5s` +0.122c [−0.117, +0.386], `cb_spot_vol_1s` +0.117c [−0.194, +0.488].
  - At **30% skip**: `cb_spot_vol_1s` +0.434c [−0.063, +0.893], `cb_spot_flow_1s` +0.332c
    [−0.071, +0.722], `hidden_fill_vol_5s` +0.310c [−0.217, +0.906], `hidden_fill_5s`
    +0.276c [−0.067, +0.655], `perp_spot_basis_chg_5s` +0.217c [−0.162, +0.626].

### Sensitivity checks on BTC 5m (5s markout OOS lift @ 20% skip)

| Signal | Primary (5-fold, `lead=0`) | `lead_ms = 50` ms | LOWO (20-fold) | Stream-only (21w) |
|---|---:|---:|---:|---:|
| `cb_spot_vol_1s` | +0.503c [+0.047, +0.927] | +0.400c [−0.057, +0.821] | +0.436c [−0.009, +0.853] | +0.082c [−0.155, +0.300] |
| `cb_spot_vol_5s` | +0.267c [−0.403, +0.976] | +0.228c [−0.424, +0.914] | +0.295c [−0.304, +0.973] | +0.059c [−0.375, +0.514] |
| `perp_spot_basis_chg_5s` | +0.200c [−0.145, +0.581] | +0.261c [−0.086, +0.664] | +0.131c [−0.206, +0.508] | +0.161c [−0.149, +0.587] |
| `pm_trade_imb_1s` | +0.282c [−0.114, +0.671] | +0.225c [−0.232, +0.668] | +0.289c [−0.114, +0.681] | +0.038c [−0.257, +0.243] |
| `hidden_fill_5s` | +0.155c [−0.110, +0.422] | +0.142c [−0.115, +0.391] | +0.174c [−0.088, +0.440] | +0.237c [−0.049, +0.583] |
| `combined_equal` | +0.186c [−0.301, +0.681] | +0.119c [−0.420, +0.630] | +0.182c [−0.302, +0.660] | +0.166c [−0.170, +0.519] |
| `combined_ridge` | +0.080c [−0.203, +0.412] | −0.195c [−0.584, +0.242] | −0.069c [−0.331, +0.207] | −0.123c [−0.361, +0.218] |

## BTC 15m results (7 windows, 5-fold chronological CV, `lead_ms = 0`)

With only 7 overlapping 15m windows (`50,715` fills), intervals are wide and no signal
passes E7:

| Family | Signal | 5s `b_1sd` (`t`) | 5s OOS lift @ 20% skip [95% CI] | Settle OOS lift @ 20% skip [95% CI] |
|---|---|---:|---:|---:|
| 1. CB Spot | `cb_spot_flow_1s` | +0.028c (+0.06) | +0.088c [−0.383, +0.725] | −1.201c [−4.727, +1.980] |
| 1. CB Spot | `cb_spot_vol_1s` | +1.348c (+1.38) | −0.071c [−0.324, +0.276] | −0.401c [−3.122, +3.157] |
| 2. CB Perp | `cb_perp_flow_5s` | +0.282c (+0.21) | +0.059c [−0.890, +1.028] | −0.363c [−2.211, +1.284] |
| 2. CB Perp | `perp_spot_basis_chg_5s` | −0.213c (−0.47) | +0.037c [−0.259, +0.572] | −1.774c [−2.959, −0.362] |
| 3. PM Flow | `pm_trade_imb_1s` | +0.432c (+0.74) | −0.241c [−0.765, +0.350] | +1.311c [−0.305, +3.039] |
| 4. Book | `book_spread` | +0.189c (+0.97) | −0.061c [−0.284, +0.153] | −1.220c [−2.330, −0.005] |
| 4. Book | `book_touch_imb` | +0.066c (+0.21) | −0.156c [−0.306, −0.040] | −0.384c [−3.620, +2.533] |
| 5. Hidden | `hidden_fill_5s` | −0.519c (−1.34) | +0.089c [−0.223, +0.601] | +1.417c [−1.281, +6.773] |
| 5. Hidden | `hidden_fill_vol_5s` | −1.107c (−1.66) | +0.317c [−0.134, +0.935] | −0.965c [−5.234, +4.580] |
| Combined | `combined_equal` | — | −0.111c [−0.780, +0.712] | −0.369c [−3.584, +2.664] |
| Combined | `combined_ridge` | — | −0.341c [−0.594, −0.110] | −5.505c [−8.820, −0.644] |

Notably, **hidden-fill flow** (`hidden_fill_5s` / `hidden_fill_vol_5s`) is the only family
with the expected adverse sign across both BTC 5m and BTC 15m on 5s markout (`+0.317c` at
20% skip and `+0.470c [−0.066, +1.193]` at 30% skip on 15m), matching the earlier Dec 6
`scripts/hidden_fills.py` check.

## Interpretation by signal family

1. **Coinbase `BTC-USD` spot volume-weighted flow (`cb_spot_vol_1s`, `cb_spot_vol_5s`) is
   the clearest short-horizon signal on BTC 5m.** Volume weighting matters sharply: Coinbase
   spot has a heavy tail of tiny retail prints (median `0.00022 BTC`, mean `0.014 BTC`), so
   unweighted imbalance (`cb_spot_flow_1s`) dilutes real sweeps with noise. On all-maker
   fills, skipping the worst 20% of `cb_spot_vol_1s` yields `+0.503c` at `lead_ms = 0` and
   `+0.400c` at `lead_ms = 50` ms, while on stream-only fills it drops to `+0.082c` —
   consistent with spot-driven sniping concentrating in unprinted institutional fills.
2. **Coinbase `BIP-20DEC30-CDE` perp flow is sparse; basis change is more promising.** The
   perp prints in only 22% of trailing 1s windows and 60% of 5s windows, and raw contract
   volume is dominated by occasional block prints. `perp_spot_basis_chg_5s` is live on 98.5%
   of fills and delivers a steady `+0.200c` to `+0.261c` 5s lift across `lead_ms = 0` and
   `lead_ms = 50` ms, worth re-evaluating on multi-day data.
3. **PM-US stream prints (`pm_trade_imb_*`) are too lagged in bursts to be reliable.** E4
   measured 1.76 s p99 print lag; `pm_trade_imb_1s` shows a noisy `+0.282c` on 5s markout
   but reverses sharply at 30s (`+2.73c` opposite sign) and settlement (`−1.15c`).
4. **Book state (`book_spread`, `book_touch_imb`) adds no out-of-sample value.** Both sit
   near zero or slightly negative across 5m and 15m.
5. **Hidden-fill flow (`hidden_fill_5s`, `hidden_fill_vol_5s`) is consistently right-signed
   but underpowered.** It has positive OOS 5s markout lift across BTC 5m (`+0.155c`),
   `lead_ms = 50` (`+0.142c`), stream-only (`+0.237c`), and BTC 15m (`+0.317c`), and arrives
   in book frames ahead of the print stream (`77 ms` p50 lag per `scripts/hidden_fills.py`).
6. **Fitting 14-feature Ridge weights on 16 training windows overfits badly** (especially on
   binary settlement outcomes: `−2.69c` on 5m, `−5.51c` on 15m). Keep any multi-signal
   combination restricted to 2–3 pre-screened signals or simple equal-weight ranks until
   hundreds of windows exist.

## Power estimate for multi-day recording

From the observed paired window-clustered SE (`sigma_w = se_lift * sqrt(n_windows)`),
windows and full calendar days (`288` windows/day for BTC 5m; `96` windows/day for BTC 15m)
needed for **80% power at two-sided `alpha = 0.05`** to detect a **`+0.10c/contract`**
out-of-sample lift at 20% skip:

| Signal (BTC 5m) | 5s `se` (20w) | 5s windows for +0.1c | **5s full days** | Settle `se` (20w) | Settle windows for +0.1c | **Settle full days** |
|---|---:|---:|---:|---:|---:|---:|
| `cb_spot_vol_1s` | 0.245c | 941 | **3.3 d** | 1.026c | 16,532 | **57.4 d** |
| `cb_spot_vol_5s` | 0.360c | 2,034 | **7.1 d** | 1.162c | 21,186 | **73.6 d** |
| `cb_spot_flow_1s` | 0.233c | 855 | **3.0 d** | 1.495c | 35,084 | **121.8 d** |
| `perp_spot_basis_chg_5s` | 0.186c | 542 | **1.9 d** | 0.716c | 8,050 | **28.0 d** |
| `pm_trade_imb_1s` | 0.202c | 638 | **2.2 d** | 0.745c | 8,702 | **30.2 d** |
| `book_touch_imb` | 0.097c | 147 | **0.5 d** | 0.774c | 9,406 | **32.7 d** |
| `hidden_fill_5s` | 0.138c | 299 | **1.0 d** | 1.703c | 45,520 | **158.1 d** |
| `combined_equal` | 0.258c | 1,043 | **3.6 d** | 0.960c | 14,454 | **50.2 d** |

**What this means for Phase 1:**

- **5-second markout is well-powered within 3 to 7 full days** of uninterrupted book +
  signal overlap on BTC 5m (and ~2 to 6 days on BTC 15m). Every candidate signal can be
  cleanly accepted or rejected on 5s markout within the first week of full-day books.
- **To-settlement markout is 5x to 10x noisier** (28 to 158+ full days to detect `+0.10c`
  alone, because binary settlement variance after `t + 5s` swamps small per-fill
  selection gains). Across the 30-day Phase 1 window (8,640 BTC 5m windows), use **5s
  markout** (at realistic `lead_ms = 50`–`150` ms) as the primary E7 screening metric,
  paired with **to-settlement markout** as a non-reversion check and **E3 back-of-queue
  replay** to confirm that skipping toxic quotes improves net maker P&L rather than just
  cutting fill rate.

## Next steps

1. Resolve open question 14 so US book frames record continuously all day alongside
   `pl record-signals`.
2. Re-run `analytics.toxicity.run_e7_study` after 5–7 full overlapping days on BTC 5m and
   BTC 15m at `lead_ms = 0`, `50`, and `150` ms, focusing on the top three candidates
   (`cb_spot_vol_1s`, `hidden_fill_5s`, `perp_spot_basis_chg_5s`).
3. Keep `c2 = 0` in `[live]` until at least one signal clears `+0.10c/contract` out of
   sample at realistic cancel latency with a 95% window-clustered lower bound above 0 and
   consistent sign in to-settlement markout.
