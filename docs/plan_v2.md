# Pair Ladder v2 (revised): One-Contract Maker for Polymarket Crypto Up/Down

Automated maker for Polymarket crypto Up/Down markets, rebuilt after the Nov 30, 2026 adversarial review ("Pair Ladder v2 Adversarial Review.md"). Platform facts in this document were verified on Nov 30, 2026 unless marked VERIFY. Nothing here is validated yet, and every parameter is a starting guess to be set from Phase 1 data.

Status: design draft, Nov 30, 2026.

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
| BTC Up/Down tenors | Docs list 15m and 1h; 5m announced Oct 27 in news, but docs show 5m only "in preprod". VERIFY | 5m, 15m, others |
| Settlement index | CF Benchmarks BRTI: mean of the 60 one-second prints before the instant, rounded to 2 decimals, at open and at close | Chainlink BTC/USD 60 s TWAP data stream |
| Opening value (K) | Stamped a few seconds after the window opens | TWAP stream value at the window start (rules wording ambiguous; VERIFY) |
| Tie | Up | Up |
| Positions | One side per market; buying the other side closes your position | Up and Down tokens on one mirrored book; merge and redeem |
| Taker fee | Theta x C x p(1 - p); API Theta 0.0695; rounded to $0.01 per order (banker's rounding); 70% API taker rebate promo Nov 21 to Dec 31, 2026 | BTC 5m/15m 0.05 x C x p(1 - p); ETH and SOL 5m 0.01 |
| Maker fee and rebate | 0; rebates only from $10M qualifying maker volume | 0; 0% under $200k 30-day maker weighted volume |
| Rate limits | 25 requests/s shared (retail API); more on request or via the market maker program | 200/s sustained per order endpoint |
| Authentication | API keys after account verification; signed requests (Ed25519 per docs; VERIFY) | EIP-712 orders, L2 API credentials |
| Tick and minimum | 0.01; 0.01 contract | 0.01 (books); 5 shares |
| Post-only, self-trade prevention, cancel-on-disconnect | NOT FOUND in docs. VERIFY | Post-only yes; heartbeat cancel after 10 s (best effort) |
| Taker delay | NOT FOUND; orders not processed within 5 s are rejected, cancels unaffected | 150 ms (changelog) or 250 ms (lifecycle page); per-market flag |
| Matching engine location | NOT FOUND; measure | AWS eu-west-2 |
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
3. **Trading starts before the window.** International BTC 5m trades began a median 594 s before the window opened (Nov 29 to 30 sample); US docs say about 90 s (VERIFY). Before the opening average starts forming, fair value is 0.5.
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
| Polymarket US, API | 1.74c (0.52c net during the promo to Dec 31, 2026) | 0 |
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

Volumes are in contracts (near 50c, one contract is about $0.50 of notional). For scale: international BTC 5m taker flow is about 13M shares per day, and the reference account currently trades about 60k to 80k. US flow per window is unknown and is measured in Phase 1. Size the project to the measured flow, not to capital.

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

- **Feeds.** PM-US WebSocket (book snapshots and deltas, trades with aggressor side if available, our order and fill events); PM-US REST (instruments, K, book snapshots for resync); settlement index (BRTI real-time if licensed, else the proxy from B4); BRTI constituent exchanges (books and trades) for the nowcast; Binance and OKX perps as leading signals only; PM-Intl public books, trades and metadata for research.
- **Clock.** chrony against a stratum-1 source (PTP if the host offers it); alarm at 5 ms offset. Every event stores the source timestamp and the local receive timestamp.
- **Integrity.** Sequence numbers or snapshot hashes on every book; REST resync every 30 s and on any gap; no quoting on a market with an unresolved gap.
- **Staleness (state-dependent).** Spot: 200 ms when fewer than 120 s remain and p is between 0.2 and 0.8, else 500 ms. Index: 2 s. Venue book: 1 s. Any breach cancels that market's quotes.
- **Connections.** Planned reconnects well before any server-side connection lifetime (the international CLOB closes WebSockets after 24 hours; assume similar limits elsewhere), ping/pong, backoff with jitter, two independent market-data connections per venue.

### 7.2 Metadata and rule-change monitor

- For every new market: store the full instrument record (index, averaging rule, open and close times, tick, minimum size, fee parameters, K once stamped) and a hash of the rules text. Diff against the previous market of the same product. Any difference pauses the product until approved by hand.
- Daily: hash the venue's fee page, product FAQ/schema, rate-limit page and changelog; alert on change.
- The fee engine takes fee parameters from metadata (or the fee page) per fill. Daily check: fees charged equal fees computed, to the cent.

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
- **Rate budgeter.** Token bucket at the granted limit (25 req/s by default). Reserve 40% for cancels. Priority: cancels, risk exits, requotes, reconciliation. Example: one market, two sides, cancel plus new = 4 requests per requote; 3 requotes/s = 12 req/s; reconciliation 1 req/s; 12 req/s of headroom. Overlapping markets (current and next window) halve the requote rate. Modify-in-place halves the cost if supported.
- **Orders.** Cancel-first; idempotent client order IDs; retry only idempotent calls; after a timeout, query state before resending. Post-only if available, else client-side crossing checks against a book no older than 200 ms. Self-trade prevention as in 7.4.
- **Watchdog.** Local cancel-all on loop stall, lost market data or lost venue session; venue cancel-on-disconnect if offered (B3).
- **Venue modes.** Detect maintenance, halts and cancel-only states; never assume orders survive them.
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
| E2 | Is there maker edge where I would quote? | 30 days of every fill plus outcomes: PM-US product from our recordings; PM-Intl BTC 5m and 15m public data for context (`/v2/trades`, with `taker_only=false` for maker wallets) | Maker P&L per contract by time x moneyness x hour; window-clustered bootstrap; split by maker wallet rank (Intl) | Target buckets (p between 0.2 and 0.8, more than 15 s left). Stop: point estimate below 0.3c or 95% lower bound at or below 0. Go: point at least 0.5c and lower bound at least 0.2c. In between: extend 30 days, then stop unless Go. Also stop if the top 10 maker wallets take all positive edge and the rest lose, unless E4 puts us among the fastest |
| E3 | How often does a touch fill round-trip, and what do leftovers cost? | E2 data plus books | Phantom maker at the touch with a queue model | Expected round-trip capture minus leftover loss below 0.3c per contract: stop |
| E4 | How fast are we? | Test servers in 3+ regions | Spot print to server, model, signing, order and cancel acks, book lag; 10k samples each | Pick the best region. p95 total reaction above 300 ms everywhere: no late quoting near 50c; stop if E2 shows no edge outside that zone |
| E5 | Can we reproduce K and the close exactly, and nowcast the index? | 14 days of index prints plus constituent data | Recompute K and close for 2,000+ windows; fit the nowcast; measure residuals | Below 100% match after clarifying with the venue: stop. Residual sd above 1 bp at 1 s: no late quoting near 50c |
| E6 | Which volatility model? | 30 days of nowcast series | EWMA 1 s vs realized 5 to 10 s vs HAR or GJR with seasonality vs implied-vol prior; QLIKE on realized averaged-window variance | Adopt the winner if it beats EWMA by 5% or more |
| E7 | Do toxicity signals help? | E2 fills plus spot trade flow | Predict 5 s and to-settlement markouts from signed spot flow (1 to 5 s), venue trade imbalance, spread state | Keep a signal only if out-of-sample markout improves by 0.1c per contract or more |
| E8 | Quote before the window opens? | E2 "pre" bucket | As E2 | Only if the 30-day lower bound is above 0 |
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
| 5. Small live | E9, then maker-only BTC with q_max 50, 10 contracts per quote, at most $2k | 3,000+ windows | Net at least +0.2c per contract with 95% lower bound above -0.1c; live 5 s markout no more than 0.3c worse than paper; zero unreconciled positions; worst window under $25; kill-switch drills passed; E10 passed |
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
8. Live, after 3,000 windows: net edge per contract below 0 with lower bound below -0.1c, or live markouts more than 0.5c worse than the census.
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
| 6 | Is US trade data with aggressor side available for the census? | API docs, recordings | Phase 1 |
| 7 | How are resting orders collateralized on US? | Docs, support | Phase 0 |
| 8 | Ack and cancel latency by region; does the engine prioritize cancels? | E4 | Phase 1 |
| 9 | Can we get a higher rate limit, or join the market maker program, at our size? | Support | Phase 3 |
| 10 | Tax treatment and forms issued | Adviser | Phase 5 |
| 11 | How the census edge splits across maker wallets | E2 wallet split | Phase 1b |
| 12 | Status of New York's lawsuit | Monthly check | Ongoing |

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

- Polymarket US: fees docs.polymarket.us/fees; crypto FAQ and schema docs.polymarket.us/faqs/crypto-faqs, /trader-guide/crypto-schema; opposing sides /learn/trading/basics/opposing-sides; rate limits /api-reference/rate-limits; market maker program /incentives/market-maker.
- Polymarket International: fees docs.polymarket.com/trading/fees; November 2026 fee changes /programs/fee-and-rebate-changes-november-2026; maker rebates /programs/maker-rebates; changelog /changelog/predictions; order lifecycle /concepts/order-lifecycle; geoblock /developers/CLOB/geoblock; Gamma, CLOB and Data API v2 live data.
- New York Attorney General press release on Polymarket US, Sep 24, 2026 (ag.ny.gov).
- Review: "Pair Ladder v2 Adversarial Review.md" (full research log S1 to S40, census method and code).
