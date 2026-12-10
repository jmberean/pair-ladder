# Pair Ladder v2 (revised): One-Contract Maker for Polymarket Crypto Up/Down

Automated maker for Polymarket crypto Up/Down markets, rebuilt after the Nov 30, 2026 adversarial review ("Pair Ladder v2 Adversarial Review.md"). Platform facts in this document were verified on Nov 30, 2026 unless marked VERIFY. Nothing here is validated yet, and every parameter is a starting guess to be set from Phase 1 data.

## Status at a glance

<!-- Live table: update a row in the same change that alters its state (CLAUDE.md). -->
**Updated Dec 10, 2026.** ✅ done · 🟡 in progress · ⬜ not started · ⛔ waits on an earlier gate · ➖ not applicable

**Where we are:** Phases 0 and 1 are running in parallel. The US recorders, index proxy and signal recorder ran from Dec 6 until the user stopped all work at ~01:40 UTC Dec 8 to conclude (`docs/results/conclusion_20261208.md`); all three resumed at 04:29 UTC. The US recorder restarted again at 16:54 UTC on Dec 8 with subscription sharding. No gate has passed yet. **Next:** get book frames recorded all day (question 14), then rerun E2 with quote-rule sides and E3 each trading day: on Dec 6 the tick rule behind the provisional E2 was right on only 77% of US stream-sided fills (`docs/results/e3_first_run_20261206.md`). Phase 1 needs 30 days of recording (to about Jan 5).

| Phase (section 12) | Status | Where it stands |
|---|---|---|
| 0. Venue and rules | 🟡 | 3 of 8 blockers settled (B1, B4, B6 below). The deadline is 30 days; counted from the plan date, that is about Dec 30 |
| 1. Recorder | 🟡 | Recording since Dec 6: US prints and books (BTC, ETH, SOL, XRP 5m and 15m), BRTI proxy, Coinbase signals (1h and 1d added Dec 7). Gaps: all recorders down Dec 8 01:31 to 04:29 UTC, and the markets WebSocket's "max subscriptions per connection" rejects silently dropped subscriptions (about 16 of 48 h Dec 7 to 8 sparse; round 8 audit W2-12; sharding built and recorder restarted Dec 8 at 16:54 UTC, up to four connections with ten requests each). Dec 6 book-frame stalls quantified (open question 14: 29.9% of prints, 46.3 m and 84.0 m venue-wide outages plus 30 s mid-window freezes). US+Intl metadata monitor built, E10 replay passed (`metadata/monitor.py`), and `ProductMonitor` wired into `LiveApp` (Kill Switch #4); daily `DocPageMonitor` cron pending |
| 1b. Census | 🟡 | Dec 6 tick-vs-quote bias measured (`-1.13c` 5m, `-2.30c` 15m downward bias, so provisional E2 is a lower bound; ETH 15m ruled out). E3 `q_max=50` attribution shows `-0.93c` to `-1.39c` on naive venue-reactive touch joiner (`docs/results/e2_e3_bias_and_attribution.md`); needs full-day books |
| 2. Fair value | 🟡 | Discrete-grid model, Kalman nowcast (`model/nowcast.py`), E6 volatility (`model/volatility.py`: `har5_lin_qlike` beats EWMA 1 s by +5.8% to +9.0% over 15 d) and E7 toxicity pipeline (`analytics/toxicity.py`) built; HAR-5s and Kalman nowcast wired into `IndexFeed` and `config/live_us.toml`. Blend fitted Dec 6 on 4,006 US windows: inside the quoting band the model adds nothing out of sample, so live quotes centre on mid (`docs/results/blend_fit_btc5m.md`). F_cal and the Phase 2 markout gate not done |
| 3. Simulator | 🟡 | Event-driven backtester built (`backtest/sim.py`, `docs/results/phase3_backtest_first_run.md`) reusing `strategy/live/` with in-flight cancel races, queue fill model, US banker's-rounded fees and FIFO attribution. First Dec 6 16-window run flips RT/pair positive (+1.60c to +4.11c vs -1.71c to -0.48c naive), confirms `[0.20, 0.40]` beats `[0.00, 0.40]` by +4.36c and `model_weight=0.0` beats `0.5`, and flagged post-only reject breaker (25.8% pause) and taker-exit over-firing (`f_exit` 23.7%). Dec 6 rerun with live rules: reject breaker 0.0%, `f_exit` 2.3% at $10 (buffer 0.01, min 3), but fills rise and RT/pair turns -0.61c at Phase 5 size: adverse selection, markout breaker now binds (18.8%). Needs 30 days for weekly walk-forward + CPCV gate. Dec 9 Codex audit fixes (#22-#29: flatten at the touch after cancel acks, print-volume budget, causal index, bench promotion needs explore and confirm and variant mean > 0) make it harsher: base confirm mean -3.2c a window vs live about +0.4c, so the sim now needs calibrating against live on the same windows |
| 4. Paper | ⛔ | Gateway built Dec 6 (`venues/pm_us/paper.py`, `pl us-paper`: same LiveApp, simulated queue fills on live books, no keyed requests); upgraded Dec 7 with `DurableLog` capture under `data/live_us/paper/`, isolated kill file, `--ui-port 8766`, `DayAnchor`, and `--root` support in `scripts/pilot_report.py`; run on live books Dec 7 (pre-flight and smoke runs; fills 3 to 10x live, so treat as an upper bound); order ids made unique per session after they collided with earlier runs' fills in the paper ledger |
| 5. Small live | 🟡 | Second agreed exception (CLAUDE.md, Dec 6): the plan's live app (Dec 6 late: kill switches 3/7/8/9/11/12, calendar, ledger, durable pilot capture with KPIs, shadow quotes and `scripts/pilot_report.py`, fault drills in `tests/fault` with all 8 bugs fixed (race-safe reconcile, stage-isolated tick, clock age, 5 s feed reset) and kill switches 10 and 14 added; book sequence numbers absent on the wire (K2 VERIFY); see `docs/pilot_runbook.md`) (`pl us-live`, 7.3 to 7.7, dashboard) built for BTC 5m under the $10 guard, $35 deposited; upgraded with E10 Kill Switch #4 (`ProductMonitor`), B6 5 s/60 s recon cadence + `min_requote_ms`, E6 `har5` vol, E5 Kalman nowcast, and E4 worker-thread BRTI offload. Not running: launched Dec 6 22:57 UTC during an unscheduled halt of all crypto Up/Down markets (from 22:44:50 UTC), stopped at 23:43 UTC by decision before it placed any order; kill file cleared Dec 7 pre-flight. Pre-pilot audit Dec 6 (`docs/results/pre_pilot_audit.md`): all 6 blockers (`B1`–`B6`), `3.1`–`3.7`, `M1`–`M18`, and `P3`–`P6` implemented Dec 7 with unit coverage and inverted fault drills (`tests/fault/test_pre_pilot_audit.py`), leaving Section 6 venue behaviors `VERIFY` on the first live run. Dec 7 pre-flight (`pl us-paper` on live books, `docs/results/preflight_paper_20261207.md`): found and fixed K never stamped (`priceToBeat` is a money object), a `us-paper` start crash, and a tick watchdog that pulled every quote after each fill; kill switch 12 (5 ms) held quoting 608 of 893 s while the Mac clock drifted 5 to 7 ms. First live runs Dec 7 (`docs/results/pilot_live_20261207.md`): run 1 placed no quotes (startup GTD check misread a lagging order lookup; fixed); run 2 quoted 82 times with no fills, churned (median quote life 0.33 s) into Cloudflare 429s at ~5.7 req/s and was stopped by the kill file; `theta` 1.5, `min_requote_ms` 1500 and `chase_touch = false` set for the next run; cash unchanged. Run 3 (`20261207T153637Z-2854`, 15:36 UTC, 4 req/s cap and 1 s forced-reconcile spacing): first live fills (5, incl. first short; no 429s at 0.2 to 1.5 req/s); K9 latched at 15:46:51 on a real fill the app dropped because the venue's cancel-all listed a just-filled order as cancelled (ghost booked at the true price; fixed: cancel-all no longer drops listed orders, late private fill reports are booked). Dec 7 after run 3: dashboard Portfolio strip (balance, all-time ledger P&L) and operator flatten (FLATTEN button, `--flatten-on-stop`) built. Run 4 (`20261207T161708Z-8647`, 16:17 UTC): 6 fills; K11 latched 16:22 on a short: the venue credits a short's sale price to `currentBalance` and books a $1 `marginRequirement`, so cash is now `currentBalance - marginRequirement`; FLATTEN closed the short under the halt (first live flatten); run P&L -$0.19; `netPositionDecimal` is negative for a short (settled). Not yet a Phase 5 gate result. Dec 7 evening: user approved an ETH/SOL/XRP 5m test under the same $10 guard, paper first; alt mode built (`--asset` on `us-live`/`us-paper`, Coinbase coin spot as the feed `strategy/live/spot_feed.py`, `[live_alt]`: join the touch, out of the last 60 s, same-side fill pause, venue-jump pause); chrony fixed (polling); hour-long paper sessions on XRP, ETH, SOL: first set lost frames after 25 min (stream subscriptions piled up; fixed: ended windows unsubscribed), rerun 20:57 UTC: a clean hour negative on all three even on paper (30 s markout XRP -4.3c, ETH -1.9c, SOL -5.2c; settlement -3.5 to -10.9c/contract), so no live alt test on this design; jump pause retuned to 10c/60c for any further run. Run `20261207T223754Z-40866` (22:37 UTC, BTC 5m): 2 fills (+$0.04 on the venue), K11 false trip: two fills booked in one reconcile, the second against the stale position; fixed (`_q_now`), regression test; venue netting itself confirmed on the wire. The ledger booked fill cash by intent, so netted fills left it $1 off each (2 fills, $2.00); now netted by position (`ledger/store.py`), old rows corrected by one +$2.00 adjustment row. Dec 7 late: BTC 5m making paused; next test is XRP/ETH 1h under the same $10 guard, gated A (quote-rule census) → B (calibrated replay of our quotes) → C (paper) → D (live), `docs/plan_1h_test.md`. Dec 8: 1h build done (`--horizon 1h`, `[live_1h]`, 1h window lookup, wider time-to-close KPI buckets; `us-record` flushes on SIGTERM); 825 unit tests and 71 fault drills pass; fill model calibrated on the Dec 7 live orders and quote replay built (`docs/results/gate_b_prep_20261208.md`); Gate C paper started early (24 h each: XRP 1h run `20261208T000714Z-49858`, ETH 1h run `20261208T000854Z-50153`); Gates A and B wait for ~3 days of 1h books (to ~Dec 10). Live run `20261208T002653Z-51490` (00:26 UTC, BTC 5m): two-fill netting fix confirmed on the wire; K9 false trip when the REST positions listing lagged a fill the order records and private feed showed, then K11 on the ghosts' -$0.05; fixed (`POS_LAG_GRACE_S`, private POSITION frames), 828 unit tests pass. Dec 8 ~01:40 UTC: user stopped all work and asked for a conclusion (`docs/results/conclusion_20261208.md`); recorders and the 1h paper runs stopped. 1h lead then checked on existing data: does not replicate out of sample (Nov 8 to 21) and XRP rests on a few large fills; 1h plan closed. Dec 8 later: tail-taker test failed on calibration (`docs/results/tail_taker_test_20261208.md`); research-tool fixes: `analytics/tape.py` drops nowcasts older than 2 s, `pl fit-blend` now rebuilds the index causally per sample (`--two-sided` for the old way); 830 unit tests pass; -$0.05 ghost correction booked. Markout breaker recalibrated from data (-2.0c over 40 fills, 120 s pause; exits and stale marks excluded), 831 unit tests pass. Win/loss analysis of 126 live fills: trend-with-us separates winners (AUC 0.82); trend guard built (`trend_guard_c`, `trend_window_s`; A/B arm B at 3c over 60 s, replacing the P3 dead-man A/B), paper check passed (both arms ran). Carryover settlement of windows an earlier run left open, and session P&L marking all open positions, fixed Dec 8; risk-limit churn fixed (`LIMIT_PLACE_MARGIN`); 836 unit tests pass. Round 8 audit (`docs/results/gemini_audit_round8_20261208.md`) implemented Dec 8: wave 1 (W5-1/2/3 safety, KPI fixes W7-1/2/4/5/6, security W6, paper fee, recorder sharding) and wave 2 (own K in fair value with the venue+offset fallback, W3-7; K11 auto-release under $0.10 held for `balance_lag_s`, W2-11; vol seeding from `brti_proxy_ws` at start, W2-8; `k_side_block` AB key ready for arm B, W1-1); `[live.ab]` set for the 2 h A/A (R0); round 8 vetted item by item and the rest built (`docs/results/round8_implementation_20261208.md`: K14 counts a carried position W5-5, weighted composite nowcast shadow-logged W3-6, `tick_floor_ms` W4-2 and `parallel_sides` W4-6 built and off; vol-seed freshness limit 5 to 90 s after the paper smoke `20261208T171044Z-21684` showed it never fired); first A/A live run `20261208T174421Z-27707` (17:44 UTC, 8.4 min of a planned 30) stopped by the kill file at -$4.02 under the user's new $3 loss rule (one whipsaw window -$3.59: long 5 at 0.82 to 0.86, Down won); `session_stop_usd = 3` built (stops the run at -$3 settled P&L, no flatten), and `l_w_usd` 5 to 3; BTC `stop_quoting_s` 5 to 60 s after a replay of 338 live fills (a fill pause showed no gain); a 500 ms requote cooldown fits the 4 req/s budget on paper (R2 arm B, not yet run); K3 stays 2.0 bp and the median nowcast stays (`docs/results/round8_replays_20261208.md`); 971 unit tests and 72 fault drills pass; A/A live run `20261208T194235Z-37863` (19:42 UTC, 25 min of a planned 2 h, operator stop, -$0.87; `docs/results/live_aa_37863_20261208.md`): clean, markouts positive to 30 s, leftover inventory at the stop decided each window; R0 not yet complete; late inventory ramp built after a council review (from 180 s before close the terminal-sd budget steps to $1.50 and falls to $0.60 at the 60 s stop, skew up to 4x; R1 never blocks a reducing quote; r10 replay: per-window sd 0.83 to 0.52, mean change not distinguishable from 0; exits keep the flat inv_gamma after the council review, `032ae6d`), first paper run (`20261208T203005Z-46299`) halted by a paper-only K9 false trip (simulator rounded positions to 6 digits; fixed `c016a02`), paper rerun `20261208T210537Z-49356` clean (no K9, 0 taker exits, position at the stop mean 0.83 contracts vs ~1.4 live); council review (3 of 3) done, send-time maker cutoff added `35e14a1`; paper smoke `20261208T220505Z-54150` clean (no K9/K11, no maker order in the last 60 s, 3 late-budget pulls canceled clean); live A/A `20261208T224118Z-57641` (22:41 to 23:51 UTC, 70 min of a planned 2 h, stopped by the kill file on request; -$1.70 on 13 settled windows; three band traps, markout breaker once; `docs/results/live_aa_57641_20261208.md`); R0 not yet complete; reduce-outside-band tested in the backtester (`scripts/sim_sweep_20261208.py`, 156 Dec 6 to 7 windows, paired by window): no mean change (+0.7c [-4.1, +5.5]), per-window sd down a third and worst window better on both days; leftover inventory is ~73% of per-window variance; Dec 8 windows and a council review before any live change; quote age at fill: fills under 1 s old lose (-1.7c at 30 s), older do not (`reports/brainstorm_memory.md`, T1 and T2); Dec 8 out of sample confirms the sd cut ($0.56 to $0.41), so `reduce_outside_band` is built into the live app as an A/B switch (off by default) and on paper arm B in run `20261209T005041Z-18438` (Dec 9 00:50 UTC, clean); live A/B with `reduce_outside_band` on arm B (`[live.ab]`) run `20261209T015444Z-22143` (Dec 9 01:54 to 02:38 UTC, user wind-down): +$1.86 venue, 127 fills, clean, arm A +$1.37 (5 windows) vs B +$0.16 (4), too few to compare; WIND DOWN now reduces then flattens at the stop instead of holding; sim: band exception + flatten at T-90 cuts per-window sd $0.56 to $0.25 with the mean unchanged (`scripts/flatten_sim.py`), adopted by the user Dec 9 (`[live]`: `reduce_outside_band`, `flatten_at_s = 90`), paper check `20261209T042929Z-63819`; XRP 5m step-inside mode (`--step-inside`) on paper `20261209T043251Z-64296`; live pilot `20261209T132556Z-69838` (Dec 9 13:25 UTC, same `[live]`): K11 latched when a T-90 flatten filled as maker and was booked a taker fee; exit fees now follow the venue's `aggressor` flag and the dashboard total P&L is anchored on the venue balance (both from the next start); fast ticks (Coinbase Exchange, Binance.US) built into the nowcast as `fast_nowcast` (`--fast-nowcast` overrides), paper smoke `20261209T145538Z-91523` clean; `[live] fast_nowcast = "main"` from the next live run (user); run `20261209T132556Z-69838` +$2.36 venue over 24 windows (16 up); fast-feed pilot `20261209T153600Z-2659` started 10:36 AM ET; `[live.ab] model_weight = 0.25` A/B from the next start; taker fills booked at the venue fill price and fee (K11 fix); `close_inside_c` / `close_ramp_c` built (off; sim +1.5c, win 49% to 55%); `lock_win_c` built, and from the next live start `[live]` sets `lock_win_c = 1` and `close_ramp_c = 8` on both arms (sim win share of traded windows 49% to 63%, mean -1.0c to 0.0c, `reports/consistency_sweep5_20261209.txt`); pilot `20261209T153600Z-2659` -$0.70 venue, 9 of 22 traded windows up; pilot `20261209T173658Z-23475` (lock + ramp on both arms, model-weight A/B): 16 of 22 traded windows won (73%), -$0.21 venue; pilot `20261209T194524Z-31204` 17 of 23 windows won (74%), -$0.28; pilot `20261209T214609Z-38779` started 4:46 PM ET; dashboard History tab of past runs built (`strategy/live/history.py`, live from the next app start); band 0.28-0.44 + 10 s move cap (`delta_cap_c`, built in sim and live, off) passes explore Dec 7 and confirm Dec 8 on a plateau (mean +1.6 to +2.8c a window), Dec 9 confirm pending; sim audit (two agents): index look-ahead in `extend_index` fixed (rerun pending), sim fills ~60% fewer than live and P&L sign agrees in 13 of 22 live windows, so band + cap goes to a live A/B, not straight to live; far-behind-touch mode (`far_back_c`, sim) weakly positive at 8 to 10c (CIs span 0); after the look-ahead fix band + cap is +1.3 to +2.0c (Dec 7) and +2.3 to +3.4c (Dec 8) vs live, CIs touching 0; sim fidelity switches (`live_cadence`, `queue_credit`) and a mid-based cap (`delta_cap_src`) built; live-fill meta-labeling POC dead on its pre-registered rule; Dec 9 holdout (pre-registered): band 0.28-0.44 passes (Dec 8+9 +1.7c [-0.3, +3.9], Dec 9 +0.2c; worst-10% window -27.5c vs -40.6c), cap adds nothing; pilot `20261209T215453Z-39774` 18 of 22 won, -$0.15; live A/B band on odd windows from pilot `20261209T235533Z-50290` (6:55 PM ET), model-weight A/B stopped unread; Codex full audit (38 findings, `docs/results/codex_audit_triage_20261209.md`): fixed #1 (no automatic flatten under a halt), #2 (kill file rechecked after send waits), #5 (position cap counts resting orders), #6/#7/#9 (send-time maker fence), #8 (2xx without id = unknown), #11 (one order-sending process per account), #30 (lock latches), then #10/#32, #17, #18, #20, #21, #35, #38; paper smokes clean; pilot `20261209T235533Z-50290` 22 of 23 windows won, +$0.66; pilot `20261210T015556Z-60511` (8:55 PM ET, fixed code): 18 of 24 windows won (75%), +$0.16 venue, clean; second wave Dec 9 ~10 PM ET (#3/#4, #12-#17, #19, #31, #33, and partly filled orders no longer dropped as terminal; K11 residual limit 25c), `docs/results/codex_audit_triage_20261209.md`; brainstorm room v3 with a self-run sim bench (`scripts/room_bench.py`, `docs/results/brainstorm_room_v3_20261209.md`); room idea `lock_mark` built in the sim and dead on the bench; window stop-loss (`stop_loss_c`, sim) dead on the bench (losses -17.7c vs wins +9.7c, `reports/loss_anatomy_20261209.txt`); no-averaging-down gate (`add_gate_loss_c`) dead on the bench; outside review: round-trip decomposition (all >30c losses are favourite-side opens, `reports/roundtrip_decomp_20261209.txt`), one-side quoting and z gates pass Dec 7 and fail Dec 8; Gemini full audit (24 findings) checked Dec 9 (`docs/results/gemini_audit_triage_20261209.md`): #7 refuted, #1/#2 (T-90 flatten not retried, blocked by K3) and #6/#8/#13 confirmed, fixes merged, paper smoke `20261210T044556Z-90274` clean; council review Dec 10 (codex): 5 of 8 findings fixed (`aa1765b`: 5xx create = unknown state, auto flatten rechecks halts per piece, reducing orders checked at send time, latest operator press wins), paper smoke `20261210T060211Z-93945` clean, live run `20261210T061405Z-94567` (1:14 AM ET): 18 of 24 windows won, +$0.01 venue, clean; run `20261210T081456Z-97689` 15 of 24, -$1.18, clean; band A/B readout at 60 windows per arm (`docs/results/band_ab_live_20261210.md`): B beats A by +4.9c a window [run-block +2.2, +7.4], B own mean +2.9c [+0.05, +5.0], A/B kept running pending the user; from 6:00 AM ET Dec 10 the venue listed no crypto 5m windows (unscheduled), run `20261210T101611Z-1409` idled (-$0.05, 9 traded windows); pilot `20261210T035649Z-83681` (10:56 PM ET, pre-fix code): 23 of 24 windows won, +$1.06 venue, clean |
| 6. Scale | ⛔ | |

