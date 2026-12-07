# E6: Volatility model comparison, Polymarket US BTC (plan 7.3 & 11)

Run 2026-12-06 using [`model/volatility.py`](file:///Users/john/Workspace/pair-ladder/model/volatility.py) on 15 days of Polymarket US official 1-second BTC settlement averages plus live Dec 6 WebSocket proxy/nowcast streams.

**Result (provisional, 15 of 30 days):** **Adopt 5-second HAR-RV (`har5_lin_qlike`, 4 components: 1m, 5m, 30m, 6h) over EWMA 1s (and over the current live EWMA 5s).** Under the E6 decision rule (*"Adopt the winner if it beats EWMA by 5% or more"*), `har5_lin_qlike` beats the plan's `ewma_1s_hl300` baseline on the primary averaged-window QLIKE target (`avg_open`) across all three horizons in both leave-one-day-out (LODO, 15 days) and chronological expanding walk-forward (10 days):

- **60 s:** **+5.8%** `[+3.5%, +8.1%]` LODO (14/15 days) · **+5.8%** `[+3.0%, +8.7%]` walk-forward (10/10 days) · **+10.0%** on 5s RV
- **300 s (BTC 5m):** **+9.0%** `[+5.0%, +12.1%]` LODO (15/15 days) · **+7.9%** `[+4.4%, +11.6%]` walk-forward (10/10 days) · **+14.6%** on 5s RV
- **900 s (BTC 15m):** **+8.9%** `[+4.7%, +13.5%]` LODO (14/15 days) · **+9.0%** `[+3.3%, +15.7%]` walk-forward (8/10 days) · **+24.5%** on 5s RV

It also beats the current live engine's `ewma_5s_hl300` by **+4.7%** (60s), **+7.6%** (300s), and **+7.3%** (900s) in LODO (**+5.4%**, **+7.5%**, **+8.0%** walk-forward). Because single-window squared returns carry an irreducible $\chi^2_1$ excess-QLIKE noise floor of $\gamma_{\text{EM}} + \ln 2 = 1.2704$, a +9% raw improvement equals a **+23% reduction in reducible averaged-window QLIKE**.

**Status:** Provisional pass on 15 days of reconstructed official settlement data. Final E6 sign-off waits for 30 days of live `brti_nowcast_ws` recording (~Jan 5, 2027) and optional Deribit DVOL logging.

---

## 1. Data and regime structure

| Input | Source | Span / Volume | Notes |
|---|---|---|---|
| Official 60-print rolling average $A[t]$ | `data/us/asset_prices/btc/*.parquet` (361 files) | 2026-11-21 21:00 to 2026-12-06 21:59:59 UTC (1,299,600 s, 0 gaps) | Exact settlement statistic (E5, 100% match on 4,050 5m & 1,352 15m windows). First 3h (Nov 21) + first 3h of Nov 22 used as 6h warm-up; 15 evaluation days (Nov 22–Dec 6). |
| Reconstructed 1 s index $I[t]$ | `model/index_recon.py` | Same 1,299,600 s | 0.133 bp sd against real Nov 30 BRTI; return correlation vs real BRTI is 0.983–0.987 (1s), 0.997 (5s), 0.998 (10s), 1.000 (60s). |
| Live streams (consistency check) | `brti_proxy_ws` & `brti_nowcast_ws` (Dec 6), `brti_reference` (Nov 30) | 6,680 s / 6,681 s (Dec 6 22:09–23:58 UTC), 6,395 s (Nov 30) | Strictly forward out-of-sample (after official series ends at Dec 6 21:59 UTC). |
| Implied vol (Deribit DVOL) | Not yet recorded locally | — | Hook implemented via `apply_prior_shrink(..., implied_vol_annual=...)`; rolling 24h RV used as local slow prior. |

**Volatility regimes in the 15-day sample.** The sample spans two sharply different volatility regimes (a severe stress test for chronological generalization):
- **Nov 22 – Dec 2 (11 calm days):** BTC \$58.9k–\$61.2k, daily 5s $\sigma \in [0.54, 1.23]\text{ bp/s}^{1/2}$ (31%–69% annualized).
- **Dec 3 – Dec 5 (3 crash days):** BTC fell from \$58.9k to \$43.0k (-27%), daily 5s $\sigma = 2.67, 3.18, 3.61\text{ bp/s}^{1/2}$ (150%–203% annualized).
- **Dec 6 (recovery):** BTC \$43.0k → \$46.5k, daily 5s $\sigma = 1.82\text{ bp/s}^{1/2}$ (102% annualized).

**Why 1 s returns are downward-biased.** Across all four series (reconstructed prints, real Nov 30 BRTI, Dec 6 live `brti_proxy_ws`, and Dec 6 live `brti_nowcast_ws`), 1-second returns exhibit positive lag-1 autocorrelation (+0.04 to +0.17, an Epps / staggered constituent-exchange refresh effect) that depresses 1-second RMS volatility by 6%–15% relative to 5 s–60 s returns:

| Series | 1 s RMS (bp/$\sqrt{\text{s}}$) | 5 s RMS | 10 s RMS | 60 s RMS | 1 s lag-1 AC |
|---|---|---|---|---|---|
| 15-day reconstructed prints | 1.514 | 1.691 | 1.698 | 1.738 | +0.107 |
| Real BRTI (`brti_reference`, Nov 30 Run 0) | 0.914 | 0.972 | 1.030 | 0.946 | +0.053 |
| Live `brti_proxy_ws` (Dec 6, 6,680 s) | 1.620 | 1.713 | 1.685 | 1.617 | +0.04 |
| Live `brti_nowcast_ws` (Dec 6, 6,681 s) | 1.425 | 1.677 | 1.702 | 1.636 | +0.17 |

---

## 2. Exact E6 targets and evaluation design

For non-overlapping $H$-second windows $[t, t + H]$ aligned to epoch multiples of $H \in \{60, 300, 900\}$ s (21,299 windows at 60 s, 4,259 at 300 s, 1,419 at 900 s), with $A[s] = \frac{1}{60}\sum_{j=0}^{59} I[s-j]$:

1. **Primary target — conditional averaged-window variance at window open (`avg_open`):**
   At window open $t - 1$, $K = A[t-1]$ and $I[t-1]$ are known (Polymarket US has zero pre-open fills, E8). Under ABM with constant $\sigma^2$, the exact discrete variance of the future innovation $A[t+H-1] - I[t-1]$ from `model/discrete.py` is $\sigma^2 I^2 \cdot c_{\text{open}}(H)$ with
   $$c_{\text{open}}(H) = (H - 59) + \frac{59 \cdot 119}{360} = H - 39.4972\quad (20.5028,\; 260.5028,\; 860.5028\text{ s}).$$
   Forecast made causally at $t - 1$; realized per-second variance proxy $y^{\text{open}}_{t,H} = ((A[t+H-1] - I[t-1])/I[t-1])^2 / c_{\text{open}}(H)$.
2. **Pre-open official-series target (`avg_diff`):**
   Evaluates $(A[t+H-1] - A[t-1])^2$ directly on the raw official series (zero reconstruction noise in the numerator). To avoid overlapping past increments $[t-60, t-1]$ leaking into the target, forecasts are made strictly before the opening average begins at $t - 60$, with exact discrete factor from `model/discrete.py`:
   $$c_{\text{diff}}(H) = (H - 59) + 2 \cdot \frac{59 \cdot 119}{360} = H - 19.9944\quad (40.0056,\; 280.0056,\; 880.0056\text{ s}).$$
3. **Low-noise diagnostic (`rv_5s`):**
   Direct 5 s realized variance $\frac{1}{H}\sum_{k=1}^{H/5} r_{5s,k}^2$ over $(t - 1, t + H - 1]$ (12, 60, and 180 df for 60, 300, and 900 s). Used both as a tight-SE diagnostic and as the low-variance Patton (2011) training target for HAR-RV (training HAR directly on single-window $\chi^2_1$ squared returns overfits single jump outliers like `2026-11-23 13:55`, where $y / \hat{v}_{\text{EWMA}} = 1{,}137$).

**Scoring and inference.** Canonical Patton (2011) QLIKE loss $\ell(\hat{v}, y) = y/\hat{v} + \log \hat{v}$ is strictly proper and finite at $y = 0$; loss differences $\Delta\text{QLIKE} = \bar{\ell}(\hat{v}_{\text{base}}, y) - \bar{\ell}(\hat{v}_{\text{model}}, y)$ are scale-invariant. Percentage improvement is computed against the baseline's scale-invariant excess QLIKE $\bar{\ell}_{\text{excess}}(\hat{v}, y) = \overline{y/\hat{v} - \log(y/\hat{v}) - 1} \ge 0$, with both **day-clustered** (conservative, 15 or 10 day clusters) and **window-clustered** 2,000-replicate ratio bootstrap 95% CIs. Reducible % improvement divides $\Delta\text{QLIKE}$ by $\bar{\ell}_{\text{excess}}(\hat{v}_{\text{base}}) - 1.2704$.

**Validation folds.** Every trainable model (HAR, GJR-GARCH, seasonality, prior shrinkage) is fit strictly out-of-sample on training days:
- **LODO (15 days):** Nov 22–Dec 6, leaving out each full UTC day in turn (matching `model/blend_fit.py`).
- **Expanding walk-forward (10 days):** strictly chronological, training only on past days ($d_{\text{train}} < d_{\text{test}}$, minimum 5 training days, testing Nov 27–Dec 6 — including the entire Dec 3–5 crash trained only on calm days).

---

## 3. Out-of-sample QLIKE results (LODO, 15 days)

All `%` improvements are relative to the E6 baseline `ewma_1s_hl300` (positive = better); intervals are 95% **day-clustered** bootstrap CIs. `vsEW5` is `%` improvement on `avg_open` against the current live `ewma_5s_hl300`.

### Horizon H = 60 s (21,299 windows · baseline `ewma_1s_hl300` excess QLIKE: open = 1.698, diff = 1.827, rv5 = 0.427)

| Model | QLIKE open | % open [day 95% CI] | Reducible % | Days won | % diff [day 95% CI] | % rv5 [day 95% CI] | vs EWMA 5s |
|---|---:|---:|---:|---:|---:|---:|---:|
| `ewma_1s_hl60` | 1.735 | -2.2% [-4.1, -0.5] | -8.7% | 5/15 | -5.2% [-7.8, -2.6] | -2.4% [-5.3, +0.3] | -3.4% |
| `ewma_1s_hl300` (baseline) | 1.698 | 0.0% | 0.0% | — | 0.0% | 0.0% | -1.2% |
| `ewma_1s_hl900` | 1.730 | -1.9% [-3.4, -0.4] | -7.6% | 4/15 | -0.1% [-1.8, +1.5] | -8.3% [-11.0, -6.0] | -3.1% |
| `ewma_5s_hl300` (live) | 1.678 | +1.2% [-0.4, +2.8] | +4.7% | 13/15 | +0.8% [-0.9, +2.7] | +1.2% [-1.3, +4.0] | 0.0% |
| `ewma_5s_hl300_clip` | 1.681 | +1.0% [-0.3, +2.5] | +4.0% | 11/15 | +0.8% [-0.6, +2.5] | +0.9% [-0.8, +3.0] | -0.2% |
| `ewma_5s_hl900` | 1.691 | +0.4% [-0.9, +1.7] | +1.7% | 11/15 | +2.2% [+0.9, +3.3] | -4.8% [-6.1, -3.4] | -0.8% |
| `rv_5s_w300` | 1.774 | -4.5% [-8.3, -0.9] | -17.8% | 3/15 | -6.2% [-10.4, -2.2] | -10.9% [-17.5, -3.8] | -5.7% |
| `rv_5s_w1800` | 1.727 | -1.7% [-3.0, -0.4] | -6.7% | 3/15 | +0.2% [-0.7, +1.3] | -10.6% [-12.2, -8.8] | -2.9% |
| **`har5_lin_qlike`** | **1.599** | **+5.8% [+3.5, +8.1]** | **+23.1%** | **14/15** | **+4.5% [+2.7, +6.2]** | **+10.0% [+6.6, +12.7]** | **+4.7%** |
| `har5_log_qlike` | 1.614 | +5.0% [+3.2, +6.8] | +19.7% | 14/15 | +3.8% [+2.3, +5.8] | +8.1% [+5.5, +10.2] | +3.8% |
| `har5_unit` | 1.622 | +4.4% [+2.7, +6.2] | +17.7% | 13/15 | +3.3% [+1.5, +5.4] | +7.4% [+4.9, +9.6] | +3.3% |
| `har5_log_ols` | 1.623 | +4.4% [+2.8, +6.0] | +17.5% | 14/15 | +3.3% [+1.5, +5.3] | +7.3% [+5.2, +9.4] | +3.3% |
| `har10_unit` | 1.630 | +4.0% [+2.1, +6.0] | +15.9% | 13/15 | +3.3% [+1.5, +5.6] | +5.5% [+3.1, +7.6] | +2.9% |
| `gjr_10s` | 1.647 | +3.0% [+0.8, +5.3] | +12.0% | 11/15 | +3.3% [+0.5, +6.2] | +0.6% [-2.5, +3.0] | +1.9% |
| `gjr_60s` | 1.705 | -0.4% [-2.6, +2.3] | -1.8% | 5/15 | +3.8% [+0.8, +6.9] | -17.1% [-19.0, -14.8] | -1.6% |
| `har5_unit_seas_f2` | 1.622 | +4.5% [+2.5, +6.3] | +17.7% | 13/15 | +3.5% [+1.8, +5.6] | +7.4% [+4.7, +9.8] | +3.3% |
| `ewma_5s_hl300_prior` | 1.638 | +3.5% [+2.1, +5.0] | +14.0% | 14/15 | +3.4% [+2.1, +5.0] | +3.7% [+1.9, +5.8] | +2.4% |
| `har_gjr_blend` | 1.617 | +4.8% [+3.0, +6.6] | +19.0% | 15/15 | +4.2% [+2.3, +6.2] | +7.4% [+5.2, +9.2] | +3.6% |

### Horizon H = 300 s — BTC 5m primary (4,259 windows · baseline excess QLIKE: open = 2.084, diff = 2.081, rv5 = 0.333)

| Model | QLIKE open | % open [day 95% CI] | Reducible % | Days won | % diff [day 95% CI] | % rv5 [day 95% CI] | vs EWMA 5s |
|---|---:|---:|---:|---:|---:|---:|---:|
| `ewma_1s_hl60` | 2.283 | -9.6% [-11.6, -7.4] | -24.5% | 0/15 | -6.1% [-8.7, -3.9] | -31.1% [-36.5, -26.0] | -11.3% |
| `ewma_1s_hl300` (baseline) | 2.084 | 0.0% | 0.0% | — | 0.0% | 0.0% | -1.6% |
| `ewma_1s_hl900` | 2.052 | +1.5% [-1.3, +3.5] | +3.8% | 8/15 | +1.0% [-1.4, +2.8] | +0.3% [-5.6, +4.6] | -0.1% |
| `ewma_5s_hl300` (live) | 2.051 | +1.5% [-0.9, +3.8] | +4.0% | 11/15 | +1.4% [-0.6, +3.4] | +0.2% [-4.8, +6.6] | 0.0% |
| `ewma_5s_hl300_clip` | 2.058 | +1.2% [-0.8, +3.2] | +3.1% | 10/15 | +1.0% [-0.7, +2.7] | +0.9% [-2.6, +5.5] | -0.3% |
| `ewma_5s_hl900` | 1.986 | +4.7% [+1.7, +7.1] | +12.0% | 13/15 | +4.1% [+1.6, +6.2] | +4.4% [+1.0, +6.6] | +3.2% |
| `ewma_10s_hl900` | 1.983 | +4.8% [+1.7, +7.4] | +12.4% | 12/15 | +4.2% [+1.6, +6.6] | +3.2% [+0.2, +5.5] | +3.3% |
| `rv_5s_w300` | 2.238 | -7.4% [-10.8, -3.6] | -19.0% | 2/15 | -7.0% [-11.6, -2.4] | -27.0% [-35.4, -15.4] | -9.1% |
| `rv_5s_w1800` | 2.006 | +3.7% [-0.1, +7.2] | +9.5% | 11/15 | +3.1% [+0.0, +6.1] | -1.8% [-6.2, +1.3] | +2.2% |
| `rv_10s_w1800` | 2.003 | +3.9% [-0.3, +8.0] | +9.9% | 11/15 | +3.3% [-0.2, +7.0] | -3.5% [-7.9, +0.0] | +2.3% |
| **`har5_lin_qlike`** | **1.896** | **+9.0% [+5.0, +12.1]** | **+23.0%** | **15/15** | **+8.5% [+4.5, +11.9]** | **+14.6% [+10.9, +17.4]** | **+7.6%** |
| `har5_log_qlike` | 1.895 | +9.1% [+4.5, +13.7] | +23.2% | 15/15 | +8.5% [+4.2, +12.8] | +12.0% [+9.5, +14.8] | +7.6% |
| `har5_log_ols` | 1.900 | +8.8% [+4.6, +12.8] | +22.5% | 15/15 | +8.2% [+4.2, +11.8] | +12.3% [+9.4, +15.7] | +7.4% |
| `har5_unit` | 1.917 | +8.0% [+4.2, +11.8] | +20.5% | 15/15 | +7.8% [+4.1, +11.1] | +10.0% [+6.6, +14.3] | +6.6% |
| `har10_unit` | 1.916 | +8.1% [+3.7, +12.6] | +20.6% | 14/15 | +7.6% [+3.6, +11.9] | +8.2% [+4.3, +12.8] | +6.6% |
| `gjr_10s` | 1.877 | +9.9% [+2.3, +16.4] | +25.4% | 11/15 | +8.9% [+1.4, +15.6] | +7.1% [-1.4, +14.0] | +8.5% |
| `gjr_60s` | 1.938 | +7.0% [-0.4, +13.6] | +17.9% | 10/15 | +6.8% [+0.8, +12.7] | -7.3% [-18.6, +1.7] | +5.5% |
| `ewma_5s_hl300_seas` | 2.051 | +1.5% [-0.5, +3.5] | +4.0% | 10/15 | +1.4% [-0.2, +3.3] | +0.7% [-3.8, +6.5] | 0.0% |
| `har5_unit_seas_f2` | 1.903 | +8.7% [+4.2, +12.8] | +22.3% | 14/15 | +8.4% [+4.1, +12.1] | +11.0% [+7.6, +14.8] | +7.3% |
| `har5_unit_seas_blk4h` | 1.891 | +9.3% [+4.6, +14.2] | +23.7% | 15/15 | +8.9% [+4.5, +13.5] | +11.0% [+7.3, +15.4] | +7.8% |
| `har5_unit_seas_f2_wknd` | 1.918 | +7.9% [+4.2, +11.4] | +20.3% | 14/15 | +7.8% [+4.3, +11.0] | +10.1% [+6.5, +14.4] | +6.5% |
| `gjr_10s_seas_f2` | 1.882 | +9.7% [+2.0, +16.7] | +24.7% | 11/15 | +8.8% [+1.2, +15.8] | +5.5% [-2.0, +11.0] | +8.2% |
| `ewma_5s_hl300_prior` | 1.928 | +7.5% [+4.7, +10.1] | +19.1% | 15/15 | +7.0% [+4.6, +9.3] | +10.5% [+7.6, +14.5] | +6.0% |
| **`har_gjr_blend`** | **1.872** | **+10.2% [+4.8, +14.9]** | **+26.1%** | **15/15** | **+9.5% [+4.2, +14.2]** | **+14.5% [+11.0, +17.4]** | **+8.8%** |

Window-clustered 95% CIs at 300 s closely match day-clustered CIs: `har5_lin_qlike` **+9.0%** `[+5.6%, +11.9%]`, `har_gjr_blend` **+10.2%** `[+5.3%, +15.2%]`, `har5_unit` **+8.0%** `[+3.9%, +11.9%]`.

### Horizon H = 900 s — BTC 15m (1,419 windows · baseline excess QLIKE: open = 2.151, diff = 2.157, rv5 = 0.352)

| Model | QLIKE open | % open [day 95% CI] | Reducible % | Days won | % diff [day 95% CI] | % rv5 [day 95% CI] | vs EWMA 5s |
|---|---:|---:|---:|---:|---:|---:|---:|
| `ewma_1s_hl300` (baseline) | 2.151 | 0.0% | 0.0% | — | 0.0% | 0.0% | -1.8% |
| `ewma_5s_hl300` (live) | 2.112 | +1.8% [-0.7, +4.2] | +4.4% | 9/15 | +1.7% [-0.8, +4.1] | +1.8% [-4.2, +9.5] | 0.0% |
| `ewma_5s_hl900` | 2.010 | +6.5% [+2.5, +9.7] | +16.0% | 13/15 | +5.2% [+1.9, +7.8] | +13.8% [+9.6, +17.7] | +4.8% |
| `rv_5s_w1800` | 2.024 | +5.9% [+1.9, +9.3] | +14.4% | 13/15 | +4.2% [+1.1, +7.0] | +7.4% [+2.9, +12.2] | +4.2% |
| `rv_5s_w3600` | 2.012 | +6.5% [+0.2, +11.1] | +15.8% | 12/15 | +5.0% [-0.4, +8.9] | +6.6% [-3.2, +13.2] | +4.8% |
| **`har5_lin_qlike`** | **1.959** | **+8.9% [+4.7, +13.5]** | **+21.8%** | **14/15** | **+8.2% [+4.1, +12.7]** | **+24.5% [+18.8, +28.8]** | **+7.3%** |
| `har5_log_ols` | 1.948 | +9.4% [+5.0, +13.8] | +23.1% | 14/15 | +9.1% [+4.7, +13.3] | +23.5% [+18.4, +27.7] | +7.8% |
| `har5_unit` | 1.966 | +8.6% [+4.6, +12.7] | +21.0% | 13/15 | +8.1% [+4.4, +11.7] | +21.1% [+15.9, +25.8] | +6.9% |
| `gjr_10s` | 2.021 | +6.0% [+0.8, +12.3] | +14.7% | 10/15 | +5.1% [-0.3, +11.0] | +9.7% [-3.3, +20.1] | +4.3% |
| `gjr_60s` | 1.945 | +9.6% [+0.5, +17.8] | +23.4% | 10/15 | +7.9% [+0.1, +15.2] | +2.3% [-13.4, +15.0] | +7.9% |
| `har5_unit_seas_f2` | 1.952 | +9.2% [+4.6, +13.7] | +22.5% | 13/15 | +8.6% [+4.2, +12.6] | +22.6% [+16.9, +27.2] | +7.6% |
| `har5_unit_seas_blk4h` | 1.926 | +10.4% [+6.1, +13.9] | +25.5% | 14/15 | +9.7% [+5.5, +13.3] | +23.4% [+19.4, +27.3] | +8.8% |
| `ewma_5s_hl300_prior` | 1.934 | +10.1% [+5.7, +13.8] | +24.6% | 14/15 | +9.2% [+4.9, +13.0] | +21.7% [+18.2, +26.7] | +8.4% |
| `har_gjr_blend` | 1.963 | +8.8% [+4.6, +13.8] | +21.4% | 14/15 | +7.9% [+3.8, +12.7] | +23.3% [+16.8, +28.4] | +7.1% |

---

## 4. Strict chronological walk-forward check (Nov 27 – Dec 6, 10 days)

Training strictly on past days ($d_{\text{train}} < d_{\text{test}}$) tests regime-shift resilience: the Dec 3–5 crash (3–4x higher volatility) is predicted using parameters fit only on calm days.

| Model | H = 60 s (% open / % rv5) | H = 300 s (% open / % rv5) | H = 900 s (% open / % rv5) | 300 s days won | 300 s vs EWMA 5s |
|---|---:|---:|---:|---:|---:|
| `ewma_5s_hl300` (live) | +0.4% / +0.4% | +0.5% / -1.2% | +1.1% / +0.3% | 6/10 | 0.0% |
| `ewma_5s_hl900` | +0.0% / -4.6% | +3.5% / +4.1% | +5.4% / +13.4% | 8/10 | +3.1% |
| `har5_log_qlike` (free sum) | +4.5% / +7.6% | +5.3% / +9.2% | +7.4% / +20.9% | 8/10 | +4.8% |
| `har5_unit` ($\sum w = 1$) | +4.3% / +7.5% | +6.2% / +9.1% | +9.5% / +22.5% | 8/10 | +5.7% |
| **`har5_lin_qlike`** | **+5.8% / +10.3%** | **+7.9% / +15.4%** | **+9.0% / +26.1%** | **10/10** | **+7.5%** |
| `har5_log_ols` | +4.3% / +7.3% | +7.2% / +13.7% | +9.6% / +26.4% | 10/10 | +6.7% |
| `gjr_10s` | +2.5% / -0.2% | +6.5% / +5.4% | +5.5% / +7.7% | 6/10 | +6.0% |
| `ewma_5s_hl300_prior` | +3.0% / +3.7% | +6.6% / +11.1% | +9.0% / +22.4% | 10/10 | +6.2% |
| **`har_gjr_blend`** | **+4.6% / +7.5%** | **+8.1% / +15.1%** | **+9.9% / +25.9%** | **10/10** | **+7.6%** |

**Key chronological finding:** unconstrained `har5_log_qlike` degrades from +9.1% (LODO) to +5.3% (walk-forward) at 300 s because its learned log-weight sum ($\approx 0.90$) pulls crash-day forecasts slightly toward the calm-day intercept. Both `har5_lin_qlike` (+7.9%, 10/10 days) and scale-invariant `har5_unit` (+6.2% at 300 s, +9.5% at 900 s) scale automatically across the 4x regime jump.

---

## 5. Diagnostics: calibration, GJR-GARCH, seasonality, and prior shrinkage

**Calibration ($E[y_{\text{rv5}} / \hat{v}]$, target = 1.000).** Pure EWMA systematically under-forecasts variance because it lacks mean reversion (quiet-period collapses cause extreme $y/\hat{v}$ QLIKE penalties when volatility bursts):
- `ewma_1s_hl300`: 1.228 (60 s), 1.351 (300 s), 1.501 (900 s).
- `ewma_5s_hl300`: 1.122 (60 s), 1.254 (300 s), 1.402 (900 s).
- `har5_lin_qlike`: **1.002** (60 s), **1.007** (300 s), **1.009** (900 s) in LODO; 1.030–1.057 in walk-forward.
- Note on the live cap (`[0.3, 5.0]` bp in `strategy/live/params.py`): `ewma_5s_hl300_clip` slightly *hurt* at 60 s and 300 s (-0.2% to -0.5% vs unclipped) because BTC volatility genuinely exceeded 5.0 bp/$\sqrt{\text{s}}$ on Dec 3–5 (hitting 6–17 bp/$\sqrt{\text{s}}$).

**Fitted `har5_lin_qlike` weights on `[1m, 5m, 30m, 6h]` 5s RV (full 15-day sample):**
- **H = 60 s:** $b_0 = 5.01 \times 10^{-10}$ (0.224 bp floor), $w = [0.375,\; 0.279,\; 0.264,\; 0.071]$ ($\sum w = 0.990$).
- **H = 300 s:** $b_0 = 1.01 \times 10^{-9}$ (0.318 bp floor), $w = [0.241,\; 0.294,\; 0.428,\; 0.053]$ ($\sum w = 1.016$).
- **H = 900 s:** $b_0 = 1.15 \times 10^{-9}$ (0.339 bp floor), $w = [0.135,\; 0.356,\; 0.516,\; 0.078]$ ($\sum w = 1.084$).

Notice how `b0` naturally produces a ~0.32 bp soft variance floor at 300 s while weights smoothly shift from 1m toward 30m as the horizon lengthens.

**GJR-GARCH(1,1) parameters.** Fitted via analytical-gradient SLSQP Gaussian QMLE:
- 10 s returns: $\alpha = 0.0638$, $\gamma = -0.0015$, $\beta = 0.9364$, persistence $\phi = 0.9995$.
- 60 s returns: $\alpha = 0.0830$, $\gamma = +0.0039$, $\beta = 0.9138$, persistence $\phi = 0.9988$.
- Asymmetric leverage $\gamma$ is effectively zero on 10 s–60 s BTC returns. GJR-10s alone has much wider day-clustered CIs than HAR (`[+2.3%, +16.4%]`, 11/15 days at 300 s; 6/10 in walk-forward). Blending `har5_unit` + `gjr_10s` (`har_gjr_blend`) adds ~1 pp at 300 s in historical CV, but performs worse on short warm-up live runs (section 6).

**Seasonality diagnostics (degrees-of-freedom check).**
- Raw 5s relative variance by UTC hour shows a visible diurnal trough during 03:00–08:00 UTC (0.41x–0.62x overall mean) and peaks around 10:00–15:00 UTC and 22:00–23:00 UTC (1.33x–1.89x).
- However, with only 15 days (14 training observations per hour, and 3 crash days concentrating extreme moves into specific hours), adding Fourier ($K=2, 3$) or 4-hour block seasonality on top of EWMA, RV, HAR, or GJR yields **0.0% to +0.7% at 60 s–300 s** (within noise) and **+0.3% to +1.8% at 900 s** (`har5_unit_seas_f2` vs `har5_unit`: +0.1% at 300 s walk-forward, +0.3% at 900 s walk-forward).
- **Weekday vs weekend:** raw weekend $\sigma = 1.886$ vs weekday $1.584\text{ bp/s}^{1/2}$ ONLY because Saturday Dec 5 was the 203%-vol crash peak out of just 2 weekends in the sample. Adding `is_weekend` (`har5_unit_seas_f2_wknd`) strictly **hurts** out-of-sample across every horizon and CV mode (-0.1% to -1.1%). Do **not** fit weekday/weekend dummies on 15 days; revisit diurnal Fourier ($K=2$) only after 30+ days of recording.

**Prior shrinkage (and Deribit DVOL hook).** Blending `ewma_5s_hl300` linearly with trailing 24h RV (`ewma_5s_hl300_prior`, learned $\lambda \approx 0.06\text{–}0.10$) captures most of HAR's gain (+7.5% LODO / +6.6% WF at 300 s; +10.1% LODO / +9.0% WF at 900 s; 15/15 and 10/10 days!), confirming that lack of mean reversion is EWMA's main defect. Adding a 24h prior on top of `har5_unit` adds nothing because HAR already includes a 6h long component. When Deribit DVOL recording is added, test replacing the rolling 24h prior via `apply_prior_shrink(..., implied_vol_annual=dvol)`.

---

## 6. Live stream consistency check (Dec 6 & Nov 30)

Parameters fit strictly on the 15-day historical reconstructed series (ending Dec 6 21:59 UTC) were rolled causally forward onto the live Dec 6 WebSocket streams (22:09–23:58 UTC, strictly future) and Nov 30 real BRTI prints, using a 30m warm-up 3-component HAR (`[1m, 5m, 30m]`, `har5_unit_30m`):

| Stream | Windows (300 s / 60 s) | Realized 5s $\sigma$ | Model | 300 s % open (QLIKE) | 60 s % open (QLIKE) | 60 s % rv5 |
|---|---|---:|---|---:|---:|---:|
| `brti_proxy_ws` (Dec 6 live) | 15 / 79 | 1.62 bp | `ewma_1s_hl300` | 0.0% (1.275) | 0.0% (1.251) | 0.0% |
| | | | `ewma_5s_hl300` | -0.6% (1.282) | +1.1% (1.238) | +0.1% |
| | | | **`har5_unit_30m`** | **+5.4% (1.206)** | **+3.4% (1.208)** | **+2.3%** |
| | | | `gjr_10s` | -35.3% (1.725) | -13.5% (1.420) | -9.1% |
| `brti_nowcast_ws` (Dec 6 live) | 15 / 79 | 1.61 bp | `ewma_1s_hl300` | 0.0% (1.270) | 0.0% (1.506) | 0.0% |
| | | | `ewma_5s_hl300` | +12.5% (1.111) | +9.3% (1.366) | +2.1% |
| | | | **`har5_unit_30m`** | **+19.7% (1.020)** | **+10.8% (1.344)** | **+5.3%** |
| | | | `gjr_10s` | -16.7% (1.482) | -1.3% (1.526) | -11.2% |
| `brti_reference` (Nov 30 real BRTI) | 14 / 74 | 1.05 bp | `ewma_1s_hl300` | 0.0% (2.660) | 0.0% (1.362) | 0.0% |
| | | | `ewma_5s_hl300` | +3.6% (2.565) | +3.3% (1.317) | +7.1% |
| | | | **`har5_unit_30m`** | **+9.5% (2.408)** | **+5.8% (1.283)** | **+17.4%** |
| | | | `gjr_10s` | +5.6% (2.510) | +5.5% (1.287) | +13.6% |

The live check confirms two critical operational points:
1. On live `brti_nowcast_ws`, `ewma_1s_hl300` suffers an even larger downward bias (1.425 bp vs 1.677 bp at 5s), so moving to 5s HAR-RV improves live averaged-window QLIKE by **+19.7%** (300 s) and **+10.8%** (60 s), and beats `ewma_5s_hl300` on all three streams.
2. `gjr_10s` is fragile after a restart or short warm-up (persistence 0.9995 causes initialization drift on a 1.8h stream), reinforcing pure HAR-RV as the simpler, safer production choice over `har_gjr_blend`.

---

## 7. Recommendation and limits

1. **Adopt `har5_lin_qlike` (4-component 5 s HAR-RV: 1m, 5m, 30m, 6h)** as the provisional E6 winner. It clears the 5% E6 threshold against `ewma_1s_hl300` across all three horizons (5.8%–9.0% raw, 22%–24% reducible) in both LODO and walk-forward, beats current live `ewma_5s_hl300` by 4.7%–8.0%, wins 14–15/15 days (LODO) and 8–10/10 days (walk-forward), requires only four $O(1)$ rolling sums at runtime, and transfers cleanly to live `brti_proxy_ws` / `brti_nowcast_ws`.
2. **Raise or remove the 5.0 bp upper cap** in `strategy/live/params.py` (`sigma_cap_bp`): BTC genuinely exceeded 5 bp/$\sqrt{\text{s}}$ during the Dec 3–5 selloff, and capping hurt QLIKE. The HAR intercept `b0` (~0.32 bp) already provides a smooth lower floor.
3. **Keep diurnal and weekend seasonality off for now:** neither adds reliable chronological value on 15 days. Re-test Fourier ($K=2$) seasonality and Deribit DVOL prior shrinkage once 30 days of live `brti_nowcast_ws` accumulate (~Jan 5, 2027).
4. **Limits:** 15 days (half the plan's 30-day target), dominated by one major volatility regime shift (Dec 3–5); historical inputs are reconstructed 1 s prints rather than 30 days of live nowcast; QLIKE improvement does not by itself pass the Phase 2 markout gate (which still requires the Phase 3 simulator).
