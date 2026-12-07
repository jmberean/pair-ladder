# Review request: an automated market maker on Polymarket US BTC 5-minute Up/Down markets

You are reviewing a small, live, automated market-making system. I can't share the code, so this
document describes the setup, the design, the research behind it and everything we have learned
from the first live runs. Please read it all, then give concrete, prioritised recommendations to
improve **profitability (edge per contract and fill quality), speed (reaction latency), and
robustness**. Also tell us what we are missing: blind spots, wrong assumptions, experiments we
should run, or reasons to stop.

Be specific and quantitative where you can. Say what you would change, why, how to test it, and
what result would tell us it worked. Where a recommendation depends on a fact we haven't given you,
say what you'd need to know. Challenge our assumptions. Being told something is a bad idea is
useful to us.

---

## 1. The market

- **Venue:** Polymarket US, the CFTC-regulated US exchange (not the international crypto venue).
  REST API with Ed25519-signed requests, a keyed markets WebSocket (book and trade frames) and a
  private WebSocket (our order executions, positions, balances). There's no FIX access and no
  cancel-on-disconnect on this API tier.
- **Product:** "BTC Up or Down" binary contracts. A new market opens every 5 minutes. Each window
  has a strike K. Up pays $1 if the closing value is at or above K, otherwise $0. Down is the
  complement. One order book per market. Buying Down at d is economically selling Up at 1 - d, and
  we treat everything in Up terms.
- **Settlement statistic:** both K and the closing value are a **rolling average of 60 one-second
  CF Benchmarks BRTI prints** (the 60 prints before the open, and the 60 before the close). We
  reproduce this exactly: our in-process BRTI proxy, built from the 7 constituent exchanges' public
  books, tracks the official series at about 0.3 bp standard deviation. Window outcomes reproduced
  100% (44 of 44). K is stamped by the venue (`priceToBeat`) and our own K matches it to within
  about 0.4 bp.
- **Tick size:** 1 cent; prices run from 0.01 to 0.99. Quantities can be fractional (min 0.01).
- **Fees:** makers pay 0. Takers pay `theta x p x (1 - p)` per contract (theta about 0.0695 on
  the API), rounded to the cent per order with banker's rounding. The venue rebates 70% of API
  taker fees until Dec 31, 2026.
- **Typical book:** 1-cent spreads at the touch most of the time, hundreds of contracts displayed
  at the touch, and frequent one-sided books near expiry or when the price is near 0 or 1. Another
  maker improves on any new best price within milliseconds (81 of our 82 quotes were improved on in
  one run).
- **Rate limit (measured, not documented):** Cloudflare returns 429 "Error 1015" at about 5.7
  requests/s sustained (about 345 in 60 s, about 100 in 10 s). The docs say 20 to 25 requests/s.
  We now cap ourselves at 4 requests/s, with 40% reserved for cancels.
- **Latency from our machine** (a laptop on home internet in the eastern US): order ack p50 about
  63 to 75 ms, p95 about 85 to 110 ms. Cancel ack p50 about 50 ms. WebSocket
  transact-to-receipt p99 about 80 to 90 ms.

## 2. The strategy (as designed and running)

**Maker only.** Post-only quotes, one level per side, at or behind the touch, normally 1 contract
per quote. The only taker orders are risk exits, and an operator "flatten".

**Fair value (`p_fair`):**
- Model: the exact discrete-grid probability that the 60-print closing average ends at or above K,
  given the current index nowcast, the prints already fixed inside the closing window, and
  volatility. Volatility comes from a 5-second HAR-RV model (1 m, 5 m, 30 m and 6 h components),
  which beat EWMA out of sample on QLIKE by more than 5%. The index nowcast is a calibrated
  3-state Kalman filter over the proxy; its residual sd is about 0.67 bp on research data and 0.8
  to 0.9 bp in-process live.
- Blend: `p_fair = logit-blend(p_model, venue mid)`. We fitted the blend weight on 4,006 settled
  windows. Inside the quoting band, the model added nothing out of sample, so **model_weight = 0:
  quotes centre on the venue mid**. The model still drives delta (price sensitivity per bp), the
  no-quote rules and risk.
- Spot-propagation: `p_fair` = venue mid shifted by the model's estimate of how much the spot
  (Coinbase BTC-USD) has moved since that book update, so we cancel first when spot moves before
  the book does.

