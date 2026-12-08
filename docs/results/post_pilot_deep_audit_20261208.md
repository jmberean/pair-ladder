# Post-Pilot Deep Forensic Audit: Strategy, Execution, Fair Value, Risk & Alpha

**Date:** Dec 8, 2026  
**Scope:** All 14 BTC 5m live pilot runs (`20261207T151029Z-99286` through `20261208T052827Z-81211`, Dec 7 15:10 UTC – Dec 8 05:55 UTC; 303 total fills: 297 maker, 3 taker exits, 3 K9 ghosts), `4,553` settled BTC 5m markets (`Nov 21–Dec 7`), Dec 6–7 `fill_outcome_model` (`840,809` fills; `196,123` OOS test fills), raw HTTP/WS wire telemetry, ledger records, and repository code state (`branch alt-coin-test`, uncommitted working tree at ~`05:49 UTC`).

---

## 1. Executive Summary

Across the 14 live runs under the `$10` guard, account equity moved from **`$35.0036` to `$38.1844` (`+$3.1808` true venue balance delta)** with `297` maker fills (settled mean **`+1.20 ± 2.39c`** across `n=292` fills in `36` windows; `5 s` markout **`-0.09 ± 0.57c`** across `n=297` fills in `37` windows). On the surface, the latest three Trend-Guard A/B runs (`73487`, `77893`, `81211`) posted app window net P&L of `+$0.81`, `+$0.88`, and `+$2.14` (`+$3.83` app net; `+$2.10` venue delta before `0550z` settles).

However, a deep multi-angle audit of the live telemetry, wire logs, code, and 17-day historical tape shows that **headline profitability is resting on a small-sample directional windfall while several fixable execution, model, and risk bugs actively impair fill quality, latency, and telemetry**:

1. **The live FLB/P&L windfall is heavily skewed by `20/20` high-price settlements (`p >= 0.70`):** On every single one of the `20` live windows where the bot filled at `px >= 0.70`, **`up_won = True` (`120/120` fills = 100.0%)**, producing `+19.98c` on buys and `-16.30c` on sells. Across all **`4,553` settled BTC 5m windows (`Nov 21–Dec 7`)**, fixed 5s-grid calibration during the main trading window (`t_left > 60 s`) shows **zero structural Favourite-Longshot Bias (`SymFav = -0.14 ± 1.15c`, `t = -0.24`)**. Where market miscalibration *does* persist structurally across all 17 days is **`t_left <= 60 s`** (`SymFav = +3.26 ± 1.84c`, `t = +3.47` in `[0.10, 0.30] + [0.70, 0.90]`), plus a live 5s markout asymmetry (`Longshot <=0.30`: `56.6%` run-through, `5s = -1.07c` vs `Favourite >=0.70`: `39.2%` run-through, `5s = +0.80c`).
2. **`fill_outcome_model` (`docs/results/fill_outcome_model_20261208.md`) suffers from threshold drift and target mismatch:** Nominal 25% skipping actually skipped `33.5%` for `logit_win_full` (`+3.544c`) vs `23.3%` for `trend` (`+1.734c`). Evaluated at an exact matched **`25.0%` OOS skip per block** (`147,089 / 196,123` fills), `logit_win` drops to **`+1.620c`** (`kept +0.929c`), underperforming **`idx_k_z_al` (`+1.950c`)**, **`trend60_al` (`+1.922c`)**, **`price_rule` (`+1.777c`)**, and a simple z-sum **`idx_k_z + trend60_al` (`+2.224c`)**. Defining edge as `p_logit - implied` gets **`-1.815c`** because logistic probabilities shrink toward `0.5` relative to market prices.
3. **True quote-to-wire latency is `210–230 ms` p50 / `479–522 ms` p95 (3.7× slower than logged `book_age_at_send_ms`):** `_place` timestamps `book_age_at_send_ms` (`49.7–63.6 ms p50`) *before* `await self.c.create(...)` acquires a rate-limiter token, hiding **`180–192 ms p50 / 219–398 ms p95`** of `limiter_wait_ms`. This limiter contention is **self-inflicted** by reconcile bloat (`526–597` `GET /v1/orders/open`, `294–336` `GET /v1/order/{id}`, `206–233` `GET /v1/portfolio/positions` per ~25m run) triggered because `_cancel()` does not add `oid` to `self.cancelled` and `rc.changed` forces `positions()` on routine drops.
4. **Silent async post-only rejections (`15/15` across `77893` & `81211`) blind the reject breaker:** Polymarket US accepts post-only crossing orders with **HTTP 200** (`executions: [], pending: false`) and rejects them ~44–281 ms later on the Private WS (`ORDER_STATE_REJECTED`, `ORD_REJECT_REASON_EXCHANGE_OPTION`, `'Order may participate but not initiate in the market'`). `_place` counts them as `"ok"` and `_gone` never forwards `ORDER_STATE_REJECTED` to `Risk.on_order(..., postonly=True)`.
5. **Key strategy components never fired in live trading:** `har5` volatility (`HAR_WARMUP_S = 1800`) has activated **0 seconds** across all 14 runs (`68280` ended at `1792.01 s` model span); `exit_min_qty = 5.0` vs `l_w_usd = 5.0` produced **0 taker exits** across 15 windows with `|q| >= 3`; `inv_gamma = 0.02` gave only **`0.370c` median skew**; and `_trend()` is blind for the first `60 s` of every window (our worst non-tail live period: `settle = -2.51c`, `5s = -1.17c`).
6. **Live taker fee & `k1_feed` & shutdown bugs:** The one multi-contract taker flatten (`E69T8SD055P6:2`, sell 2 @ `0.62`) proves Polymarket US collects **`feeCoefficient = 0.11` (`$0.0500`)** immediately from cash vs `api_taker_theta = 0.0695` (`$0.009` net after `70%` rebate in ledger), causing a permanent **`-$0.0410`** ledger drift. Meanwhile **100% (`31/31`)** of `k1_feed` trips in the last 4 runs fired on `0.99/None` or `None/0.01` books (plus window open rolls), costing `5.0 s` cooldown each, and run `66676` lost its `summary_*.json` due to unshielded `await` calls in `_shutdown`.

---

## 2. Prioritized Findings & Concrete Recommendations

