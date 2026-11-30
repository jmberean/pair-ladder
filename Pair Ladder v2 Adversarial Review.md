# Adversarial Review: Pair Ladder v2 (Polymarket 5-minute crypto Up/Down)

Review date: November 30, 2026. Reviews the design draft "Pair Ladder v2" dated the same day.
Panel perspectives: quant researcher, microstructure practitioner, risk manager, production engineer.

How to read this: Sections 0a to 0c are the evidence (sources, claim checks, data I pulled). Section 1 is the verdict. Section 2 lists every issue by severity, then walks areas A to K question by question. Sections 3 to 8 are the formula audit, improvements, experiments, gates, kill criteria and open questions. Source numbers in brackets, like [S4], refer to the research log.

---

## 0a. Research log

**Tools available:** web search and page fetch (yes); Python 3 with numpy/scipy in a sandbox (yes, used for all Monte Carlo and arithmetic); live read-only access to Polymarket's public APIs (Gamma, CLOB, Data API v2) through a browser (yes; the sandbox shell itself could not reach Polymarket hosts). Not available: Chainlink Data Streams credentials, a Polymarket US account, or any ability to place orders. Nothing below involved trading.

**Date discipline:** every platform fact is dated. Polymarket changed fees, rebates, taker delays, settlement and data feeds at least a dozen times in 2026, so a fact older than the latest change is treated as possibly stale.

| # | Source (title + URL) | Tier | Publish / as-of date | Venue | What it supports |
|---|---|---|---|---|---|
| S1 | Polymarket docs, Trading Fees, docs.polymarket.com/trading/fees | 1 | Read Nov 30, 2026 (two cached variants seen: pre and post Nov 20) | International | Fee formula C x feeRate x p(1-p); old table (Crypto 0.07, rebate 20%); new table (BTC 5m/15m 0.05, other crypto 0.01); fees in USDC/pUSD; makers never charged |
| S2 | Polymarket docs, Fee and Rebate Changes November 2026, docs.polymarket.com/programs/fee-and-rebate-changes-november-2026 | 1 | Effective Nov 20, 2026 23:59 UTC | International | New coefficients; tiered maker rebates; taker rebate tiers |
| S3 | Polymarket docs, Maker Rebates Program, docs.polymarket.com/programs/maker-rebates | 1 | Read Nov 30, 2026 | International | Tiers: none under $200k 30-day maker weighted volume (0%), then 3/7/10/15%; wV = C x p(1-p); daily pUSD; $1 minimum |
| S4 | Polymarket docs, Predictions Changelog, docs.polymarket.com/changelog/predictions | 1 | Entries Jan 5 to Nov 30, 2026 | International | Fee history, post-only and heartbeats (Jan 6), rate limits (Apr 8, Jun 1), CLOB V2 and pUSD (Apr 28), TWAP (Aug 7, Aug 14), taker delay (Aug 17, Sep 4), PolyBolt and Chainlink key (Sep 15, Nov 16), Nov 20 fees |
| S5 | Polymarket docs, Place Orders, docs.polymarket.com/trading/place-orders | 1 | Read Nov 30, 2026 | International | GTC, GTD (min 3 min, expires 1 min early), FOK, FAK, post-only flag; min_order_size; batch 1 to 15 orders; `delayed` status |
| S6 | Polymarket docs, Order Lifecycle, docs.polymarket.com/concepts/order-lifecycle | 1 | Read Nov 30, 2026 | International | Taker delay described as 250 ms (conflicts with S4); trade statuses MATCHED, MINED, CONFIRMED, RETRYING, FAILED |
| S7 | Polymarket docs, Prices and Orderbook, docs.polymarket.com/concepts/prices-orderbook | 1 | Read Nov 30, 2026 | International | Complementary (mint/merge) matching; displayed price = midpoint unless spread > 10c |
| S8 | Polymarket docs, Matching Engine Restarts, docs.polymarket.com/trading/matching-engine | 1 | Read Nov 30, 2026 | International | Post-only mode for 2 minutes after restart; HTTP 425; cancel-only mode |
| S9 | Polymarket docs, Real-Time Data and Chainlink TWAP, docs.polymarket.com/market-data/realtime-data and /chainlink-twap | 1 | Read Nov 30, 2026 | International | PolyBolt endpoint; `price.crypto.twap` 60 s; Chainlink API key required; redistribution limits |
| S10 | Polymarket docs, Manage Positions, docs.polymarket.com/trading/positions/manage | 1 | Read Nov 30, 2026 | International | Split/merge/redeem into pUSD; relayer path "gasless"; no redemption deadline |
| S11 | Polymarket docs, Polymarket USD (pUSD), docs.polymarket.com/concepts/pusd | 1 | Read Nov 30, 2026 | International | Collateral is pUSD (USDC-backed wrapper); admin pause risk |
| S12 | Polymarket docs, Manage Orders / Send Heartbeat, docs.polymarket.com/trading/manage-orders | 1 | Read Nov 30, 2026 | International | Heartbeat: cancel-all if no heartbeat for 10 s, scan every 5 s, best effort |
| S13 | Polymarket docs, Geoblock, docs.polymarket.com/developers/CLOB/geoblock | 1 | Read Nov 30, 2026 | International | Primary servers AWS eu-west-2; closest non-restricted region eu-west-1; co-location after KYC/KYB |
| S14 | Polymarket Gamma API, live market JSON (btc-updown-5m-1796055300 and later; eth-, sol-, btc-15m-) | 1 | Pulled Nov 30, 2026 | International | Verbatim rules text; feeSchedule (BTC rate 0.05, ETH/SOL 0.01, rebateRate 0.2); cryptoMarketConfig twapLookbackSeconds 60; orderMinSize 5; resolutionMechanism "oracle"; fallbackResolutionType "none"; closedTime 21 s after window end |
| S15 | Polymarket CLOB API, /book and POST /books, live snapshots | 1 | Pulled Nov 30, 2026, 16:15 to 16:40 UTC | International | Unified book test; spreads; depth; tick 0.01 |
| S16 | Polymarket CLOB API, /clob-markets/{condition_id} | 1 | Pulled Nov 30, 2026 | International | `itode: true` (taker-delay flag), fee data r 0.05, min size 5 |
| S17 | Polymarket Data API v2 (/v2/trades, /v2/activity, /v2/user-pnl) | 2 | Pulled Nov 30, 2026 | International | 24 h trade census (288 BTC windows, 48 ETH windows); reference account history |
| S18 | Polymarket US docs, Fee Schedule, docs.polymarket.us/fees | 1 | Exchange-wide change effective Nov 25, 2026 | Polymarket US | Fee = Theta x C x p(1-p); API Theta 0.0695; maker rebate tiers start at $10M; $0.01 banker's rounding; API 70% taker rebate promo Nov 21 to Dec 31, 2026 |
| S19 | Polymarket US docs, Crypto FAQs and Crypto Schema, docs.polymarket.us/faqs/crypto-faqs and /trader-guide/crypto-schema | 1 | Read Nov 30, 2026 | Polymarket US | Settlement on CF Benchmarks BRTI, mean of 60 one-second prints before each instant; priceToBeat stamped a few seconds after open; 15m and 1h listed, 5m in enum "can appear in preprod"; tick 0.01; 25,000-contract accountability level |
| S20 | Polymarket US docs, Opposing Sides, docs.polymarket.us/learn/trading/basics/opposing-sides | 1 | Read Nov 30, 2026 | Polymarket US | Only one side can be held; buying the other side cashes out |
| S21 | Polymarket US docs, API Rate Limits, docs.polymarket.us/api-reference/rate-limits | 1 | Read Nov 30, 2026 | Polymarket US | 25 requests/s general; 5 s processing stopgap; email for higher limits |
| S22 | Polymarket Transparency page, polymarket.com/es/transparency | 1 | Read Nov 30, 2026 | Both | US traders prohibited on the international platform |
| S23 | NY Attorney General press release, ag.ny.gov (Sep 24, 2026) | 1 | Sep 24, 2026 | Polymarket US | NY lawsuit against QCX LLC d/b/a Polymarket US |
| S24 | Chainlink docs, Report Schema v2 (TWAP), docs.chain.link/data-streams/reference/report-schema-v2 | 1 | Read Nov 30, 2026 | Oracle | TWAP report fields; price is a time-weighted average over the window; sampling method not stated |
| S25 | Dai, Jia, Yu, "Settlement Manipulation in Prediction Markets", arXiv 2606.31675 (SSRN 7028398) | 3 | v1 Jun 30, 2026; later revision | International | Final-seconds spot manipulation in BTC 5m; absent in 15m; stopped after 60 s averaging |
| S26 | Shen et al., "The Ghosts of Polymarket: When Off-Chain Matches Meet On-Chain Reverts", arXiv 2606.16852 | 3 | v2 Oct 10, 2026 | International | 2.04M reverted matchOrders; matched trades voided before settlement; partially mitigated |
| S27 | Feil and Nendel, "Optimal Market Making in Prediction Markets", arXiv 2607.17991 | 3 | Jul 2026 | General | Stochastic control for binary-settling market making |
| S28 | Dalen, "Toward Black Scholes for Prediction Markets", arXiv 2510.15205 | 3 | Rev. Apr 2026 | General | Avellaneda-Stoikov quoting in logit units |
| S29 | Gueant, Lehalle, Fernandez-Tapia, "Dealing with the Inventory Risk", arXiv 1105.3115 (MAFE 2013); Avellaneda and Stoikov, Quant. Finance 8(3), 2008 | 3 | 2008, 2013 | General | Reservation price and spread under inventory risk |
| S30 | Moallemi and Yuan, "A Model for Queue Position Valuation in a Limit Order Book" | 3 | 2016 | General | Queue value is of the same order as the spread in large-tick markets |
| S31 | "Fill probabilities and post-fill returns" (adverse selection of maker orders), arXiv 2502.18625 | 3 | 2025 | General | Negative correlation between fill probability and post-fill return |
| S32 | Dune blog, "Polymarket fast markets" (F. Armani), dune.com/blog/polymarket-fast-markets | 2 | Apr 14, 2026 (data to Mar 30) | International | Automated addresses 55% of 5m taker volume; spring volumes |
| S33 | CryptoSlate (TWAP reform), KuCoin news, Coinpaprika and CryptoBriefing (Chainlink TWAP feeds, from $150/month) | 4 | Jul 31 to Aug 2026 | International / oracle | Opening and closing values both moved to TWAP; feed launch Jul 31; pricing |
| S34 | The Block, Cointelegraph (taker fees on 15m crypto) | 4 | Jan 6, 2026 | International | Start of taker fees |
| S35 | Protos (500 ms taker delay removed), Covers/aggregator (250 ms lock from Jun 5) | 4 | Feb 20, 2026; Jun 3, 2026 | International | Taker delay history before Aug |
| S36 | Casino.org, SCCG, CryptoBriefing syndication (Polymarket US 5m launch) | 4 | Oct 27 to 30, 2026 | Polymarket US | 5m BTC, ETH, SOL, XRP launch announced; one claims Chainlink 60 s TWAP |
| S37 | CryptoSlate, Polymarket US review | 4 | 2026 (read Nov 30) | Both | US residents cannot use polymarket.com; NY suit pending |
| S38 | ABA Tax Times 2026; KPMG 2026 event-contract reporting; Withum; Thomson Reuters | 4 | 2026 | US tax | Tax treatment unsettled (gambling vs capital vs Section 1256) |
| S39 | Bloomberg Law, Cointelegraph, Forklog coverage of S25 | 4 | Jul 15 to 16, 2026 | International | Headline numbers of S25 (secondary) |
| S40 | dev.to posts, VPS vendor blogs (latency, "price to beat has no API") | 5 | 2026 | International | Hypotheses only, never used as evidence |

