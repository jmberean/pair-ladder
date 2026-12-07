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