| Priority | Area | Finding (Code / Wire Evidence) | Measured Impact | Recommended Update |
|---|---|---|---|---|
| **P0** | Execution / REST | `_cancel()` (`app.py:1851`) omits `self.cancelled.add(oid)`; `_gone` & `fresh` fire REST lookups on own cancels/terminal WS frames (`81211` ran prior to `05:49Z` `_priv_final` patch; even with `_priv_final`, missed `self.cancelled` & `cum=0`/lagging WS still hit `_gone` & force `rc.changed=True -> positions()`) | `294–336` `order/{id}`, `526–597` `orders/open`, `206–233` `positions` per run; `820` deferred requests (`77893`); **`210–230 ms` p50 / `479–522 ms` p95** true book-to-wire latency | Add `self.cancelled.add(oid)` when `cancel_acked` & `leaves == qty` (or keep `cancel_acked` fast-drop if `abs(cum - booked) < 1e-9`); do NOT trigger `positions()` when `rc.changed` came solely from an explained drop; batch cancel+place wait accounting & fix `logged_book_age` to include `limiter_wait_ms` (or record true wire-send time). |
| **P0** | Risk / Venue | All `15/15` post-only crossing rejects (`77893`: 11, `81211`: 4) returned HTTP 200 then `ORDER_STATE_REJECTED` on Private WS (`'Order may participate but not initiate in the market'`) | `postonly_rejected = 0`, `K6.postonly = 0.0` even during active crossing bursts; genuine async rejects would also miss K6 | In `_gone` (`app.py:891`) and `on_private_frame`, handle `ORDER_STATE_REJECTED`: inspect `orderRejectReason` / `text` with `self._postonly_re` and call `self.risk.on_order(now, False, postonly=...)` (adjusting prior `"ok"`), incrementing `stats["postonly_rejected"]` or `rejected`! |
| **P0** | Feed Gate | `31/31` `k1_feed` trips in `68280..81211` were one-sided `0.99/None` or `None/0.01` books (or `no venue book` at `05:30:00.452Z`) imposing `5.0 s` `feed_reset_s` lockout | ~`40–60 s` wasted downtime per run, plus `5.6 s` lockout across window opens (`05:30z` in `81211`) | Distinguish book transitions / quiet one-sided boundary books (`bid >= 0.98, ask is None` or `ask <= 0.02, bid is None` with recent trade/book update or healthy spot/index) from true feed/WS stalls; do not carry a `window` roll `no venue book` into a 5s K1 lockout if the prior book retired cleanly. |
| **P0** | Accounting / Fees | Wire activity `E69T8SD055P6` (`2 @ 0.62`, `17:45z`): venue collected **`$0.0500`** (`feeCoefficient = 0.11`), config/ledger booked `$0.03 * 0.30 = $0.009` | Permanent **`-$0.0410`** ledger-vs-venue balance error across `seq=168..769`; `exits.py` under-prices taker fees by ~4–5× upfront | Use runtime `w.fee_coefficient` (`0.11`) rather than stale `api_taker_theta = 0.0695` in `ledger` / `cash.py` (`fee_usd`), and stop crediting async taker rebates directly to spot `cash_usd` on fill (or track `rebate_pending` inside `fee_slack` without subtracting from fill cash until settled). |
| **P0** | Ops / Reliability | `_shutdown()` (`app.py:2966–2986`) awaits unshielded REST calls before `write_json(summary)` and `contextlib.suppress(Exception)` misses `CancelledError`/`KeyboardInterrupt` (`66676`); `ruff` fails on `ops/watch/` (`9` errors) | Run `66676` (`$0.78`, `20` fills) ended without `summary_*.json` or `stop` event; CI/lint red on 9 `ops/watch/` errors | Wrap `self.capture.flush()` + `write_json(summary)` in `try...finally` (with timeout on final balances/cancel checks) in `_shutdown`; clean up the 9 `E501`/`SIM115`/`E702` lint issues in `ops/watch/watch_live.py` & `ops/watch/watch_rate.py`. |
| **P1** | Quoter / Churn | `min_requote_ms = 1500` gates `_place` but NOT `"requote"` cancels (`app.py:1726`); `LIMIT_PLACE_MARGIN = 0.03` cut worst-case churn (`6->3`) but fast `<1s` `"requote"` rose (`43 -> 55`) | `36.5–38.4%` of cancels happen `<1 s` (`p50_life = 1.60–1.61 s`), leaving us unquoted for the rest of the 1.5s cooldown & burning limiter budget | Apply cooldown symmetry (except on spot jump / crossing risk / band exit / adverse move beyond safe bound), OR widen `theta` slightly when cooldown active instead of cancelling early just to wait empty-handed. |
| **P1** | Vol / Fair Value | `HAR_WARMUP_S = 1800` never warmed up in any run (`68280` reached `1792.01 s` model span vs `1795 s` needed); `nowcast` `s_e` p50 (`0.506–1.394 bp`) exceeds `s_e_max_bp = 0.5` `53–100%` of the time | 100% of live runs traded on 1s EWMA (`+5.8% to +9.0%` worse QLIKE than `har5`); constant spread widening (`2.2–4.0c`) + `4–30` K3 3s halts per run | Seed `IndexFeed` `har5` history at startup from `data/index/btc-usd/brti_proxy_ws/` (or progressive 5m/15m HAR tiers) instead of starting cold; test weighting/Kalman-filtering exchange mids (or excluding lagged `lmax`/`gemini` spikes) to cut `s_e` noise and stop over-halting K3 (`kill_nowcast_bp = 2.0`). |
| **P1** | Strategy / Risk | `_trend()` blind `[0, 60 s]` (`left >= 240s` `5s=-1.17c, settle=-2.51c`); `inv_gamma = 0.02` produces `0.370c` p50 skew; `exit_min_qty = 5.0` never fired (`exits=0` across `15` `|q|>=3` windows) | Closing fills slightly negative (`-0.42c` 5s); first 60s loses `-2.51c` settle even on Arm B | Compute window opening trend using pre-open / `30s` rolling mid or `spot`/`index` move from window `K` during `[0, 60s]`; replay `inv_gamma` in `[0.04, 0.10]` (`q_max` invariant) and test `exit_min_qty = 3.0` (with `0.11` upfront fee!) once 3–5d books land. |
| **P1** | Private WS Race | `on_private_frame` (`app.py:2417`) skips frames if `oid` is not yet in `self.orders`; `raw/private` delivers frames with `dt < 0` before `self.c.create()` returns | Instant fills or async rejects arriving during HTTP create round-trip are missed by `_priv_seen` and `_priv_final` | Buffer recent `ORDER_STATE_*` frames for unknown recent `oid`s for e.g. `5 s` (or check buffered `_priv_recent` upon `self.orders[oid] = ...` insertion). |
| **P2** | Research / Alpha | `fill_outcome_model` (`33.5%` vs `23.3%` skip) inflated `logit_win`; market FLB is `0` for `t_left > 60 s` over 17 days (`-0.14 ± 1.15c`), but **`+3.26 ± 1.84c` for `t_left <= 60 s`** | Misinterpreting `+3.54c` or Dec 7–8 `20/20` high-price settlements risks deploying an uncalibrated filter | Fix `_quantile_keep` in `scripts/fill_outcome_model.py` to match exact quantile skips per block; add paired window-clustered diff SEs; in the upcoming 3–5d book test, compare `trend_guard`, `idx_k_z + trend`, `fav_side`, and **`t_left` conditioning (`0..60 s` early vs `<=60 s` late)**. |