Not used as evidence: the viral post about the reference account, its dashboard image, and anything from vendors of bots, VPS, courses or signals.

---

## 0b. Claims register

Status key: VERIFIED, PARTIALLY VERIFIED, CONTRADICTED, CONFLICTING, UNVERIFIED, OUTDATED.

| # | Claim | Plan says | Verified finding | Status | Sources | Impact on design if wrong |
|---|---|---|---|---|---|---|
| 1 | Product | Rolling 5-minute BTC Up/Down windows | Slug `btc-updown-5m-<unix start>`, 288 windows/day; markets created about 24 h ahead; trading starts long before the window (median first trade 594 s before start) | VERIFIED | S14, S17 | Pre-window trading needs a K-forming model (issue 19) |
| 2 | Payout | $1 winner, $0 loser | Winners redeem 1 pUSD each, no deadline | VERIFIED (collateral wording OUTDATED: pUSD since Apr 28, 2026) | S10, S11, S4 | Low; code must handle pUSD, not USDC.e |
| 3 | Settlement source and window | Chainlink BTC/USD 60 s TWAP | Live metadata: `twapLookbackSeconds: 60`, source btc-usd-twap-60s-streams; same for ETH, SOL 5m and BTC 15m | VERIFIED | S14 | Model target L = 60 s is right |
| 4 | Tie rule | Up if close >= open | Rules: "greater than or equal to the price at the beginning of that range" | VERIFIED | S14 | None |
| 5 | Definition of open and close | Close = 60 s TWAP; open = "price to beat" | Rules text says Up if "the TWAP ... of the time range specified in the title" is >= "the price at the beginning of that range". Secondary source says both open and close moved to the TWAP feed. Exact sampling instants not published | PARTIALLY VERIFIED | S14, S33 | If K or close are defined differently than assumed, every probability is biased; must be checked against Chainlink data for 200+ windows (experiment 5) |
| 6 | Switch date | Snapshot to TWAP on Aug 7, 2026 | Aug 7, 2026 00:00 UTC with a 30 s lookback for 5m; 5m moved to 60 s on Aug 14, 2026 | PARTIALLY VERIFIED (incomplete) | S4 | Backtests must segment Aug 7 to 14 (30 s) and after Aug 14 (60 s) |
| 7 | Taker fee | C x 0.05 x p(1-p) on BTC 5m/15m | True since Nov 20, 2026 23:59 UTC. Was 0.07 from Mar 30 to Nov 20, and a different curve (peak 1.56% of notional) before Mar 30. ETH and SOL 5m are 0.01. One docs fee page still shows the old table | VERIFIED for BTC now; CONTRADICTED for ETH; history OUTDATED | S1, S2, S4, S14 | ETH economics and any pre-Nov 20 backtest are wrong if 0.05 is hard-coded |
| 8 | Maker fee and rebates | Maker fee 0; taker fees fund a daily, tiered program | Maker fee 0. Rebate = tier % of taker fee your fills generate: 0% under $200k 30-day maker weighted volume (wV = C x p(1-p)), then 3, 7, 10, 15%. Market metadata still shows rebateRate 0.2 | VERIFIED (0% for a new account); market field CONFLICTING | S2, S3, S14 | Plan's "6c + rebates" overstates; rebates are about 0 to 0.19c/share (issue 3) |
| 9 | Merge | Sets merge to $1 USDC before settlement | Merge 1 Yes + 1 No into 1 pUSD supported via SDK, relayer ("gasless") or contract; doc does not explicitly say "before resolution"; cost not stated | PARTIALLY VERIFIED | S10 | Low; merging is unnecessary in v1 (issue 27) |
| 10 | Tick size | Usually $0.01, finer near extremes | Live books report tick 0.01, including at mids of 0.015; Gamma reports min tick 0.001 on some BTC 5m markets; docs say ticks change via `tick_size_change` events | PARTIALLY VERIFIED | S5, S14, S15 | Read tick from the book and events, not metadata |
| 11 | Post-only | Open question | Exists on the international venue since Jan 6, 2026 (flag on GTC/GTD; rejected if it would match) | VERIFIED | S4, S5 | None; on Polymarket US: NOT FOUND |
| 12 | Polymarket US 5m markets | Listed | News says launched Oct 27, 2026; US docs list 15m and 1h, with 5m only "in preprod ahead of listing" | CONFLICTING | S19, S36 | If not live on US, the plan has no legal venue for 5m (issue 1) |
| 13 | Exchanges lead the oracle | "Usually lead by a short delay" | No primary data on Chainlink aggregation latency or lead-lag | UNVERIFIED | none | Lead-adjustment could be wrong-signed; measure (experiment 5) |
| 14 | Bot share | Majority of volume | 55% of 5m taker volume from automated addresses, Feb 15 to Mar 15, 2026; makers not measured | PARTIALLY VERIFIED (dated) | S32 | Competition likely higher now |
| 15 | Rule changes in 2026 | Taker fees in January, TWAP in August | At least 12 relevant changes: fees (Jan 5, Feb 12, Mar 6, Mar 30, Nov 20), taker delay (Feb 18, Jun 5, Aug 17, Sep 4), TWAP (Aug 7, Aug 14), CLOB V2 and pUSD (Apr 28), Chainlink key for PolyBolt and RTDS shutdown (Nov 30) | PARTIALLY VERIFIED (understated) | S4, S35 | Weekly re-checks are too slow (issue 12) |
| 16 | Purpose of fees | "Introduced specifically to kill latency arbitrage" | Official purpose: fund maker rebates and liquidity. Anti-arbitrage effect is commentary | PARTIALLY VERIFIED | S1, S34 | Low |
| 17 | Reference account | Profitable "Quant Pair Ladder" bot | Lifetime trade P&L +$660.7k is gross of fees; fees -$479.7k, taker rebates +$209.9k, maker rebates +$34.9k, rewards +$2.5k; net +$428.2k on $21.8M USDC volume (45.2M is shares). Active since Jun 11, 2026. Now 91% maker fills; net P&L fell from $5.6k/day (Aug 17 to Sep 4) to $0.6k to $0.9k/day in November | PARTIALLY VERIFIED; profile figure misleading | S17 | Edge is shrinking and was largely taker-driven (section 0c) |
| 18 | Every trade is a taxable event | Stated as fact | Federal treatment of event contracts is unsettled (gambling, capital asset, or Section 1256) | UNVERIFIED | S38 | Record-keeping must support any treatment |
| 19 | Official client, signed orders | Yes | CLOB V2 since Apr 28, 2026 (V1-signed orders unsupported; fees set at match time) | VERIFIED | S4 | Use V2 SDK only |
| R1 | Venue access for a NY resident | Phase 0 question | International platform prohibits US persons (2022 CFTC settlement; ToS). Polymarket US is available in NY but NY sued it on Sep 24, 2026 (pending) | VERIFIED | S22, S23, S37 | Critical (issue 1) |
| R2 | Polymarket US contract terms | Assumed same | Different: BRTI index (not Chainlink), 60 one-second prints averaged at open and close, priceToBeat stamped a few seconds after open, tick 0.01, positions net (no sets), fees Theta 0.0695 for API takers, maker rebates only from $10M volume, 25 req/s | VERIFIED (docs) / CONFLICTING with news on index | S18 to S21, S36 | Near-total redesign for that venue |
| R3 | Oracle data access | "Track it continuously" | Chainlink subscriptions (incl. TWAP) on PolyBolt need a Chainlink API key from Nov 30, 2026; RTDS price feeds shut down Nov 30, 2026; Data Streams pricing reported from $150/month for select feeds | VERIFIED (cost Tier 4) | S4, S9, S33 | New cost and licensing constraint; key handling rules |
| R4 | Chainlink TWAP method | Not stated | Report carries a TWAP price over the window; sampling grid, input (mid vs benchmark), node aggregation and update rate not published; Polymarket snapshot examples show 1 s spacing | UNVERIFIED (NOT FOUND) | S9, S24 | Last-10-second probabilities uncertain (issue 20) |
| R5 | Oracle failure handling | Not stated | Rules silent. Metadata: resolutionMechanism "oracle", fallbackResolutionType "none". One observed market resolved 21 s after close | NOT FOUND | S14 | Unknown tail risk; ask Polymarket in writing |
| R6 | Order types, sizes | Partly open | GTC, GTD (expiry at least 3 min out, effective 1 min early), FOK, FAK, post-only; min order 5 shares; batch of up to 15 | VERIFIED | S5, S14 | GTD cannot expire inside a 5-minute window; use cancels plus heartbeat |
| R7 | Rate limits | "Respect rate limits" | POST and DELETE /order: 120,000 per 10 min (200/s sustained); POST and DELETE /orders: 2,000 per 10 s; US Retail API 25 req/s total | VERIFIED | S4, S21 | US limit binds a cancel/replace quoter (issue 26) |
| R8 | Taker delay | Not mentioned | Crypto up/down markets hold marketable orders before matching: 250 ms per lifecycle doc; changelog says 250 to 50 ms on Aug 17 and 50 to 150 ms on Sep 4; market flag `itode: true`. 500 ms delay was removed Feb 18 | CONFLICTING (250 vs 150 ms) | S4, S6, S16, S35 | The single most important maker-protection mechanism is absent from the design (issue 4) |
| R9 | Settlement failures | Not mentioned | Trades can go MATCHED to FAILED; 2.04M reverted matchOrders documented; partially mitigated | VERIFIED | S6, S26 | Inventory must be provisional until CONFIRMED (issue 13) |
| R10 | Cancel on disconnect | Not mentioned | Heartbeat API: orders cancelled after 10 s without heartbeat, scan every 5 s, best effort | VERIFIED | S12 | Use it, but it is a 10 to 15 s backstop, not protection |
| R11 | Engine location | "Test several regions" | AWS eu-west-2 primary; eu-west-1 closest non-restricted; co-location in eu-west-2 after KYC/KYB | VERIFIED | S13 | Hosting decision is made for you |
| R12 | Stanford/SMU study | Not covered | Final-seconds spot order flow spikes and reversals around BTC 5m settlement; manipulation largely absent in 15m; disappeared after the 60 s averaging change | VERIFIED (Tier 3) | S25 | Residual manipulation risk now mostly in the averaging window |
| R13 | Live market activity | Not measured | BTC 5m: $6.56M taker notional per day, $22.8k per window (median $21.9k), 1,496 taker trades per window; ETH 5m about $2.5k per window | VERIFIED (own measurement, 1 day) | S17 | Capacity is small (issue 3) |
| R14 | "Pairs under $1" | Core opportunity | The Up and Down books are one book: Down asks mirror Up bids level for level; best Up ask + best Down ask = 1 + spread (1.01 to 1.05 observed) | CONTRADICTED as an instantaneous opportunity | S7, S15 | Core thesis reframed (issue 2) |

---

## 0c. Market data findings

All pulls were read-only, from Polymarket's public APIs on Nov 30, 2026. Code is in the appendix.

### 1. The Up and Down books are one book

Method: eight simultaneous snapshots of both tokens (one POST /books call each, identical server timestamps) for the BTC 5m window starting 16:30 UTC, taken 210 to 215 s into the window.

| Check | Result |
|---|---|
| Top 10 Up bid levels equal top 10 Down ask levels at 1 - price, same size | 20 of 20 levels matched in 7 snapshots; 19 of 20 in the one where the two books were 6 ms apart |
| Best Up ask + best Down ask | 1.01 to 1.05, always exactly 1 + the Up spread |