**Quoter:**
- Half-spread `h = max(h_min, c0 + c1 x delta x sigma x sqrt(tau_gap) + c2 x toxicity)`, where
  h_min = 1 tick, c0 = 0.5c, c1 = 1.5, c2 = 0 (no toxicity signal has passed validation), and
  tau_gap = our reaction time (p95 0.15 s) minus competitors' (0.01 s), plus a 0.05 s floor.
- Reservation price `r = p_fair - (h / q_max) x q` (inventory skew; q_max = 10 contracts).
- `bid = min(floor(r - h), others' best bid + 1 tick, others' best ask - 1 tick)`. The ask mirrors
  it. So we improve the touch by a tick only when r allows, and never cross.
- A resting quote is kept (to hold queue position) unless fair has moved more than
  `theta x h` since it was placed (theta = 1.5), or it sits within h/2 of r on the wrong side.
  Since the live runs, we no longer cancel a quote just because someone improved on it
  (`chase_touch = false`). There is a 1.5 s per-side placement cooldown.
- **No-quote rules:** the first 3 s of a window; the last 5 s; the last 15 s if p is between 0.2
  and 0.8; a moneyness band (quote only when |mid - 0.5| is between 0.20 and 0.40, which our
  census found to be where the maker edge was); a delta/latency rule (no quote if the move in p
  within our reaction time could exceed h/2); one-sided books; stale feeds.
- Every quote is a **good-till-date order** about 10 s ahead (a dead-man switch), replaced 3 s
  before it lapses. We verified on the wire that the venue expires them by itself.

**Exit manager:** never looks at entry price. Holding is valued at `p_fair - (h / q_max) x q` per
contract. It exits as a taker when the touch, less the fee, less a 1c buffer, beats holding, but
only for positions of at least 5 contracts. Beyond q_max it force-exits. Otherwise it holds to
settlement and reduces through its passive quotes.

**Risk and kill switches:** a $10 worst-case loss guard counts every resting order as filled and
every position at its maximum loss. Every order goes through it. Other limits: a per-window
worst-case loss of $5, and a daily loss limit. The kill switches cover:
- stale feed or book (K1)
- nowcast residual over 2 bp (K3)
- a rule change in the market metadata (K4)
- a genuine order reject rate over 5% (K6)
- ack latency over 3x baseline, which widens quotes, and over 5x, which cancels (K7)
- low rate headroom: throttle, then cancel (K8)
- reconciliation mismatch, latched (K9)
- a busted fill (K10)
- an unexplained balance change, latched (K11)
- clock offset over 5 ms against NTP (K12)
- an event-loop stall (K13)
- daily loss (K14)
- a 4-sigma spot shock in 5 s, which cancels all
- macro event blackouts (CPI, NFP, FOMC)
- an average 5 s markout below -1c over 20 fills (15-minute pause)
- 6 losing windows in a row (1-hour pause)

**Reconciliation:** REST is the source of truth. The private WebSocket triggers immediate
reconciles, spaced at most once a second, except fills, failed cancels and unknown creates, which
go at once. Fills count only from `cumQuantity`. Each fill id is booked once. A position gap
books a "ghost" fill and freezes quoting (K9).

**Stack:** Python 3.12 asyncio on a MacBook. BRTI proxy computed in a worker thread. Parquet and
DuckDB for research; JSONL capture of every decision, order, fill, markout, shadow quote and raw
venue I/O. A local dashboard has STOP, PAUSE, CANCEL ALL and FLATTEN.

## 3. Research results before going live (priors, not proof)

- **Maker census (E2), Polymarket US, all makers, sides inferred:** in the target band, BTC 5m
  makers earned about **+0.26c per contract [+0.10, +0.42]** over 4,295 windows (Nov 22 to Dec 6),
  and BTC 15m about +0.13c [-0.13, +0.38]. Caveats: the public trade stream misses 32 to 43% of
  volume (likely direct-access fills), so sides are inferred. The tick rule is right on only 77% of
  fill groups and the quote rule on 95 to 99%. Measured on Dec 6, the tick rule *understates* true
  maker edge by about 1.1c. On the international venue (different oracle and fees, context only),
  makers as a group showed no edge at the low-fee regime, and the top 10 wallets took all of it.