---

## 3. Live Pilot History & Execution Performance (All 14 Runs)

### 3.1 Master Run Table (`data/live_us/live`)

All 14 live BTC 5m runs under `$10` max loss / `5` max order / `10` max position (`short_price_convention = "yes"`):

| Run ID | Dur (s) | Uptime | Placed | Maker Fills (Ex / Gh) | Cash Start -> End (`Venue Δ`) | App Net (`$`) | Trips | A/B Arm B Override | Exit Reason |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| `20261207T151029Z-99286` | 86 | 0.000 | 0 | 0 | `35.0036 -> 35.0036` (`0.00`) | 0.00 | 4 | `gtd 30/5` | interrupted (Ctrl-C) |
| `20261207T151459Z-356` | 217 | 0.157 | 82 | 0 | `35.0036 -> 35.0036` (`0.00`) | 0.00 | 16 | `gtd 30/5` | kill file (`429` burst) |
| `20261207T153637Z-2854` | 911 | 0.096 | 48 | 4 (0 / 1) | `35.0036 -> 35.0136` (`+0.01`) | +0.01 | 34 | `gtd 30/5` | duration reached |
| `20261207T161708Z-8647` | 457 | 0.160 | 66 | 6 (1 / 0) | `35.0136 -> 34.8236` (`-0.19`) | +0.12 | 10 | `gtd 30/5` | interrupted (Ctrl-C) |
| `20261207T172759Z-18009` | 1,174 | 0.232 | 181 | 46 (1 / 0) | `34.8236 -> 34.1936` (`-0.63`) | -0.32 | 26 | `gtd 30/5` | interrupted (Ctrl-C) |
| `20261207T174826Z-19848` | 318 | 0.186 | 31 | 11 (1 / 0) | `34.1936 -> 34.4736` (`+0.28`) | 0.00 | 9 | `gtd 30/5` | stop requested (dashboard) |
| `20261207T223754Z-40866` | 432 | 0.001 | 2 | 2 | `34.4736 -> 34.5136` (`+0.04`) | +0.04 | 1 | `gtd 30/5` | interrupted (Ctrl-C) |
| `20261208T002653Z-51490` | 1,222 | 0.141 | 122 | 19 (0 / 2) | `34.5136 -> 34.7444` (`+0.2308`) | +0.2808 | 20 | `gtd 30/5` | stop requested (dashboard) |
| `20261208T031559Z-66676` | 1,358 | 0.082 | 90 | 20 | `34.7444 -> [35.5244]` (`[+0.78]`) | +0.78 | 10 | `gtd 30/5` | **NO SUMMARY** (Ctrl-C) |
| `20261208T033852Z-68280` | 1,812 | 0.198 | 183 | 36 | `35.5244 -> 36.0844` (`+0.56`) | +0.86 | 10 | `gtd 30/5` | duration reached |
| `20261208T042707Z-73487` | 1,319 | 0.229 | 166 | 42 | `36.0844 -> 35.6744` (`-0.41`) | +0.81 | 11 | `trend_guard_c 3.0` | stop requested (dashboard) |
| `20261208T045750Z-77893` | 1,446 | 0.192 | 196 | 48 | `35.6744 -> 36.5544` (`+0.88`) | +0.88 | 11 | `trend_guard_c 3.0` | stop requested (dashboard) |
| `20261208T052806Z-81038` | 12 | 0.000 | 0 | 0 | `36.5544 -> 36.5544` (`0.00`) | 0.00 | 0 | `trend_guard_c 3.0` | stop requested (dashboard) |
| `20261208T052827Z-81211` | 1,618 | 0.211 | 207 | 63 | `36.5544 -> 38.1844` (`+1.63`) | +2.14 | 18 | `trend_guard_c 3.0` | stop requested (dashboard) |

*Note on `66676`:* `summary_20261208T031559Z-66676.json` was never written; `report.txt` shows `app 0.78`, `ledger 0.7800` and the subsequent run `68280` opened at `cash_start = 35.5244` (`34.7444 + 0.7800`).

### 3.2 Structural Anatomy of Our `297` Live Maker Fills

Decomposing all `297` live non-exit, non-ghost fills reveals five distinct performance regimes:

