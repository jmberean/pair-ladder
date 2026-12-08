# External review (Gemini, Dec 7, 2026): what we accept, reject and test

Source: `gemini_resp.md` (repo root, untracked), answering `docs/prompts/pair_ladder_review_prompt.md`.
Each claim was checked against the code and the four live runs of Dec 7
(`data/live_us/runs/live/`). Verdicts: **done** (built now), **already** (we had it; the
prompt did not say so or was out of date), **wrong** (our data or code contradicts it),
**test** (plausible, needs an offline test before any live change).

## The central premise is wrong for our quoter

Gemini's top recommendations assume we join the back of a ~450-contract queue at the touch.
We don't. On a 1-cent-spread book with `model_weight = 0`, r sits at mid (touch + 0.5c), and h
is about 2 to 3c (0.5c + 1.5 × delta × sigma × sqrt(0.15 s) at recent vol), so
`floor(r - h)` lands 2 to 3 ticks behind the touch. Wanted-quote offsets from the touch over
every decision row (runs 3 and 4):

| Ticks behind the touch | 0 | 1 | 2 | 3 | 4 | 5+ |
|---|---|---|---|---|---|---|
| Bid, run 3 | 1 | 27 | 148 | 176 | 16 | 2 |
| Bid, run 4 | 0 | 4 | 34 | 136 | 43 | 141 |

The "queue at quote ~450" we reported is the displayed size at our own (deeper) level.
So we are already the "L2 sweep-catcher" (deeper, in fact). A fill happens when the market
travels 2 to 3c to us, which is exactly when a trend is under way. The 11 maker fills: 5 s
markout mean -1.8c, 30 s mean +0.5c, 3 of them cancel races. Too few to conclude anything.
The real question is whether the moves that reach a level 2 to 3c away overshoot (30 s mean
reversion, which the census suggests) or keep going (run 4, 16:20 window).

## Item by item