- **Back-of-queue phantom maker (E3)**, replaying recorded books: +0.35c [-3.45, +3.44] per
  contract on BTC 5m, which is noise. With a 50-contract inventory cap, a passive touch-joiner
  shows decisive losses.
- **Backtest (Phase 3)**, event-driven, using the same strategy code: a naive touch-joiner loses
  at every latency. Our strategy flips round-trip capture positive, but on tiny volume (about 23
  contracts a window at research size, 1.8 a window at $10 size; quoting uptime about 12%) and
  with ±5 to ±14c confidence intervals over 16 windows. Restricting to the 0.20 to 0.40 band beat
  quoting near 50c by about 4.4c. Taker exits over-fired (23.7% of contracts against a 10% target)
  because a widened h meets a rebated fee of about 0.36c.
- **Toxicity signals (E7)** from Coinbase spot and perp flow and venue state: none cleared
  +0.10c per contract of out-of-sample markout improvement. Baseline 5 s markouts for all makers
  are about **-0.56 to -0.64c**, and 30 s markouts are positive (mean reversion).
- **Volatility regime:** BTC fell 27% from Dec 3 to Dec 5, with 5 s sigma reaching 2.7 to 3.6
  bp/sqrt(s), against 0.5 to 1.2 bp/sqrt(s) on calm days. Recent days are about 1.8 to 2.2
  bp/sqrt(s).

## 4. Live pilot so far (Dec 7, 2026; 4 short runs, $10 guard, 1-contract quotes)

**Totals:** 196 quotes placed, 12 fills, P&L **-$0.18**. 0 order rejects, 0 post-only rejects, 0
rate-limit 429s since the fixes. Ack p50 about 63 to 75 ms.

| Run | Minutes | Placed | Fills | Quoting uptime | Median quote life | Requests/s | P&L | Notes |
|---|---|---|---|---|---|---|---|---|
| 1 | 1.4 | 0 | 0 | 0% | - | - | $0.00 | startup expiry check misread a lagging status lookup |
| 2 | 3.6 | 82 | 0 | 14% | 0.33 s | 2.4 average, 5.7 peak minute | $0.00 | quote churn into Cloudflare 429s; stopped |
| 3 | 15 | 48 | 4 + 1 recovered | 9% | 2.5 s | 0.55 average, 2.4 peak | +$0.01 | K9 latched on a fill the app dropped |
| 4 | 7.6 | 66 | 7 incl. 1 flatten | 15% | 1.0 s | 1.1 average, 2.7 peak | -$0.19 | K11 latched on short-margin accounting |

**Fill-level observations:**
- **5-second markouts:** +3.0c on run 3's 4 fills, and **-4.6c on run 4's 6 fills**.
- In one falling window (run 4, 16:20) we bought at 69c and sold at 23c, then bought at 19c and
  sold at 14c, then went short at 21c and flattened at 1c. The window lost 31c in total. Each buy
  was filled just before the price fell further: classic adverse selection.
- A long held into the last seconds at 88c settled at $1 (+12c). Holding to settlement beat
  selling at the 99c bid minus the fee.
- Queue ahead of us at the quote: p50 about 430 to 470 contracts. Time to fill: p50 about 1.5 to
  1.9 s.
- Three of the run-3 fills were cancel races: they filled while our cancel was in flight.
- Paper trading (simulated fills on live books) gave 20 fills in 10 minutes, against 0 to 7 live
  at similar quoting. Paper fills are optimistic.

**Venue behaviours learned on the wire:**
- `GET /v1/order/{id}` lags the private feed. It returns 404 right after a create and right after
  a cancel, and read NEW 160 ms after the order had expired. The private WebSocket is timely (2 ms).
- The cancel-all endpoint's list of cancelled ids **includes an order that had filled 14 ms
  before the cancel landed**. We had trusted that list and dropped the fill.
- A short (BUY_SHORT at 0.21) **credits the sale price to `currentBalance` and books a $1.00
  `marginRequirement`**. Correct cash is `currentBalance - marginRequirement`.
- Short positions show as negative `netPositionDecimal`. Resting bids don't reduce the balance.
- The short-price convention is the Up price (we verified it with two post-only test orders).
- Good-till-date orders expire about 2 ms after their time.
- Cloudflare's limit is about 5 requests/s sustained (above).

