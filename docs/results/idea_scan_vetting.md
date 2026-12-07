# Idea scan (external LLM research, Dec 6, 2026): what survived our checks

An outside research pass proposed 10 ideas and 9 "facts worth checking". Each was
checked against our data or a primary source on Dec 6. Ideas found by looking at the
same data still need out-of-sample tests on Dec 6 onward.

## Facts it raised

| Claim | Check | Result |
|---|---|---|
| Kalshi API terms forbid using its data for anything but trading on Kalshi | Read the Developer Agreement PDF | **True.** Section 3: use "expressly limited to facilitating a member's own trading on the Exchange; all other usages are disallowed". 3.1 prohibits collecting or storing API data otherwise; 3.5 prohibits "benchmarking or competitive purposes". Kalshi polling in `pl record-signals` is now off (`kalshi_enabled = false`). The Kalshi pilot (`scripts/kalshi_pilot.py`, `data/kalshi/`) used the same API for a venue comparison. Whether to keep that data is the user's decision; nothing more is collected. |
| `GET /v1/asset-prices/history` serves BRTI publicly | Called it (`assets=crypto:btc`, `bucket=ASSET_PRICE_BUCKET_1S`, up to 3,600 candles a call, no key) | **True, with a twist: the series is the rolling 60-print settlement average, not raw BRTI.** Its 1-second changes have sd $0.73, matching Coinbase's 60-second average ($0.74) rather than raw Coinbase ($5.14); correlation with the 60-second average is 0.9996. **`priceToBeat` equals the series' close at T-1 in 10 of 10 windows**, to the cent. So K is the average of the 60 prints ending at the window start, and this endpoint is a free official check for E5 (K) and the closing average. |
| Windows trade about 90 s before they start | Time & Sales, 40.6M BTC 5m and 15m fills, Nov 22 to Dec 5 | **False for these products.** No fill before `windowStart`; the earliest came at 0.0 s and 0.1 s. Matches the recorder's observation that upcoming windows are closed until they open. |
| `priceToBeat` is null for a few seconds after open | Docs only | Plausible; to be measured by polling after open. |
| Retail modify is cancel-then-resubmit; FIX size decreases keep priority | Docs | Consistent with what we had. |
| Open orders share buying power; the exchange cancels unfunded orders after a fill elsewhere | Docs only | Relevant to the guard and risk design; VERIFY live. |
| Maintenance froze a 5m window on Dec 3 | One Reddit report | Anecdote. The plan already stops quoting before Thursday maintenance; make that 10 minutes, not 5. |
| Block trades of 100k+ contracts exist | Secondary source | Cannot explain the stream's missing volume: that volume consumes visible book. |
| BRTI proxy should include Bullish and Crypto.com, uncrossing and dynamic spacing | `index/brti.py`, `config/research.toml` | Already does (Methodology v17.0, Constituent List v13.7). |

## Ideas

