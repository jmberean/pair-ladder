# E5, part 2: BRTI proxy K/close reproduction and Section 7.3 nowcast

**Status: provisional PASS on available local data; full E5 gate still waits on 14 days / 2,000+ windows of continuous proxy recording.**

- **60-print rolling average accuracy (Nov 30 streaming WS vs official `asset_prices`, 3,876 s):** bias **+0.104 bp** (+$0.61), sd **0.117 bp** ($0.69), p95 **0.273 bp**, p99 **0.525 bp**, max **0.714 bp** ($4.21).
- **Window outcome reproduction:** **44 / 44 (100%)** on all overlapping streaming WS settled BTC windows (34 / 34 on 5m, 10 / 10 on 15m), plus **10 / 10 (100%)** on Nov 30 REST Run 2 (BTCUSD). One violent pre-halt crash window (`2026-12-06 22:40:00 UTC`) showed a **-$5.81 (-1.27 bp)** proxy K error.
- **Section 7.3 causal nowcast (`model/nowcast.py`):** calibrated 3-state Kalman error-correction filter reduces residual sd to **0.667 bp** on Dec 6 (`brti_nowcast_ws` vs `brti_proxy_ws` 1s, down from 0.917 bp raw RMSE and 0.815 bp uncalibrated incremental) and **0.526 bp** on Nov 30 (median-of-mids vs official CF Benchmarks `brti_reference`). Both **pass E5's 1.0 bp rule**, while **exceeding Kill Switch #3's `s_e < 0.5 bp` threshold** 52–82% of the time because top-of-book median-of-mids has a structural noise floor against depth-weighted KDE BRTI. Feeding the full KDE proxy as `S(t)` against `brti_reference` yields **0.261 bp** sd (Kill Switch #3 only **5.9%**).

Reproduce every number below locally (no network calls):
```
uv run python -m analytics.e5_proxy
```
Code: `model/nowcast.py`, `analytics/e5_proxy.py`, tests in `tests/unit/test_e5_nowcast.py`.

---

## 1. Local data coverage and overlaps

Snapshot taken from local Parquet tables on 2026-12-07 00:05:59 UTC (note: the continuous Dec 6 `pl stream-brti` recorder was still writing new files at analysis time).

| Table | Contiguous segments (UTC) | Unique 1s prints | Overlaps |
|---|---|---|---|
| `btc-usd/brti_proxy_ws` | 2026-11-30 22:01:44 – 23:12:31 | 4,112 | `brti_reference`, `asset_prices`, settled markets |
| `btc-usd/brti_proxy_ws` | 2026-12-06 19:05:22 – 19:07:30 | 71 | Short test segment (`brti_nowcast_ws` 40 s) |
| `btc-usd/brti_proxy_ws` | 2026-12-06 22:09:39 – 2026-12-07 00:05:59 | 6,981 | `brti_nowcast_ws`, settled markets (no `asset_prices` after 21:59:59) |
| `btc-usd-live/brti_proxy_ws` | 2026-12-06 22:55:27 – 23:43:08 | 2,809 | `btc-usd-live/brti_nowcast_ws`, research WS cross-check |
| `btc-usd/brti_proxy` (REST) | 2026-11-30 19:23:46 – 20:28:46 (Run 1, BTCUSDC) | 3,849 | `brti_reference`, `asset_prices`, settled markets |
| `btc-usd/brti_proxy` (REST) | 2026-11-30 20:30:07 – 21:15:06 (Run 2, BTCUSD) | 2,698 | `brti_reference`, `asset_prices`, settled markets |
| `btc-usd/brti_reference` | 2026-11-30 19:27:01 – 21:13:35; 22:11:35 – 23:11:29 | 9,990 | Official 1s CF Benchmarks BRTI prints |
| `us/asset_prices/btc` | 2026-11-21 21:00:00 – 2026-12-06 21:59:59 | 1,299,600 | Official Polymarket US 60-print rolling average |
| `us/btc-{5m,15m}/markets` | 2026-11-21 22:00 – 2026-12-06 23:50 | 4,317 / 1,440 windows | Settled outcomes (`price_to_beat` null after Dec 6 22:44:50 halt) |

**Exact settlement formula verification (`brti_reference` vs `asset_prices`):**
Computing the exact 60-print rolling mean of the 9,990 published 1s CF Benchmarks `brti_reference` prints at `offset = 0 s` matches Polymarket US's `asset_prices` across all **9,872** overlapping seconds with bias **-$0.0000**, sd **$0.0029** (= $0.01 / sqrt(12), pure uniform cent-rounding noise), and max absolute error **$0.0050** (0.001 bp). Offsets `-1 s` and `+1 s` jump to sd `$0.817` (max `$3.44`). This confirms mathematically that `asset_prices[t] = round(mean(BRTI[t-59..t]), 2)`.

---

## 2. Sub-second alignment (200 ms proxy -> 1 s grid)

Tested on the Nov 30 streaming WS recording (`calc_ms` snapped to nearest 100 ms to handle pre-fix `...001 ms` float drift) against both 1s `brti_reference` and 60-print `asset_prices`:

| Resampling rule | 1s vs `brti_reference` (n = 3,595) bias / sd (bp) | 60-print avg vs `asset_prices` (n = 3,876) bias / sd (bp) |
|---|---|---|
| **`t.000` (exact whole second)** | **+0.099 / 0.297** | **+0.104 / 0.117** |
| **`last tick <= t.000`** | **+0.099 / 0.297** | **+0.104 / 0.117** (n = 3,878) |
| `(t-1).800` (200 ms before `t`) | +0.099 / 0.419 | +0.104 / 0.120 |
| `t.200` (200 ms after `t`) | +0.103 / 0.524 | +0.108 / 0.137 |
| `t.400` (400 ms after `t`) | +0.107 / 0.739 | +0.111 / 0.153 |
| `t.600` (600 ms after `t`) | +0.121 / 0.861 | +0.128 / 0.170 |
| `t.800` (800 ms after `t`) | +0.118 / 0.978 | +0.125 / 0.181 |
| Mean over `[t.000, t.800]` | +0.110 / 0.597 | +0.115 / 0.143 |
| Mean over `[t-1.000, t-1.800]` | +0.090 / 0.643 | +0.093 / 0.139 |

**Finding:** CF Benchmarks' 1-second BRTI print is an instantaneous snapshot at the exact integer second `t.000`, **not** a mean over the second. Resampling by exact `:000 ms` (or `last tick <= t.000` as a fallback if a `:000 ms` tick is skipped) minimizes error on both 1s prints and 60-print rolling averages.

---

## 3. Proxy 60-print rolling average vs official `asset_prices`

| Series | n (s) | Bias (bp / $) | sd (bp / $) | p95 \|e\| (bp) | p99 \|e\| (bp) | Max \|e\| (bp / $) |
|---|---:|---:|---:|---:|---:|---:|
| Official `brti_reference` 60s (sanity) | 9,872 | -0.000 / -$0.00 | 0.0005 / $0.0029 | 0.001 | 0.001 | 0.001 / $0.005 |
| **Streaming WS proxy 60s (Nov 30)** | **3,876** | **+0.104 / +$0.61** | **0.117 / $0.69** | **0.273** | **0.525** | **0.714 / $4.21** |
| REST Run 1 (Nov 30, Bullish BTCUSDC, -1s) | 3,608 | +0.372 / +$2.16 | 0.242 / $1.40 | 0.779 | 0.867 | 1.088 / $6.31 |
| REST Run 2 (Nov 30, Bullish BTCUSD, -1s) | 2,641 | -0.103 / -$0.60 | 0.168 / $0.98 | 0.344 | 0.486 | 0.544 / $3.16 |
| Live vs Research WS 1s (Dec 6 cross-check) | 2,809 | +0.003 / +$0.01 | 0.178 / $0.82 | 0.354 | 0.703 | 2.937 / $13.57 |
| Live vs Research WS 60s (Dec 6 cross-check) | 2,632 | +0.003 / +$0.01 | 0.021 / $0.10 | 0.044 | 0.056 | 0.077 / $0.35 |

Two independent streaming WS proxy instances (`btc-usd` and `btc-usd-live`) running concurrently on Dec 6 agree to **0.021 bp ($0.10)** sd over 60 seconds, showing that WebSocket arrival jitter contributes almost nothing to 60-print error; the remaining ~0.12 bp sd against official `asset_prices` is methodological/depth difference (mainly shallow Crypto.com and LMAX order books).

---

## 4. Window-by-window K, close, and outcome reproduction

Using Part 1's confirmed rule (`K = avg60(windowStart - 1)`, `close = avg60(windowEnd - 1)`, tie pays Up):

| Product | Dataset | Windows | Outcome match (proxy K & close) | Outcome match (stamped K + proxy close) | K error vs stamped `price_to_beat` (mean ± sd / max) | Close error vs `asset_prices` (mean ± sd) | `(C - K)` diff error (mean ± sd) |
|---|---|---:|---:|---:|---:|---:|---:|
| `btc-5m` | Nov 30 WS | 13 | 13 / 13 | 13 / 13 | +0.066 ± 0.150 bp (max 0.245 bp / $1.44) | +0.086 ± 0.122 bp | +0.019 ± 0.245 bp |
| `btc-5m` | Dec 6 WS | 21 | 21 / 21 | 6 / 6 | -0.180 ± 0.540 bp (max 1.272 bp / $5.81) | n/a (AP ends 21:59) | n/a |
| **`btc-5m`** | **All WS** | **34** | **34 / 34 (100%)** | **19 / 19 (100%)** | **-0.012 ± 0.332 bp (max 1.272 bp / $5.81)** | **+0.086 ± 0.122 bp** | **+0.019 ± 0.245 bp** |
| `btc-5m` | Nov 30 REST Run 2 | 8 | 8 / 8 | 8 / 8 | -0.101 ± 0.190 bp (max 0.435 bp / $2.53) | -0.060 ± 0.195 bp | +0.041 ± 0.224 bp |
| `btc-15m` | Nov 30 WS | 3 | 3 / 3 | 3 / 3 | -0.065 ± 0.096 bp (max 0.172 bp / $1.01) | +0.000 ± 0.167 bp | +0.065 ± 0.177 bp |
| `btc-15m` | Dec 6 WS | 7 | 7 / 7 | 2 / 2 | -0.025 ± 0.066 bp (max 0.072 bp / $0.33) | n/a | n/a |
| **`btc-15m`** | **All WS** | **10** | **10 / 10 (100%)** | **5 / 5 (100%)** | **-0.049 ± 0.078 bp (max 0.172 bp / $1.01)** | **+0.000 ± 0.167 bp** | **+0.065 ± 0.177 bp** |
| `btc-15m` | Nov 30 REST Run 2 | 2 | 2 / 2 | 2 / 2 | -0.280 ± 0.218 bp (max 0.435 bp / $2.53) | -0.011 ± 0.162 bp | +0.269 ± 0.055 bp |

**Notes on Dec 6:**
1. **The `2026-12-06 22:40:00 UTC` K outlier (-$5.81 / -1.27 bp):** The five earlier stamped Dec 6 5m windows (`22:15`–`22:35`) matched `price_to_beat` within **-0.07 bp to +0.17 bp** (-$0.33 to +$0.77). At `22:40:00`, immediately preceding the 22:44:50 UTC venue halt, BTC whipsawed **$164 (36 bp)** inside the single 60-second opening window `22:39:00`–`22:39:59`, while exchange mids diverged sharply (`gemini_mid - raw = -$9.12`, `cryptocom_mid - raw = +$15.01`, `lmax_age_ms` median 356 ms). This is a concrete example of why `strategy/live/params.py` enforces `k_match_bp = 1.0`: during a disorderly multi-exchange dislocation, our proxy can drift > 1 bp from official BRTI and live quoting should pause.
2. **Post-halt windows (`22:45` onward):** Polymarket US left `price_to_beat = null` on 15 `btc-5m` and 5 `btc-15m` windows after the halt, yet still published settled `up_won` outcomes. Our proxy K & close reproduced **20 / 20** of those outcomes.

---

## 5. Near-K sensitivity analysis (all 5,728 historical settled BTC windows)

Because 44 overlapping WS windows is too small to observe rare near-K flips directly, we score the closing margin `|C_official - K|` across all **5,728** settled BTC windows on disk (`4,295` 5m + `1,433` 15m, Nov 21 – Dec 6) against our measured Nov 30 streaming proxy 60-print error (`bias = +0.104 bp`, `sd = 0.117 bp`, `max = 0.714 bp`; `(C - K)` difference `sd = 0.245 bp`):

| Closing margin band | BTC 5m (n = 4,295) | BTC 15m (n = 1,433) | Total (n = 5,728) | Proxy risk interpretation |
|---|---:|---:|---:|---|
| `\|C - K\| < $0.50` | 27 (0.63%) | 5 (0.35%) | 32 (0.56%) | Inside 1-sigma 60s error ($0.69) — high flip risk |
| `\|C - K\| < $1.00` | 41 (0.95%) | 12 (0.84%) | 53 (0.93%) | Inside ~1.5-sigma 60s error |
| `\|C - K\| < $2.00` | 95 (2.21%) | 19 (1.33%) | 114 (1.99%) | Inside ~3-sigma 60s error |
| `\|C - K\| < $5.00` | 211 (4.91%) | 43 (3.00%) | 254 (4.43%) | Beyond Nov 30 max ($4.21), inside Dec 6 crash max ($5.81) |
| `\|C - K\| < 0.10 bp` | 28 (0.65%) | 7 (0.49%) | 35 (0.61%) | Inside mean proxy bias (+0.104 bp) |
| `\|C - K\| < 0.25 bp` | 61 (1.42%) | 17 (1.19%) | 78 (1.36%) | Inside p95 60s error (0.273 bp) |
| `\|C - K\| < 0.50 bp` | 131 (3.05%) | 27 (1.88%) | 158 (2.76%) | Inside p99 60s error (0.525 bp) |
| `\|C - K\| < 1.00 bp` | 271 (6.31%) | 57 (3.98%) | 328 (5.73%) | Safe except extreme crash dislocations |

- **Analytical expected flip rate** under Gaussian Nov 30 proxy error:
  - **Stamped K + proxy close:** **0.304%** (~6 flips per 2,000 windows).
  - **Proxy K + proxy close** (constant bias cancels, diff sd = 0.245 bp): **0.555%** (~11 flips per 2,000 windows).
- **Operational implication:** The settlement *rule* is 100% reproduced (Part 1: 5,402 / 5,402). A non-licensed proxy with 0.12 bp 60s error will inevitably disagree on ~0.3% of windows that settle within ~$1 of K. Live quoting must always use the venue's stamped `price_to_beat` for K, keep the `k_match_bp` guard, and avoid late quoting near 50c.

---

## 6. Causal Section 7.3 nowcast residual study

We evaluate three strictly causal estimators (60-print warmup; `s_e` over rolling 60 prints; Kill Switch #3 triggers when `s_e >= 0.5 bp`, any of the last 3 prints has `|e| >= 1.0 bp`, or `|e| > 2.0 bp` cancel-all):
1. **`raw_spot`**: raw composite `S(t-)` directly (`e = I(t) - S(t-)`).
2. **`uncalibrated`**: `I_hat(t) = I(t_last) + (S(t-) - S(t_last))` (`beta = 1, b_hat = 0`, matching current `strategy/live/index_feed.py`).
3. **`calibrated`**: `model/nowcast.py` `IndexNowcaster` — 3-state online Kalman filter on `theta = [beta, kappa, alpha]` estimating `I_hat(t) = I(t_last) + beta * (S(t-) - S(t_last)) + b_hat(t)` with mean-reverting basis adjustment `b_hat(t) = I(t_last) * (alpha - kappa * (I(t_last) - S(t_last)) / S(t_last))`.

| Benchmark (post-warmup `n`) | Method | Bias (bp) | sd (bp) | RMSE (bp) | p95 / p99 \|e\| (bp) | `s_e` p50 / p95 (bp) | KS3 trigger % (`s_e` / last-3) | Cancel >2bp % | E5 <=1bp | B4 <=0.5bp |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| **Dec 6 research** 20ms `brti_nowcast_ws` vs 1s `brti_proxy_ws` (`n=6,920`, vol 1.63 bp/s) | `raw_spot` | +0.343 | 0.851 | 0.917 | 1.815 / 2.422 | 0.683 / 0.972 | 91.4% (89.6 / 50.7) | 3.2% | PASS | FAIL |
| | `uncalibrated` | +0.000 | 0.815 | 0.815 | 1.690 / 2.506 | 0.775 / 1.178 | 93.2% (92.2 / 41.7) | 2.8% | PASS | FAIL |
| | **`calibrated`** | **+0.002** | **0.667** | **0.667** | **1.365 / 2.013** | **0.629 / 0.935** | **81.6% (79.5 / 30.6)** | **1.1%** | **PASS** | **FAIL** |
| **Dec 6 live** 20ms `btc-usd-live` nowcast vs 1s proxy (`n=2,746`) | `raw_spot` | +0.633 | 0.816 | 1.033 | 1.961 / 2.521 | 0.704 / 0.964 | 98.1% (97.2 / 61.2) | 4.6% | PASS | FAIL |
| | `uncalibrated` | +0.001 | 0.848 | 0.848 | 1.777 / 2.590 | 0.805 / 1.183 | 98.2% (97.9 / 45.8) | 2.9% | PASS | FAIL |
| | **`calibrated`** | **+0.007** | **0.695** | **0.695** | **1.407 / 2.040** | **0.655 / 0.949** | **92.0% (90.7 / 33.0)** | **1.1%** | **PASS** | **FAIL** |
| **Nov 30 mids (`t.000`)** vs official `brti_reference` (`n=3,534`, vol 1.03 bp/s) | `raw_spot` | -0.395 | 0.690 | 0.795 | 1.564 / 2.181 | 0.604 / 0.896 | 82.2% (76.6 / 34.4) | 1.7% | PASS | FAIL |
| | `uncalibrated` | -0.000 | 0.593 | 0.593 | 1.295 / 2.005 | 0.555 / 0.913 | 60.9% (56.6 / 23.7) | 1.0% | PASS | FAIL |
| | **`calibrated`** | **+0.001** | **0.526** | **0.526** | **1.139 / 1.828** | **0.486 / 0.775** | **52.2% (47.7 / 17.2)** | **0.7%** | **PASS** | **FAIL** |
| **Nov 30 mids (`(t-1).800`, 200ms lead)** vs official `brti_reference` (`n=3,534`) | `raw_spot` | -0.394 | 0.783 | 0.877 | 1.751 / 2.611 | 0.702 / 1.027 | 90.9% (88.2 / 40.6) | 2.9% | PASS | FAIL |
| | `uncalibrated` | -0.000 | 0.744 | 0.744 | 1.659 / 2.687 | 0.725 / 1.156 | 75.2% (71.8 / 31.2) | 2.7% | PASS | FAIL |
| | **`calibrated`** | **-0.005** | **0.648** | **0.648** | **1.393 / 2.342** | **0.623 / 0.972** | **71.6% (68.0 / 25.6)** | **1.7%** | **PASS** | **FAIL** |
| **Nov 30 full KDE proxy (`t.000`)** vs official `brti_reference` (`n=3,534`) | `raw_spot` | -0.101 | 0.298 | 0.314 | 0.542 / 1.144 | 0.211 / 0.483 | 7.5% (4.3 / 3.7) | 0.3% | PASS | PASS |
| | `uncalibrated` | -0.000 | 0.321 | 0.321 | 0.689 / 1.234 | 0.274 / 0.543 | 11.9% (7.8 / 5.2) | 0.0% | PASS | PASS |
| | **`calibrated`** | **+0.001** | **0.261** | **0.261** | **0.544 / 1.076** | **0.208 / 0.463** | **5.9% (3.0 / 2.9)** | **0.1%** | **PASS** | **PASS** |

### Key nowcast findings

1. **Calibration matters substantially:** Across every dataset, `IndexNowcaster` eliminates drifting basis bias (on Dec 6 the basis `I - S` swung from `-0.13 bp` during the 22:30 crash to `+0.87 bp` at 23:30), cuts RMSE by **27–34%** vs raw median-of-mids and **11–18%** vs uncalibrated incremental (`IndexFeed`), and cuts `|e| > 2 bp` cancel-all spikes by **2.5–3x** (from 2.8–4.6% down to **1.1%** on Dec 6 and **0.7%** on Nov 30).
2. **Why naive differencing (`beta=1, b_hat=0`) underperforms:** Because the basis `B(t) = I(t) - S(t)` is strongly mean-reverting (lag-1 autocorrelation **+0.55** on Dec 6, **+0.63** on Nov 30, **+0.42** for KDE vs BRTI), pure differencing amplifies basis noise whenever `phi < 0.5` (visible directly on `nov30_kde_proxy_vs_brti_ref`, where `uncalibrated` worsens sd from 0.298 to 0.321 bp, while the Kalman error-correction term reduces it to **0.261 bp**).
3. **Structural noise floor of top-of-book median-of-mids vs Kill Switch #3 (`s_e < 0.5 bp`):**
   - On Dec 6, same-instant `t.000` median-of-mids vs full KDE proxy already has sd **0.845 bp** (compared to 0.851 bp with the 9 ms lag of `brti_nowcast_ws`), and even an in-sample linear combination of all 7 exchange mids only reaches **0.715 bp**. Almost none of the error is timing lag; it is the difference between top-of-book unweighted mids and the depth-weighted order-book KDE.
   - As a result, while calibrated median-of-mids **passes E5 (`sd <= 1.0 bp`)** in both calm (0.526 bp) and volatile crash (0.667 bp) regimes, it **triggers Kill Switch #3's `s_e >= 0.5 bp` limit 48–91% of the time**.
   - By contrast, the full KDE proxy tracked against official BRTI achieves **0.261 bp** sd (`s_e` median **0.208 bp**, p95 **0.463 bp**, Kill Switch #3 **5.9%**).
   - **Actionable takeaway:** Either (a) keep Kill Switch #3 at `0.5 bp` and restrict late near-50c quoting whenever top-of-book median-of-mids is used (safe default), or (b) replace top-of-book median-of-mids with a fast depth-weighted book composite (or Rust KDE in < 1 ms) so `s_e` drops below `0.3 bp`.

---

## 7. What still waits for the full E5 gate (14 days / 2,000+ windows)

1. **Multi-day continuous proxy vs `asset_prices` overlap:** `data/us/asset_prices/btc` currently ends at `2026-12-06 21:59:59 UTC`, 10 minutes before the continuous Dec 6 proxy run began (`22:09:39 UTC`). Re-running `scripts/e5_settlement_check.py` after 14 days of continuous `pl stream-brti` recording will give 2,000+ overlapping BTC 5m windows (~1.2M seconds) to measure:
   - Realized empirical flip rate on near-K windows (checking our 0.30% / 0.56% analytical forecast).
   - High-volatility tail behavior (whether crash dislocations like `2026-12-06 22:40` occur frequently and whether deeper Crypto.com / LMAX books eliminate them).
   - Multi-day stability of the Kalman nowcast parameters (`beta`, `kappa`, equilibrium basis) across Asian/European/US sessions and scheduled macro releases.
2. **Wiring `IndexNowcaster` into `strategy/live/index_feed.py`:** Replacing the current `beta = 1, b_hat = 0` formula with `model/nowcast.py` will cut live nowcast RMSE by ~18% and cancel-all spikes by ~2.5x once ready.