**Operational issues seen:**
- K3 (nowcast residual over 2 bp) trips often, several times per run, costing quoting uptime.
- K7 (ack latency) may count our own rate-limiter queueing as venue latency: it read 253 ms p95
  while the venue answered in about 68 ms.
- The fair value is the venue mid (model_weight 0), so it moves about 1c whenever anyone pennies
  the touch. That drives requotes through the wrong-side-of-r rule even with theta = 1.5.
- The Mac clock drifts 5 to 7 ms against NTP, and K12's limit is 5 ms, so we step the clock before
  each run.
- Startup venue checks block the loop for about 6 to 8 s, which trips the watchdog once (harmless).
- Uptime is low (9 to 15%). Most non-quoting time is the moneyness band, one-sided books, K3, the
  late-zone rules and spot shocks.

## 5. Constraints (please respect these)

- **Only Polymarket US trades.** No other venue's API data may be used for trading decisions here.
  In particular, Kalshi's terms forbid using its API data for this.
- **Maker-only by design.** Taker orders are only for risk exits.
- **The $10 worst-case loss cap and 1-contract size stay** until the research gates pass: a
  positive Polymarket US census edge, a positive queue-aware backtest at p95 in every weekly block,
  then paper, then small live. Suggestions that need more size are welcome, but label them "after
  the gates".
- **No entry-price logic.** Inventory control is the reservation price, and exits compare
  risk-adjusted values.
- **One code path** for simulation, paper and live; only the execution gateway changes.
- **The window is the statistical unit** (one outcome per window): window-clustered errors,
  walk-forward validation, no pooling across rule regimes.
- **Python today.** A Rust hot path is planned only if internal p99 exceeds 5 ms. Hosting is
  currently a laptop; a colocated or cloud host near the venue is possible.

## 6. What I'd like from you

Please structure your answer as follows:

1. **The three to five changes most likely to improve net edge per contract,** ranked by expected
   impact over effort. For each: what to change, why it should help (mechanism), how to measure it
   (metric, sample size, decision rule) and the main risk.
2. **Adverse selection specifically.** Our fills look toxic in trends, and the market-wide 5 s
   markout is about -0.6c. How would you detect and avoid toxic fills at our latency? Should we
   quote wider, quote less, pull on order-flow or spot signals, skew differently, use a
   momentum-aware fair value, or avoid certain states (trend, time-to-close, distance from K)?
   What would you test first?
3. **Fair value.** Is centring on the venue mid right when the model adds no out-of-sample
   information in the band? How should we stop mid flicker from driving requotes (a
   microprice, a size-weighted mid, a robust filter, trade-based fair)? Should the model matter
   more near expiry, when the discrete 60-print average makes the outcome more predictable?
4. **Queue position and fill quality.** With about 450 contracts ahead at the touch and
   competitors who penny us in milliseconds, is one-tick improvement, joining or resting behind
   best? How should we think about queue value against adverse selection in a 5-minute binary?
5. **Speed.** Where is our latency budget best spent: hosting location, a Rust hot path,
   WebSocket handling, signing, or decision logic? What latency would we need to compete for the
   touch, and is competing for it even the right goal?
6. **Uptime and rules.** Which of our no-quote rules and kill switches (K3 at 2 bp, the moneyness
   band, the late zone, spot shocks) are likely costing more than they save? How would you tune
   them without overfitting?
7. **Exits and settlement.** Are hold-to-settlement and the exit thresholds sensible for a
   5-minute binary? When should we flatten as a taker, given fees and the rebate?
8. **Experiment design.** Given about 12 fills per hour at our size, how do we reach decisions in
   reasonable time? What should we log that we aren't logging? How do we use the shadow quotes
   (hypothetical ladders at 1 to 3 ticks), the recorded tape and paper trading to learn faster
   without fooling ourselves?
9. **Robustness.** What failure modes, given the venue quirks above, have we probably not thought
   of yet?
10. **Anything else,** including reasons this strategy might not be viable at any size, other
    product choices (the 15-minute markets, other assets), and what would make you stop.

Where you suggest formulas or parameter values, give the formula and a starting value, and say
how you would calibrate it from our data. Short pseudocode is welcome.