| Slice / Bucket | Fills (`n`) | `1 s` Markout | `5 s` Markout | `30 s` Markout | Settlement (`n`) | Notes |
|---|---:|---:|---:|---:|---:|---|
| **All Maker Fills** | 297 | — | `-0.09 ± 0.57c` (`G=37`) | — | `+1.20 ± 2.39c` (`292, G=36`) | Excluding 3 exits & 3 ghosts |
| **Through (`s*(mid-px) < -0.5c`)** | **143 (48.1%)** | `-1.50c` | `-1.59c` | `-1.06c` | **`-1.55c` (`139`)** | Nearly half of fills are already stale when executed |
| **At touch (`[-0.5c, +0.5c]`)** | 11 (3.7%) | `-0.77c` | `-2.36c` | `-4.59c` | `-3.45c` (`11`) | Zero cushion against crossing flow |
| **Rested behind (`> +0.5c`)** | **142 (47.8%)** | `+1.76c` | `+1.60c` | `+1.81c` | **`+4.17c` (`141`)** | Positive at *every* horizon |
| `cancel_race = True` | 68 (22.9%) | — | `+0.67c` (`68`) | `-1.17c` (`65`) | **`-0.63c` (`60`)** | Hit during/after cancel send |
| `cancel_race = False` | 229 (77.1%) | — | `-0.32c` (`227`) | `+0.59c` (`218`) | **`+2.73c` (`206`)** | *(Subgroups with fills-file settle marks: n=266)* |
| Time to fill `< 0.5 s` | 66 | — | `+0.37c` (`65`) | `-0.10c` (`62`) | **`+6.85c` (`61`)** | |
| Time to fill `0.5–2.0 s` | 142 | — | `-0.05c` (`141`) | `-0.70c` (`133`) | `+0.91c` (`128`) | |
| Time to fill `>= 2.0 s` | 89 | — | `-0.50c` (`89`) | `+1.73c` (`88`) | **`-0.14c` (`77`)** | Stale resting toxicity shows at 5s |
| **Queue `q0 == 0`** | 25 | `+0.94c` | `-0.04c` | `-1.33c` | **`-8.00c` (`25`)** | Stepping into thin/zero-queue touch is toxic |
| **Queue `0 < q0 <= 300`** | 41 | `+0.13c` | `-2.10c` | `-0.14c` | `-0.93c` (`41`) | |
| **Queue `300 < q0 <= 600`** | 153 | `+0.18c` | `+0.31c` | `-0.20c` | **`+2.67c` (`150`)** | Thick MM books shield passive fills |
| **Queue `q0 > 600`** | 78 | `-0.21c` | `+0.17c` | `+1.48c` | **`+2.47c` (`76`)** | |
| Elapsed `[0, 60 s)` (`left >= 240s`) | 56 | `-0.12c` | **`-1.17c`** | `+0.38c` | **`-2.51c` (`55`)** | `trend_guard` blind spot (`_trend` returns `None`) |
| Elapsed `[60, 120 s)` (`left 180–240`) | 103 | `+0.06c` | `+0.05c` | `+0.96c` | `+0.20c` (`103`) | |
| Elapsed `[120, 180 s)` (`left 120–180`) | 84 | `-0.18c` | `-0.12c` | `+1.65c` | **`+4.28c` (`82`)** | |
| Elapsed `[180, 240 s)` (`left 60–120`) | 47 | `+0.46c` | `+1.36c` | `-3.74c` | **`+7.18c` (`45`)** | |
| Elapsed `[240, 300 s]` (`left < 60s`) | 7 | `+5.07c` | `-4.20c` | `-22.67c` | **`-29.57c` (`7`)** | Late toxicity spikes in `18009` / `66676` |
| Role: `flat` (`q_before = 0`) | 96 | `+0.30c` | `+0.02c` | `+0.04c` | `-1.18c` (`94`) | |
| Role: `opening` (`\|q'\| > \|q\|`) | 80 | `+0.26c` | `+0.28c` | `+1.01c` | **`+4.51c` (`78`)** | |
| Role: `closing` (`\|q'\| < \|q\|`) | 121 | `-0.07c` | **`-0.42c`** | `-0.25c` | `+0.91c` (`120`) | Passive closing barely skewed (`0.37c` p50) |

### 3.3 Why Live Pilot FLB Looks Extreme (`+9.16c` vs `-8.85c`)

Breaking our `297` live fills down by implied price **and** direction exposes the exact source of the apparent `18c` gap:

| Category | `n` (`G`) | `5 s` Markout (`95% CI`) | Settlement (`95% CI`) | Window Outcomes |
|---|---:|---:|---:|---|
| **Implied Longshot `<= 0.30`** | 137 (34) | `-1.07 ± 0.94c` | `-8.85 ± 7.62c` (`133`) | `77/136` (`56.6%`) Through |
| — `px <= 0.30`, Bid Up (`s=+1`) | 80 (21) | `-0.86 ± 1.28c` | `-3.26 ± 14.55c` (`76`) | `px <= 0.30`: `8/22` wins (`25/144` fills) `up_won=True` |
| — `px >= 0.70`, Sell Up (`s=-1`) | 57 (16) | `-1.37 ± 1.48c` | **`-16.30 ± 1.60c` (`57`)** | **`px >= 0.70`: `20/20` wins (`120/120` fills) `up_won=True`!** |
| **Implied Mid `(0.30, 0.70)`** | 29 (16) | `+0.48 ± 2.21c` | `+11.68 ± 19.87c` (`28`) | |
| **Implied Favourite `>= 0.70`** | 131 (32) | `+0.80 ± 1.02c` | `+9.16 ± 7.03c` (`131`) | `51/130` (`39.2%`) Through |
| — `px <= 0.30`, Sell Up (`s=-1`) | 68 (18) | `+0.21 ± 1.88c` | `-0.87 ± 17.75c` (`68`) | |
| — `px >= 0.70`, Buy Up (`s=+1`) | 63 (19) | `+1.44 ± 0.89c` | **`+19.98 ± 1.71c` (`63`)** | **`20/20` wins (`120/120` fills) `up_won=True`!** |

**Crucial takeaway:**
- On the `<= 0.30` side (`8/22` windows Up won, `17.4%` of fills — well calibrated!), buying Up vs selling Up settled at `-3.26c` vs `-0.87c` (no huge FLB!). The entire live pilot FLB gap (`+9.16c` vs `-8.85c`) comes from **`20` out of `20` live high-price windows (`>= 0.70`) settling `up_won = True`**. Treating `±1.60c` within-cell SE as proof of structural FLB severely understates directional outcome variance.
- At the **5-second markout** horizon, however, Longshot fills (`<= 0.30`) *did* fare `-1.87c` worse than Favourite fills (`-1.07c` vs `+0.80c`): Longshots suffered both higher run-through incidence (`56.6%` vs `39.2%`) and worse through-fill adverse selection (`-2.42c` vs `-0.41c`).

### 3.4 A/B Tests: GTD (`10/3` vs `30/5`) and Trend Guard (`3c / 60 s`)

- **GTD A/B (`2854..68280`):** Arm A (`10/3s`, `n=74`): `5s = +0.43c`, `30s = +1.47c`, `settle = +3.03c (n=58)`. Arm B (`30/5s`, `n=70`): `5s = +0.58c`, `30s = -5.29c (n=64)`, `settle = -0.54c (n=65)`. Longer GTD (`30/5s`) saves trivial refresh churn (`6–15` refreshes/run) while exposure to stale fills jumps at 30s (`10/3s` is safer).
- **Trend Guard A/B (`73487 + 77893 + 81211`, 15 windows / 153 fills):**
  - **Arm A (off):** `94` fills (`7` windows, `13.4/win`), `5s = -0.77 ± 0.87c`, `settle = +0.66 ± 3.20c`, total **`+$0.62`**.
  - **Arm B (`3.0c / 60s`):** `59` fills (`8` windows, `7.4/win`), `5s = -0.44 ± 1.55c`, `settle = +2.51 ± 8.22c`, total **`+$1.48`**.
  - **First-60s Blind Spot:** Because `_trend` (`app.py:1584–1597`) requires `t0 <= book.recv - 60.0`, Arm B provided zero protection during `[0, 60 s]` (`05:05z` in `77893`: 1 fill `<60s` lost `-26.0c`; `05:30z`/`05:50z` `<60s` fills also lost). Overall, `left in [240, 305)` has `5s = -1.17c, settle = -2.51c (n=55)`.