| Phase 0 blocker (2.2) | Status | Where it stands |
|---|---|---|
| B1 BTC 5m live for API trading | ✅ | Listed in production (Nov 30, Dec 6); first real order still to come from the MVP |
| B2 API market making allowed | ⬜ | No written answer on file |
| B3 Order types and venue modes | 🟡 | From docs: post-only, good-till-date, modify is cancel/replace, 5 s stopgap, Thursday maintenance; no cancel-on-disconnect on retail; self-trade prevention not found. Tiny test orders (post-only, good-till-date expiry, short-side convention) built into `pl us-probe` and `pl us-live`. First live run Dec 7 (`20261207T151029Z-99286`): good-till-date orders expire by themselves 2 ms after `goodTillTime` (the check misread a lagging `GET /v1/order` as a failure; fixed, re-reads until a final state); short convention settled "yes" (Up price); resting bids do not reduce `currentBalance`. Post-only rejects settled Dec 8: HTTP 200, then a private `ORDER_STATE_REJECTED` frame ("Order may participate but not initiate in the market"); API taker fee charged at the market's `feeCoefficient` 0.11, not 0.0695 (`docs/results/gemini_post_pilot_audit_check_20261208.md`) |
| B4 Real-time BRTI | ✅ | Proxy error sd 0.297 bp over one hour (`docs/results/brti_proxy_validation.md`) |
| B5 Trade data with aggressor side | 🟡 | Stream sides 57 to 68% of volume; Time & Sales complete without side; support question drafted. Scored on US stream sides (Dec 6): quote rule 95% (5m) and 99% (15m) of fill groups, tick rule 77% |
| B6 Is 25 req/s enough | 🟡 | Simulated on Dec 6 recorded books and 44 Hz nowcast (`analytics/rate_budget.py`, `docs/results/e1_b6_and_e4_latency_audit.md`): 1 BTC 5m market passes unconditionally under Cancel+New (min headroom 24.7%, 0 KS#8 triggers) and Modify-in-place (min 82.6%); 2 concurrent markets pass with Modify-in-place or `>= 500 ms` requote cooldown. `app.py` recon poll fixed to 5 s/60 s and `min_requote_ms` added; verify under B3 whether venue modify bills 1 or 2 tokens. Reopened Dec 7: live run 2 hit Cloudflare 429 (Error 1015) at ~5.7 req/s sustained, well under the documented 20 to 25; the simulation did not count reconcile reads forced by cancels and private frames (about 7 to 9 requests per quote cycle). Client cap set to 4 req/s and forced reconciles spaced to 1 s (`force_reconcile_min_s`) |
| B7 New York lawsuit | 🟡 | Monthly check, ongoing |
| B8 Tax treatment | ⬜ | Needed by Phase 5 |

| Experiment (section 11) | Status | Where it stands |
|---|---|---|
| E1 Legal, product, tools | 🟡 | Same as B1 to B8 (3 of 8 settled: B1, B4, B6) |
| E2 Maker edge where we would quote | 🟡 | Nov 22 to Dec 6 (15 d, tick-rule sides): BTC 5m +0.26c [+0.10, +0.42], 15m +0.13c [-0.13, +0.38] with Nov 25 flip (-0.60c before, +0.35c after); ETH 15m negative (-0.14c settle, -0.09c 5 s markout) and ruled out. Dec 6 paired bias audit (`docs/results/e2_e3_bias_and_attribution.md`): tick rule is biased **downward** vs quote-rule sides by -1.13c [-2.12, -0.19] on BTC 5m and -2.30c [-3.82, -1.29] on BTC 15m (zero-tick errors carry +7.8c to +9.9c true maker edge), so provisional E2 is a lower bound. Rerun with quote-rule sides once books record all day; needs 30 days. Dec 7: 1h Up/Down (tick-rule, Nov 22 to Dec 6, ~358 windows): target XRP 1h +4.10c [+1.03, +7.34], ETH 1h +1.81c [+0.08, +3.38], SOL and BTC 1h flat (`docs/results/census_1h_20261207.md`); 1h books recorded from Dec 7 23:35 UTC. International 30-day censuses ✅ as priors |
| E3 Our own back-of-queue fills | 🟡 | Dec 6 (`docs/results/e3_first_run_20261206.md`, `docs/results/e2_e3_bias_and_attribution.md`): uncapped size-1 at 250 ms is +0.35c [-3.45, +3.44] (18 BTC 5m windows) and +0.73c [-1.62, +3.41] (5 15m windows). Adding Section 4.1 FIFO round-trip/leftover attribution and the plan's `q_max=50` cap strips out directional noise and exposes significant losses across 50 to 500 ms (`-0.93c` to `-1.39c` on BTC 5m, negative round-trip capture, 74 to 84% losing leftovers) for a naive venue-reactive touch joiner. Needs full-day books and spot/nowcast cancel-first evaluation |
| E4 Latency | 🟡 | New York only (Dec 6, `docs/results/e1_b6_and_e4_latency_audit.md`): Python hot-path composite 0.068 ms p50 / 0.122 ms p99 (41x under 5 ms Rust trigger; Ed25519 sign 0.018 ms p99); full BRTI proxy 10.56 ms p50 / 11.78 ms p99 (offload off event loop). Full-day raw_ws: BTC 5m books 46 ms p50 / 164 ms p99; prints 1.34 s p99 (2.18 s on 15m); REST 17 ms p50; clock offset 1.55 ms p99; Q14 book stalls affected 29.9% of prints. Other regions not tested |
| E5 Reproduce K and the close | 🟡 | Part 1 confirmed on all 5,402 BTC windows, Nov 22 to Dec 6 (`docs/results/e5_settlement_definition.md`). Part 2 (`model/nowcast.py`, `analytics/e5_proxy.py`, `docs/results/e5_proxy_nowcast.md`): whole-second `t.000` alignment optimal (60-print proxy vs official `asset_prices` sd 0.117 bp), **44/44 (100%)** overlapping WS window outcomes matched (10/10 REST Run 2); calibrated Kalman nowcast passes `<= 1 bp` everywhere (0.261 bp full KDE proxy, 5.9% KS#3; 0.53 to 0.67 bp unweighted median-of-mids, triggering KS#3's 0.5 bp limit 52 to 82%). Waits on 14 days / 2,000+ windows of continuous proxy data |
| E6 Volatility model | 🟡 | 15-day study on reconstructed 1 s BRTI (1.3M s, Nov 22 to Dec 6; `model/volatility.py`, `docs/results/e6_volatility_model.md`): provisional winner `har5_lin_qlike` (5 s HAR-RV on 1m/5m/30m/6h trained by QLIKE) beats EWMA 1 s by +5.8% (60 s), +9.0% [+5.0, +12.1] (300 s, 15/15 days), and +8.9% [+4.7, +13.5] (900 s, 14/15 days) in LODO, and +5.8%/+7.9%/+9.0% in chronological walk-forward — clearing the 5% adoption rule at every horizon; confirmed on Dec 6 live streams (+5.4% proxy, +19.7% nowcast). GJR leverage ~0; keep seasonality off until 30+ days. Final sign-off waits for 30 days of live nowcast |
| E7 Toxicity signals | 🟡 | Full 5-family causal pipeline built (`analytics/toxicity.py`, Coinbase spot/perp + venue flow + book state + hidden fills; zero Kalshi data) and run on Dec 6 overlap (20 BTC 5m, 7 BTC 15m windows; `docs/results/e7_toxicity_signals.md`). Keep `c2 = 0` for now: `cb_spot_vol_1s` is strongest lead (+0.503c 5 s lift at `lead_ms=0`, +0.400c [-0.057, +0.821] at `lead_ms=50 ms`), `hidden_fill_5s` and `perp_spot_basis_chg_5s` right-signed but not significant yet; ~1 to 3.3 full days needed for 80% power on 5 s markout (`>= +0.10c`) |
| E8 Quote before the window opens | ➖ | No US fill before `windowStart` (section 3) |
| E9 Tiny live maker | ⛔ | Phase 5 |
| E10 Catch rule changes | ✅ | Offline replay passed (`metadata/monitor.py`, `docs/results/e10_rule_change_replay.md`): 19,115 recorded windows replayed (11,777 Intl + 7,338 US); caught Nov 20 Intl fee hike with 0 lag and 0 false positives across 216 tick transitions; 0 false positives across 7,338 US windows; 100% catch at 0 lag on all 7 historical/synthetic scenarios (Sep 4 delay, Nov 20 fee, US tick/fee/rules/duration/notices). `ProductMonitor` wired into `strategy/live/app.py` (Kill Switch #4); deploy daily `DocPageMonitor` and run a live kill-switch #4 drill before Phase 5 |

## Contents

- [0. What changed from v1](#0-what-changed-from-v1)
- [1. Goals and non-goals](#1-goals-and-non-goals)
- 🟡 [2. Venue and access](#2-venue-and-access-phase-0-decides): Phase 0 blockers, 3 of 8 settled
- [3. Market mechanics the design relies on](#3-market-mechanics-the-design-relies-on)
- [4. Economics](#4-economics)
- [5. Strategy](#5-strategy)
- [6. Architecture](#6-architecture)
- [7. Module specs](#7-module-specs)
  - 🟡 [7.1 Data layer](#71-data-layer): recorders built (US, index, signals, international); live app market data on two staggered WebSockets with merged frames (Dec 6, recorder sharded across up to four connections Dec 8); no live state store
  - 🟡 [7.2 Metadata and rule-change monitor](#72-metadata-and-rule-change-monitor): US+Intl `ProductMonitor` and `DocPageMonitor` built, E10 replay passed (`metadata/monitor.py`), and `ProductMonitor` wired into `LiveApp` (Kill Switch #4); `pl check-docs` and the `us-live` doc pre-flight built, dashboard rule-change approval built (Dec 6); daily cron pending
  - 🟡 [7.3 Fair value engine](#73-fair-value-engine): live (`strategy/live/fair.py`, `index_feed.py`): exact grid aligned by E5, online E6 HAR-5s vol + E5 Kalman nowcast wired in `config/live_us.toml`, worker-thread BRTI offload; blend fitted Dec 6 (weight 0 inside the quoting band, so quotes centre on mid); F_cal not calibrated; Dec 7 tape studies (`docs/results/leadlag_fair_filter_20261207.md`): Polymarket's book leads all our feeds (nowcast, Coinbase spot, BIP) by 0.5 to 1.5 s and venue-only moves do not revert; a lagged-mid filter gains ~2% MSE only via spot, not adopted
  - 🟡 [7.4 Quoter](#74-quoter): built and live (`strategy/live/quoter.py`), section 9 parameters scaled to $10; Dec 7: reservation is r = p - gamma q p(1 - p) as specified (`inv_gamma` 0.02; was h q / q_max), spot shift between book frames in z-space; live fills so far adverse (30 s markout -3.3c mean over 68 maker fills on BTC, bids -6.8c, asks +0.6c)
  - 🟡 [7.5 Exit manager](#75-exit-manager-replaces-the-residual-manager): built (`strategy/live/exits.py`); taker exits as a limit at the touch, rest cancelled after 1 s (Phase 3 sim flagged over-firing at 70% taker rebate); Dec 7: hold value uses gamma p(1 - p), not h (a vol spike no longer forces taker exits)
  - 🟡 [7.6 Risk manager](#76-risk-manager): $10 guard plus breakers and limits (`strategy/live/risk.py`); good-till-date dead-man orders built (10 s ahead, replaced 3 s before expiry), used once a per-run check sees the venue expire one; venue expiry confirmed on the wire Dec 7. Dec 6: post-only crossing rejects split from the 5% genuine-error breaker; limits on worst case with resting orders; exit buffer, minimum size and stale-book guard; kill switches 3, 7, 8 (40% cancel lane), 9 (latched freeze), 11 (cash model), 12 (NTP) and the maintenance, macro and next-window calendar built (`strategy/live/`); exit parameters untuned, post-only reject text and macro dates VERIFY; Dec 7: kill switch 7 judges venue wire time only (limiter wait logged apart); moneyness band float-edge fix and 2c keep hysteresis (Dec 7); K11 false trips on Dec 7 traced to venue netting of opposite positions (fill cash now by position)
  - 🟡 [7.7 Execution gateway](#77-execution-gateway-polymarket-us): client, WebSocket books with venue-state checks, fills from order lookups (`cumQuantity`) checked against positions, 5 s/60 s recon cadence + cancel-first-safe `min_requote_ms`, local dashboard; first live run Dec 6
  - 🟡 [7.8 Positions, settlement and ledger](#78-positions-settlement-and-ledger): fee engine; append-only per-fill and settlement ledger with daily CSV export and balance reconciliation (`ledger/store.py`), wired into `us-live` and `us-paper` (separate paper ledger), ledger write failure halts quoting (Dec 6)
  - 🟡 [7.9 Recorder and analytics](#79-recorder-and-analytics): census, E3 attribution, power, latency/rate-budget audit, E5 proxy, E7 toxicity, all wired into `cli.py`
  - 🟡 [7.10 Backtester](#710-backtester): event-driven simulator built (`backtest/sim.py`) reusing `strategy/live/` with in-flight cancel races and US fees; first Dec 6 run and live-rules rerun done (`docs/results/phase3_backtest_first_run.md`, `backtest/rerun.py`); walk-forward/CPCV waits on 30 days
- [8. Latency budget](#8-latency-budget)
- [9. Initial parameters](#9-initial-parameters-starting-guesses-phase-1-data-sets-them)
- [10. KPIs](#10-kpis)
- 🟡 [11. Research program](#11-research-program-before-any-quoting-code): E1 to E7 and E10 run (E10 replay ✅; E8 ➖; E9 ⛔)
- 🟡 [12. Rollout plan and gates](#12-rollout-plan-and-gates): Phases 0 and 1
- [13. Kill criteria](#13-kill-criteria)
- [14. Tech stack](#14-tech-stack)
- [15. Security](#15-security)
- [16. Compliance, tax and records](#16-compliance-tax-and-records)
- [17. Open questions](#17-open-questions)
- [18. Removed from v1](#18-removed-from-v1)
- [Appendix A. Review traceability](#appendix-a-review-traceability)
- [Appendix B. Formula reference](#appendix-b-formula-reference)
- [Appendix C. Key sources](#appendix-c-key-sources-verified-nov-30-2026)

---

## 0. What changed from v1

| Topic | v1 | v2 | Why (review issue #) |
|---|---|---|---|
| Venue | International Polymarket (on-chain, pUSD, Chainlink) | Polymarket US is the only trading venue; international is read-only research data | US persons are barred from the international platform (1) |
| Core idea | Buy complete sets below $1 | One-contract market making: quote a bid and an ask on Up, exit by selling | The Up and Down books are one book; a "pair" is a round trip (2) |
| Profit source | 3 to 6c per set plus rebates | Measured spread capture minus adverse selection, about 0 to 0.4c/share gross; rebates assumed 0 | Market census and rebate tiers (3) |
| Research before code | Recorder, then model, then backtest | Public-data maker census and latency/oracle measurements decide go or no-go before any quoter is written | Cheapest way to kill or confirm (3, 11) |
| Fair value | Exchange composite vs Chainlink TWAP, continuous formulas | Settlement-index nowcast with tracked basis; exact discrete-average formulas on the venue's sampling grid | Basis is worth 10 to 20c near 50c late (5, 19, 20) |
| Quote width | h0 + vol + toxicity | Adds delta x spot vol x latency gap; delta-based quote/no-quote rule | Fair moves 3 to 35c per bp (4, 9) |
| Inventory control | 1c skew, average-cost pair constraint | Reservation price r = p - gamma x q x p(1 - p); no entry-price terms | Sunk-cost rules hold losers (7, 9) |
| Ladder | 2 to 3 levels | One level at or behind the touch | Deep levels collect the most toxic fills (9) |
| Taker pair ladder, directional first leg | Yes | Removed | Not an arbitrage; winner's curse (2, 16) |
| Residual manager | Hold vs sell vs complete | Exit manager: hold vs passive exit vs aggressive exit | Sell and complete are the same trade (8) |
| Risk limits | Fill-based caps, linear time decay, 15 bp divergence | Worst case including resting orders, delta-dollar cap, per-window loss, markout and streak breakers | One sweep could cost 9x the daily limit (6, 22) |
| Fees | 0.05 hard-coded | Read per market at runtime; US formula with cent rounding | Rates differ by venue, asset and date (10) |
| Rule changes | Re-check weekly | Metadata diffing on every new market, auto-pause | 12+ changes in 2026 (12) |
| Assets | BTC then ETH | BTC only until a second asset passes its own census | ETH flow is a tenth of BTC; different fee (10, K) |
| Merging | Merge sets immediately | None (US nets positions; capital is not binding) | (27) |

---

## 1. Goals and non-goals

**Goals**
- Decide cheaply, from data, whether passive quotes at the touch earn more spread than they lose to adverse selection on the legal venue, for a bot with our measured reaction time.
- If yes, run a maker-only quoter on one BTC Up/Down product with bounded worst-case loss per window and per day.
- Keep directional risk small: inventory, delta-dollar and terminal-variance caps that include resting orders.
- Stop early if the evidence says no (section 13).

**Non-goals (v1)**
- Trading on the international platform (prohibited for US persons).
- Taker strategies of any kind, including "pair completion" and directional first legs. The only taker orders are risk exits.
- Complete sets, merging, on-chain settlement handling.
- ETH or other assets, other tenors, cross-venue arbitrage.
- Rebates as a profit source.

---

## 2. Venue and access (Phase 0 decides)

### 2.1 Venue facts (Nov 30, 2026)

| Item | Polymarket US (trading venue) | Polymarket International (research data only) |
|---|---|---|
| Legal for a NY resident | Yes today; New York sued Polymarket US on Sep 24, 2026 (pending) | No: US persons prohibited |
| BTC Up/Down tenors | 5m, 15m, 1h and 1d live in production (checked Nov 30 and Dec 6, 2026), plus ETH, SOL and XRP 5m and 15m | 5m, 15m, others |
| Settlement index | CF Benchmarks BRTI: mean of the 60 one-second prints before the instant, rounded to 2 decimals, at open and at close | Chainlink BTC/USD 60 s TWAP data stream |
| Opening value (K) | Stamped a few seconds after the window opens. It is the average of the 60 one-second BRTI prints ending at the window start: it equals the 1-second value at T-1 of the venue's public `GET /v1/asset-prices/history` series (10 of 10 windows, Dec 6), which is itself the rolling 60-print average. While `priceToBeat` is null, the docs allow a re-fetch at most every 2 s, stopping after 60 s, then back-off. The institutional reference-data list can lag up to an hour, so K is read from the retail market endpoints | TWAP stream value at the window start (rules wording ambiguous; VERIFY) |
| Tie | Up | Up |
| Positions | One side per market; buying the other side closes your position | Up and Down tokens on one mirrored book; merge and redeem |
| Taker fee | Theta x C x p(1 - p); API Theta 0.0695 per the docs, but the one live API taker fill (Dec 7 17:47, 2 at 0.62) was charged $0.05, i.e. the market's `feeCoefficient` 0.11 (`docs/results/gemini_post_pilot_audit_check_20261208.md`); rounded to $0.01 per order (banker's rounding); 70% API taker rebate from 12:01 AM ET Nov 21 to Dec 31, 2026 (the fee page says only "We intend to extend the program based on how it performs") | BTC 5m/15m 0.05 x C x p(1 - p); ETH and SOL 5m 0.01 |
| Maker fee and rebate | 0; tiered maker rebates on straights: none below $10M 30-day maker volume, Theta -0.0035 from $10M, -0.0070 from $50M, -0.0104 from $200M (about 0.26c a contract at 50c); combos earn none | 0; 0% under $200k 30-day maker weighted volume |
| Rate limits | 25 requests/s shared (retail API), counted per source IP and Cloudflare location: every key and process on one IP shares the bucket; more on request or via the market maker program | 200/s sustained per order endpoint |
| Authentication | API keys after account verification; signed requests (Ed25519 per docs; VERIFY) | EIP-712 orders, L2 API credentials |
| Tick and minimum | 0.01; 0.01 contract | 0.01 (books); 5 shares |
| Post-only, self-trade prevention, cancel-on-disconnect | Post-only yes; good-till-date orders (`TIME_IN_FORCE_GOOD_TILL_DATE`); no cancel-on-disconnect on the retail API (FIX only); retail self-trade prevention NOT FOUND | Post-only yes; heartbeat cancel after 10 s (best effort) |
| Taker delay | NOT FOUND. Latency stopgap: a new order or a modify (cancel/replace) not processed within 5 s is rejected ("Order Processing Max Delay Exceeded"); standalone cancels never are | 150 ms (changelog) or 250 ms (lifecycle page); per-market flag |
| Matching engine location | NOT FOUND; API and gateway sit behind Cloudflare (Newark edge from New York) | AWS eu-west-2 |
| Trade data | No public trade tape (docs). The retail trade stream (keyed WebSocket) gives each print's taker side but misses 32 to 43% of volume, likely fills between two direct-access parties. The daily Time & Sales file has every fill (checked: per-window sums equal sharesTraded) but no side | Data API v2 with taker_only flag |
| Settlement speed | Typically within a minute | About 20 s after close (one observation) |
| Position limit | 25,000-contract accountability level | None relevant |

### 2.2 Phase 0 blockers and decision rules

| # | Question | How to answer | Decision rule |
|---|---|---|---|
| B1 | Is BTC 5m live for API trading on Polymarket US? | Query the instruments endpoint for the 5m horizon; ask support in writing | No by the Phase 0 deadline: target BTC 15m on Polymarket US and run the census on 15m |
| B2 | May a verified retail account run an automated market maker through the API? | Written answer from support; read the rulebook; ask about the market maker program | No: apply to the program; refused: stop |
| B3 | Post-only, self-trade prevention, cancel-on-disconnect, order modify, taker delay, maintenance modes | Docs, support, tiny test orders | Missing post-only: client-side crossing checks with a fresh-book guard. Missing cancel-on-disconnect: local watchdog plus half the resting size |
| B4 | Real-time BRTI access (license, cost, latency) | CF Benchmarks sales; methodology document | No license: build a proxy from the constituent exchanges named in the methodology and test it against published BRTI history; proxy error sd above 0.5 bp at 1 s: no quoting in the last 120 s, or stop |
| B5 | Is US trade data with aggressor side available (public or authenticated)? | API docs; record the WebSocket feed | If not, the census comes only from our own recordings (Phase 1) |
| B6 | Is 25 req/s enough? | Budget in section 7.7; ask for an increase | Single level and modify-in-place must fit; otherwise wait for a higher limit |
| B7 | Status of New York's lawsuit | Monitor filings monthly | An order blocking NY residents: stop |
| B8 | Tax treatment and forms | Tax adviser | Required before Phase 5 |

Phase 0 deadline: 30 days. Any blocker still unanswered at the deadline is a stop.

---

## 3. Market mechanics the design relies on

1. **One contract, two prices.** On both venues, buying Down at d is economically selling Up at 1 - d. Quote everything in Up terms: a bid and an ask on Up. On the international book, best Up ask + best Down ask = 1 + spread, always (measured level by level on Nov 30, 2026).
2. **Settlement is an average of discrete index prints.** Close and open are means of 60 prints (US: one-second BRTI prints before each instant). The exact grid and timestamp alignment must be confirmed in Phase 1 by recomputing K and the close for every window.
3. **Trading starts before the window.** International BTC 5m trades began a median 594 s before the window opened (Nov 29 to 30 sample). On US, no BTC 5m or 15m fill came before `windowStart` in 40.6M Time & Sales fills (Nov 22 to Dec 5), although the crypto FAQ still says windows open about 90 s early (re-read Dec 6). Before the opening average starts forming, fair value is 0.5.
4. **Fair value moves very fast late.** Near 50c with BTC at 50% annual vol, the Up price moves 2.8c per bp of BTC at the open, 10c at 60 s left, 25c at 10 s left.
5. **Fees and rules change often.** International: at least 12 relevant changes in 2026. Treat every fee, delay, tick and rule as runtime data.

---

## 4. Economics

### 4.1 What a maker fill earns

A "pair" is a round trip on one contract. Over any period:

```
P&L = sum over round trips of (sell price - buy price)          spread captured
    + sum over leftover inventory of (payout - entry price)      inventory markout, usually negative
    - taker fees on risk exits
    + rebates                                                    assume 0
    - fixed costs (data licenses, servers)
```

Adverse selection is the leftover term: the legs that do not round-trip are mostly the ones the market moved against. The reference account's last day: round trips +$1,120, leftovers -$534 (62% of leftover shares lost).

### 4.2 Measured evidence (international BTC 5m, Nov 29 16:25 to Nov 30 16:20 UTC, 288 windows)

| Measure | Value |
|---|---|
| Taker flow | $6.56M per day; $22.8k per window; about 45.8k shares per window |
| Spread | 1 tick 63% of the time; top-of-book near 50c 76 to 128 shares |
| All makers, gross to resolution | +0.43c/share (t 1.55 by window) |
| Near 50c (p within 0.40 to 0.60) | +0.19c/share (t 0.21) |
| By time in window | 0 to 60 s +0.94c; 60 to 180 s about 0; 180 to 240 s +0.43c; 240 to 300 s about +0.9c |
| By hour (UTC) | 06 to 12: -0.91c; other blocks positive |
| Reference account (x-MoneyForWhiskas) | Net $0.6k to $0.9k/day in November, down from $5.6k in late August; maker fills +0.43c/share |

One day, one venue that is not ours. Use it for priors and for the decision rules, not as a forecast.

### 4.3 Fees and rebates used in planning

| Venue | Taker fee per contract at 50c | Maker rebate assumed |
|---|---|---|
| Polymarket US, API | 1.74c (0.52c net during the promo to Dec 31, 2026; the app/web rate is Theta 0.11) | 0: we are Tier 1 (under $10M a month); the largest makers earn up to about 0.26c, roughly our whole break-even, which is one more reason to measure our own fills at the back of the queue (E3) |
| International BTC 5m/15m (research only) | 1.25c | 0 |

### 4.4 Break-even and the go threshold

```
net per share = E_m - f_exit x c_exit - O
E_m    = gross maker edge per share at the touch, after adverse selection (measured)
f_exit = share of volume exited with taker orders (target <= 10%)
c_exit = taker fee + half spread at exit (about 1.74c + 0.5c = 2.24c on US at 50c)
O      = fixed costs / volume (about $400/month over 2M contracts = 0.02c)
```

Example: E_m = 0.4c gives 0.4 - 0.224 - 0.02 = +0.16c/share; E_m = 0.2c gives -0.04c. So E_m must be at least about 0.25c/share before anything else matters. The go threshold in section 12 (point estimate 0.5c, lower bound 0.2c) adds margin for our being slower than the average maker.

### 4.5 Capacity and return targets

Capital is not the constraint: inventory plus resting orders at 100 to 1,000 contracts per side need about $0.4k to $4k. Flow and edge are.

| Capital | Target | Net P&L per day | Your fill volume per day at 0.5c/share net | At 0.2c/share net |
|---|---|---|---|---|
| $10k | 50%/yr | $14 | 2.7k contracts | 6.8k contracts |
| $50k | 50%/yr | $68 | 13.7k contracts | 34k contracts |
| $250k | 50%/yr | $342 | 68.5k contracts | 171k contracts |

Volumes are in contracts (near 50c, one contract is about $0.50 of notional). For scale: international BTC 5m taker flow is about 13M shares per day, and the reference account currently trades about 60k to 80k. Size the project to the measured flow, not to capital.

First US census (provisional, sides inferred by the tick rule, Nov 22 to Dec 5, 2026; `docs/results/us_census_btc_provisional.md`): all-maker E2 target edge BTC 5m +0.25c [+0.08, +0.41], 15m +0.14c [-0.13, +0.41]; the edge sits at |p - 0.5| between 0.2 and 0.4, near zero at 50c. Back-of-queue fills (E3): first run on Dec 6 (18 BTC 5m windows) is too short to say anything about edge. Scored on US stream-sided prints (Dec 6), the tick rule is right on only 77% of fill groups (93.5% on Kalshi), so these figures carry an unknown bias (`docs/results/e3_first_run_20261206.md`).

Measured US flow (Time & Sales, trading day Dec 5, 2026): BTC 5m 58.6M contracts, $28.5M ($99k per window); BTC 15m 13.5M contracts, $6.5M ($68k per window). ETH 5m is about $2.7k per window and SOL and XRP 5m about $1k, at or below kill criterion 7 (about $2.3k): they are recorded for their own census but are unlikely products. The $250k row's 171k contracts a day is optimistic for one back-of-queue maker; plan on 10k to 30k until E3 says otherwise.

---

## 5. Strategy

**One contract, one level, maker-only.**

1. Compute fair value p (section 7.3) and its delta to the index.
2. Compute a reservation price r from inventory, then a half-spread h from delta, spot volatility, our latency gap and toxicity (section 7.4).
3. Quote a post-only bid and ask on Up at or behind the touch, only when the quote/no-quote rules allow.
4. Cancel first on every input change that moves fair by more than half the quoted half-spread.
5. Exit inventory passively through the skewed quote; use a taker exit only when the exit manager says the risk reduction is worth the cost or a limit forces it (section 7.5).
6. Hold remaining inventory to settlement; never add risk late near 50c.

Quote only when all of these hold: K is known (stamped or recomputed and matching); index and spot feeds fresh; basis residual within limit; delta x spot vol x sqrt(our p95 reaction time) is below 0.5h; not inside an event blackout or a risk lockout; not in the last 15 s with p between 0.2 and 0.8.

---

## 6. Architecture

```
 +------------------+  +------------------+  +-------------------+  +-------------------+
 | PM-US adapter    |  | Index adapter    |  | Spot feeds        |  | PM-Intl adapter   |
 | WS book, trades, |  | BRTI (licensed)  |  | BRTI constituent  |  | READ-ONLY: books, |
 | our orders/fills |  | or proxy         |  | exchanges; perps  |  | trades, metadata  |
 | instruments, K   |  |                  |  | as signals        |  | (research only)   |
 +--------+---------+  +--------+---------+  +---------+---------+  +---------+---------+
          |                     |                      |                      |
          v                     v                      v                      v
 +--------------------------------------------------------------------------------------+
 | Data layer: normalize, clock sync, sequence and integrity checks, staleness flags    |
 +-----------+------------------------------+--------------------------+-----------------+
             |                              |                          |
             v                              v                          v
 +------------------------+   +---------------------------+   +-----------------------+
 | Metadata and rules     |   | Fair value engine         |   | Recorder (Parquet)    |
 | monitor: diff every    |   | index nowcast and basis,  |   | everything, raw       |
 | new market, auto-pause |   | discrete-average model,   |   +-----------------------+
 +-----------+------------+   | vol model, calibration    |
             |                +-------------+-------------+
             v                              v
 +--------------------------------------------------------------------------------------+
 | Strategy: quoter (reservation price, delta-scaled spread, quote/no-quote rules)      |
 |           exit manager (hold, passive exit, aggressive exit)                         |
 +----------------------------------------+---------------------------------------------+
                                          v
                    +------------------------------------------------+
                    | Risk manager: pre-trade on worst case including |
                    | resting orders; breakers; kill switches         |
                    +-----------------------+------------------------+
                                            v
                    +------------------------------------------------+
                    | Execution gateway (PM-US): auth, rate budgeter, |
                    | cancel-first, watchdog, idempotency, recon      |
                    +-----------------------+------------------------+
                                            v
                    +------------------------------------------------+
                    | Positions and ledger: fills, busts, settlement, |
                    | exact fees, per-fill tax ledger                 |
                    +------------------------------------------------+

 Offline: maker census, round-trip census, markouts, attribution, calibration,
          latency and rate-limit reports, backtester
```

---

## 7. Module specs

### 7.1 Data layer

- **Feeds.** PM-US WebSocket (book snapshots and deltas, trades with aggressor side if available, our order and fill events); PM-US REST (instruments, K, book snapshots for resync); settlement index (BRTI real-time if licensed, else the proxy from B4); BRTI constituent exchanges (books and trades) for the nowcast; Coinbase Derivatives' US perpetual-style BTC future (`BIP-20DEC30-CDE`, public data on the Coinbase Advanced Trade feed) as a leading signal only, kept only if it passes E7; PM-Intl public books, trades and metadata for research. Binance is not used: its API answers HTTP 451 "restricted location" from the US (checked 2026-12-06), and routing around that would break its terms. OKX answers from the US but is a signal only if its terms allow US use (VERIFY).
- **Clock.** chrony against a stratum-1 source (PTP if the host offers it); alarm at 5 ms offset. Every event stores the source timestamp and the local receive timestamp.
- **Integrity.** Sequence numbers or snapshot hashes on every book; REST resync every 30 s and on any gap; no quoting on a market with an unresolved gap.
- **Staleness (state-dependent).** Spot: 200 ms when fewer than 120 s remain and p is between 0.2 and 0.8, else 500 ms. Index: 2 s. Venue book: 1 s. A trade print with no book frame for that market within 1 s after it also marks the book stale. On Dec 6 from about 21:16 UTC, book frames stopped for all 8 recorded products for over 30 minutes while prints continued. The REST book for BTC 5m stayed frozen as trades printed through it, so a REST resync does not cure this. Any breach cancels that market's quotes.
- **Connections.** Planned reconnects well before any server-side connection lifetime. The US markets WebSocket closes with code 1001 "max connection age" 48 to 61 minutes after connecting, and sometimes with "server shutting down" (recorder log, Dec 6); the international CLOB closes after 24 hours. Ping/pong, backoff with jitter, two independent market-data connections per venue, opened at staggered times so they never reach their age limit together.

### 7.2 Metadata and rule-change monitor

- For every new market: store the full instrument record (index, averaging rule, open and close times, tick, minimum size, fee parameters, K once stamped) and a hash of the rules text. Diff against the previous market of the same product. Any difference pauses the product until approved by hand.
- Daily: hash the venue's fee page, product FAQ/schema, rate-limit page, trading-hours page and changelog, and read the exchange notices list (polymarketexchange.com/notices.html, which announces off-schedule maintenance); alert on change.
- The fee engine takes fee parameters from metadata (or the fee page) per fill. Daily check: fees charged equal fees computed, to the cent.
- Fee programs that market metadata does not show (the 70% API taker rebate to Dec 31, 2026; future rebate or tier changes) are regime boundaries set by hand (`config/live_us.toml [census_us] fee_programs`), so research never pools across them.

### 7.3 Fair value engine

**Settlement variable.** D = A_close - K, where each is the mean of N index prints on its sampling grid (US: 60 one-second BRTI prints before the instant). Up wins if D >= 0.

**Exact model on any sampling grid** (arithmetic Brownian motion for the index over minutes; Monte Carlo in the review confirms this is within 1.5% of geometric):

```
weights:   w_i = +1/N for close-grid prints, -1/N for open-grid prints (until K is known)
past:      prints already published (known values)
future:    prints not yet published, offsets u_1 <= u_2 <= ... <= u_m from now (u_0 = 0)
W_F      = sum of w_i over future prints
E[D]     = sum over past prints of w_i x I(tau_i)  +  W_F x I_hat(t)
Var[D]   = sigma_t^2 x I_hat(t)^2 x sum_{k=1..m} (u_k - u_(k-1)) x (sum of w_i over prints k..m)^2
           + W_F^2 x s_e^2                                         (nowcast error, see below)
z        = E[D] / sqrt(Var[D])
p_model  = F_cal(z)                                                 (ties go Up)
delta    = dp/dI = f_cal(z) x W_F / sqrt(Var[D])                    (report in cents per bp)
```

This one formula covers before the window (K still forming, so p = 0.5 until the opening grid starts), inside the window, and the final seconds, on the real grid. The continuous formulas from v1 remain correct as checks (Appendix B). With all 60 one-second prints in the future and the first one d seconds away: Var = sigma^2 x I^2 x (d + 19.5).

**Index nowcast and basis.**

```
I_hat(t) = I(t_last) + beta x (S(t) - S(t_last)) + b_hat(t)
S        = composite of the BRTI constituent exchanges (USD-quoted)
e        = I(new print) - I_hat(just before the print)       nowcast residual, every print
beta, b_hat: rolling regression or Kalman filter; s_e = rolling sd of e
```

Quote only if |e| < 1 bp on the last 3 prints and s_e < 0.5 bp. Otherwise widen by delta x s_e, and stop quoting near 50c in the last 120 s. Any measured exchange-to-index lead enters through S and beta, estimated from recorded data, never assumed.

**Volatility.** sigma_t^2 = seasonal(hour, weekday) x event_multiplier(t) x g_t, with g_t from HAR or GJR-GARCH on 5 to 10 s nowcast returns, optionally blended with implied vol (Deribit DVOL converted to per-second). Chosen by QLIKE on realized variance of the 60-print average over 60 to 900 s horizons (experiment 6). Volatility error is the main model error (20% sigma error is 3 to 4c of probability), so this gets more effort than tail shape.

**Distribution and calibration.** Start with the Normal CDF (averaging makes increments near-normal; fat tails and jumps moved p by under 0.7c in Monte Carlo). Calibrate F_cal by isotonic regression on window outcomes per time-remaining bucket; refit weekly. Uncertainty band: bootstrap over sigma and s_e.

**Blend with the market.**

```
logit(p_fair) = a + b1 x logit(p_model) + b2 x logit(mid) + b3' x [time remaining, spread, depth, |z|]
```

Fit with one observation per window per time bucket, cross-validated by day. If b1 is not reliably above 0 out of sample, use the model only for the no-quote rules and center quotes on mid.

**Outputs per update.** p_fair, delta, z, Var[D], s_e, sigma_t, quote-permission flags with reasons.

**Validation.** The window is the unit (one outcome). Primary metric: simulated markout P&L (5 s, 30 s, to settlement) of quotes centered on p_fair versus on mid. Secondary: calibration error at most 2 percentage points per bucket; log loss no worse than mid, with window-clustered errors.

### 7.4 Quoter

```
q        = signed inventory in Up contracts (+ = long Up), worst case includes resting orders on that side
r        = p_fair - gamma x q x p_fair x (1 - p_fair)                    reservation price
tau_gap  = max(0, our_reaction_p95 - (competitor_reaction + venue_taker_delay)) + tau_floor
h        = max(h_min, c0 + c1 x delta x sigma_spot x sqrt(tau_gap) + c2 x toxicity)
bid      = min(floor_tick(r - h), best_bid + tick)       join, or improve by at most one tick
ask      = max(ceil_tick(r + h), best_ask - tick)
size     = min(size_max, headroom under every limit, k_q x median queue at the touch)
gamma    : set so that at |q| = q_max the reducing side sits at p_fair (skew = h)
```

- Post-only on every quote. Never bid at or above our own ask; never send an order that would cross our own resting order.
- One level per side. At q = q_max the increasing side is pulled entirely.
- **Event loop, cancel-first.** On every index, spot or book update: recompute p_fair and r. If |p_new - p_at_quote| > theta x h, or a quote is now within h/2 of r on the wrong side, cancel first, then requote (modify in place if the venue supports it).
- **Quote/no-quote rules** (all must pass): K known and matching our recomputation; feeds fresh (7.1); nowcast residual within limits (7.3); delta x sigma_spot x sqrt(our reaction p95) < 0.5h; not in an event blackout or risk lockout; not in the late zone (last 15 s with p between 0.2 and 0.8); pre-window quoting only if experiment 8 passes.

### 7.5 Exit manager (replaces the residual manager)

Three choices, valued on the same risk-adjusted basis and never on entry price:

```
hold:        value per contract = p_fair - gamma x p(1 - p) x q                 (risk-adjusted)
passive:     reduce through the skewed quote (no fee, may not fill)
aggressive:  exit x contracts when  exit_price_net >= p_fair - gamma x p(1 - p) x (q - x/2)
             exit_price_net = best bid - taker fee(best bid) for long Up; mirror for short
forced:      on any limit breach, the smallest x that restores every limit
```

On Polymarket US, "buying Down" and "selling Up" close the same position; use whichever has the better net price after fees and cent rounding.

### 7.6 Risk manager

Pre-trade on every order, using the worst case (all resting orders filled).

| Limit | Definition | Start value |
|---|---|---|
| Inventory | abs(q + resting same-side) per market | q_max = 50 contracts |
| Delta dollars | abs(sum of q_i x delta_i), dollars per bp of BTC | D_max = $2 per bp |
| Terminal variance | sqrt(sum of q_i^2 x p_i x (1 - p_i)) per market (copula covariance only if a second asset is added) | V_max = $25 |
| Worst-case window loss | resting fills plus move to 0 or 1 | L_w = $25 |
| Daily loss | realized plus worst-case open | L_d = $75 |
| Markout breaker | average 5 s markout over the last 20 fills | below -1c: pause 15 min |
| One-sided streak | same-side fills within 10 s | 5: cancel all, pause 60 s |
| Losing windows | consecutive | 6: pause 1 h |
| Spot shock | move in 5 s | above 4 sigma: cancel all |
| Calendar | scheduled US data (8:30 ET), FOMC (2:00 PM ET), census-negative hours | blackout +/- 2 min; hour blocks per census |

The delta-dollar cap replaces v1's linear time decay: near expiry delta rises (10c per bp at 60 s left), so the cap tightens on its own, without forcing exits.

**Kill switches**

| # | Trigger | Threshold | Action | Reset |
|---|---|---|---|---|
| 1 | Feed stale (spot, index, venue) | 7.1 thresholds | Cancel that market | Auto after 5 s healthy |
| 2 | Book integrity gap | Any | Cancel, resync | Auto after clean resync |
| 3 | Nowcast residual | abs(e) > 1 bp on 3 prints, or s_e > 0.5 bp | No late quotes near 50c; above 2 bp cancel all | Auto |
| 4 | Metadata or rules change | Any diff | Pause product | Manual |
| 5 | Venue mode (maintenance, halt, cancel-only) | Any | Cancel all; obey mode | Auto when normal |
| 6 | Order reject or error rate | Above 5% over 1 min | Cancel all, pause 5 min | Auto; manual on repeat |
| 7 | Ack latency | p99 above 3x baseline over 1 min | Widen; above 5x cancel all | Auto |
| 8 | Rate-limit headroom | Below 20% for 30 s | Fewer requotes; below 5% cancel all | Auto |
| 9 | Reconciliation mismatch | Any | Cancel all, freeze, rebuild state | Manual |
| 10 | Fill busted or adjusted by venue | Any | Reconcile, alert | Manual review |
| 11 | Unexplained balance change | Any | Halt, revoke keys | Manual |
| 12 | Clock offset | Above 5 ms | Cancel all | Auto on recovery |
| 13 | Watchdog | Event-loop stall above 250 ms; lost session | Cancel all | Auto |
| 14 | Loss limits | L_w or L_d | Stop window or day | Next window or day |
| 15 | Breakers | Table above | Pause | Timed |
| 16 | Manual (phone) | | Cancel all, halt | Manual |

### 7.7 Execution gateway (Polymarket US)

- **Auth and keys.** Per the US API docs (VERIFY signing scheme); separate keys per environment; trading keys without withdrawal rights if the venue offers scopes.
- **Rate budgeter.** Token bucket at the granted limit (25 req/s by default). Reserve 40% for cancels. Priority: cancels, risk exits, requotes, reconciliation. Example: one market, two sides, cancel plus new = 4 requests per requote; 3 requotes/s = 12 req/s; reconciliation 1 req/s; 12 req/s of headroom. Overlapping markets (current and next window) halve the requote rate. Modify-in-place halves the cost if supported. The bucket is per source IP and Cloudflare location, so research jobs (recorder, settlement fetches) run from another IP or are counted in it.
- **Orders.** Cancel-first; idempotent client order IDs; retry only idempotent calls; after a timeout, query state before resending. Post-only if available, else client-side crossing checks against a book no older than 200 ms. Self-trade prevention as in 7.4. Pulls and risk reductions use standalone cancels, which the 5 s latency stopgap never rejects. A modify can be rejected by it, and the state of the original order after such a reject is VERIFY, so the gateway treats it as unknown and reconciles.
- **Watchdog.** Local cancel-all on loop stall, lost market data or lost venue session. The retail API has no cancel-on-disconnect, so every quote is a good-till-date order (`TIME_IN_FORCE_GOOD_TILL_DATE`, `goodTillTime` a few seconds ahead) refreshed while healthy: if we die, the exchange expires our quotes. VERIFY the minimum expiry and that expiry costs no queue position when refreshed by modify.
- **Venue modes.** Detect maintenance, halts and cancel-only states; never assume orders survive them. Weekly maintenance (Thursday 6 to 8 am ET) cancels all orders: stop quoting 10 minutes before (one report of a 5m window freezing during maintenance on Dec 3), reconcile after. Maintenance is not only on Thursdays. A notice reportedly set one for Tuesday Nov 24, 6 to 8 am ET (VERIFY; the notices list did not load on Dec 6), and the docs say trading may be paused without notice. Windows that would overlap scheduled maintenance are not listed, so a missing next window pauses the product, and the notices list is read daily (7.2).
- **Reconciliation.** Open orders every 5 s; positions and balance every 60 s and on every fill; mismatch triggers kill switch 9.
- **International adapter.** Read-only. No order or wallet code ships in v1.

### 7.8 Positions, settlement and ledger

- Positions net on Polymarket US; settlement credits the USD balance about a minute after close. Track pending settlement separately from available buying power.
- Verify how the venue reserves buying power for resting bids and asks (B3) and size quotes from available buying power.
- Ledger: every fill with exchange timestamp, price, size, side, exact fee in cents (banker's rounding), rebates, settlement payout, and the quote and model state that produced it. Daily reconciliation against venue statements. Annual export for tax.

### 7.9 Recorder and analytics

- **Record raw.** PM-US books, trades, our orders, cancels and fills, instrument metadata and K; index prints; constituent exchange books and trades; perps; PM-Intl public books, trades and metadata; clock offsets; latency probes.
- **Storage.** Parquet by day and product; DuckDB for research; daily checksums and completeness report.
- **Jobs.** Maker census (maker P&L per contract by time bucket x moneyness x hour, window-clustered intervals; by maker wallet where data allows); round-trip census (phantom maker at the touch with a queue model); markouts at 1, 5, 30 s and to settlement by bucket; P&L attribution (spread capture, inventory markout, exit fees, fixed costs); calibration; latency and rate-limit reports.

### 7.10 Backtester

- Event-driven replay, one book per contract. For international research data, merge the Up and Down token streams into one book first.
- Fill model: fills when trades print through our price, or when volume traded at our price exceeds the queue ahead (trades deplete the queue; cancellations ahead are ignored, which is conservative). At 1-tick spreads, model our own order's effect on queue position.
- Latency: measured distributions for market data in and orders and cancels out. Report every result at p50, p95 and p99 latency.
- Venue rules per regime: fee parameters with cent rounding, any taker delay, tick and minimum size.
- Validation: weekly walk-forward; CPCV with a one-window embargo; deflated Sharpe and probability of backtest overfitting across the parameter search. Never pool across rule regimes.
- Same strategy code in sim, paper and live; only the gateway changes.

---

## 8. Latency budget

| Segment | Target p95 | How measured |
|---|---|---|
| Constituent exchange print to our server | 5 ms or less (same region) | Exchange timestamp vs local receive |
| Index print to our server | 50 ms or less | Index timestamp vs local receive |
| Decode, nowcast, decision | 2 ms (Python), 0.2 ms (Rust) | Internal spans |
| Request signing | 1 ms or less | Internal spans |
| Our server to venue and back (cancel ack) | Measure from 3+ regions | Cancels of resting test orders |
| Total reaction: spot event to cancel acknowledged | Below competitor reaction plus any venue taker delay | End-to-end probe |

Measured from a home connection in New York, Dec 6, 2026 (`pl us-latency`, `pl stream-brti --nowcast-ms 20`): network round trip about 11 ms to Cloudflare's edge; public REST 17 ms p50, 85 ms p99; book frames every ~100 ms, 46 ms p50 and 152 ms p99 after their transactTime; prints 54 ms p50 but 1.76 s p99 after their tradeTime (the trade stream falls behind in bursts, so reaction must key off books and spot, not prints); clock offset under 1.1 ms. The full BRTI proxy takes 13 ms per computation after an exact speed-up of its KDE step (it was 30 to 40 ms): above the 5 ms rule, so the fast path is a median-of-mids nowcast every 20 ms (0.55 bp sd from the proxy, +0.47 bp bias to calibrate), and the full proxy stays on the 200 ms grid for settlement.

Rules: host in the region with the lowest p95 total reaction. If p95 exceeds 300 ms from every region, no quoting near 50c in the last 120 s, and stop if the census shows no edge in the remaining buckets. Move the hot path to Rust when internal p99 exceeds 5 ms or when queue position at the touch decides fills.

---

## 9. Initial parameters (starting guesses; Phase 1 data sets them)

| Parameter | Start | Set from |
|---|---|---|
| h_min | 1 tick (1c) | Venue tick |
| c0, base half-spread | 0.5c | Census markouts at the touch |
| c1, latency-term multiplier | 1.5 | Latency measurement and simulation |
| c2, toxicity weight | 0 | Only after a signal passes experiment 7 |
| tau_floor | 50 ms | Data jitter |
| theta, requote trigger | 0.5 x h | Simulation |
| gamma, skew | Skew = h at q_max | Inventory variance target |
| q_max per market | 50 contracts (Phase 5) | Loss budget |
| Size per quote | 10 contracts (Phase 5) | Queue at the touch, headroom |
| D_max | $2 per bp | Loss budget |
| V_max | $25 terminal sd per market | Loss budget |
| L_w | $25 worst-case loss per window | Phase 5 budget |
| L_d | $75 per day including worst-case open | Phase 5 budget |
| Late no-quote zone | Last 15 s with p between 0.2 and 0.8 | Discrete-sampling analysis |
| Delta/latency rule | Quote only if delta x sigma_spot x sqrt(tau_p95) < 0.5h | Latency measurement |
| Spot staleness | 200 ms late near 50c, 500 ms otherwise | Delta table (Appendix B) |
| Index staleness | 2 s | 1 s print cadence |
| Nowcast residual | 1 bp on 3 prints; s_e 0.5 bp | Nowcast study |
| Markout breaker | Average 5 s markout below -1c over 20 fills: pause 15 min | Census |
| One-sided streak | 5 same-side fills in 10 s: cancel, pause 60 s | Census |
| Losing windows | 6 in a row: pause 1 h | |
| Event blackout | +/- 2 min around scheduled releases | Calendar |
| Rate budget | 25 req/s total, 40% reserved for cancels | Venue limit |

---

## 10. KPIs

- Net P&L per day, per window, per contract; attribution into spread capture on round trips, inventory markout, exit fees and fixed costs.
- Maker edge per contract by bucket (time x moneyness x hour) against the census expectation.
- Markouts at 1, 5 and 30 s and to settlement.
- Round-trip rate; leftover contracts at settlement and their win rate (v1's failure showed up here: 62% losers).
- Fill rate at the touch; queue position at fill.
- Reaction time p50, p95, p99; cancel-ack latency; rate-limit headroom.
- Quote uptime when allowed, and no-quote time by reason.
- Calibration error by bucket; nowcast residual sd.
- Incidents: kill-switch activations, reconciliation mismatches, busts.
- Daily Sharpe; maximum drawdown in windows and days.

---

## 11. Research program (before any quoting code)

| # | Question | Data | Method | Decision rule |
|---|---|---|---|---|
| E1 | Can I trade this legally, on which product, with which tools? | Polymarket US account, instruments API, written answers | Blockers B1 to B8 (section 2.2) | Any blocker unresolved after 30 days: stop |
| E2 | Is there maker edge where I would quote? | 30 days of every fill plus outcomes. PM-US: the daily Time & Sales file (every fill, no side) with taker sides from the retail stream where it printed the fill and inferred elsewhere (quote rule on recorded books, then sweep, then tick), scored on the stream-sided fills (`pl us-tns`, `us-settle`, `us-census`); the stream alone misses 32 to 43% of volume. PM-Intl BTC 5m and 15m public data for context (`/v2/trades`, with `taker_only=false` for maker wallets) | Maker P&L per contract by time x moneyness x hour; window-clustered bootstrap, with a day-cluster bootstrap as a robustness check; markouts at 5, 30 and 60 s; E2 target split by stream-sided vs inferred fills; split by maker wallet rank (Intl) | Target buckets (p between 0.2 and 0.8, more than 15 s left). Stop: point estimate below 0.3c or 95% lower bound at or below 0. Go: point at least 0.5c and lower bound at least 0.2c. In between: extend 30 days, then stop unless Go. Also stop if the top 10 maker wallets take all positive edge and the rest lose, unless E4 puts us among the fastest |
| E3 | What would our own fills earn, joining at the back of the queue? Run alongside E2 from the start: E2 measures the average maker, and the gate is the two together | E2 data plus recorded books | Phantom maker at the touch with a queue model (`census/queue_sim.py`, `pl us-e3`): joins behind displayed size after our latency, fills only when traded volume exceeds the queue ahead or the price trades through, rejoins when the touch moves | Back-of-queue edge below 0.3c per contract, or expected round-trip capture minus leftover loss below 0.3c: stop |
| E4 | How fast are we? | Test servers in 3+ regions | Spot print to server, model, signing, order and cancel acks, book lag; 10k samples each | Pick the best region. p95 total reaction above 300 ms everywhere: no late quoting near 50c; stop if E2 shows no edge outside that zone |
| E5 | Can we reproduce K and the close exactly, and nowcast the index? | 14 days of index prints plus constituent data | Recompute K and close for 2,000+ windows; fit the nowcast; measure residuals | Below 100% match after clarifying with the venue: stop. Residual sd above 1 bp at 1 s: no late quoting near 50c |
| E6 | Which volatility model? | 30 days of nowcast series | EWMA 1 s vs realized 5 to 10 s vs HAR or GJR with seasonality vs implied-vol prior; QLIKE on realized averaged-window variance | Adopt the winner if it beats EWMA by 5% or more |
| E7 | Do toxicity signals help? | E2 fills plus spot trade flow (`pl record-signals`: Coinbase BTC-USD and BIP-20DEC30-CDE trades and ticker; no Kalshi data, whose API terms limit use to trading on Kalshi) | Predict 5 s and to-settlement markouts from signed spot flow (1 to 5 s), venue trade imbalance, spread state, and fills the stream does not print: increments of the live `stats.sharesTraded` in book frames with no matching print, signed by which side of the book shrank (window-end `sharesTraded` already equals the Time & Sales sum). First check that those increments arrive live and ahead of the print stream | Keep a signal only if out-of-sample markout improves by 0.1c per contract or more |
| E8 | Quote before the window opens? (US: no fill before `windowStart` so far, section 3, so moot there unless that changes) | E2 "pre" bucket | As E2 | Only if the 30-day lower bound is above 0 |
| E9 | Does a tiny live maker match the census? | Live account, 5 to 10 contracts, one level, 2 weeks | Log every quote, fill, markout and queue position | Live 5 s markout worse than the census bucket by more than 0.3c: stop |
| E10 | Do we catch rule changes? | Recorded metadata across past changes (Intl Sep 4 delay change, Nov 20 fee change) and any US change | Replay through the metadata monitor | Must pause within one window, or no Phase 5 |

---

## 12. Rollout plan and gates

Gates are in windows. For a 15m product, windows accumulate three times slower; keep the window counts.

| Phase | Work | Typical duration | Gate to move on (all required) |
|---|---|---|---|
| 0. Venue and rules | E1 (B1 to B8) | Up to 30 days | Written confirmation of NY eligibility, API market making allowed, product live for API trading, index data access; venue's written answer on index failure handling |
| 1. Recorder | Data layer, recorder, metadata monitor; PM-US plus index plus constituents; Intl research collectors | 30 days of recording (build analytics in parallel) | 99.9%+ of seconds present for book, trades, index and spot; zero unresolved book gaps after resync; clock offset p99 under 5 ms; 8,000+ windows (5m) recorded; E5 reconstruction 100% |
| 1b. Census | E2, E3, E8 | 1 week | E2 Go band; E3 passes; sign stable in at least 3 of 4 weekly blocks |
| 2. Fair value | Nowcast, discrete model, vol (E6), calibration, blend, toxicity (E7) | 2 weeks | On held-out days (4,000+ windows): model-centered quotes beat mid-centered by 0.2c per contract or more in simulated markout P&L, lower bound above 0; calibration error 2 pp or less per bucket; log loss no worse than mid. If not met, center on mid and use the model only for no-quote rules |
| 3. Simulator | Backtester (7.10) with E4 latency | 2 weeks | Net P&L above 0 at measured p95 latency in every weekly block; at least -0.1c per contract at p99; deflated Sharpe above 0 and PBO below 0.2 |
| 4. Paper | Shadow quotes on PM-US | 2 weeks | Paper vs simulated fill counts within 25%; 5 s markouts within 0.3c of simulation; 2,000+ windows |
| 5. Small live | E9, then maker-only BTC with q_max 50, 10 contracts per quote, at most $2k | until the net interval is tight (below) | Net per contract, window-clustered 95% interval, run until its half-width is at most 0.3c (about 13,000 windows, ~45 days of 5m windows, at the Dec 8 dispersion: SE 0.32c at 3,000 windows; per-contract sd falls with size, so recheck at Phase 5 size), then pass if the lower bound is above 0 (restated Dec 8 from "+0.2c with lower bound above -0.1c at 3,000 windows", which passes +0.5c of true edge only 46% of the time: round 8 audit W7-7, user decision); live 5 s markout no more than 0.3c worse than paper; zero unreconciled positions; worst window under $25; kill-switch drills passed; E10 passed |
| 6. Scale | Raise size; second asset only after its own census | Ongoing | At most 2x size per step, each after 2,000+ windows at the previous size with edge per contract down no more than 30% |

---

## 13. Kill criteria

Stop the project if any holds:

1. No legal venue gives a NY resident API order entry on a BTC Up/Down product within 30 days (Phase 0), or a court order blocks Polymarket US for New York.
2. Census in target buckets: point estimate below 0.3c per contract or lower bound at or below 0, after one 30-day extension at most.
3. The positive maker edge belongs to a few wallets faster than our best measured reaction time.
4. K and the close cannot be reproduced for 100% of windows after the venue clarifies.
5. Best p95 reaction time above 300 ms from every region and no edge outside the late near-50c zone.
6. A fee, rebate or delay change pushes the census edge below 0.3c per contract.
7. Product flow below 10% of the international BTC 5m level (about $2.3k taker notional per window) for two consecutive weeks.
8. Live, once the net interval is tight (half-width at most 0.3c, as the Phase 5 gate): its upper bound below 0, or live markouts more than 0.5c worse than the census. (Restated Dec 8: the old "point below 0 with lower bound below -0.1c after 3,000 windows" fires about half the time at zero edge; round 8 audit W7-7.)
9. Any loss-of-funds security incident or unexplained balance change.

---

## 14. Tech stack

- **Language.** Python 3.12 + asyncio (uvloop) for v1; network geography dominates latency. Rust hot path when internal p99 exceeds 5 ms or queue position at the touch decides fills.
- **Hosting.** Region chosen by E4 (the US venue's engine location is not published; test the regions its API resolves to and their neighbors). International research collectors can run anywhere.
- **Storage.** Parquet + DuckDB for research; Postgres for live state and the ledger.
- **Monitoring.** Prometheus + Grafana; phone alerts for every kill switch and limit; authenticated phone kill.
- **Research.** numpy, polars, scipy, scikit-learn (isotonic calibration), arch or statsmodels (HAR, GJR-GARCH).

**Repo layout**

```
pair-ladder-v2/
  config/              params per environment (sim, paper, live), per venue and product
  venues/pm_us/        auth, REST, WebSocket, order gateway, rate budgeter
  venues/pm_intl_ro/   read-only research collectors
  index/               settlement index adapter (BRTI or proxy), nowcast, basis filter
  metadata/            instrument diffing, docs hashing, auto-pause
  model/               discrete-average fair value, volatility, calibration, blend
  strategy/            quoter, exit_manager
  risk/                limits on worst case, breakers, kill switches
  ledger/              positions, settlement, fees to the cent, tax export
  recorder/            parquet writers, completeness reports
  census/              maker census, round-trip census, wallet split
  backtest/            replay engine, fill and queue model, latency model
  analytics/           markouts, attribution, calibration, latency reports
  tests/               unit, replay, fault injection (sweeps, disconnects, busts, rule changes)
```

---

## 15. Security

- **No wallet in v1.** Polymarket US holds a USD balance; the international adapter is read-only and holds no keys.
- **API keys.** One set per environment, least privilege, in a secrets manager (never in code or config), rotated quarterly, IP-allowlisted if the venue supports it. Trading hosts cannot withdraw.
- **Account.** Withdrawal allowlist and 2FA on the venue account; alert on any login, key creation or withdrawal.
- **Data licenses.** Index and data keys stay server-side; follow redistribution terms.
- **Supply chain.** Pin SDK and dependency versions; review diffs on venue upgrades; staging run after any venue change.
- **Hosts.** Minimal images; SSH keys only; no inbound ports except monitoring over VPN; audit logs. Unexplained balance changes trigger kill switch 11.
- **Never** run third-party bot code or share keys with tools that ask for them.

---

## 16. Compliance, tax and records

- Store the venue's written answers (B2, B3) and the rulebook version in force.
- Quote only orders intended to trade (no spoofing); self-trade prevention (no wash trades); respect the 25,000-contract accountability level.
- Tax treatment of event contracts is unsettled (gambling, capital asset, or Section 1256). See an adviser before Phase 5. Keep the per-fill ledger (7.8) and export yearly.
- Check New York's lawsuit monthly (kill criterion 1).

---

## 17. Open questions

| # | Question | How to resolve | Needed by |
|---|---|---|---|
| 1 | Is BTC 5m live for API trading on Polymarket US, and does it settle on BRTI? | Instruments API, support | Phase 0 |
| 2 | Exact sampling grid and timestamps of the 60-print averages; is K available by API at open? | Docs, support, E5 | Phase 1 |
| 3 | Post-only, self-trade prevention, cancel-on-disconnect, modify-in-place, taker delay, maintenance schedule on US | Docs, support, tiny tests | Phase 0 |
| 4 | What happens if the index is late, wrong or missing at the close? | Written answer from the venue | Phase 0 |
| 5 | Real-time BRTI: license, cost, latency, redistribution terms | CF Benchmarks | Phase 0 |
| 6 | Is US trade data with aggressor side available for the census? Partly: Time & Sales is complete without side; the stream gives side for 57 to 68% of volume. Does the stream omit fills between two direct-access parties, and is there any full feed with side? | Support (question drafted Dec 6), `pl us-match` party test | Phase 1 |
| 7 | How are resting orders collateralized on US? | Docs, support | Phase 0 |
| 8 | Ack and cancel latency by region; does the engine prioritize cancels? | E4 | Phase 1 |
| 9 | Can we get a higher rate limit, or join the market maker program, at our size? | Support | Phase 3 |
| 10 | Tax treatment and forms issued | Adviser | Phase 5 |
| 11 | How the census edge splits across maker wallets | E2 wallet split | Phase 1b |
| 12 | Status of New York's lawsuit | Monthly check | Ongoing |
| 13 | What did the fee page's unlabeled note "Effective exchange-wide from 09:45 PM ET, Wednesday, November 25, 2026" change? It is not the 70% API rebate (Nov 21). If it raised app/web taker fees, census days on either side of it are different regimes | Support; split the census at Nov 26 02:45 UTC and compare | Phase 1b |
| 14 | Why did book frames stop on every market on Dec 6 (from about 21:16 UTC) while prints continued, and how often does it happen? | Support; scan the raw WebSocket log for prints with no following book frame | Before any live quoting |
| 15 | Can a retail key quote RFQs, and is there crypto RFQ flow? **Partly answered Dec 9 (read-only log, `scripts/rfq_passive_log.py`):** RFQ events come on the private WebSocket (SUBSCRIPTION_TYPE_RFQ, not gRPC); our retail key is accepted and sees the whole market's RFQs (the changelog opens RFQs to all retail API keys, Oct 1, 2026). Flow is ~99% sports parlays; single-leg crypto RFQs are rare and $500+; crypto-only combos ~70 a minute. The winning makers on 21 combo trades priced at -1.5c a contract vs a leg-mid fair value before the combo maker fee, so no edge for us (`notes.md`, `scripts/rfq_combo_edge.py`). Whether we may quote ("participant restrictions"), the maker fee and the last-look time are still unknown; not pursued | Docs, support, read-only log | None (probe only) |

---

## 18. Removed from v1

| Component | Why removed | Replaced by |
|---|---|---|
| Complete sets and "pair under $1" thesis | Up and Down are one book (international) or net (US); a pair is a round trip | One-contract market making (sections 4, 5) |
| Taker pair ladder (6.4) | Never an instantaneous arbitrage; sequential version is directional | Nothing (taker orders only for risk exits) |
| Directional first leg | Buffer below model error; winner's curse | Nothing in v1 |
| Pair constraint on average cost | Sunk-cost rule that holds losers | Reservation price (7.4) |
| Three-option residual table | Sell and complete are the same trade | Exit manager (7.5) |
| 2 to 3 level ladder | Deep levels fill only on adverse moves | One level at or behind the touch |
| Linear time-decaying U_max | Forces exits at the worst time; does not cap delta | Delta-dollar and terminal-variance caps (7.6) |
| Efficiency-ratio regime filter | Weak, frequency-dependent | Signals that pass E7 only |
| Portfolio covariance with unconditional rho | Wrong away from 50c | Single asset; copula if a second asset is added (Appendix B) |
| Merging and on-chain settlement code | Not available on US; capital not binding | Venue settlement tracking (7.8) |
| ETH in v1 | Flow about a tenth of BTC; different fee | Own census before adding |
| Maker rebates as income | 0% below volume tiers on both venues | Assumed 0 |
| Hot wallet | No on-chain trading | API key security (15) |

---

## Appendix A. Review traceability

Every issue from the review and where v2 addresses it.

| Issue | Topic | Addressed in |
|---|---|---|
| 1 | Venue and NY legality | 0, 2, 12 (Phase 0), 13 (1) |
| 2 | One book; pairs are round trips; leftovers adversely selected | 0, 3, 4.1, 5, 18 |
| 3 | Economics and capacity overstated | 4, 11 (E2, E3), 13 (2) |
| 4 | Taker delay and latency scaling | 2.1, 7.4 (tau_gap), 8, 11 (E4) |
| 5 | Oracle anchoring and basis | 7.3 (nowcast), 7.6 (kill 3), 2.2 (B4), 11 (E5) |
| 6 | Resting-order exposure in limits | 7.6 |
| 7 | Sunk-cost pair rules | 7.4, 7.5 |
| 8 | Sell equals complete | 7.5, 18 |
| 9 | Skew size, ladder depth, quoting off the touch | 7.4, 9 |
| 10 | Hard-coded fees | 4.3, 7.2 |
| 11 | Validation unit and power | 7.3 (validation), 12 (Phase 2) |
| 12 | Rule-change velocity | 7.2, 11 (E10) |
| 13 | Failed or busted fills | 7.6 (kill 10), 7.8 |
| 14 | Heartbeats, engine modes, connection lifetime | 7.1, 7.7 |
| 15 | Volatility forecast error | 7.3, 11 (E6) |
| 16 | Directional buffer | 1, 18 |
| 17 | Self-trading | 7.4, 7.7, 16 |
| 18 | Unconditional correlation | 7.6, 18, Appendix B |
| 19 | K forming before the window | 7.3 (exact formula), Appendix B |
| 20 | Discrete sampling in the last seconds | 7.3, 5 (late zone), 9 |
| 21 | Linear blend | 7.3 |
| 22 | Linear U_max decay | 7.6 (delta-dollar cap) |
| 23 | Efficiency ratio | 18, 11 (E7) |
| 24 | Backtester mechanics | 7.10 |
| 25 | Latency injection | 7.10, 8, 11 (E4) |
| 26 | US rate limit | 7.7, 2.2 (B6) |
| 27 | Merging | 18 |
| 28 | Index data access and licensing | 2.2 (B4), 15, 17 (5) |
| 29 | Time-of-day and event toxicity | 7.6 (calendar) |
| 30 | Misleading fee takeaways | 4 |
| 31 | Small API facts | 7.1, 7.2, 7.7 |
| 32 | Security | 15 |
| 33 | Tax and records | 7.8, 16 |

Review improvements 1 to 12 map to: venue (2), census (11 E2), reframe (5, 18), oracle nowcast (7.3), latency (8, 7.4), risk on worst case (7.6), metadata and statuses (7.2, 7.8), delta-scaled spread (7.4), volatility (7.3, E6), blend (7.3), backtester (7.10), copula (Appendix B, only with a second asset). Review experiments 1 to 10 are E1 to E10 here.

---

## Appendix B. Formula reference

**Fees.** International: fee = rate x C x p x (1 - p), rate from the market's `feeSchedule` (BTC 5m/15m 0.05; ETH and SOL 5m 0.01). Polymarket US: fee = Theta x C x p x (1 - p), API Theta 0.0695, rounded to the cent per order with banker's rounding (5 contracts at 50c: exact 8.69c, charged 9c).

**Discrete averages (exact for arithmetic Brownian motion).** See 7.3. Useful closed form: N equally spaced future prints, spacing Delta, first print d seconds away:

```
Var[A] = sigma^2 x I^2 x ( d + Delta x (N - 1)(2N - 1) / (6N) )     N = 60, Delta = 1 s:  d + 19.5
```

**Continuous checks (v1 formulas, still correct).** Before the closing average: Var[A] = sigma^2 S^2 ((T - L - t) + L/3). Inside it: E[A] = I + (r/L) S, Var[A] = sigma^2 S^2 r^3 / (3 L^2). K forming, for T0 - L <= t < T0 with u = t - T0 + L and I_bar the mean of observed prices so far:

```
E[A - K]   = (u / L) x (S_t - I_bar)
Var[A - K] = sigma^2 S^2 x ( (L^3 - u^3) / (3 L^2) + (W - L) + L/3 )      W = window length
before T0 - L:  p = 0.5,  Var = sigma^2 S^2 x ( L/3 + (W - L) + L/3 )
```

**Delta near 50c (cents per bp of BTC, 50% annual vol, continuous averaging).**

| Time left | 300 s | 240 s | 180 s | 120 s | 60 s | 30 s | 10 s | 5 s |
|---|---|---|---|---|---|---|---|---|
| Delta | 2.8 | 3.2 | 3.8 | 5.0 | 10.0 | 14.2 | 24.6 | 34.7 |

**Reservation price and exit.** r = p - gamma x q x p(1 - p). Exit x contracts aggressively when exit_price_net >= p - gamma x p(1 - p) x (q - x/2).

**Two-asset covariance (only if a second asset is added).** Cov_ij = Phi2(z_i, z_j; rho_latent) - p_i p_j, with z_i = Phi^-1(p_i) and rho_latent from 1 s returns over the last hour. The v1 formula with an unconditional rho overstates covariance 1.3 to 3x away from 50c.

**Power.** Windows needed to detect a per-contract edge e with leftover exposure: n = ((1.96 + 0.84) x sd / (e x contracts per window))^2, sd = 0.5 x leftover contracts per window. Example: 50 round-trip contracts and 10 leftovers per window need 785 windows for a 1c edge; 25 leftovers need 4,906.

---

## Appendix C. Key sources (verified Nov 30, 2026)

- Polymarket US: fees docs.polymarket.us/fees; crypto FAQ and schema docs.polymarket.us/faqs/crypto-faqs, /trader-guide/crypto-schema; opposing sides /learn/trading/basics/opposing-sides; rate limits /api-reference/rate-limits; market maker program /incentives/market-maker. Rechecked Dec 6, 2026: fees, rate limits (latency stopgap, per-IP buckets), crypto FAQ, markets API overview /api-reference/market/overview (`priceToBeat` polling), trading hours /learn/trading/access-and-limits/trading-hours, combos and RFQ /trader-guide/combos.
- Polymarket International: fees docs.polymarket.com/trading/fees; November 2026 fee changes /programs/fee-and-rebate-changes-november-2026; maker rebates /programs/maker-rebates; changelog /changelog/predictions; order lifecycle /concepts/order-lifecycle; geoblock /developers/CLOB/geoblock; Gamma, CLOB and Data API v2 live data.
- New York Attorney General press release on Polymarket US, Sep 24, 2026 (ag.ny.gov).
- Review: "Pair Ladder v2 Adversarial Review.md" (full research log S1 to S40, census method and code).