| # | Idea | Verdict after checks |
|---|---|---|
| 1 | Better side classification, scored on stream-sided prints, de-biased by (1 - 2e) | **Doing it.** `census/us_sides.py` already uses the quote rule on recorded books, then the tick rule; `pl us-match` scores it. Note that stream-sided prints are not a random sample (likely retail-involved), so accuracy there may differ for the hidden fills. |
| 2 | Quote only the favorite side in the profitable band | **Not supported.** In the band \|p-0.5\| 0.2 to 0.4, BTC 5m maker edge was +0.42c [-0.85, +1.56] buying the favorite and +0.59c [-0.54, +1.84] buying the longshot. Up vs Down was +0.28 vs +0.71 (15m: -0.27 vs +1.73). No significant asymmetry. One-sided quoting is a directional bet: its settlement P&L intervals are about 7 times wider than two-sided quoting's. Retest on markouts only if it comes back. |
| 3 | Logit-space reservation price with time to expiry; skew by size, not price, under a hysteresis threshold | **Plausible design change** for the quoter (plan 7.4): it addresses the time-blind skew and queue loss on 1c re-pricing. Test in the backtester (Phase 3), not now. |
| 4 | Cancel when the queue ahead of us collapses in one book frame without prints | **Plausible E7 feature.** Testable on recorded books plus Time & Sales. Needs a realistic cancel delay (about 70 to 100 ms from New York). |
| 5 | Early queue position at open and knowing K before it is stamped | **Partly wrong:** there is no pre-open trading. The K part stands: K is computable at T from our proxy, and the venue's series confirms its definition. Measure `priceToBeat` stamp delay and first-minute back-of-queue edge (the first minute showed +0.55c for all makers). |
| 6 | Constituent order-book velocity and dispersion as a pull signal | **Plausible E7 feature;** the proxy part already exists. |
| 7 | Fat-tailed, regime-aware volatility for fair value; pause on volatility jumps | **Plausible fair-value work (Phase 2):** fit on spot history outside Polymarket data, score by calibration. |
| 8 | Pause around scheduled US macro releases and the equity open, rather than whole hours | **Plausible,** and better grounded than hour-of-day rules. The 14 days include Thanksgiving week. Pre-register event windows and test on later weeks. |
| 9 | Good-till-date expiry as a dead-man's switch | **Already in the plan (7.7).** Minimum expiry to be measured live. |
| 10 | Hold inventory to settlement instead of taker stop-losses, with tighter caps up front | **Plausible,** consistent with the exit manager comparing risk-adjusted values. Test in the backtester. The Kalshi "20c" figure is an anecdote. |

# Second idea scan (external LLM research, Dec 6, 2026, later)

A second pass proposed 14 ideas and a list of "new facts". Checked against our data and
the venue's docs on Dec 6. Plan changes it led to are in `docs/plan_v2.md` (2.1, 3, 7.1,
7.2, 7.7, E7, E8, open questions 13 to 15).

## Facts it raised

| Claim | Check | Result |
|---|---|---|
| The 70% API taker rebate began Nov 25, 21:45 ET, so the census mixes two fee regimes | Fee page | **False.** The rebate began 12:01 AM ET, Sat Nov 21 (matches `config/live_us.toml`), so the census is inside it. The page also carries an unlabeled note "Effective exchange-wide from 09:45 PM ET, Wednesday, November 25, 2026"; what it changed is open (plan question 13). |
| Polymarket US expects to extend the rebate past Dec 31 | Fee page | **Overstated.** Only "We intend to extend the program based on how it performs." Jan 1 stays a regime boundary. |
| New orders and cancel/replace are rejected if not processed in 5 s; pure cancels are not | Rate-limit page | **True.** Reject text "Order Processing Max Delay Exceeded". The MVP maker already pulls with standalone cancels (`strategy/mvp_maker.py`). |
| Limits are per source IP and Cloudflare location | Rate-limit page | **True:** keys on one IP share counters. Research jobs on the trading IP eat the trading budget. |
| `priceToBeat`: re-fetch at most every 2 s while null | Markets API overview | **True,** and stop after 60 s, then back off. |
| Windows open about 90 s before they start | Crypto FAQ; Time & Sales | **The FAQ says so; our fills say no** (none before `windowStart` in 40.6M fills). |
| Maintenance also falls on other weekdays (Tue Nov 24, 6 to 8 AM ET) | Notices list; trading-hours page | **Unconfirmed:** the notices list did not load. The trading-hours page does say trading "may be paused without prior notice". |
| WebSocket max connection age of 12 to 24 h | Recorder log | **False:** 48 to 61 minutes. |
| RFQs on any instrument with a 3 s maker last look | Combos/RFQ guide | **True.** RFQ events are gRPC-only, and no page says retail keys may quote. |
| BRTI proxy should add v17.0 uncrossing and dynamic spacing | `index/brti.py` | Already does. |

## Ideas