---

## 4. Execution, Latency, Rate Limiter & Venue Wire Audit

### 4.1 The Hidden `limiter_wait_ms` Latency Penalty

Across the last five 15–30 minute runs (`66676`, `68280`, `73487`, `77893`, `81211`), the hot latency waterfall (`hot_*.jsonl`) shows:

| Run | `n` | `b2d` p50 / p95 | `d2s` p50 / p95 | `lim_wait` p50 / p95 | `s2a_wire` p50 / p95 | Logged `book_age` p50 / p95 | **True `book -> wire_send`** p50 / p95 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `66676` | 90 | 24.5 / 86.3 ms | 1.4 / 215.9 ms | 192.1 / 385.8 ms | 62.9 / 80.3 ms | 50.6 / 243.7 ms | **215.5 / 478.8 ms** |
| `68280` | 183 | 30.7 / 99.0 ms | 1.0 / 241.9 ms | 179.9 / 218.7 ms | 62.7 / 80.2 ms | 54.2 / 288.8 ms | **209.9 / 488.3 ms** |
| `73487` | 166 | 29.5 / 95.9 ms | 0.7 / 235.4 ms | 190.6 / 398.1 ms | 64.3 / 83.3 ms | 49.7 / 287.6 ms | **224.4 / 504.9 ms** |
| `77893` | 196 | 45.7 / 94.4 ms | 0.8 / 240.6 ms | 182.4 / 366.3 ms | 63.4 / 83.0 ms | 63.6 / 290.6 ms | **229.8 / 521.5 ms** |
| `81211` | 207 | 42.6 / 95.4 ms | 0.8 / 262.7 ms | 189.1 / 355.1 ms | 61.2 / 81.7 ms | 55.1 / 300.9 ms | **223.6 / 505.4 ms** |

**Two structural causes verified in `app.py` and `client.py`:**
1. **Metric under-reporting (`app.py:1766–1824`):** `send_t = time.time()` is captured *before* `await self.c.create(req)` acquires a token from `RateLimiter`. Adding `limiter_wait_ms` reveals our order hits the matching engine **`~210–230 ms` p50 / `~500 ms` p95** after the book frame arrived (plus `~40 ms` WS transact-to-receipt lag), whereas competitors requote after spot moves in `157–208 ms p50` and penny our quotes in `233–257 ms p50` (`97.8–99.8%` pennied rate)!
2. **Sequential tick stalls + `reserve_tokens = 0.4` (`client.py:89–145`):** In `_act` (`app.py:1726–1740`), all cancels are awaited sequentially before places, and `bid` before `ask`. On **100%** of slow `1st_in_tick` placements (`d2s >= 10 ms`: `13/13` in `77893`, `11/11` in `81211`), the tick was preceded by a cancel; and all `38–45` same-tick `2nd_in_tick` placements wait behind the 1st leg's limiter + HTTP ack. Meanwhile `CancelLaneLimiter(rate=4.0, capacity=4.0, reserve=0.4)` reserves `1.6` tokens, forcing non-cancels to accumulate `2.6` tokens (`+400 ms` stall once tokens drop below `2.6`), producing `746–820` deferred requests per run!

### 4.2 Root Cause of REST Reconcile Bloat & 404 / `_priv_final` Timing

In `77893` (`1,445.5 s`, `1,528` HTTP calls) and `81211` (`1,618.0 s`, `1,717` HTTP calls), **read polling consumed >72% of our HTTP budget**:

| Endpoint | `77893` Calls (`1,528` total) | `81211` Calls (`1,717` total) | Why It Fired & Waste Breakdown |
|---|---:|---:|---|
| `GET /v1/orders/open` | 526 | 597 | `force_reconcile_min_s = 1.0` fired every ~1 s after cancels & private frames (`321/526` with `dt < 4.5 s` in `77893`) |
| `GET /v1/order/{id}` (`200 / 404`) | 294 (`277 / 17`) | 336 (`320 / 16`) | **`164/294` (`77893`)** and **`180/336` (`81211`)** looked up our *own* `cancel_acked` orders; **`274/294` (`93.2%`)** & **`317/336` (`94.3%`)** already had terminal WS frames |
| `GET /v1/portfolio/positions` | 206 (1 / `7.0 s`) | 233 (1 / `6.9 s`) | `rc.changed = True` forced `positions()` even with **no fill nearby** (`56/206` in `77893`; `70/233` in `81211`) |
| `GET /v1/account/balances` | 88 | 116 | Fired whenever `cashm.pending` or `fresh` re-read ran (`27` `recon_reread` events in `77893`) |
| `POST /v1/orders` | 197 | 208 | Only `~12–13%` of total HTTP budget! |
| `POST /v1/order/{id}/cancel` | 181 | 196 | + `5–11` `POST /v1/orders/open/cancel` |

**Exact code mechanisms verified in `app.py`:**
1. **`_cancel()` misses `self.cancelled` (`app.py:1851` vs `677`):** `_recon_read` starts with `if oid in self.cancelled: self._drop(o, now); rc.changed = True; continue`, which **only** matches orders popped earlier or orphans, because `_cancel()` sets `o.cancel_acked = ack_t` without adding to `self.cancelled`. Every single canceled order therefore falls through to `await self._gone(o, now)`.
2. **Even WITH the post-`05:28Z` `_priv_final` patch (`app.py:856, 2434`, `mtime 05:49:02Z`):**
   - If the open-orders read finishes *just before* the private WS frame arrives (as in `E6KWHGX015P5` in `81211`: `orders/open` returned at `.380`, `PRIV` `FILLED` arrived `19 ms` later at `.399`), `_gone` finds `_priv_final = None`, queues `self.c.order(oid)` in the limiter for `~470 ms` (until `.850`), and gets HTTP `404`!
   - If `404` hits on a `cancel_acked` order without `_priv_final`, `_gone` (`875–877`) returns `(0.0, False)`, which triggers `rc.changed = True` (`686`) -> **`GET /v1/portfolio/positions`**!
   - Even worse, if `on_private_frame` (`2417`: `v in self.orders or v in self._dropped`) receives a frame **during `await self.c.create()`** before `self.orders[oid] = ...` (`1811`) executes (`dt < 0` negative deltas observed directly in `81211`), it is **dropped before tracking starts**!
   - And if a genuine read-replica `404` hits on an *uncanceled* resting order whose WS frame hasn't arrived (`cum is None`), `_gone` (`878`) **drops `o` and books a phantom `_on_fill`**.