Consequence: a taker can never buy 1 Up + 1 Down below $1 at the same moment. Any "pair under $1" is two trades at different times: you buy a leg, the price moves your way, you exit. That is a round trip on one contract, not an arbitrage.

### 2. Spreads, depth, and how fast fair value moves

Method: polled each book about once per second for two windows per asset (16:30 to 16:40 UTC).

| Metric | BTC 5m | ETH 5m |
|---|---|---|
| Snapshots | 106 | 117 |
| Spread = 1 tick (1c) | 63% | 79% |
| Spread = 2c | 21% | 16% |
| Spread >= 3c | 16% | 4% |
| Top-of-book size, mid between 0.20 and 0.80 (median, bid / ask) | 128 / 76 shares | 48 / 50 shares |
| Depth within 2.5c of best (median, bid / ask) | 634 / 867 shares | 282 / 271 shares |
| Tick reported by the book | 0.01 | 0.01 |

Price path from the eight paired snapshots (Up best bid / best ask, about 85 s before close): 0.55/0.57, 0.43/0.44, 0.50/0.55, 0.48/0.49, 0.48/0.50, 0.54/0.56, 0.45/0.48, 0.45/0.46. That is moves of up to 12c between snapshots less than a second apart. A maker quoting fair +/- 1.5c is inside one second of normal noise.

### 3. Who makes money in BTC 5m: a full-day trade census

Method: every taker fill (Data API v2 `/v2/trades`, taker-only by default; verified by comparing with `taker_only=false`, which returned 2.6 times as many records) for 288 consecutive BTC 5m windows, window starts Nov 29 16:25 UTC to Nov 30 16:20 UTC, each joined to its resolved outcome. Every fill has a taker and a maker, so maker gross P&L to resolution = minus taker gross P&L to resolution. Fees estimated as 0.05 x size x p(1-p) per taker fill.

| Total | Value |
|---|---|
| Taker notional | $6.56M per day; $22,761 per window (P10 $15.8k, median $21.9k, P90 $30.5k) |
| Taker fills | 430,792 (1,496 per window) |
| Up won | 141 of 288 |
| Aggregate maker gross P&L at resolution | +$57,314 per day = +0.43c per share traded (+0.87% of notional) |
| Statistical strength | Per-window $199 mean, $2,182 sd, t = 1.55; per-share basis t = 2.62 |
| Estimated taker fees | $89,000 per day (0.67c per share) |

Maker edge by time in window (cents per share, positive = makers won; t uses window-level totals):

| Bucket | Shares | Maker c/share | t |
|---|---|---|---|
| Before window start | 0.84M | -0.03 | -0.02 |
| 0 to 60 s | 2.64M | +0.94 | 0.88 |
| 60 to 120 s | 1.99M | +0.11 | 0.20 |
| 120 to 180 s | 2.21M | -0.17 | -0.35 |
| 180 to 240 s | 2.74M | +0.43 | 1.49 |
| 240 to 270 s | 1.52M | +0.89 | 2.51 |
| 270 to 300 s | 0.99M | +0.86 | 1.22 |
| After close | 0.28M | +0.23 | 4.97 |

Maker edge by distance from 50c (|p - 0.5|):

| Bucket | Shares | Maker c/share | t |
|---|---|---|---|
| Under 0.10 (near the money) | 2.89M | +0.19 | 0.21 |
| 0.10 to 0.20 | 1.94M | +1.01 | 1.18 |
| 0.20 to 0.30 | 1.56M | +0.79 | 1.11 |
| 0.30 to 0.40 | 1.55M | +0.77 | 1.65 |
| 0.40 and over (near 0 or 1) | 5.25M | +0.15 | 0.93 |

By time of day (UTC): 00 to 06 +0.91c, 06 to 12 -0.91c, 12 to 18 +1.39c, 18 to 24 +0.36c per share.

ETH 5m (48 windows, one every 30 minutes over the same day): $2,467 taker notional per window; makers lost $1,445 in total (t = -0.67, noise).

Reading: on this day, liquidity providers as a group earned a thin positive edge, about 0.4c per share before rebates, and roughly zero near 50c, where most of a symmetric quoter's fills would land. This is one day and mixes fast and slow makers. A new, slower maker should expect less than the average. Spring 2026 volume was far higher: Dune measured about $2.3B of 5-minute volume from Feb 15 to Mar 30 across assets, with BTC about 77% of fast-market turnover [S32]. Today's BTC 5m flow of $6.6M per day is roughly a sixth of that rate (the two measures are not identical, so treat the ratio as approximate).

### 4. The reference account (x-MoneyForWhiskas)

Proxy wallet 0x3048d65321be3497164cdfc2996f94f98a2e7537, found through Gamma public search. Lifetime data from `/v2/user-pnl` (daily cumulative series, Jun 11 to Nov 30, 2026):

| Component | Amount |
|---|---|
| Trade P&L (this is the "+$660.6K PnL" on the profile) | +$660,668 |
| Taker fees paid | -$479,692 |
| Taker rebates | +$209,906 |
| Maker rebates | +$34,853 |
| Rewards | +$2,450 |
| Net economic P&L | +$428,185 |
| USDC volume (profile "45.2M" is shares) | $21.8M |
| Trades | 1,719,369 |
| Daily net P&L | mean $2,475, sd $2,191, 14 losing days of 173, worst -$1,625 |

Net P&L by rule regime:

| Period | Regime | Net P&L/day | USDC volume/day | Fees as % of volume | Net margin (bps of volume) |
|---|---|---|---|---|---|
| Jun 11 to Jul 1 | Snapshot settlement, crypto fee 0.07 | $753 | $37.8k | 2.09% | 199 |
| Jul 1 to Aug 7 | Same | $2,414 | $107.2k | 2.29% | 225 |
| Aug 7 to Aug 14 | 30 s TWAP | $2,711 | $136.4k | 2.10% | 199 |
| Aug 14 to Aug 17 | 60 s TWAP, 250 ms taker delay | $871 | $95.0k | 2.12% | 92 |
| Aug 17 to Sep 4 | Taker delay 50 ms | $5,649 | $242.7k | 2.22% | 233 |
| Sep 4 to Oct 1 | Taker delay 150 ms | $3,793 | $238.7k | 2.34% | 159 |
| Oct 1 to Nov 1 | Same | $2,464 | $121.3k | 2.32% | 203 |
| Nov 1 to Nov 20 | Same | $638 | $45.6k | 0.98% | 140 |
| Nov 20 to Nov 30 | BTC fee 0.05, tiered rebates | $932 | $40.0k | 0.87% | 233 |

Behavior over the last 31 hours (5,936 fills, all in BTC 5m, 373 markets): 91% of fills (78% of notional) were maker fills; it never sold a share; no merges, only redemptions (344 in 15.8 hours); median 200 shares bought per market; pair cost (VWAP Up + VWAP Down) median 0.943 (P10 0.761, P90 1.129), below $1 in 68% of markets; 69% of bought shares ended paired; median 61 unpaired shares per market.

Profit split over the 24 hours that overlap the census (285 markets):

| Component | P&L |
|---|---|
| Paired shares (the "locked" margin) | +$1,120 |
| Unpaired leftovers | -$534 |
| Total before fees | +$586 |
| Unpaired leftovers that lost / won | 12,647 / 7,805 shares (62% lost) |
| Maker fills | +0.43c per share (same as the market-wide maker average) |
| Taker fills | +3.06c per share |

What this shows: (1) the headline profile number is gross of $480k in fees, and half of the net came from taker rebates; (2) it made most of its money as a selective taker, not as a maker; (3) its daily profit has fallen by about 85% from the late-August peak, mainly through lost volume, and the shift to maker quoting coincides with the decline; (4) the "pair ladder" mechanism works exactly as the unified-book view predicts: completed pairs show a locked margin, and the leftovers are the legs the market moved against, which lose almost half of what the pairs made.

What it does not show: the account's code, intent, or whether it is one bot. Correlation of P&L with rule changes is suggestive, not causal.

---

## 1. Executive verdict

The core thesis, buy complete sets below $1 and lock in profit, does not survive contact with the venue: Polymarket runs the Up and Down tokens as one mirrored order book, so a set costs 1 + spread at any instant, and every "pair" is really a round trip on one contract whose profit is the spread captured minus the adverse move on the legs that do not pair. The real question is whether a maker can capture more spread than it loses to informed flow; on the one day I measured, all makers together earned about 0.4c per share in BTC 5m, near zero around 50c, on about $6.6M of daily taker flow, and maker rebates are 0% for a new account under the November 20 tiers. The three most serious problems are: (1) venue and legal fit, because John is a New York resident and the design targets the international platform that prohibits US persons, while the legal venue (Polymarket US) settles on a different index, nets positions, charges different fees, and is being sued by New York; (2) the economic premise, which assumes 3 to 6c per set and ignores adverse selection, the taker delay, and the size of the market; (3) the fair value model anchoring on an exchange composite rather than the oracle, with cancel triggers and kill thresholds that are roughly 15 to 50 times too coarse for an instrument whose fair value moves 3 to 35c per basis point of BTC. The reference account confirms the decay: its net profit is $0.6k to $0.9k per day now, down from $5.6k, and most of its history was selective taking plus taker rebates. I would approve Phase 1 (data recording) only with changes: first settle the venue, then record the legal venue's data plus the oracle, and run the public-data maker census for 30 days before writing any quoting code. If the census shows near-zero maker edge in the buckets this design would quote, stop there.

---

## 2. Issue register

Sorted by severity. "Est. impact" is per the evidence in sections 0c and 3; where it is a judgment, it says so.