| # | Gemini says | Verdict | Evidence / what we do |
|---|---|---|---|
| 1a | K7 counts our rate-limiter wait; time the wire only | **done** | `UsClient` records each request's wire time (`WIRE_MS`); K7 and the ack stats use it, the limiter wait is logged as `wait_ms` / `limiter_wait_ms`. Test `test_ack_series_uses_wire_time_not_limiter_wait` |
| 1b | Move to a VPS near the venue: cuts RTT from ~65 to 5-20 ms, adverse selection 2.3× lower | **wrong in size** | From this Mac: ping to Cloudflare's edge (EWR) 9 ms, TCP 12 ms, an unauthenticated 401 answered at ~58 ms. So ~50 of our ~65 ms ack is behind Cloudflare (edge to origin and the venue). A VPS saves the 9 ms edge hop plus whatever is between EWR and the origin: maybe 10 to 25 ms, not 2.3×. Cheap test: time the same 401 from a $5 VM in us-east-1 and Chicago for an hour. Also breaks the Keychain-only credential rule; needs a decision |
| 1c | One token bucket for all REST with a cancel reserve; back off on 429 | **already** | `CancelLaneLimiter`, 4 req/s, 40% cancel lane; 429 clears tokens; creates never retried |
| 2a | Size-weighted microprice instead of mid | **test** | Mid flicker is real but rarely the cancel cause: a 0.5c mid move is far below our `theta × h` (~4c) drift trigger and the h/2 safety margin. Test whether microprice predicts the mid 5 s and 30 s ahead better than mid on recorded US books before changing fair value |
| 2b | Keep-band hysteresis: cancel only if bid > r - 0.65h | **wrong** | Our keep rule cancels at r - 0.5h, which is already wider; 0.65h would cancel more |
| 2c | Propagate spot with the 7-exchange composite, not Coinbase alone | **test** | We have the composite in-process (index proxy). Compare pass-through of Coinbase vs composite on recorded data (E5/E7 data) |
| 3 | Stop joining deep touch queues; rest at L2 | **wrong premise** | See above: we rest 2 to 3 ticks back already |
| 3b | Queue-collapse pull: level size drops >40% in 300 ms without trades | **test** | New E7 candidate from book data only (allowed: Polymarket US data). Evaluate on recorded books for fills 2 to 3 ticks back, not on touch fills |
| 4a | Decouple exit valuation from h; v_hold with gamma_hold | **already, in effect** | `exit_min_qty = 5` (audit P6) means no aggressive exit below 5 contracts; f_exit 0% in the $10 sweep. At 1-contract size the formula change is unmeasurable |
| 4b | Side-specific post-fill cooldown, 1.5c × exp(-t/15 s) | **test** | Fits the run-4 pattern and uses no entry price, but it is a toxicity term (c2), so by plan it needs an E7-style out-of-sample pass first. Test in the backtester: next-fill markout on the same side within 15 s of a fill |
| 5a | Conditional model weight in the last 60 s when fixed prints diverge from spot (abs(D_fix) > 2 bp) | **test** | Cheap: rerun `pl fit-blend` on that subset. Note we rarely quote there (late-zone and delta/latency rules) |
| 5b | Vol-normalized, smoothed K3 | **test after root cause** | First find why the live residual is 0.8 to 0.9 bp vs 0.67 bp in research (already queued). Per-exchange staleness and outlier exclusion already exist in `index/brti.py` |
| 2 (sect.) | Asian delta is √3 × a European binary's inside 60 s | **already** | Correct math, and already in the exact discrete-grid model that gives our delta |
| 2 (sect.) | Asymmetric pull on a 15 s spot trend (z15 < -1.5 widens the bid) | **test** | Same backtest as 4b; E7's spot signals were symmetric and scored on all-maker touch fills |
| 6 | K12: Linux + chrony, or relax to 15 ms | **already** | chrony disciplines the Mac clock since Dec 7 (`ops/chrony/`) |
| 6 | Moneyness band, late zone, spot-shock rules | **mixed** | Delta/latency no-quote rule already exists (close to its 0.75c cap). New finding from our own logs: a third of cancels in runs 3 and 4 were "outside moneyness band", i.e. mid oscillating across a band edge. A small hysteresis on the band edges is a cheap churn fix to test |
| 7 | Date-aware rebate; evaluate exits at 0% rebate | **already** | `taker_rebate_end`, us-live refuses to start after it with a rebate set; `exit_fee_unrebated`; census regime boundary on Jan 1 |
| 8 | Use 30 s markout (window-clustered) as the primary metric; alternate A/B by window | **accept** | Fits the plan's window unit. Our power arithmetic agrees in order of magnitude (hundreds of fills, not tens of thousands of windows). The app already tags an `ab_arm` |
| 8 | Paper sim: queue at displayed size, consume on prints, latency, cancel races | **mostly already** | `paper.py` joins at displayed size, consumes on prints, pro-rata on cancels, `--latency-ms`. It still fills 3 to 10× more than live; the pro-rata cancel rule (others' cancels move us forward) is the first suspect. Calibrate paper against live over the same windows |
| 9.1 | Cloudflare 1015 bans 30 to 60 s during a crash | **unverified** | Our run 2 saw 429s; check how long they lasted in `raw/` before designing around it |
| 9.2 | FILLED is absorbing; REST never overrides the private feed | **already** | Fills only from `cumQuantity`, dropped orders kept 30 s, cancel-all list never treated as "no fill" |
| 9.3 | Shorten GTD to 5 to 6 s | **defer** | Costs requests under a 4 req/s budget; worst case today is one contract for 10 s |
| 9.4 | Settlement and margin-release lag at window rollover | **watch** | Runs 3 and 4 settled to the cent with no K11 trip; keep it on the watch list |
| 9.5 | Fractional fills and dust | **already** | No aggressive exit below 5 contracts; dust settles |
| 9.6 | Constituent outage or divergence | **already** | `index/brti.py` excludes stale, erroneous and deviating exchanges per the methodology |
| 10 | 15 m markets may suit a slow maker better | **test** | Cheap descriptive check on recorded books: spread, touch depth and how often price travels 2 to 3c, 5 m vs 15 m |
| 10 | Stop criteria | **accept, after review** | Sensible shape; fold into plan section 13 only after the user agrees |

## What we did and what comes next

Done now: K7 times the venue only. Next, in order: the 1-hour live run (unchanged
strategy, so the new K7 and the run's fills give a clean baseline); then offline tests on
recorded data, cheapest first: moneyness-band hysteresis (churn), microprice predictive
power, same-side post-fill and trend markouts on fills 2 to 3 ticks back, the queue-collapse
signal, the last-60 s blend subset, 5 m vs 15 m descriptives, paper vs live calibration.
None changes live settings until it passes on recorded data.

## Round 2 (follow-up answer, same day)

Gemini accepted both corrections (the keep-band arithmetic and the VPS estimate) and
revised its view. Vetted:

| Point | Verdict | Notes |
|---|---|---|
| The keep rule makes us flee on a drift: a bid at floor(r - h) is cancelled once r falls within h/2 of it, i.e. while the touch is still about a tick above us, so we only fill on jumps | **correct, and the key insight** | Checked against `keep_resting`: the bid is safe only while price <= r - h/2, and with `model_weight = 0`, r follows the venue mid, so we flee from venue-only overshoots (the fills we want) just as fast as from spot-driven moves (the ones we don't) |
| Split the keep rule by why r moved: cancel at once on a spot-driven move (model delta × composite spot move < -0.75c), loosen it when only the venue mid moved | **test** | The natural form of the round-1 trend idea. Test on tape before touching live |
| Cap depth at 3 ticks; no quote when h > 3.5c rather than resting 5+ back | **test** | Run 4 had 141 bid decisions 5+ ticks back. Falls out of the depth surface below |
| Spot-backing ratio B2 and z15 as the overshoot-vs-trend separator; intervening-level non-trade depletion as the second one; evaluate features at t0 minus our wire time | **test** | Sound design, causal at 65/100/150 ms. "Invisible volume is informed" is a hypothesis, not a fact |
| Moneyness-band hysteresis (enter at 0.20..0.40, leave outside 0.18..0.42) | **accept, test on decision rows first** | It removes the toggles at the edge, not all band cancels; "a third of cancels" overstates it. Count re-entries within N s in runs 3 and 4 first |
| Microprice: low priority; regression test of 5 s mid change on (micro - mid) | **accept as low priority** | |
| First-passage surface estimator: hypothetical quotes every 2 s at k = 1..4 ticks back, pessimistic (trade-through) and optimistic (attrition) queue bounds, cancel at trigger + sampled wire time, window-clustered ratio estimator by (k, time-to-close, distance from K) | **accept: the main next build** | Extends `census/queue_sim.py` (E3) from the touch to k ticks back with our keep rule. Its distance measure `T_eff = max(T - 60, 0) + min(T, 60)^2 / 180` is right above 60 s but wrong inside the averaging window and ignores fixed prints: use our model's `z` instead. **Data limit:** US books exist only since Dec 6 (169 BTC 5m windows recorded so far), not the 4,000+ Gemini assumes (that count is settled windows with Time & Sales, no books). Calm-vs-volatile-week splits need one to two more weeks of recording |
| Revised stop criteria: cancel-race dominance gate (> 35% of fills), "deep-level queue mirage" check (> 70% of deep queue clearing is non-trade vanishing with negative 30 s markout), two-stage gate (tape first, then 150 to 200 live fills) | **propose to the user** | Better suited to our situation than round 1's. Goes into plan section 13 only with agreement |
| Benchmark an authenticated warm connection from AWS us-east-1 and us-east-2 before ruling a VPS out | **accept, low priority** | Only worth it if ~25 ms of the ~50 ms is backhaul to a distant origin |

## Round 3 (critique of the deep-arrival design)

Prompt: our design for a "deep arrivals" study and four questions (look-ahead, whether
spot-flat means uninformed, power, keep-rule exception vs a lagged fair value). Vetted:

| Point | Verdict | Notes |
|---|---|---|
| Replace the ratio B2 = I/V with the linear unexplained move U = side × (I - V), in cents | **accept** | The ratio blows up when a sweep lands inside one 100 ms frame |
| Never use the 200 ms BRTI grid for sub-second features; use the 20 ms nowcast, Coinbase ticks and BIP ticks, all on local receive time | **accept** | The nowcast table (`brti_nowcast_ws`, 20 ms) and ticker (`recv_ms`) are recorded for the same span as the books |
| Primary events need a strict trade-through; "level lost 50%" counts only with prints at P*, reported separately | **accept** | A level that empties by cancels never filled a back-of-queue order |
| "Spot flat" must mean all fast references flat: worst-case adverse move over nowcast, Coinbase spot and BIP | **accept** | Binance and CME (not recorded) may lead all three; see the next row |
| Test first whether Polymarket leads our feeds: average feed moves from -500 to +500 ms around every 2c-in-300ms Polymarket mid jump (reverse impulse response); a Hayashi-Yoshida lead-lag as a check | **accept: study A, now** | If our feeds catch up after the jump by half or more, "venue-only" moves are mostly a blind spot and the overshoot idea is dead |
| Event counts and sample sizes (5,000+ events raw, ~500 to 1,000 with a spot-hedged 30 s markout) | **plausible, unverified** | Their numbers are estimates; the study will count. Keep/Pull rule adoption waits for ~1,000 clean windows either way |
| Spot-hedged markout: subtract delta × nowcast move from t0 + 2 s to t0 + 30 s | **accept** | A control variate; leaves the first 2 s unhedged so catch-up still shows. Check the rule doesn't predict 2-to-30 s spot moves |
| Build a complementary filter instead of a keep-rule exception: fair follows fast spot at once (beta × delta × dS) and the venue mid with time constant tau, clamped within max_dev of mid | **accept as the design to test** | Our current spot propagation is the tau = 0 case (reset to mid on every book frame), so "tau > 0 beats tau = 0" is the hypothesis. It fits the blend finding: zero weight on model level, full weight on fast changes |
| Calibrate tau on every 1 s in-band snapshot: predict the spot-hedged mid 30 s ahead, MSE over tau in {0, 1, 2, 4, 8, 15, 30} s and beta in {0.7, 0.85, 1.0}, window-clustered; adopt only if tau* beats tau = 0 on dislocation states (abs(mid - fair) >= 1.5c) at p < 0.01 and at least 40% of the gap reverts | **accept: study B, now** | High power on 169 windows (tens of thousands of snapshots, clustered by window) |
| Leave-one-day-out and threshold grids on 169 windows have no power | **accept** | Defer Keep/Pull grids until about 1,000 clean windows over two vol regimes |
| Drop the Dec 6 halt and 15 min around restart | **accept** | |

## Round 4 (after the lead-lag and filter studies)

Gemini asked us to rule out our own ingestion lag before believing a 0.5 to 1.5 s lead, proposed
a venue-anchored calm-regime quoter with post-jump cooldowns, a feed-rescue threshold (a feed
must show at least 60% of the Polymarket jump by -100 ms to beat our ~65 ms cancel), an
open-touch product screen (`F_open`), and a 14-day stop clock with three gates. Checked the
same day (scratch scripts `ts_audit.py`, `ex_books.py`):

| Point | Verdict | Evidence |
|---|---|---|
| Audit receive lag before trusting A | **done: lead is real but smaller than A said** | Receive minus exchange time: Coinbase ticker 9 ms p50 (35 ms p99), Polymarket books 45 ms p50 (354 ms p99). On exchange time (Polymarket `server_ms`, Coinbase trade time) Polymarket still leads. But the Coinbase ticker updates only on trades (~140 ms apart) and BIP's every ~500 ms, and the nowcast is a median of 7, which lags its fastest member. Per-exchange book mids (20 ms grid) at t0, share of the 2.35c jump: Crypto.com 55%, Coinbase book 36%, Gemini 31%, Kraken 23%, Bitstamp 20%, Bullish 12%, LMAX ~0 (1 s updates). So Polymarket leads the fastest book we have by roughly 100 to 200 ms and the median nowcast by 0.5 s or more |
| Feed-rescue bar: 60% of the jump by -100 ms | **fails on every free feed we have** | Best at -100 ms: Crypto.com 22%, Coinbase book 14%. CME (paid history, a few dollars) is the remaining candidate; needs the user's decision |
| Our live nowcast (median of 7) is a slow trading signal | **new finding** | For spot-cancel-first, the fastest single book (Crypto.com, then Coinbase book) leads the median by 100 to 300 ms. Not enough to beat the venue, but better than the median |
| BTC 5m is HFT-saturated (`F_open` < 0.15) | **wrong on our data** | `F_open` = 0.52 in band (spread 2c+ 15% of frames, one side 50 or fewer 39%); median touch min-side 81 contracts |
| Screen other products by `F_open` | **done: ETH, SOL, XRP are wide open** | `F_open` 0.996 to 0.9996 on ETH/SOL/XRP 5m and SOL/XRP 15m, 0.86 ETH 15m, 0.35 BTC 15m; median spread 2c and 2 to 12 contracts at the touch on the alts. Printed volume per window inside the band (median): BTC 5m 22,201, BTC 15m 17,121, ETH 15m 994, ETH 5m 445, XRP 5m 294, SOL 5m 180, SOL 15m 171, XRP 15m 165 contracts. Enough flow for a 1-contract maker at the front of a thin queue. Edge unknown: needs the E2 census and markouts on these products |
| Venue-anchored calm-regime quoter with cooldowns after jumps | **test later** | Needs the strict trade-through first-passage simulator and more windows |
| 14-day stop clock for BTC 5m (feed rescue, posture niches, throughput) | **propose to the user** | Gate 1 already fails on free feeds |

## Round 5 (live run results, alt pivot)

| Point | Verdict | Notes |
|---|---|---|
| Whipsaw guard: hard same-side pause after a fill (15 s), both sides off for 15 s after a 2c/300 ms jump or an 8c 10 s range, stop the window once its range passes 30c; tape test of four variants on p10 window P&L and hedged 30 s markout | **accept as the next BTC sim test** | Hard pause over a 1.5c adder is right for 10 to 70c swings. Needs the strict trade-through replay; lower priority now that BTC 5m looks structurally adverse |
| Don't quote alts on venue mid plus jump-pull alone; record each coin's spot (Coinbase, Crypto.com books) and check lead-lag first | **accept** | Coinbase ETH/SOL/XRP-USD added to `[signals]` (ticker and trades; book-level feeds would be better, a code change). Crypto.com alt books not recorded yet |
| Minimum alt fair value and protection: mid plus 0.85 × delta × fast spot move; join the touch on 2c, step inside only at 3c+; own-coin shock pull; pull alts 5 s after a BTC 5m venue jump; stay out of the last 60 s; hard same-side pause; q_max 5 with a 0.5c-per-contract skew | **accept as the starting design** | Its T_eff inside 60 s is wrong again (see round 2); use our grid model's delta once the coin's index proxy exists |
| Census on recorded-book days only, quote rule and stream sides; tick-rule days only as a volume sanity check; wait for about 5 days of books | **accept** | First look (Dec 6 18:50 to 24:00 only; tick rule still on 32 to 57% of contracts, scoring 56 to 70%): ETH 5m -0.95c [-5.0, +2.5], ETH 15m -3.96c [-8.8, +0.3] with 30 s markout -4.0c [-7.0, -1.1], XRP 5m +1.68c [-2.0, +5.4]. Inconclusive; ETH 15m is the only clearly negative signal. The census needs a mode that drops tick-rule sides |
| Product rule: in-band volume at least 250 contracts a window (ETH 15m, ETH 5m, XRP 5m), 30 s maker markout lower bound above +0.25c and 5 s above -0.5c on 5+ days, spot shows 50%+ of venue jumps by t0, pick the max of prints × markout; ETH 5m on a tie | **accept** | |
| Two-day live kill rule on an alt: 5 s markout below -0.5c, 1 s trade-through above 50%, or adverse spot move in the 1 s after fills above 1c | **accept** | Plus its fingerprint table (1 s markout, two-sided windows, instant fills) as the live readout |

## Round 6 (math audit)

Every formula as coded, with units; Gemini labelled each correct, error or improvement. Worked
examples checked numerically before acting.

| Item | Gemini | Verdict | Notes |
|---|---|---|---|
| 1 Fair value | correct algebra; s_e double-counts up to 1 s of diffusion; Phi too thin-tailed | **accept (later)** | Student-t numbers confirmed: variance-matched t4 at z = 1 gives 11.5% vs 15.9%, at z = 2.5 1.21% vs 0.62%. Matters for delta and rules (model weight is 0 in band). Fit p = F_t(z / c) on settled windows; not isotonic |
| 2 Volatility | overlapping 5 s EWMA unbiased; 300 s half-life too slow for guards | **accept (later)** | A 30 to 60 s half-life for guards and pauses |
| 3 Quoting: "slower disables the no-quote guard" | error | **rejected** | Its example raised the latency inside h but not inside the guard; both use `our_reaction_p95_s`. Checked: the guard fires for X >= 0.041, 0.026, 0.019 at 0.15, 0.25, 0.40 s, so slower fires earlier. True part: with c1 = 1.5 the guard rarely binds on BTC because h scales with the same X |
| 3 Quoting: skew h × q / q_max | error | **accept as improvement** | The plan's design rule is r = p - gamma q p(1 - p); the code ties gamma to h. Use a fixed gamma |
| 4 Spot propagation in logit | error | **fixed** | Confirmed: mid 0.90, model 0.995, z move -0.3: logit gave 0.796, z-space 0.837 (4c). Now Phi(Phi^-1(mid) + dz) in `strategy/live/fair.py` (live and sim share it) |
| 5 Exits use h in the holding value | error | **accept** | Same point as round 1; its BTC worked example checks (fires at q = 5 in a vol spike). Replace h / q_max with gamma_hold p(1 - p) (0.015 to 0.025). Low urgency at 1-contract size |
| 6 Cash netting | correct | **ok** | Its fee caveat is covered: K11's tolerance includes the rebate slack |
| 7 Stats: pairs cluster bootstrap with 3 to 15 windows under-covers | error | **accept** | Standard result. Use cluster t with G - 1 df or a wild cluster bootstrap with Webb weights below ~30 windows; treat G < 10 as descriptive. Our paper/live run intervals (3 to 15 windows) were too narrow |
| 7 Ratio estimator optimistic when busy windows are worse | error | **accept as caution** | Wait for 30+ windows before trusting ratio point estimates |
| 7 Kill rule error rates (~9 to 17% false stop, ~17% false continue at -1c) | improvement | **accept** | Hedge the 5 s markout or use a two-stage rule |
| 8 Pause calibration by marginal markout, vol-normalized thresholds | improvement | **accept (later)** | Needs ~300 to 400 simulated fills on tape |

Round 6 follow-up: the Student-t link was fitted and tested out of sample (`scripts/fit_t_link.py`):
no evidence it helps (0.00013 nats, interval crosses zero, nu ~13). The small-sample cluster-t
interval is in the run reports (`kpi.ratio_ci`). Skew and exits use gamma p(1 - p).

## Round 7 (our conclusion; asking for solutions)

Gemini agreed resting two-sided quotes at REST speed are structurally negative and proposed
slow, structural edges instead. Checked the same evening on recorded data
(`scripts/r7_w3_parity.py`, `scripts/r7_w3_parity_episodes.py`, `scripts/r7_rollover.py`).

| Idea | Gemini | Verdict | Evidence |
|---|---|---|---|
| A. 15m window and its third 5m window settle on the same closing average, so K15 < K5 means Up15 >= Up5 always | highest promise | **premise correct; edge tiny** | All 2,125 settled 15m/5m pairs (4 coins) have identical `settlementPrice`; 0 outcome violations. On ~4.5 h of W3 books per coin (Dec 6 to 7), net-positive strict inversions (bid of the dominated leg over ask of the dominant, rebated fees) appear in 2 to 5 of ~55 windows per coin, mostly 1 to 2c gross and under 1 s; only 8 episodes (one SOL window) last 1 s+ and stay positive at full fees, often with ~0 to 20 contracts. All with dK under 2 bp, i.e. near-identical contracts. Not a business at $10; a passive "price the thin leg off the deep leg" quote is the same latency race (an arber takes it when the deep leg moves first) |
| B. Rollover: the new book opens near 0.50 while K and the last 30 s say otherwise | high promise | **premise wrong** | 134 clean BTC 5m windows: venue mid at t = 1 s already tracks the model (corr 0.97, mean gap 1.9c, spread 2.8c at 1 s, 1.2c by 2 s) while 60%+ of windows open 4c+ from 0.50. Crossing when model beats the touch: +7.9, +3.4, +10.3, 0.0, -2.7c at 1/2/3/5/10 s, sd 50c, n 56 to 88: noise, no pattern |
| C. Last-60 s lock-in divergence | moderate | **already queued** | Same as round 1 item 5a (fit-blend on the abs(D_fix) > 2 bp subset); blend weight was 0 in band |
| D. Fee-free 1-contract orders at p <= 0.07 or >= 0.93; buy the decided side at 0.99 late | thin | **arithmetic right; small real trickle, tail risk unmeasured** | `ledger/fees.py` rounds half-even per order: 0.0695 x 0.99 x 0.01 x 1 = $0.0007 -> $0.00 (up to 7 contracts at 0.99). `scripts/r7_tail_taker.py`, 135 BTC 5m windows: in the last 30 s the model passes p > 0.996 with an ask at 0.99 (or a bid at 0.01) in 130 windows; buying there made +1.02c a contract, 0 losses. 0 of 130 bounds the loss rate only below ~2.3%, and break-even is 1%: calibrate the model's extreme tail on the ~4,000 settled windows (official 1 s series) before believing it. At most ~1c x 1 to 7 contracts x 288 windows a day. A taker strategy: needs the user's agreement (plan is maker-only) |
| E. Polymarket BTC 5m jumps lead the alt books | long shot | **dead** | `scripts/r7_btc_alt_lead.py`, ~1,600 BTC 5m jumps of 4c+ (mean 4.8c): alt 5m mids already show 45 to 67% of their 1 s move at t0 and 82 to 94% by +100 ms (Gemini's bar: under 40%). What is left after +100 ms is 0.2 to 0.4c, under fees |
| 1. Step 1 tick inside a spread that has been 3c+ for 3 s with a still mid | moderate | **one lead: XRP 5m; confirm on complete fills** | `scripts/r7_maker_postures.py` (queue 0, fill only on a print through our price or at it once someone sits behind us, 35 ms to live, 65 ms cancel, 15 s pause after a fill, out of the last 60 s; `reports/r7_postures_*.json`). Too rare on BTC and ETH (0 to 0.08 fills a window). XRP 5m on stream prints: 30 s markout +3.7c [+1.3, +6.0], 5 s +1.8c [+0.7, +2.8], settle +6.2c [-0.5, +13.0], 74 fills in 31 windows (0.44 a window); holds for 1.5 s and 5 s ages (+2.8c lower bounds +0.8 and +0.5). But 68 of 74 fills are Dec 7, the stream misses 45 to 85% of alt volume (likely the informed fills, which would also fill us), and it is one of ~24 variants tried. SOL 5m/15m and XRP 15m: around zero. On Time & Sales (Dec 6 only, 14 to 15 windows) everything is noise |
| 1. Gemini's mechanism: a fresh widening is toxic, an aged one is not | | **not supported** | Fresh (age 0) is about 0 on every product (BTC 5m 30 s +0.25c [-0.9, +1.4], 2.3 fills a window), not clearly negative; aged differs only on XRP 5m |
| 1. Join the touch 2 s after a fast maker reprices | long shot | **dead** | Queue ahead p50 140 (BTC 5m), 6 to 13 (alts); 30 s markouts -2.2 to +1.6c, none with a lower bound above 0 |
| 1. Quote early (t < 60 s) | wrong premise | **agree** | Its delta arithmetic checks (1.29 c/bp at T = 280 s ATM, 1.78 at T = 120 s, p = 0.25, at its 2 bp/sqrt(s)). Data: touch-maker 30 s markouts near the money by phase (`scripts/r7_window_phase.py`): BTC 5m early +1.0c vs mid-window +1.9c; ETH +1.9 vs +3.9; SOL +2.4 vs -0.2; XRP -0.4 vs +0.2. Early never beats mid by 2c except SOL (noisy) |
| 1. Quote late (last 60 s) two-sided | wrong | **agree** | We already stay out of the last 60 s |
| 1. Patient one-sided quoting on a slow edge (parity, rollover K, lock-in) | best maker posture | **no slow edge found to drive it** | A, B and C above |
| Bonus: in W1 the 15m and first 5m window share K, so the 15m price sits nearer 0.50 | weak | **holds; not tradable** | K equal in 100% of pairs; the 15m mid is further from 0.50 than the 5m mid beyond both half-spreads in 0.2 to 0.8% of half-second frames (`scripts/r7_w1_relation.py`). Model-dependent, not an arbitrage |
| Far from the touch (overshoot catching) | dead | **agree, tested** | Leadlag study (`docs/results/leadlag_fair_filter_20261207.md`): venue-only moves do not revert; our live maker fills had 30 s markout -3.3c mean (bids -6.8c, asks +0.6c, 68 fills) |
| Sec. 3: opportunistic event taker (no resting orders; fire on W3 inversions, rollover K, last-60 s lock-in, fee-free tails) | maker-only is the wrong frame | **only the tail leg survives** | W3 inversions are sub-second and need two legs (our ~65 ms per order, leg risk); rollover shows no edge; lock-in is the queued fit-blend subset; tails are row D. A taker-only design removes the stale-quote problem, which is right, but it needs a trigger with edge after fees, and D is the only candidate |
| Sec. 3: pair-arb hybrid (rest on the thin leg priced off the deep leg, hedge on fill) | | **same latency race** | When the deep leg moves first, a faster arber takes our stale thin-leg quote; the W3 data shows arbers already hold the pair within fees. It also needs dK < 5 bp, which is 13 to 21% of pairs |
| Sec. 5: RFQ quoting at 400 req/s on the Retail API | | **confirmed in the docs** | Approved rate-limits page: `POST /v1/rfqs/quotes` and quote delete 400 req/s, general limit 25 req/s (we self-limit to 4), RFQ/combo creation 1 req/s. RFQs are open to all Retail API keys since Oct 1. Combo fills carry no maker rebate. Unexplored: what RFQs arrive on crypto Up/Down (our one look at `/v1/rfqs/trades` showed combo instruments only). A real lead for a quote-on-request design, where the venue latency race matters less |
| Sec. 5: slower crypto markets (hourly/daily/weekly Above/Below and Price Range ladders) | | ~~listed in the docs as preprod; not seen in production~~ **in production (corrected Dec 7 late)** | Crypto FAQ (approved copy): ladders exist "in the preprod environment and roll out to production as announced". The first 1,600 active production markets hold only hand-listed yearly BTC ranges and one-touch markets (Dec 7). Watch the changelog (`pl check-docs`). Correction: a listing filtered with `categories=crypto` shows ~1,500 crypto markets in production, including 1h and 1d Up/Down for all four coins and hourly/daily/weekly Above/Below and Range ladders; the earlier scan only covered the first 1,600 markets of all categories |
| Sec. 5: institutional tier via FIX at "Tier 2, >= 0.075% volume share", six-tier ladder | | ~~partly wrong~~ **correct (corrected Dec 8)** | FIX sessions exist (Institutional API, changelog). The six tiers in the changelog are taker-rebate tiers by monthly taker volume ($250K+ for Tier 2), and maker rebates start at $10M a month; no 0.075% share rule appears in our copies of the docs. Correction: `trader-guide/rate-limits.md` does tie FIX to Tier 2 at a 0.075% trailing 30-day volume share (Tier 1 has no FIX); our earlier check read only the fees page and changelog |
| Sec. 2F: re-test alt making in week 1 of January, after the rebate ends | | **accept** | Takers pay 3.3x after Dec 31 (`taker_rebate_end`), so sniping a 1c stale quote stops paying and adverse selection on resting quotes should fall. Cheap to re-run the stream screen and posture replay on early-January books before any final stop |
| Polymarket International public book as a leading signal | high value | **user's call (terms), not run** | Its makers price from Binance, not in BRTI. CLAUDE.md keeps International read-only research data; using it as a live signal for US trading needs the user's read of its terms first |
| CME BTC/MBT history from Databento | best legal leader | **already queued** | Same as round 4; Gemini itself expects it not to clear our 65 ms cancel |
| IBIT/FBTC spot ETFs; options | low priority / skip | **agree** | |
| Fastest-exchange composite instead of the 7-exchange median | free fix | **already measured; does not help** | Crypto.com shows 55% of a venue jump at t0 but the best feed shows 22% at -100 ms (notes, Dec 7); no free feed beats our ~65 ms cancel |
| Rebate cliff Jan 1 (fees 3.3x) | | **correct** | `taker_rebate = 0.70` to 2027-01-01; 1 / 0.3 = 3.3 |
| Institutional/FIX tier thresholds (Tier 2 >= 0.075% volume share, 200 msg/s FIX, RFQ 400 req/s, six-tier ladder) | | **unverified** | Our docs confirm only that a direct-access tier exists (gRPC, `docs/mvp_live_us.md`). Treat the numbers as VERIFY |
| Stop resting two-sided quotes on 5m/15m crypto at Retail REST speed; move to slower markets or a faster tier | recommendation | **agrees with our evidence** | The decision is the user's |

Reading: none of the structural edges is big enough to change the conclusion for resting quotes. Three leads remain, all small: XRP 5m step-inside (below), the late fee-free 0.99 buy (needs tail calibration and a taker exception), and RFQ quoting (unexplored), plus a January re-test after the rebate ends. The one real
relation (5m/15m co-terminal settlement) is already arbitraged by faster participants to within
fees, apart from rare sub-second slips. The only open lead is the user's own narrow option in
Gemini's form: step inside a stale 3c+ spread on XRP 5m. It must hold on complete fills
(Time & Sales for Dec 7, published ~23:30 UTC, then each new day) before any paper run:
`uv run pl us-tns --day 2026-12-07` then
`uv run python scripts/r7_maker_postures.py --prints tns`. Pass: 30 s lower bound above
+0.3c with 0.5+ fills a window over 3+ days.

## Round 8 (upgrade plan: toxicity filters, prediction, quieter niches, RFQ)

Prompt: our facts, tested ideas and 20 sample live fills (`reports/live_fills_20261207.csv`,
all 73). Gemini's answer arrived cut off at the kill-criteria table. Checked against the fills,
our config and the docs (fees page in `data/live_us/docs_monitor.json`; RFQ pages fetched Dec 7).

| Claim | Verdict | Evidence |
|---|---|---|
| Two 17:35 bid fills carry half the bid loss | **understated** | The 17:35 window holds 23 of 68 maker fills and -285c, more than the whole -227c. Without it: 45 maker fills, 9 windows, 30 s +1.3c (bids -1.3c, asks +4.2c). Its bids at 0.77 to 0.80 lost 55 to 64c at 30 s yet settled +20 to +23c (a whipsaw). Live evidence for "structurally adverse" therefore rests mostly on one window; the tape studies (venue leads our feeds) stand on their own |
| Instant fills are the toxic ones | **confirmed** | Filled under 0.5 s after placing: -10.8c (n = 18) vs -0.7c (n = 50); without 17:35: -0.9c (13) vs +2.2c (32). Fits placing into a moving book |
| Fill at 5.75 s before close should have been blocked by the last-60 s guard | **wrong premise** | BTC has no 60 s rule: `late_zone_s = 15` with p in 0.2..0.8 (the 60 s rule is alt mode). Those fills were at p 0.85 and 0.93, allowed by design |
| Break-even: a toxicity filter needs ~89% recall 125 ms ahead; a directional passive quote needs 77 to 87% hit rate | **arithmetic right, inputs assumed** | Rechecked: q0 = 64%, 0.072 kept, recall 88.8%; 10/11.5 = 87.0%, 5/6.5 = 76.9%. g = +1.5c and L = -6c are its assumptions |
| Never rest deep on BTC 5m | **agree** | Same as the leadlag study and round 7 |
| RFQ: Retail 400 req/s, `SUBSCRIPTION_TYPE_RFQ` on the private WebSocket, 200 ms quote target, 3 s maker last look, 1 s to execution, ties to earlier `createdTime`, combos 2 to 50 legs or single instruments | **verified** | docs.polymarket.us `trader-guide/combos.md`, `api-reference/rfqs/overview.md`, `api-reference/websocket/private.md`, `api-reference/rate-limits.md`. Institutional RFQ limits are 400 to 2,000 req/s by tier (not 600 to 2,000). No penalty for declining in last look is documented; RFQ volume and categories are not documented |
| Combo maker fee 0.03 × C × p(1 - p), no maker rebate | **verified** | Fees page |
| 70% API taker rebate may be extended | **verified** | Fees page: "Runs through December 31, 2026. We intend to extend the program based on how it performs." |
| Simulator: complete Time & Sales, latency injection, two-bound queue model, calibrate on the live runs (fills within 0.8 to 1.2x, 30 s markout within 1.5c) | **accept** | `scripts/r7_maker_postures.py` already uses T&S, 35/65 ms and the pessimistic bound; the live calibration step is new and worth doing |
| Record RFQ events and some non-crypto books passively for 7 days | **accept, needs a build** | Read-only; the RFQ stream needs the keyed private WebSocket |
| Non-crypto markets P(+EV) 55 to 70% | **unsupported** | No data behind the number; measure spreads and markouts first |

## Round 9 (research brief: can a slow trader win on smarter math, statistics or ML?)

Prompt: `research_smarter_not_faster.md` (session scratchpad). The answer (`gemini_resp.md`) came
from an agent that read this workspace. Checked: 15 citations online (Dec 8) and its claims about
our data.

| Check | Verdict |
|---|---|
| Citations | 13 of 15 exist with the stated title. Errors: MPRA 126350 is by Whelan alone (not Bürgi, Deng and Whelan); Shi & Zhai's abstract has no "79% survives a 1 s delay" (it reports 3.5% weekly after costs); the "top 1% of makers = 84.1%" figure is not in Qin & Yang's abstract; Dai et al.'s 821 wallets / $8.2M / Binance nudges are not in their abstract. SSRN 6615739 and the Tsaknaki DOI were blocked (403), unverified. Cardozo & Rivero-Wildemauwe's longshot figures are in the abstract, but it notes the result changes with grouping (-6.3c equal-weighted) |
| Claims about our data | Correct where checked: 4,623 settled BTC 5m and 1,543 BTC 15m windows; blend fit -0.0027 nats for w by time left at 60 s or less and a 6.7 pp calibration error there; tail-taker +1.02c with 0 of 130 losses |
| Bottom line: passive two-sided making on 5m/15m crypto cannot be rescued by better fair value or LOB ML at our latency | **agrees with our evidence** (Budish et al., Yao & Ye on queue rationing, LOB ML failing under realistic spreads) |
| #1: calibrated selective taking in the $0.00-fee tails (p <= 0.07 or >= 0.93), last 60 s, Beta / Venn-Abers calibration, 65 ms fill replay | **accept as the next offline test**: needs no new data; it is a taker strategy, so it needs the user's agreement to depart from maker-only |
| #2: step inside stale wide spreads on alts | **already our lead**; needs 3+ more days of books |
| #3: minute-scale regime defense (BOCPD, L2 stress) on the live placement rule | **plausible, loss reduction only**, its own estimate -0.5 to +0.5c |
| #4 to #7: ladder relative value, RFQ with last look, HAR/diurnal on 1h/1d wings, seasoned-Asian pricing | **need new recording** (ladders, RFQ events) or already built (`model/discrete.py`) |
| "What does not work" table | **agrees** with our classifier and toxicity results |