### 4.3 Async Post-Only Rejections Completely Bypass `Risk` & KPIs

Across `77893` (`11` instances) and `81211` (`4` instances), **100% (`15/15`)** of post-only rejections came asynchronously:
- `POST /v1/orders` returned **HTTP 200** `{"id": oid, "executions": [], "pending": false}` (`_place` line `1803` logged `self.risk.on_order(now, True)`!).
- `44–281 ms` later, Private WS pushed `ORDER_STATE_REJECTED` with `orderRejectReason: "ORD_REJECT_REASON_EXCHANGE_OPTION"`, `text: "Order may participate but not initiate in the market"`.
- In `_gone()` (`app.py:891–901`), only `EXPIRED` and `CANCELED/CANCELLED` update counters; `ORDER_STATE_REJECTED` logs `order_gone` (`state="ORDER_STATE_REJECTED"`) and drops silently. **`stats["postonly_rejected"] = 0`, `report.txt` says `candidates 0`, and `K6.postonly` (`postonly_reject_rate_max`) never sees a single rejection.** Note also our `postonly_reject_re` (`cross|participat|post.?only`) *does* match `"Order may participate but not initiate in the market"`, once checked against async rejection text.

### 4.4 Dual-Socket `MarketStream` & Clock Health

All runs maintained `2–3` connects with `0.0001–0.0003 s` total `down_s`, `~40–50%` deduplicated `duplicate_frames` (expected from 2 staggered sockets), `1` clean rotation on ~20m+ runs, and clock offset within `±1.7 ms` (`chrony` polling). No WS continuity issues caused trading halts.

---

## 5. Fair Value, `har5`, Nowcast & Quoter / Exits Audit

### 5.1 `har5` Volatility Has Never Activated Live

- `IndexFeed` (`index_feed.py:42, 212–217`) requires `min_span = 1795 s` (`HAR_WARMUP_S = 1800`) AND `min_count = 1616` valid 5s returns before switching from `1 s` EWMA (`halflife = 300 s`) to `har5`.
- Out of all 14 live runs, the longest (`68280`, total run `1811.6 s`) had a model span of only **`1792.01 s`** — failing the `1795 s` check by 3 seconds before shutdown. Thus **0 live quotes ever used `har5`**. Because `IndexFeed` initializes empty deques at process start, every <35-minute session trades exclusively on the inferior `1 s` EWMA (`E6`: `+5.8% to +9.0%` worse QLIKE).

### 5.2 Unweighted Median-of-Mids Nowcast Causes `s_e` Inflation & `k3_nowcast` Halts

- Live `nowcast` `s_e_bp` vs the `s_e_max_bp = 0.50` limit (`config/live_us.toml` default / `params.py`):
  - `2854`..`19848`: median `0.758–1.017 bp` (`98.8–100.0% >= 0.50`)
  - `51490`: median `0.764 bp` (`98.9% >= 0.50`), `17` `k3_nowcast` trips
  - `68280`: median `0.523 bp` (`61.5% >= 0.50`), `5` `k3` trips (`16.6 s` halted)
  - `73487`: median `0.492 bp` (`48.3% >= 0.50`), `4` `k3` trips (`13.2 s` halted)
  - `77893`: median `0.586 bp` (`78.1% >= 0.50`), `4` `k3` trips
  - `81211`: median `0.506 bp` (`53.1% >= 0.50`), `6` `k3` trips (`18.1 s` halted)
- Whenever `s_e >= 0.50` or any of the last 3 residuals `>= 1.0 bp`, `app.py:1558–1560` sets `nowcast_ok = False`, adding `|delta_c_per_bp|/100 * s_e` to half-spread `h` (`p50 h = 2.22–4.01c` vs `1.30–2.41c` when `s_e < 0.5`) and blocking near-`50c` late quotes (`nowcast off near 50c, last 120 s`). Meanwhile live `btc-usd-live` proxy telemetry shows `lmax_age_ms` updates only once per second (`p50 = 595 ms, max = 999 ms`) while unweighted median-of-7 treats all exchanges symmetrically.

### 5.3 `k1_feed` False Trips on Quiet Boundary Books

- Checking nearest decisions before every `k1_feed` trip across recent runs:
  - `77893`: `6/6` `venue book 1.0 s old` trips (plus `1` open `no venue book` = `7` total) occurred on `0.99/None` or `None/0.01` one-sided books.
  - `81211`: **`12/12` (100%)** of `k1_feed` trips occurred on `None/0.01` (`2`, including `t=1796708100.452` at window roll `05:30z` with `0.82s` left!) or `0.99/None` (`10`)!
- Once triggered, `_feed_gate` (`app.py:1473–1490`) enforces a mandatory **`5.0 s` `feed_reset_s` lockout** (`~28–45 s` of wasted `feed healthy <5 s` wait time per run), even carrying across window boundaries.

### 5.4 Quoter Churn (`min_requote_ms` & `LIMIT_PLACE_MARGIN`), Shadow Book & Exits

- **Asymmetric cooldown:** `LIMIT_PLACE_MARGIN = 0.03` (added to `risk.py` at `05:20:33Z`, live in `81211`) successfully cut `"window worst case"` cancels (`6 -> 3` total, `4 -> 2` `<1 s`). However, `min_requote_ms = 1500` in `_act` (`app.py:1731–1740`) does not gate `"requote"` cancels (`1726`), so fast `<1 s` `"requote"` cancels actually rose `43 -> 55` (`77893 -> 81211`) out of `181 -> 197` cancels!
- **Inventory skew & Exits:** At `inv_gamma = 0.02`, median `|r - p_fair|` when `q != 0` was only **`0.370c`** (`p90 = 0.833c`, `>= 1c` in only `11/201` fills), too small to move tick quotes across `h = 2.5–4c`. Meanwhile `exit_min_qty = 5.0` vs `l_w_usd = 5.0` meant **13 of 15 windows reaching `|q| >= 3` stayed at `|q| = 3..4` without ever triggering an automated exit** (`exits = 0` across all runs after Dec 7 `17:48z`).
- **Competitor speed (`competition` KPIs):** Across `68280..81211`, our price improvements are pennied **`97.8–99.8%` of the time** within **`232.5–256.9 ms` p50**, while competitors requote after spot moves in **`157.3–207.8 ms` p50** (below our `210–230 ms p50` / `479–522 ms p95` wire-send time). Shadow hypothetical ladder (`touch|k0`, `fair|k1`) remains slightly negative at `5 s` (`-0.22c` to `-1.30c` across `68280–81211`).