| # | Idea | Verdict after checks |
|---|---|---|
| 1 | Price the last 60 s on the locked-in prints (shifted strike, one-third variance) and quote where others misprice | **Already our fair value (plan 7.3).** A maker cannot capture a mispriced book: a post-only quote at fair value would cross it. All makers earned -0.05c [-0.28, +0.18] in the last 30 s of BTC 5m. What remains is the book-vs-fair-value check, which needs the BRTI proxy recorded beside the US books. |
| 2 | Quote the first seconds, before `priceToBeat` is stamped, when pre-open drift moves fair value off 50c | **Test** (same as first scan's idea 5): stamp delay and book mid against our fair value in the first 10 s. First minute is +0.55c for all makers, found by looking. Needs the proxy recorded. |
| 3 | Sell longshots at 2 to 10c (and buy 90 to 98c) in the last 90 s | **Rejected.** All makers, p <= 0.10 or >= 0.90, last 90 s, Nov 22 to Dec 5 (inferred sides): BTC 5m +0.08c [-0.10, +0.29] (4,006 windows), 15m +0.32c [-0.16, +0.86], against the claimed +1.2 to 2.5c. The same tails earn more earlier in the window (5m +0.34c [+0.18, +0.52]), and each loss is 90 to 98c. |
| 4 | Split all results at the Nov 25 rebate start | **Premise false** (see facts). Split anyway at the fee page's unlabeled note (Nov 26 02:45 UTC, plan question 13), E2 target: BTC 5m +0.24c [-0.11, +0.58] before vs +0.25c [+0.07, +0.44] after; **BTC 15m -0.56c [-1.14, +0.01] before vs +0.39c [+0.09, +0.71] after.** The break date came from the fee page, not the data, but the before side is only 4 days (399 windows), and what the note changed is unknown. Reproduce this row and row 3: `uv run python scripts/us_census_cuts.py`. |
| 5 | Quote the side that earns less rebate volume credit | **Skip.** First scan found no significant side asymmetry in the 0.2 to 0.4 band. |
| 6 | Rest small "catcher" orders 3 to 5c behind the touch for sweeps | Later, as an E3 queue-sim variant. |
| 7 | Clip size from Time & Sales as a sign of uninformed flow | **Cheap census split.** Note that a 1-contract order at 2c or less pays $0.00 after rounding. |
| 8 | Quote RFQs using the 3 s last look | **Probe only** (plan question 15). |
| 9 | Weekday 15:00 to 16:00 ET (BRRNY fixing hour) against a weekend placebo | Well designed, too few weekdays now. Pre-register; test later. |
| 10 | Hourly-contract pinning and live open interest | Skip: we do not record 1h markets. |
| 11 | Hidden fills from live `sharesTraded` increments with no print | **Half confirmed (Dec 6, 19:00 to 21:16 UTC, raw log).** `sharesTraded` steps in book frames were matched to stream prints by exchange time (`lastTradeSetTime` against `tradeTime`). Steps with no print hold 45% of BTC 5m volume and 51% of 15m, and they arrive live: book-step lag after the trade is 77 ms p50, 126 ms p90, about 220 ms p99, against 0.9 s (5m) and 2.2 s (15m) p99 for the print stream. Signal value is unproven. The 5 s mid move in the direction of the touch change is +0.44c after hidden steps (5m; 15m +0.34c), but +0.25c (+0.14c) after every frame with no fill at all, so hidden fills add about +0.2c, with 5-minute-block se of 0.24c (5m) and 0.13c (15m). Needs more days of books. Reproduce: `uv run python scripts/hidden_fills.py 2026-12-06 19 20 21`. |
| 12 | Post-maintenance reopen and synchronized max-age drops | Skip: tiny, and the max-age premise is false. |
| 13 | Coinbase perpetual's Friday 17:00 to 18:00 ET halt | Skip: a few windows a week. |
| 14 | Exact v17.0 replicator as alpha | Reject (the research's own verdict); the proxy already follows v17.0. |