| # | Severity | Area / Section | Issue | Why it matters (mechanism + example) | Est. impact | Fix | Confidence |
|---|---|---|---|---|---|---|---|
| 1 | Critical | I; Phase 0; 6.7, 6.8, 11 | The design targets the international venue, which prohibits US persons. The legal venue for a NY resident (Polymarket US) is a different product | International ToS bars US persons [S22]; VPN use risks account closure. Polymarket US: BRTI settlement (60 one-second prints) not Chainlink [S19]; positions net, so no complete sets or merges [S20]; API taker fee Theta 0.0695 [S18]; maker rebates start at $10M volume; 25 req/s [S21]; 5m listing unconfirmed in docs; NY lawsuit pending [S23] | Plan cannot run legally as written; US redesign touches 6.1, 6.2, 6.4, 6.7, 6.8, 11 | Make venue the first gate. If Polymarket US: re-spec around BRTI, netting, US fees, US API; confirm 5m listing via API; get written confirmation of API use for market making | High |
| 2 | Critical | 3.3, 4, 6.3, 6.4 | "Complete sets below $1" are not an arbitrage. Up and Down share one mirrored book | Measured: Down asks mirror Up bids level for level; best asks sum to 1 + spread [S15]. A pair needs two fills at different times, so its "locked" margin is a round-trip profit. Legs that do not pair are the ones the market moved against: reference account, last 24 h: paired +$1,120, unpaired -$534, unpaired legs lost 62% of the time | Rows 1 and 4 of the 3.3 table cannot happen; realized "pair margin" is roughly halved by leftovers | Reframe as one-contract market making: quote bid and ask on Up (the Down bid is the Up ask). Report spread captured on round trips and inventory markout separately. Drop the taker pair ladder | High |
| 3 | Critical | 1, 3, 8 | Economic premise and capacity overstated by about 10x | Market-wide maker gross edge was +0.43c/share on Nov 29 to 30 (t 1.55 by window), about 0 within 10c of 50c; plan assumes 3 to 6c per set. Rebates: 0% for under $200k 30-day maker weighted volume [S3]. BTC 5m taker flow is $6.6M per day | Realistic gross edge 0 to 0.4c/share; at 1% of maker flow (130k shares/day) that is $0 to $530/day before latency handicap (judgment) | Rebuild section 3 from measured maker P&L by bucket; add kill criteria (section 7) | Medium-High (one day of data) |
| 4 | Critical | 6.3, 7, 10 | Latency design ignores the taker delay and is mis-scaled | Crypto up/down markets delay marketable orders (150 ms per changelog since Sep 4; 250 ms per lifecycle doc) [S4, S6, S16]. A maker whose cancel lands inside that window wins the race against takers reacting to the same move. Plan's x = 5 bp spot trigger equals 16 to 50c of fair value; h0 = 1.5c is inside one second of noise (fair moves 2 to 10c per second near 50c) | Stale-quote loss 0.8 to 2.8c/share per episode in the last 60 s at 150 to 250 ms gaps (section 3, F12), larger than the measured average edge | Design the latency budget around the delay: event-driven cancel-first on every spot tick that moves fair more than h/2; co-locate in eu-west-1 or eu-west-2 [S13]; read `itode` per market; scale h with delta x spot sd over your p95 reaction time | High on mechanism; Medium on delay value |
| 5 | Critical | 6.1, 6.2, 6.6 | Fair value anchors on an exchange composite, not the oracle | K and the close come from Chainlink's TWAP stream. A static basis between composite (partly USDT-quoted) and Chainlink of 2 bp moves z by 0.25 at r = 120 s and 0.5 at r = 60 s: 10 to 19c near 50c. The 15 bp divergence kill switch equals about 1 sd of the remaining move at the open and 4 sd at 60 s left, so it never fires before the damage. Real-time Chainlink data now needs a Chainlink API key [S4, S9] | Systematic 5 to 20c mispricing near 50c in the last 2 minutes whenever basis drifts (computed) | Estimate oracle price as last oracle value plus composite innovations since that print; track basis with a Kalman filter; kill if basis residual exceeds 1 bp; buy the Chainlink key now (Phase 1) | High |
| 6 | Critical | 6.6, 7 | Risk limits count fills, not resting orders | A sweep fills every resting bid on one side at once. Example: 3 levels x 50 shares on BTC and ETH, current and next window: about $270 lost on resting bids plus $100 of held leftovers = $370, versus a 2% daily limit of $40 on $2k capital | One event can cost 9 times the daily limit | Check limits against worst-case inventory if all resting orders fill; size ladders from remaining loss budget | High |
| 7 | High | 6.3, 6.4, 6.5 | Pair constraint and Q_pair anchor on average cost; residual manager says sunk cost is irrelevant | Average-cost rules refuse risk-reducing exits on losers and force fee-paying exits on winners. Example in section 3, F14 and F17 | Holds losing leftovers to expiry (the 62% loser rate above) | One rule: quote around a reservation price = fair minus inventory penalty; exit when the risk reduction is worth more than the exit cost; ignore entry price | High |
| 8 | High | 6.5 | "Sell now" and "complete the pair" are the same trade on a unified book | With ask_down = 1 - bid_up and symmetric fees, 1 - (ask_down + fee) = bid_up - fee(bid_up) exactly. Completing locks extra collateral until merge or redemption | Zero P&L benefit, extra capital and settlement steps | Exit by selling the held token (or resting a post-only sell); keep "complete" only for venues without a sell path | High |
| 9 | High | 6.3, 7 | Inventory skew is negligible; 2 to 3 level ladders collect the most toxic fills; quotes sit off the touch | gamma = 1c at full inventory versus fair moves of 2 to 10c per second. With a 1c market spread 63% of the time, fair +/- 1.5c sits behind the touch and fills mainly when price runs through it. Deeper ladder levels fill only on larger moves | Adverse selection concentrated on exactly the fills the plan gets | Quote at the touch only when the model allows; single level; skew scaled to spread (at max inventory, the reducing side at fair, the increasing side pulled) | High |
| 10 | High | 3, 6.4, 6.10 | Fee rate hard-coded at 0.05 | ETH and SOL 5m use 0.01 [S14]. BTC was 0.07 from Mar 30 to Nov 20 and a different curve before. US uses Theta 0.0695 with $0.01 rounding [S18] | ETH taker costs overstated 5x (1.25c vs 0.25c at 50c); historical backtests off by up to 0.5c/share | Read `feeSchedule` per market at runtime; store it with every recorded market; fee model per regime in the backtester | High |
| 11 | High | 6.2, 9 | Validation unit and power | All ticks in a window share one outcome; tick-level log loss overstates the sample. Detecting plausible improvements needs 10.6k to 90k windows (37 to 313 days of BTC 5m) (section 3, F11) | Phase 2 gate will pass or fail by noise | One evaluation per window (or window-clustered errors); gate on decision metrics (simulated markouts), not log loss alone | High |
| 12 | High | 12, 6.10 | Rule-change velocity is much higher than assumed | At least 12 relevant changes in 2026 (0b row 15). Taker delay moved four times; fee coefficient three times | An unnoticed change can flip the sign of the edge the same day | Diff market metadata (feeSchedule, cryptoMarketConfig, itode, tick, min size, rules text hash, resolution source) for every new market; pause on any change; poll changelog; segment backtests by regime | High |
| 13 | High | 6.7, 6.8 | Matched trades can fail on-chain | Trade statuses MATCHED to FAILED [S6]; 2.04M reverted matchOrders documented, attackers voided fills before settlement [S26] | Phantom inventory; wrong limits and P&L | Treat inventory as provisional until CONFIRMED; reconcile on status events; alert on FAILED rate | High |
| 14 | High | 6.1, 6.7 | Venue operating modes not handled | Heartbeat cancels after 10 s (up to 15 s) without a heartbeat [S12]; engine restarts give 2 minutes of post-only mode, HTTP 425, cancel-only mode [S8]; CLOB WebSocket 24-hour connection lifetime; RTDS price feeds shut down Nov 30, 2026 | Stale quotes during restarts and reconnects | Run heartbeats; handle 425/503 and mode flags; planned WebSocket reconnects; migrate to PolyBolt | High |
| 15 | High | 6.2 | Volatility forecast error dominates model error | Monte Carlo: fat-tailed or jumpy increments change p by at most 0.7c (averaging makes sums near-normal); 40% vol-of-vol changes p by up to 4c; a 20% sigma error moves p by 3 to 4c at z of 0.5 to 1 | 3 to 4c fair-value error in normal conditions | Vol model with intraday seasonality, event calendar, 5 to 10 s returns, implied-vol prior; score with QLIKE on realized TWAP variance | High |
| 16 | High | 6.4 | Directional first-leg buffer (2c) is smaller than model error | You only trade when model and market disagree, which selects model errors (winner's curse). Model error sd is 3 to 5c (issues 5, 15) | Negative EV first legs | Drop directional taking from v1, or require edge above 2 model-error sd after shrinking toward mid | Medium-High |
| 17 | High | 6.3, 6.4 | Self-trading through mint matching | A resting BUY Up at b and your own taker BUY Down at d >= 1 - b can match each other (Up and Down buys mint a set [S7]). Wash trading is prohibited [S22] | Compliance breach plus fees on a zero-risk trade | Never send a Down buy that crosses your own Up bid; enforce bid_up + bid_down <= 1 - tick and cancel-before-take | Medium |
| 18 | High | 6.6 | Portfolio variance uses an unconditional outcome correlation | Phi between two binaries depends on both probabilities. With latent BTC-ETH correlation 0.8, the plan's formula overstates covariance 1.55x at (0.9, 0.6) and 3.06x at (0.97, 0.55) | Long BTC Up plus long ETH Down looks hedged when it is not | Gaussian (or t) copula on remaining moves with latent correlation from 1 s returns | High |
| 19 | Medium | 6.2 | K-forming variance added naively | Trading starts about 10 minutes before the window. Correct Var[A - K] has a covariance term; adding variances overstates it (340 vs 280 sigma^2 s at 60 s before start) | p biased toward 0.5 before open; small | Use the exact formula in section 3, F10 | High |
| 20 | Medium | 6.2 | Discrete oracle sampling in the last seconds | 1 s sampling raises remaining variance by 16% at 10 s left and 3x at 1 s left; the sampling grid and timestamp alignment are not published [S24] | Overconfident p in the last 10 s near 50c | No quoting near 50c in the last 10 to 15 s; calibrate empirically once oracle data is recorded | Medium |
| 21 | Medium | 6.2 | Linear blend w x model + (1 - w) x mid | Fixed w in probability space misbehaves near 0 and 1 and ignores when the market is informative | Small to moderate | Logistic blend in logit space with time-to-expiry, spread and depth as features, fit window-clustered | Medium |
| 22 | Medium | 6.6 | U_max decays linearly to 0 at expiry | Forces exits into thin, high-delta books; does not cap what actually explodes near expiry (delta) | Pays spread and fees at the worst time | Cap delta dollars (shares x dp/dS) and terminal variance; stop adding risk late near 50c instead of forcing exits | Medium |
| 23 | Medium | 6.6 | Efficiency-ratio regime filter | Weak predictor at 5-minute horizons; extra parameters | Little benefit | Use vol surprise, signed spot flow, Polymarket trade toxicity; keep only signals that move markouts | Medium |
| 24 | Medium | 6.10 | Backtester mechanics | Must rebuild one book from both token streams; fills arrive via mint and merge; trades print after the taker delay; 1c spreads make queue position decisive | Double-counted or missed fills; misattributed timing | Unified-book replay, explicit taker-delay model, queue model per S30 | High |
| 25 | Medium | 6.10 | Latency injection of 50 to 200 ms is a guess | The relevant comparison is your p95 reaction time versus the taker delay plus competitor latency; data-in latency matters as much as order latency | Sim P&L overstated if real p95 exceeds 200 ms | Measure from the chosen region first; inject measured distributions on both data and orders; stress at p99 | High |
| 26 | Medium | 10, 6.7 | US API rate limit | 25 requests/s shared across all endpoints [S21]. A 2-sided quoter repricing once per second per level on BTC and ETH needs about 8 to 24 req/s before fills and reconciliation | Throttled cancels at the worst moments | Single level, cancel-replace only on material change, request higher limits or join the market maker program | Medium |
| 27 | Medium | 6.8 | Merging early | Capital in use is about $0.4k to $4k at 100 to 1,000 shares per side per window; the account in 0c never merges | Complexity for no P&L | Skip merges in v1; redeem in batches | High |
| 28 | Medium | 6.1, 11 | Chainlink data access, cost and licensing | Key required; redistribution only to signed-in users of your app; reported pricing from $150/month [S9, S33] | Cost and a credential to protect | Budget it; keep the key server-side; log terms | Medium |
| 29 | Medium | 6.6 | Time-of-day and event toxicity | On the census day makers lost 0.91c/share from 06 to 12 UTC; manipulation before the TWAP change clustered at night and weekends [S25] | Concentrated losses | Per-hour and event blackout limits learned from the census | Medium (one day) |
| 30 | Low | 3.2, 3.3 | Fee and scenario arithmetic is correct but the takeaways mislead | "Maker roughly doubles margin" compares different prices; "lopsided pairs pay less fees" only arises after the market has moved | Misleads prioritization | Replace with measured maker P&L by bucket | High |
| 31 | Low | 6.7 | Small API facts | GTD expiry must be 3+ minutes ahead and fires 1 minute early [S5]; tick field 0.001 in metadata vs 0.01 in books; Data API v1 retired (now v2 with cursors) | Rejects and broken tooling | Use cancels plus heartbeat; read tick from book events; use v2 | High |
| 32 | Low | 11 | Security gaps | No mention of approval/allowance hygiene (allowance revocation and nonce bumps were attack vectors [S26]), API credential scoping, Chainlink key, SDK pinning across breaking upgrades (V1 to V2 broke clients [S4]) | Loss of funds or keys | See section 2, G6 | Medium |
| 33 | Low | I | Tax and records | About 1.7M trades for the reference account; treatment unsettled [S38] | Filing cost and risk | Per-fill ledger with fees and rebates; tax adviser before live | Medium |

---

## 2b. Area walkthrough (A to K)

Each answer references issue numbers above and numbers from sections 0c and 3.

### A. Economic premise

1. **Profit-per-set math.** Arithmetic reproduces for BTC at 0.05: 2.519c, 3.751c, 6.000c, 3.913c. Fees peak at 50c (1.25c/share). But rows 1 and 4 cannot happen at one instant (issue 2), ETH is 0.01 (issue 10), and the equation has no adverse-selection term.
2. **Maker fills and fair value.** Getting filled on the Up bid usually means someone sold because fair just fell. Data: near 50c, all makers together earned +0.19c/share (t 0.21); the reference account's unpaired legs lost 62% of the time. Treat a maker fill near 50c as roughly zero EV unless you are faster or better informed than the average maker.
3. **Rebates.** A new account earns 0%. Tier 1 (3%) needs $200k of 30-day maker weighted volume, about 800k shares at 50c (about 93 shares filled per BTC window around the clock), and pays about 0.04c/share at 50c. Tier 4 (15%) pays about 0.19c/share. Too small, and changed at Polymarket's discretion. Do not plan around them.
4. **Edge after competition.** Some edge remains in aggregate (+0.43c/share, one day), concentrated away from 50c and in the last minute. Signs it is being competed away: the reference account's net per day fell about 85%; spreads sit at 1 tick 63% of the time. The decisive evidence would be a 30-day census with maker edge by bucket trending to zero (experiment 2).
5. **Capacity.** Near-the-money top of book is 76 to 128 shares; depth within 2.5c is 630 to 870 shares. Taker flow is about 46k shares per window. A new maker at the touch might realistically get around 1% of flow, about 450 shares per window. Above roughly 100 shares per level you become the top of book and attract the toxic flow first.
6. **Returns on capital.** Capital is not the binding constraint: inventory plus resting orders need about $0.4k to $4k. Flow and edge are.

| Capital | Target | Net P&L needed per day | Your fill notional per day at 50 bps net | At 20 bps net |
|---|---|---|---|---|
| $10k | 50%/yr | $14 | $2.7k | $6.8k |
| $50k | 50%/yr | $68 | $13.7k | $34k |
| $250k | 50%/yr | $342 | $68.5k | $171k |

$68.5k per day is about 1% of all BTC 5m taker notional and 1.7 times the reference account's current volume, at a 50 bps net margin, which is more than half the market-wide maker gross margin (about 87 bps on the census day) and far above the near-50c average (about 0). So $10k to $50k is plausible only if the edge is real; $250k cannot be deployed productively in this market.

### B. Fair value model

1. **Variance formulas.** Both cases are correct for arithmetic Brownian motion; Monte Carlo agrees within sampling error (ratio 0.99 to 1.01 for r from 300 s to 10 s). Geometric Brownian motion changes the variance by under 1.5% even at 100% annual vol. Fat tails and jumps barely matter after averaging (at most 0.7c of probability); uncertainty in sigma matters (up to 4c).
2. **Discrete sampling.** With 1 s samples, remaining variance is 3% higher at 60 s left, 16% at 10 s, 32% at 5 s, 3x at 1 s. The sampling grid and report timing are not published (R4). Do not quote near 50c in the last 10 to 15 s.
3. **Basis risk.** See issue 5. Enter lead-lag through an explicit model: oracle_hat(t) = oracle(last print) + beta x (composite(t) - composite(at last print)) + basis_hat, with beta and lag estimated from recorded data, and widen quotes by the basis-estimate sd times delta.
4. **K.** Inside the window K is fixed (TWAP value at the start). Before the window, use the exact formula (section 3, F10). On Polymarket US, K is stamped a few seconds after open [S19]; quote nothing until it is.
5. **Volatility.** 1 s EWMA on composite mids picks up bid-ask bounce across venues and lags regime changes. Use 5 to 10 s returns or a realized kernel, scale by an intraday seasonal profile, add scheduled-event multipliers (8:30 ET data, 2:00 PM ET FOMC, 9:30 ET equity open), and test against realized 60 s TWAP variance.
6. **Blending.** Use a logistic model: logit(p) = a + b1 x logit(p_model) + b2 x logit(mid) + b3 x features, fit on one observation per window per time bucket, cross-validated by day.
7. **Validation.** Log loss and Brier by time bucket are fine metrics but need the window as the unit. Two to four weeks gives 4.0k to 8.1k BTC windows, which is not enough to detect any of the improvements I simulated (10.6k to 90k windows needed; section 3, F11). Gate instead on simulated markout P&L of model-centered versus mid-centered quotes, which uses every quote and is the quantity that pays.
8. **Where it is most wrong.** In order of cost: oracle mapping and basis (10 to 20c near 50c late), volatility regime (3 to 5c), last-seconds sampling (several cents near 50c), scheduled-event jumps (gap risk), K forming before the window (under 1c).

### C. Maker quoter

1. **Formulas.** Signs are right: long Up lowers the Up bid and raises the Down bid. On a unified book the two bids are one two-sided quote on Up: bid = p - h - s, ask = 1 - bid_down = p + h - s. Magnitudes are wrong (issue 9).
2. **Pair constraint versus residual manager.** They conflict; the residual manager is right. Unified rule in issue 7.
3. **Asymmetric toxicity.** Yes. After an up-tick in spot, sellers of Up are the informed side. Lean quotes in the direction of short-horizon spot flow and widen the exposed side. Validate each signal with markouts.
4. **Cancel/replace triggers.** x = 5 bp is far too coarse; y = 1c corresponds to 0.1 to 0.3 bp of spot ($0.80 to $2.50 at $80k), which fires on most ticks late in the window. The gap between a spot move and your cancel landing is your loss window unless your cancel beats the taker delay. Measure it (experiment 4).
5. **Quote cutoff.** Variance collapsing fast means delta near 50c explodes (10 to 35c per bp in the last 60 s at 50% vol), so quote less near 50c late, and more freely far from 50c where delta is small. Base the cutoff on delta times reaction-time move versus h, not on a clock. The census agrees partly: makers did well from 240 to 300 s overall, but that edge sits away from 50c.
6. **Size and ladder.** Use a reservation-price framework adapted to binaries (S27, S28): reservation = fair - q x gamma x p(1 - p), half-spread from fill-intensity estimates. Single level at the touch; size capped by inventory headroom and by about 1x the typical queue at the touch.

### D. Taker pair ladder

1. **Average versus marginal cost.** Use marginal. Two cases in section 3 (F17) show the average-cost rule pairing when it should not and refusing when it should.
2. **Fee-adjusted cost.** Correct for international BTC taker buys today. Venue- and asset-specific; on Polymarket US fees round to the cent per order with banker's rounding (5 contracts at 50c: exact fee 8.7c, charged 9c, about 0.06c/contract extra).
3. **Directional first leg.** "Guarantees positive EV" only if fair is unbiased. Buffer should be at least 2 model-error sd for that state (6 to 10c near 50c late). Simpler: drop it in v1.

### E. Residual manager

1. **Completeness.** Sell and complete are the same trade (issue 8). Missing options: a passive post-only sell at or near fair; partial exit to the risk limit; offset in a correlated market (ETH 5m, BTC 15m); doing nothing. Perp hedging is impractical: 100 Up shares at 60 s left near 50c carry about $10 per bp of delta, which needs about $100k of BTC perp notional to hedge, with large gamma.
2. **Risk penalty.** Yes. Hold value = p - lambda x q x p(1 - p) per share, with lambda set so that at the portfolio limit holding is never preferred to exiting at fair minus one tick.

### F. Risk management

1. **Time-decaying cap.** Cap the quantities that explode: delta dollars (shares x dp/dS) and new fills near 50c late. Terminal payoff variance per share, p(1 - p), does not explode, so forcing inventory to zero at expiry is unnecessary and expensive.
2. **Portfolio variance.** Formula is right if rho is the conditional phi for the current probabilities; with an unconditional estimate it is wrong by 1.3 to 3x away from 50c (issue 18). Correlation is also regime-dependent; estimate on 1 s returns over the last hour.
3. **Efficiency ratio.** Weak (issue 23).
4. **Kill switches that do not fire today:** (a) resting-order exposure; (b) adverse markout breaker (for example, average 5 s markout worse than -1c over the last 20 fills); (c) one-sided fill streaks (for example, 5 same-side fills within 10 s); (d) venue post-only or cancel-only modes, 425 and 503 responses; (e) metadata or rules changes; (f) taker-delay flag change; (g) FAILED or RETRYING trades; (h) order-ack latency p99 above a threshold; (i) heartbeat failures; (j) wallet balance change not explained by fills; (k) clock offset above 5 ms; (l) Chainlink authentication failure; (m) resolution delayed beyond 2 minutes; (n) scheduled-event windows.
5. **Missing limits.** Per-window maximum loss; per-asset caps; fractional Kelly sizing on measured edge and variance; consecutive losing windows (for example, stop after 6); time-of-day limits; event blackouts (2 minutes either side of 8:30 ET releases and 2:00 PM ET FOMC); liquidation-cascade triggers from exchange liquidation feeds.
6. **Worst plausible day.** FOMC surprise at 2:00 PM ET, BTC down 1.5% in 20 s. Your Up bids in BTC and ETH, current and next window, get swept before cancels land (venue under load): about $270 lost on resting bids (3 levels x 50 shares x 0.45 x 4 markets) plus about $100 of held leftovers: $370. On $2k that is 18.5% in one event, versus the plan's $40 daily limit. A slower version: a one-way trending day with 288 windows each losing $2 of adverse leftovers: -$576.

### G. Execution, inventory, infrastructure

1. **Latency budget** (to be measured; ranges are judgment): Binance or Coinbase print to your server (cross-region 70 to 200 ms; same region about 1 ms) + decode and model (Python 0.2 to 2 ms, with GC tails) + signing (pre-signed grid: about 0; on demand 1 to 5 ms) + network to eu-west-2 (1 to 2 ms from eu-west-1; about 90 ms from US East per Tier 5 measurements) + venue processing (unknown) = your reaction time. The taker delay protects you only if this total beats competitor takers' total plus the delay. Biggest cut: host in eu-west-1 or co-locate in eu-west-2, take spot data from the closest venue, and pre-sign a price grid each window.
2. **Python asyncio.** Adequate for v1: network geography dominates. Move the hot path to Rust when measured internal p99 exceeds about 5 ms, or when competing for queue position at the touch.
3. **Merge and redeem.** Merge is available and gasless through the relayer [S10], but capital is not binding and the reference account never merges. Redeem after resolution (about 20 s after close in one observation); no deadline. Batch redemptions; retry on relayer failure; never let a failed redemption block quoting.
4. **Data integrity.** Use exchange timestamps plus local receive time; chrony with offset alarms; book sequence via snapshot hash and periodic REST resync; planned reconnects (24-hour WebSocket lifetime; PING every 10 s [S9]). Corrupted books create phantom fills in backtests and crossed post-only rejects live.
5. **Reconciliation.** Every 5 s for open orders; on every trade-status event for fills; every minute against on-chain balances. On mismatch: cancel all, freeze, rebuild state from the venue, resume only after a clean reconciliation.
6. **Security.** In addition to section 11: minimal token approvals and an alarm on any approval change; separate CLOB API keys per environment with no withdrawal rights; Chainlink key server-side only; pinned SDK versions with a staging test after every venue upgrade; withdrawal address allowlist; hardware-backed signing if feasible.

### H. Backtesting and validation

1. **Fill model.** Conservative in queue terms but missing: unified-book reconstruction, mint and merge fills, taker-delay timing, failed settlements, and the effect of your own orders at a 1c spread (you often become the queue). Cancellations ahead of you are ignored, which is conservative.
2. **Latency 50 to 200 ms.** Plausible as a range, but measure it. The comparison that decides outcomes is reaction time versus the taker delay.
3. **Sample size.** It depends on leftover exposure. With 50 sets and 10 leftover shares per window, 785 windows detect a 1c/set edge; with 25 leftovers, 4,906 windows (section 3, F25). Two to four weeks is enough only if leftovers stay small. The larger problem is regime change: no fee or delay regime in 2026 lasted more than about two months.
4. **Overfitting.** Walk-forward by week is reasonable; with 12+ parameters plus a model, use CPCV with a one-window embargo and report deflated Sharpe and probability of backtest overfitting. Do not pool across rule regimes.
5. **Gates.** Section 6.
6. **Paper good, live bad.** Shadow quotes do not move other traders, are not adversely selected by your real queue position, never suffer post-only rejects, failed settlements or rate limits, and ignore that takers choose whom to hit. Expect live fill rates to be lower and markouts worse.

### I. Regulatory, venue, operational

1. **Venue access.** Issue 1. On Polymarket US, also confirm KYC, API approval, whether retail API keys may run a market-making bot, and the 25,000-contract position accountability level.
2. **Rule-change detection.** Issue 12.
3. **Tax.** Treatment is unsettled (gambling, capital, or Section 1256) [S38]. High trade counts need a per-fill ledger. Get advice before going live.
4. **Outages.** Chainlink or Polygon outage mid-window: resolution may be delayed or disputed and the metadata shows no fallback (R5); hold no near-50c inventory when any dependency is degraded. Venue outage: heartbeat cancels after 10 to 15 s; post-only mode on restart.

### J. Missing pieces

Venue decision and venue-specific spec; oracle data subscription; per-market metadata ingestion and diffing; heartbeat; trade-status-aware inventory; engine-mode handling; self-trade prevention; resting-order risk; delta-dollar limits; markout breakers; event calendar; WebSocket lifecycle; PolyBolt migration; region choice and latency measurement; capacity model; incident runbooks and on-call alerts; deployment and rollback with config versioning; a per-fill accounting ledger for fees, rebates and tax.

### K. Simplification

Cut the taker pair ladder (not an arbitrage), the directional first leg, ETH, the portfolio covariance engine, the efficiency-ratio filter, merging, and the three-option residual table. A leaner v1 that still tests the core hypothesis: one asset (BTC), one level at the touch, quotes centered on mid with the model used only as a do-not-quote filter (delta too high, basis uncertain, K unknown), hard inventory cap, exit by selling, heartbeat on. The hypothesis: passive fills at the touch earn more spread than they lose to adverse selection, for a bot with our measured reaction time. Most of that can be tested before writing a quoter, from public data (experiments 2 and 3).

---

## 3. Formula audit

Units: sigma is per-second log volatility (50% annual = 0.89 bp per root-second); L = 60 s; window length 300 s; T0 = window start, T = window end, r = T - t. "Correct" means re-derived and, where possible, checked by Monte Carlo (appendix).

**F1. profit_per_set = 1 - (cost_up + fee_up) - (cost_down + fee_down) + rebates.** Correct as accounting for a set held to settlement; approximate as economics. The two legs fill at different times, so the set is a round trip whose "margin" is conditional on the price coming back. Full-strategy P&L = sum over pairs of (1 - c_up - c_down - fees) + sum over leftovers of (payout - cost - fee) + rebates, where rebates = tier% x taker fee generated by your maker fills (0% for a new account). Example: reference account, one day: pairs +$1,120, leftovers -$534.

**F2. fee(p) = 0.05 x p x (1 - p) per share, taker only.** Correct for BTC 5m and 15m since Nov 20, 2026, 23:59 UTC. Wrong for ETH and SOL 5m (0.01), for Polymarket US (Theta x C x p(1 - p), API Theta 0.0695, rounded to the cent per order) and for any date before Nov 20. Example at p = 0.50 per share: BTC 1.25c; ETH 0.25c; US API 1.74c; US API during the 70% promo 0.52c net.

**F3. Fee table (10/90c 0.45c; 30/70c 1.05c; 44c 1.23c; 50c 1.25c).** Correct (recomputed: 0.450, 1.050, 1.232, 1.250).

**F4. Scenario table.** Arithmetic correct: 2.519c, 3.751c, 6.000c, 3.913c. Feasibility wrong: rows 1 and 4 need best Up ask + best Down ask below $1, which a unified book never shows. Row 2's maker bid at 44c sits 5 ticks below the best Up bid implied by a 51c Down ask (49c), so it fills only after a 5c drop. Row 3 is a 6c-wide two-sided quote that earns 6c only on a full round trip. Example of what a simultaneous taker set really costs at Up 0.49 / 0.50: 0.50 + 0.0125 + 0.51 + 0.0125 = 1.035, a 3.5c loss.

**F5. Case 1 (t <= T - L): E[A] = S; Var[A] = sigma^2 S^2 ((T - L - t) + L/3).** Correct for arithmetic Brownian motion with continuous averaging and no drift. Derivation: the average of a Brownian path over L seconds has variance L/3 about its starting point, plus the full variance accumulated before averaging starts. Example: r = 300 s, 50% vol: Var = 260 sigma^2 S^2 s, sd = 14.35 bp; Monte Carlo 256.6 (ratio 0.987, within sampling error). Geometric Brownian motion: under 1.5% different at 100% annual vol.

**F6. Case 2 (inside the window): E[A] = I + (r/L) S; Var[A] = sigma^2 S^2 r^3 / (3 L^2).** Correct. Example: r = 30 s: Var = 2.5, sd = 1.41 bp at 50% vol; Monte Carlo ratio 0.998.

**F7. Continuity at r = L.** Correct: L - L + L/3 = L/3 = L^3 / (3 L^2).

**F8. z = (E[A] - K) / sqrt(Var[A]); p_up = Phi(z).** Approximate. Shape errors are small after averaging (t(3) increments or Poisson jumps change p by at most 0.7c in Monte Carlo); the large errors come from sigma, basis and discrete sampling. Example: true sigma 20% above estimate at z = 1: model 0.841, truth Phi(1/1.2) = 0.798, a 4.3c error. With 40% vol-of-vol: errors up to 3.6 to 4.0c.

| r | Model | z = 0 | 0.25 | 0.5 | 1.0 | 1.5 | 2.0 | Max error |
|---|---|---|---|---|---|---|---|---|
| any | Normal | 0.500 | 0.599 | 0.691 | 0.841 | 0.933 | 0.977 | |
| 240 s | t(3) increments | 0.498 | 0.596 | 0.692 | 0.842 | 0.935 | 0.978 | 0.23c |
| 240 s | jumps (1 per 120 s, 3 sd) | 0.498 | 0.596 | 0.690 | 0.841 | 0.934 | 0.978 | 0.31c |
| 240 s | stochastic vol (40%) | 0.499 | 0.621 | 0.728 | 0.869 | 0.940 | 0.972 | 3.64c |
| 20 s | t(3) increments | 0.498 | 0.598 | 0.696 | 0.848 | 0.938 | 0.979 | 0.66c |
| 20 s | stochastic vol (40%) | 0.501 | 0.623 | 0.731 | 0.873 | 0.941 | 0.974 | 3.98c |

**F9. "In the last 60 s variance collapses like r^3."** Correct, and it implies an exploding delta: inside the window dp/dS = phi(z) x sqrt(3) / (sigma x sqrt(r)), which is sqrt(3) times a spot-settled binary's delta at the same r. Example: r = 30 s, 50% vol: 0.399 x 1.732 / (0.89 x 5.48) = 0.142 per bp, so 14.2c of fair value per basis point.

| r (s) | 300 | 240 | 180 | 120 | 90 | 60 | 30 | 15 | 10 | 5 |
|---|---|---|---|---|---|---|---|---|---|---|
| Delta near 50c, cents per bp (50% vol) | 2.78 | 3.17 | 3.79 | 5.01 | 6.34 | 10.02 | 14.17 | 20.05 | 24.55 | 34.72 |
| Same at 35% vol | 3.97 | 4.53 | 5.41 | 7.16 | 9.06 | 14.32 | 20.25 | 28.64 | 35.07 | 49.60 |

**F10. "If K is still forming, add its variance to the denominator."** Wrong in detail. K and A depend on the same price path, so their covariance matters. For T0 - L <= t < T0, with I_bar the average of observed prices over [T0 - L, t] and u = t - T0 + L:

- E[A - K] = (u / L) x (S_t - I_bar)
- Var[A - K] = sigma^2 S^2 x [ (L^3 - u^3) / (3 L^2) + (T - T0 - L) + L/3 ]
- For t < T0 - L: p_up = 0.5 exactly (no drift) and Var = sigma^2 S^2 x [L/3 + (T - T0 - L) + L/3].

Example at t = T0 - 60 s: correct variance 20 + 240 + 20 = 280 sigma^2 S^2 s; naive Var[A] + Var[K] = 320 + 20 = 340, 21% too high. Small effect on p (p is near 0.5 here anyway), but trading starts about 10 minutes before the window, so it is quoted.

**F11. fair = w x p_model + (1 - w) x mid; validation by log loss and Brier.** Approximate. Linear blending ignores state-dependent informativeness and distorts near 0 and 1. Example: p_model 0.95, mid 0.85, w = 0.5: linear 0.900; logit-space average 0.912. Power to validate, from simulation (one evaluation per window, two-sided 5%, 80% power):

| Market error sd | Model error sd | Mean log-loss gain | Windows needed | Days of BTC 5m |
|---|---|---|---|---|
| 3.0c | 2.0c | 0.00195 nats | 19,503 | 68 |
| 2.0c | 1.5c | 0.00062 nats | 90,204 | 313 |
| 2.0c | 0 (perfect) | 0.00145 nats | 10,631 | 37 |

**F12. h = h0 + k_sigma x sigma_window + k_tox x toxicity.** Form acceptable; missing the term that dominates: delta times the spot move during your exposure. Corrected: h >= c0 + c1 x Delta(t) x sigma_spot x sqrt(tau_gap) + c2 x toxicity, where tau_gap = max(0, your p95 reaction time - (competitor reaction time + taker delay)), plus a floor for the queue-priority race. Example: r = 60 s, Delta = 10c/bp, sigma = 0.89 bp/sqrt(s), tau_gap = 0.25 s: 10 x 0.89 x 0.5 = 4.45c, three times h0. Expected loss to a latency taker per stale-quote episode, h = 1.5c, fee 1.25c, near 50c:

| r | gap 150 ms | 250 ms | 500 ms | 1,000 ms |
|---|---|---|---|---|
| 240 s | 0.00c | 0.03c | 0.15c | 0.49c |
| 120 s | 0.08c | 0.23c | 0.67c | 1.46c |
| 60 s | 0.84c | 1.46c | 2.75c | 4.70c |
| 30 s | 1.75c | 2.75c | 4.70c | 7.55c |

Fair-value sd accumulated over a latency gap, near 50c, 50% vol: 1.1c in 150 ms at r = 240 s; 3.5c at r = 60 s; 8.5c at r = 10 s.

**F13. skew = gamma x (U - D) / U_max; bid_up = p - h - skew; bid_down = (1 - p) - h + skew.** Signs correct. Equivalent to a two-sided quote on Up of [p - h - s, p + h - s]. Magnitude too small (gamma = 1c versus fair moving 2 to 10c per second). Corrected (Avellaneda-Stoikov style, binary payoff variance): s = q x lambda x p(1 - p), with lambda set so s = h at q = U_max (reducing side at fair). Example: p = 0.5, U_max = 100, h = 3c: lambda = 0.03 / (100 x 0.25) = 0.0012; at q = 50, s = 1.5c.

**F14. Pair constraint bid_down <= 1 - a_up - m_pair.** Wrong (sunk cost). Example: hold 100 Up bought at 0.60; fair is now 0.30, so Down fair is 0.70. The constraint caps the Down bid at 0.39, 31c below fair, so the risk-reducing leg never fills and you carry 100 shares with a payoff sd of $46. A Down bid at 0.69 would cut that risk for about $1 of expected value. Corrected: bid_down = (1 - p) - h + s(q); no entry-price term.

**F15. "If 2h >= m_min, any two fills at these quotes already form a profitable pair."** True only if fair does not move between the fills. Pair cost = 1 - 2h + (p1 - p2) - (s1 - s2), where p1, p2 are fair at each fill. Example: first fill buys Up at 0.485 (fair 0.50, h = 1.5c); fair falls to 0.45; second fill buys Down at 0.535: cost 1.020, a 2c loss. Adverse selection makes p1 > p2 the usual case after a first fill.

**F16. c_eff(c) = c + 0.05 x c x (1 - c).** Correct for international BTC taker buys at today's rate. Example: c = 0.51: 0.5225. Venue- and asset-specific (F2).

**F17. Q_pair = sum over ask levels j of q_j x 1[a_open + c_eff(c_opp_j) <= 1 - m_pair].** Wrong anchor (average cost). Two cases:

- Held Up at a_open = 0.60, fair now 0.30, Down ask 0.71: c_eff = 0.7203; 0.60 + 0.7203 = 1.320 > 0.99, so the rule never pairs. Marginal view: pairing costs 2.03c per share versus Down fair (0.70) to remove most of the position's risk; usually worth it once over the limit.
- Held Up at 0.40, fair now 0.70, Down ask 0.31: c_eff = 0.3207; 0.40 + 0.3207 = 0.721 <= 0.99, so the rule pairs. Marginal view: pairing costs 2.07c per share versus Down fair (0.30); if within limits, holding is worth 2.07c more.

Corrected: exit (sell or complete) a quantity x iff the risk reduction is worth more than x x (c_eff - fair of the leg bought), with risk valued through the same lambda as F13.

**F18. Directional first leg: buy if c_eff(ask) <= fair - buffer.** Approximate; the guarantee assumes fair is unbiased, but you only trade when model and market disagree. Example: market mid has 1c error sd, model has 4c; when model - mid = 3c, the posterior mean is mid + 3/17 = mid + 0.18c; buying at the ask (mid + 0.5c) plus 1.25c fee loses 1.57c per share in expectation. The buffer must exceed about 2 model-error sd, or the model must be shown to be more accurate than the market.

**F19. Residual values: hold = p_up; sell = bid_up - fee(bid_up); complete = 1 - (ask_down + fee(ask_down)).** Each is correct; sell and complete are identical on a unified book. Example: Up bid 0.62, so Down ask 0.38: sell = 0.62 - 0.01178 = 0.60822; complete = 1 - (0.38 + 0.01178) = 0.60822.

**F20. U_max(r) = U0 x min(1, r / r_ref) x regime_mult.** Questionable form. Example: U0 = 100, r_ref = 120 s: at r = 30 s the cap is 25; holding 60 forces 35 shares out in the last 30 s, when delta near 50c is 14c/bp and spreads are widest. Corrected: cap delta dollars, sum of |q_i| x Delta_i <= D_max dollars per bp; cap terminal variance (F22); block new risk late near 50c.

**F21. ER = |S_t - S_(t-w)| / sum of |dS| over w.** Correct definition (Kaufman). Example: 60 one-second moves of +/-1 bp netting +6 bp: ER = 0.10. Depends on sampling frequency (finer sampling lowers ER for the same path) and has little established predictive power at this horizon.

**F22. Var_resid = sum_i sum_j w_i w_j rho_ij sqrt(p_i(1 - p_i) p_j(1 - p_j)).** Correct if rho_ij is the conditional phi coefficient at the current probabilities. Corrected covariance: Cov_ij = Phi2(z_i, z_j; rho_latent) - p_i p_j, z_i = Phi^-1(p_i). Example with latent correlation 0.8 (unconditional phi 0.59 at 0.5/0.5):

| (p_BTC, p_ETH) | True covariance | Plan formula | Plan / true |
|---|---|---|---|
| (0.50, 0.50) | 0.1476 | 0.1476 | 1.00 |
| (0.90, 0.60) | 0.0558 | 0.0868 | 1.55 |
| (0.95, 0.95) | 0.0223 | 0.0280 | 1.26 |
| (0.80, 0.20) | 0.0397 | 0.0945 | 2.38 |
| (0.97, 0.55) | 0.0164 | 0.0501 | 3.06 |

**F23. Maker fill model: fill only if trades print through our price and volume at our price exceeds the queue ahead.** Approximately conservative. Must treat both tokens' prints as one book (mint and merge executions), apply the taker delay to print times, and account for our own order changing the queue at a 1c spread.

**F24. Kill thresholds: stale feed 1 s (exchanges), 2 s (CLOB); divergence 15 bp; loss limit 2%.** Too loose for this instrument. Example: 1 s of BTC movement (0.89 bp sd) is 12.6c of fair-value sd at r = 30 s; a 1 s stale spot feed late in the window means quoting blind. Use 150 to 250 ms staleness limits on spot when |z| is small and r < 120 s; divergence on the basis residual at 1 bp; loss limits per window and including resting orders (issue 6).

**F25. Power calculation used in this review.** Windows needed to detect a per-set edge e: n = ((z_0.975 + z_0.8) x sd / (e x sets))^2, with sd = 0.5 x leftover shares per window (leftovers held to expiry near 50c).

| Sets per window | Leftover shares | 1c edge | 2c edge | 3c edge |
|---|---|---|---|---|
| 50 | 10 | 785 | 197 | 88 |
| 50 | 25 | 4,906 | 1,227 | 546 |
| 100 | 25 | 1,227 | 307 | 137 |
| 100 | 50 | 4,906 | 1,227 | 546 |
| 200 | 50 | 1,227 | 307 | 137 |

---

## 4. Improvements ranked by expected value

Ranked by expected benefit divided by effort. Effort is in working days for one engineer.

| Rank | What | Why it helps | Effort | How to test it worked |
|---|---|---|---|---|
| 1 | Decide the venue; re-spec for Polymarket US or stop | Without it nothing else is usable; avoids building for a venue you cannot use | 1 to 3 | Written answers to section 8 questions 1 and 7; API instrument list shows the tenor; one tiny order round trip |
| 2 | Extend the census to 30 days and to the legal venue, with maker P&L by time, moneyness, hour and maker wallet | Tells you before building whether there is edge where you would quote, and whether it all goes to a few fast wallets | 2 | Window-clustered 95% intervals per bucket (experiment 2) |
| 3 | Reframe as one-contract market making; drop taker ladder, merge, three-option residual table, ETH | Removes the parts that cannot work or do not pay; weeks of code saved | 0.5 (spec) | Fewer modules; same simulated P&L |
| 4 | Oracle-anchored fair value with basis tracking; buy the oracle data | Removes the largest model error (10 to 20c near 50c late) | 3 to 5 | Reconstruct K and close for 2,000 windows, 100% match; basis residual sd under 0.5 bp |
| 5 | Latency design around the taker delay: region, event-driven cancel-first, pre-signed price grid, heartbeat | Decides whether quotes get picked off | 3 to 7 | Measured p95 spot-print to cancel-ack below the delay; share of fills within 200 ms after a fair move larger than h |
| 6 | Risk on worst-case inventory including resting orders; delta-dollar caps; markout breaker | Bounds the worst day to the loss budget | 2 | Fault-injection test: simulated sweep stays within limit |
| 7 | Metadata diffing, trade-status-aware inventory, engine-mode handling | Survives the 2026 rate of rule changes and failed settlements | 2 to 3 | Replay the Nov 20 change and FAILED trades; system pauses within one window |
| 8 | Delta-scaled spread and delta-based cutoff | Prices latency risk explicitly | 2 | Simulated markouts by bucket improve |
| 9 | Volatility forecaster with seasonality and events | Second-largest model error (3 to 5c) | 3 to 5 | QLIKE on realized 60 s TWAP variance beats 1 s EWMA by 5%+ |
| 10 | Logit blend with features, window-clustered evaluation | Uses the market where it is informative | 2 to 3 | Markout P&L of model-centered versus mid-centered quotes |
| 11 | Unified-book backtester with taker delay and queue model | Makes simulation results mean something | 7 to 10 | Paper versus sim fill counts within 25% |
| 12 | Copula portfolio risk (only when a second asset is added) | Correct hedging math | 1 to 2 | Covariance matches simulated outcomes |

---

## 5. Experiments to run before writing production code

| # | Question | Data needed | Method | Decision rule |
|---|---|---|---|---|
| 1 | Can I legally run this, where, on which product? | Polymarket US account, US API instrument list, written answers from support | Query instruments for `crypto_horizon = 5m`; ask about API market making, post-only, self-trade prevention, cancel-on-disconnect, rate limits, index data | No BTC 5m with API order entry for NY within 60 days: drop 5m; consider US 15m only if its own census passes; otherwise stop |
| 2 | Is there maker edge where I would quote? | 30 days of every fill plus outcomes for the chosen venue and tenor (international via Data API v2 with `taker_only=false` to get maker wallets) | Maker P&L per share by time bucket x moneyness x hour, window-clustered bootstrap; same split by maker wallet rank | In target buckets (p between 0.2 and 0.8, more than 15 s left): point estimate below 0.3c/share or 95% lower bound at or below 0: stop. If the top 10 maker wallets capture all positive edge and the rest are negative: stop unless experiment 4 shows you would be top-10 fast |
| 3 | How often does a touch fill get its round trip, and what do leftovers cost? | Same as 2 plus book snapshots | Simulated phantom maker at the touch with a queue model; round-trip probability and leftover markout to resolution | Expected (spread on round trips minus leftover loss) below 0.3c/share: stop |
| 4 | How fast am I versus the taker delay? | Servers in eu-west-1 (and eu-west-2 colocation if eligible), plus US-East for contrast | Measure spot print to server, model, signing, order ack, cancel ack, WebSocket book lag; 10k samples | p95 spot-to-cancel above the verified delay: no quoting near 50c in the last 120 s; above 300 ms from every region: stop |
| 5 | Can I reproduce K and the close exactly? | 7 to 14 days of the oracle stream (Chainlink TWAP and spot for international; BRTI for US) | Recompute K and close for every window; compare with 2,000 resolutions; estimate composite-to-oracle lag and basis | Below 100% match after clarifying with Polymarket: stop until resolved. Basis residual sd above 1 bp at 1 s: no quoting near 50c late |
| 6 | Which volatility model? | 30 days of composite spot and oracle data | EWMA 1 s vs realized 5 to 10 s vs HAR with seasonality vs implied-vol prior; target realized 60 s TWAP variance | Adopt the winner if QLIKE improves 5%+; otherwise keep the simplest |
| 7 | Do toxicity signals help? | Census fills plus spot trade flow | Predict 5 s and to-resolution markouts of maker fills from spot signed flow (1 to 5 s), Polymarket imbalance, spread state | Keep a signal only if out-of-sample markout improves by 0.1c/share or more |
| 8 | Should I quote before the window opens? | Census "pre" bucket over 30 days | As experiment 2 | Quote pre-window only if the 30-day lower bound is above 0 |
| 9 | Does a tiny live maker match the census? | Live account on the legal venue, 5 to 20 contracts, one level, BTC, 2 weeks | Log every quote, fill, markout and queue position | Live 5 s markout worse than the census bucket by more than 0.3c/share: stop |
| 10 | Will the system notice a rule change? | Recorded metadata across the Sep 4 delay change and the Nov 20 fee change | Replay through the metadata differ | Must pause within one window, or no Phase 5 |

---

## 6. Revised phase gates

| Phase | Pass criteria (all required) |
|---|---|
| 0. Venue and rules | Written confirmation of: NY eligibility; API access permitted for automated market making; the target product is live for API trading; access to the settlement index data (license or key). Polymarket's written answer on oracle failure handling. Fail if any item is missing after 30 days |
| 1. Recorder (30 days) | 99.9%+ of seconds present for book, trades, oracle and spot; zero unresolved book-hash mismatches after resync; clock offset p99 under 5 ms; 8,000+ windows recorded; oracle reconstruction matches 100% of resolutions |
| 1b. Census | Maker edge in target buckets at least 0.5c/share with window-clustered 95% lower bound at least 0.2c over 8,000+ windows; same sign in at least 3 of 4 weekly blocks |
| 2. Fair value | On held-out days (4,000+ windows): simulated markout P&L of model-centered quotes beats mid-centered by 0.2c/share or more with lower bound above 0; calibration error 2 percentage points or less in every time bucket; log loss no worse than mid |
| 3. Simulator | Net P&L above 0 at measured p95 latency in every weekly block; at least -0.1c/share at p99 latency; deflated Sharpe above 0 and PBO below 0.2 across the parameter search; no pooling across rule regimes |
| 4. Paper | Paper versus simulated fill counts within 25%; 5 s markouts within 0.3c/share of simulation; 2,000+ windows |
| 5. Small live | Maker-only, BTC, at most $2k and 20 contracts per level; 3,000+ windows; net P&L at least +0.2c/share with 95% lower bound above -0.1c; live 5 s markout no more than 0.3c/share worse than paper; zero unreconciled positions; worst window loss under $25; FAILED trades under 0.1%; kill-switch drills passed |
| 6. Scale | At most 2x size per step, each after 2,000+ windows at the previous size with edge per share down no more than 30%; any second asset needs its own census pass |

---

## 7. Kill criteria for the whole project

Stop pursuing the strategy if any of these holds:

1. No legal venue gives a NY resident API order entry on the target product within 60 days, or a court order blocks Polymarket US for New York residents.
2. The 30-day census shows maker edge in the buckets you would quote below 0.2c/share, or a 95% lower bound at or below 0.
3. The positive maker edge belongs to a handful of wallets that are faster than anything you can measure from your best region.
4. Your best measured p95 spot-to-cancel time exceeds the verified taker delay by more than 100 ms, and the census shows no edge in slow, low-delta buckets.
5. K and the close cannot be reproduced for 100% of windows, even after Polymarket clarifies the rule.
6. A fee or delay change cuts the census edge below 0.2c/share.
7. BTC 5m taker notional stays below $10k per window for two consecutive weeks.
8. Live, after 3,000 windows: net edge per share below 0 with a lower bound below -0.1c, or live markouts more than 0.5c/share worse than the census.
9. Any loss-of-funds security incident, or an unexplained balance change.

---

## 8. Open questions

1. Is BTC 5m live for API trading on Polymarket US today, and does it settle on CF Benchmarks BRTI (US docs) or Chainlink (news coverage)?
2. International markets: is "the price at the beginning of that range" exactly the 60 s TWAP stream value at the window start, and is the close the stream value at the end? What is the TWAP sampling grid and timestamp alignment? Is the price to beat published by any API?
3. Current taker delay on crypto up/down: 150 ms (changelog, Sep 4) or 250 ms (order lifecycle page)? Are cancels of resting orders processed while a taker order sits in its delay?
4. What happens if the Chainlink TWAP stream is late, wrong or missing at the close? The market metadata shows no fallback resolution type.
5. International maker rebates: does the per-market `rebateRate: 0.2` still apply, or only the November 20 tiers?
6. Are taker sells charged the same fee formula as taker buys? The docs say only takers pay but do not say it per side.
7. Polymarket US: post-only, self-trade prevention, cancel-on-disconnect, market-maker program terms, and higher rate limits for automated quoting.
8. Price and licensing terms for real-time oracle data (Chainlink Data Streams TWAP and spot, or BRTI) for a private trading system.
9. Tax: treatment for a New York resident trading on a CFTC-regulated exchange, and which forms Polymarket US issues.
10. Status of New York's lawsuit against Polymarket US and any interim relief.
11. Order and cancel acknowledgment latency on each venue, and whether the async commit pipeline can reorder a cancel relative to a delayed taker order.
12. How the census maker edge splits across maker wallets (answerable from `taker_only=false` data; not done here).

---

## Appendix A. How the data was pulled

All endpoints are public and unauthenticated. The sandbox shell was blocked from Polymarket hosts, so the scripts ran in a browser on Polymarket's own origins (read-only).

- Market metadata: `https://gamma-api.polymarket.com/events?slug=btc-updown-5m-<unix window start>`; fields `description`, `clobTokenIds`, `conditionId`, `outcomes`, `outcomePrices`, `feeSchedule`, `cryptoMarketConfig`, `closedTime`.
- Books: `GET https://clob.polymarket.com/book?token_id=...` and `POST https://clob.polymarket.com/books` with both token IDs (same timestamp for both books).
- Trades: `GET https://data-api.polymarket.com/v2/trades?condition=<conditionId>&limit=1000&cursor=...` (taker fills by default; `taker_only=false` adds maker fills). Data API v1 now returns HTTP 410.
- Reference account: Gamma `public-search?q=moneyforwhiskas&search_profiles=true` for the proxy wallet; `/v2/activity`, `/v2/trades`, `/v2/user-pnl?user=<wallet>&interval=all&fidelity=1d`.

Core of the census (JavaScript, run once per window):

```js
// for each resolved window: payUp = 1 if Up won else 0
for (const t of trades) {                       // taker fills only
  const isUp = t.outcome === 'Up';
  const pUp  = isUp ? t.price : 1 - t.price;    // express every fill in Up terms
  const q    = ((t.side === 'BUY') === isUp) ? t.size : -t.size;  // + = taker long Up
  const takerPnl = q * (payUp - pUp);           // gross, to resolution
  const fee      = 0.05 * t.size * t.price * (1 - t.price);
  const sec      = t.timestamp - windowStart;   // bucket by time in window
  // maker P&L for this fill = -takerPnl (every fill has one maker and one taker)
}
```

Unified-book test (JavaScript):

```js
const [u, d] = await fetch('https://clob.polymarket.com/books', {method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: JSON.stringify([{token_id: upId}, {token_id: downId}])}).then(r => r.json());
// for each of the top 10 Up bids (p, size): find a Down ask at 1 - p with the same size
// and vice versa; also compare best Up ask + best Down ask with 1 + Up spread
```

## Appendix B. Monte Carlo and arithmetic code (Python)

TWAP variance, discretization and distribution checks:

```python
import numpy as np
from scipy.stats import norm, t as tdist
rng = np.random.default_rng(7)
L, T, dt = 60.0, 300.0, 0.05

def analytic_var(r):                      # units of sigma^2 S^2 seconds
    return (r - L + L/3.0) if r >= L else r**3/(3*L*L)

def mc_var(r, n=20000):
    steps = int(round(r/dt)); out = np.empty(n)
    for c in range(0, n, 4000):
        m = min(4000, n - c)
        path = np.cumsum(rng.standard_normal((m, steps))*np.sqrt(dt), axis=1)
        tg = np.arange(1, steps+1)*dt
        A = path[:, tg > (r-L)].mean(axis=1) if r >= L else path.sum(axis=1)*dt/L
        out[c:c+m] = A
    return out.var()

def discrete_var(r, delta=1.0):           # TWAP from 1 s samples at T-L+delta ... T
    N = int(L/delta); times = T - L + delta*np.arange(1, N+1)
    fut = times[times > T - r] - (T - r)
    return np.minimum.outer(fut, fut).sum()/N/N if len(fut) else 0.0

for r in [300, 180, 90, 60, 30, 10, 3]:
    print(r, analytic_var(r), mc_var(r))
for r in [60, 30, 10, 5, 3, 2, 1]:
    print(r, discrete_var(r)/analytic_var(r))
```

Results: analytic vs Monte Carlo ratio 0.987 (r = 300), 1.007, 1.004, 0.998, 0.998, 1.005, 1.035 (r = 3, noisy); discrete/continuous 1.03 (60 s), 1.05 (30 s), 1.16 (10 s), 1.32 (5 s), 1.56 (3 s), 1.87 (2 s), 3.00 (1 s). Distribution tests replace the Gaussian increments with t(3) scaled to unit variance, compound Poisson jumps holding total variance fixed, or a per-path lognormal volatility multiplier (40% dispersion), then compare P(A >= -z x sd) with Phi(z).

Delta, latency exposure, copula covariance and power:

```python
def sd_bps(r, vol):
    s = vol/np.sqrt(365.25*86400)*1e4
    return s*np.sqrt((r - L + L/3) if r >= L else r**3/(3*L*L))
def delta_c_per_bp(r, vol, z=0.0):
    g = 1.0 if r >= L else r/L            # dE[A]/dS inside the averaging window
    return 100*norm.pdf(z)*g/sd_bps(r, vol)
def exp_excess(s, c):                     # E[(|X| - c)+], X ~ N(0, s)
    a = c/s
    return 2*(s*norm.pdf(a) - c*(1 - norm.cdf(a)))
from scipy.stats import multivariate_normal
def cov_copula(p1, p2, rho):
    z1, z2 = norm.ppf(p1), norm.ppf(p2)
    return multivariate_normal([0, 0], [[1, rho], [rho, 1]]).cdf([z1, z2]) - p1*p2
za, zb = norm.ppf(0.975), norm.ppf(0.8)
def windows_needed(edge, sets, leftovers):
    return ((za + zb)*0.5*leftovers/(edge*sets))**2
```

The log-loss power simulation draws true probabilities p = Phi(0.8 x N(0,1)) for 400,000 windows, outcomes from p, a market estimate p + N(0, market error) and a model estimate p + N(0, model error), clipped to [0.01, 0.99], and computes n = ((z_0.975 + z_0.8) x sd(d) / mean(d))^2 for the per-window log-loss difference d.

## Appendix C. Final checks

- Research protocol completed before evaluation; every R3 item has a row in 0b (rows R1 to R14 plus 1 to 19), with status, venue and date.
- Economics-critical facts (fees, settlement, rebates, venue access) rest on Tier 1 sources or are marked otherwise.
- No Tier 5 source, the viral post or the dashboard image is used as evidence.
- Every formula in the plan is re-derived with a worked number (F1 to F24); Monte Carlo used where it helps.
- Areas A to K are each answered in section 2b.
- Every Critical and High issue has a concrete fix.
- Limits of this review: the trade census covers one day (BTC) and 48 windows (ETH); book statistics cover four windows; the reference account's intent is inferred from its fills, not known.