---

## 6. Accounting, Fee Discrepancy & Operational / Test Audit

### 6.1 Ledger Reconciliation (`$35.0036 -> $38.1844`) & `-$0.0410` Fee Mismatch

- **Exact all-time venue cash continuity:** `35.0036` (`99286..51490` `-0.2592`) -> `34.7444` (`+0.7800` in `66676`) -> `35.5244` (`+0.5600` in `68280`) -> `36.0844` (`-0.4100` in `73487`) -> `35.6744` (`+0.8800` in `77893`) -> `36.5544` (`+1.6300` in `81211`) -> **`$38.1844`** (`+$3.1808` total).
- **Root cause of the permanent `-$0.0410` ledger diff (`seq=168..769`):**
  - On `18009`'s taker flatten (`E69T8SD055P6:2`, sell `2` @ `0.62`, `trade_cash_usd = $1.24`), Polymarket US's activity record shows **`marketMetadata.feeCoefficient = 0.11`** and **`commissionNotionalTotalCollected = $0.0500`** (`round(0.11 * 2 * 0.62 * 0.38) = $0.05`). The venue deducted `$0.0500` immediately (`33.0036 + 1.24 - 0.05 = 34.1936`).
  - `ledger` & `cash.py` (`app.py:924`) hardcoded `api_taker_theta = 0.0695` (`$0.03` gross) and credited the `70%` rebate (`$0.021`) immediately to cash (`+$1.231`), causing a permanent **`-$0.0410`** ledger-vs-venue balance offset and under-estimating real taker exit fees in `exits.py`.
- **Expected transient settlement / `81211` `0.51` gaps:**
  - Polymarket US credits `currentBalance` right at window close before `settle_due` (`w.end + 20 s`) polls settlement (`seq=512`, `seq=556`, `seq=659` showed `+1.00`/`+2.00` transient balance lead before snapping back to `-0.0410` on `SETL`).
  - In `81211`, `app_net = +$2.14` vs `venue_delta = +$1.63` (`+$0.5100` gap) is **100% explained** by `0550z` (`q_end = -3`, `5` fills summing `cash_usd = -$0.51`), which had not yet settled when `81211` stopped `25 s` after `0550z` ended (and `0555z` was already flat for `--flatten-on-stop`). Note `carryover_settlements` (`app.py:2850`) cleanly recovered `73487`'s unsettled `0405z`/`0445z` at `77893` start (`seq=576..577`).
  - Two partial fills in `51490` (`seq=238, 240`, qty `0.27` @ `0.10`/`0.14`) introduced sub-cent `+$0.0008` (`34.7436 -> 34.7444`).

### 6.2 Shutdown Crash Gap (`66676`), Test Suite & Lint State

- **Unshielded `_shutdown` (`app.py:2966–2986`):** `contextlib.suppress(Exception)` around `await self.c.balances()` / `_rolling_kpi` does not trap `asyncio.CancelledError`/`KeyboardInterrupt`, and `self.capture.write_json(f"summary_{self.run_id}.json", ...)` is not inside an unconditional `finally` block — explaining why `66676` stopped at WS disconnect without writing `summary_*.json` or a `stop` event.
- **Verification suite status (Dec 8):**
  - `uv run pytest tests/unit -q` (run outside sandbox; inside sandbox 44 socket tests fail with `PermissionError`): **`841 passed in 29.97s`**.
  - `uv run pytest tests/fault -q`: **`71 passed in 2.68s`**.
  - `uv run ruff check .`: **Fails with `9` errors** (`ops/watch/watch_live.py`: `E501` ×6, `SIM115` ×1; `ops/watch/watch_rate.py`: `SIM115` ×1, `E702` ×1).
- **Recorder coverage (`data/us/raw_ws`, `data/index`):** Clean except expected shutdown gap from `~01:32 UTC` to `04:29 UTC` Dec 8 (`conclusion_20261208.md`), one `249 s` gap in `2026-12-07/23.jsonl.gz`, and earlier `13:xx–14:xx UTC` Dec 7 gaps.

---

## 7. Alpha & Multi-Week Statistical Audit (`fill_outcome_model` & 17-Day Tape)

### 7.1 Matched-25% Out-of-Sample Replay on `fill_outcome_model` (`196,123` Test Fills)

`scripts/fill_outcome_model.py` (`docs/results/fill_outcome_model_20261208.md`) compared `logit_win_full` (`+3.544c`) vs `trend` (`+1.734c`) using `_quantile_keep`, which applies a training quantile threshold on out-of-sample blocks — skipping **`33.5%`** of fills for `logit_win` vs **`23.3%`** for `trend`, **`21.3%`** for `price_rule`, and **`17.7%`** for `index_z_rule`.

Re-evaluating on exact **matched `25.0%` OOS skip per block** (`147,089 / 196,123` kept; base mean `-0.690c` over `128` test windows) with `fom.fit_logit(lam=10.0)`:

| Scorer (Matched 25.0% Per-Block Skip) | Kept Mean | Lift over Base (`-0.690c`) | Notes |
|---|---:|---:|---|
| **`idx_k_z + trend60_al` (train z-sum)** | **`+1.533c`** | **`+2.224c`** | Simple 2-feature linear sum beats full 28-feature logit |
| `idx_k_z_al` alone | `+1.260c` | `+1.950c` | Spot position relative to `K` normalized by vol |
| `trend60_al` (`trend_with_c`) | `+1.232c` | `+1.922c` | Current live Arm B feature |
| `price_rule` (`implied`) | `+1.087c` | `+1.777c` | Pure favourite-side filter on Dec 6–7 |
| **`logit_win` (`28` features)** | `+0.929c` | **`+1.620c`** | Inflated `+3.544c` headline was driven by `33.5%` skip & calibration drift |
| **`logit_edge = p_logit - implied`** | **`-2.505c`** | **`-1.815c`** | Worse than random: logistic predictions shrink toward `0.5` vs market |

*Methodological note:* Predicting `P(win)` (`logit_win`) mostly rediscovers `implied` (`auc_win = 0.903` vs `0.901` for `price_rule`!), whereas `p_logit - implied` is miscalibrated because `logit_win` flattens extreme market probabilities (`204,768` primary-band Dec 6–7 fills). Future classifier research should directly predict **signed fill edge (`settle_c`)** or residual over market price rather than raw `win`.

### 7.2 17-Day FLB Persistence (`4,553` Settled BTC 5m Windows, Nov 21 – Dec 7)

Checking unweighted fixed **5-second time-grid** snapshots (`<= 10 s` print age) across all `4,553` settled BTC 5m windows settles why Dec 6–7 looked strongly FLB-skewed while the broader tape did not:

| Period / Slice (`5 s` Grid) | `n` Grid Points (`G` Windows) | Symmetric Fav Edge (`SymFav`, `95% CI`) | `t`-stat |
|---|---:|---:|---:|
| **`t_left > 60 s`, Primary `[0.1..0.3, 0.7..0.9]` (ALL 17d)** | **72,224 (`4,547`)** | **`-0.14 ± 1.15c`** | **`-0.24`** |
| — `W1` (Nov 21–29) | (`2,308`) | `-0.77 ± 1.63c` | `-0.92` |
| — `W2` (Nov 30–Dec 5) | (`1,716`) | `+0.22 ± 1.86c` | `+0.23` |
| — `Dec 06–07` only (`5s` grid) | (`523`) | `+1.59 ± 3.15c` | `+0.99` |
| `t_left > 60 s`, Wide `[0.05..0.40, 0.60..0.95]` (ALL 17d) | 132,200 (`4,553`) | `-0.21 ± 0.95c` | `-0.42` |
| **`t_left <= 60 s`, Primary `[0.1..0.3, 0.7..0.9]` (ALL 17d)** | **3,601 (`1,307`)** | **`+3.26 ± 1.84c`** | **`+3.47`** |
| — `W1` (`t_left <= 60 s`) | 1,894 (`676`) | `+3.11 ± 2.59c` | `+2.35` |
| — `W2` (`t_left <= 60 s`) | 1,344 (`493`) | `+2.57 ± 2.97c` | `+1.69` |
| — `Dec 06–07` (`t_left <= 60 s`) | 363 (`138`) | `+6.64 ± 5.40c` | `+2.41` |
| **`t_left <= 60 s`, Extreme `[0.01..0.10, 0.90..0.99]` (ALL 17d)** | **45,287 (`4,541`)** | **`+0.88 ± 0.13c`** | **`+12.91`** |

Decomposing the **196,123 Dec 6–7 FOM OOS fills (`128` windows)** directly isolates what actually happened in Dec 6–7:
- **Unconditional market drift in those 128 windows:** `mid in [0.10, 0.30]` settled `-4.99c` below mid (`up_rate = 0.1454` vs `mid = 0.1954`), and `mid in [0.70, 0.90]` settled `+5.11c` above mid (`up_rate = 0.8572` vs `mid = 0.8061`).
- **Maker adverse selection was uniform (`~1.8–1.95c`) on BOTH sides:** In `[0.10, 0.30]`, maker buys got `-6.94c + 1.16c = -5.78c` while maker sells got `+3.05c + 1.21c = +4.26c`; in `[0.70, 0.90]`, maker buys got `+3.30c + 1.18c = +4.49c` while maker sells got `-6.93c + 1.13c = -5.80c`. Notice **true maker alpha is identically `-0.76c` (`mid 0.1–0.3`) and `-0.63c` (`mid 0.7–0.9`)**, regardless of Favourite vs Longshot!
- Meanwhile, **`t_left <= 60 s` is the one calendar-persistent Favourite bias across all 17 days (`+3.26c`, `t=+3.47`)**, matching `blend_fit_btc5m.md` (`tau <= 60`: market max calibration gap `3.78 pp`).

---

## 8. Concrete Next-Step Action Plan

### Track A: Safe Engineering Fixes Before Next Live Session (Unit-Tested + Replay-Checked)
1. **Cut REST reconcile calls by ~70% and eliminate limiter queuing (`app.py`, `client.py`):**
   - Record `self.cancelled.add(oid)` when `cancel_acked` & `leaves == qty` (or handle cleanly in `_recon_read`); stop triggering `positions()` when `rc.changed` only comes from an explained own cancel; buffer `on_private_frame` events for recent unknown order IDs (`5 s` TTL) so `< 0 ms` race frames aren't discarded; fix `logged_book_age` in `hot` logs to distinguish decision time from true wire-send time.
2. **Route async `ORDER_STATE_REJECTED` to `Risk.on_order(..., postonly=...)` (`app.py`):**
   - Count `'Order may participate but not initiate in the market'` (`ORD_REJECT_REASON_EXCHANGE_OPTION`) into `stats["postonly_rejected"]` and `Risk` breaker logic (reversing the tentative `"ok"` recorded on HTTP 200).
3. **Fix `k1_feed` false trips on boundary/quiet books (`app.py`):**
   - Only trip `book_stale_s` when the active side or mid isn't pinned at `0.01/0.99` (or relax `feed_reset_s` for quiet one-sided boundary books and clear on clean window roll).
4. **Fix taker fee accounting & `_shutdown` safety & `ruff` (`app.py`, `cash.py`, `exits.py`, `ops/watch/`):**
   - Use `w.fee_coefficient` (`0.11`) for gross taker fees, track pending rebate conservatively via `fee_slack` rather than subtracting uncredited rebates from ledger `cash_usd`, wrap `summary_*.json` write in `try/finally` in `_shutdown`, and clean up the `9` ruff lint errors in `ops/watch/`.
5. **Fix `min_requote_ms` cancel/place symmetry & close the first-60s `_trend` blind spot (`app.py`):**
   - Honor `min_requote_ms` before `"requote"` cancels unless a safety/band/spot condition fires; initialize `_trend_hist` or fall back to spot/index move from `K` during `[0, 60 s]`.

### Track B: Model & Strategy Retest After 3–5 Days of Books (Offline Replay First)
1. **Fix `har5` cold-start warmup (`index_feed.py`)** by seeding from `brti_proxy_ws` (or graduated 5m/15m HAR tiers) and evaluate depth-weighted / outlier-trimmed nowcast vs unweighted median-of-7 to reduce `s_e > 0.50 bp` and spurious `k3_nowcast` halts.
2. **Fix `fill_outcome_model.py` evaluation** (exact matched-skip quantiles per block + signed edge target `settle_c`), then test on the new 3–5 day multi-day book capture:
   - `trend_guard_c` (live baseline, with first-60s spot/index extension)
   - `idx_k_z + trend60` combined score (which beat `logit_win` `+2.22c` vs `+1.62c` at matched 25% skip)
   - `fav_side` filter conditioned by `t_left` (`t_left <= 60 s` where multi-week FLB is `+3.26c, t=+3.47` vs `t_left > 60 s` where it is `0`)
   - `inv_gamma` sweep (`0.04–0.10`) & `exit_min_qty` (`3.0` vs `5.0`) using realistic `0.11` upfront taker fees.
