# Instrument scan: where else could a maker earn an edge? (Dec 8, 2026)

Research only. No orders, no keyed requests, no Kalshi data. Two full Time & Sales days (file 20261206 = Dec 5 17:00 to Dec 6 17:00 ET; file 20261207 = Dec 6 17:00 to Dec 7 17:00 ET), every Polymarket US market, plus recorded books on Dec 6 to 8 for crypto. Scripts are in `scripts/instrument_scan/`; tables in `data/scan/out/`.

Labels: CONFIRMED (computed here), PRIOR (from an existing doc, cited), HYPOTHESIS.

## Answer

No instrument shows a proven edge yet. The most promising maker candidate is the 1-hour BTC Up/Down market: a 1 c spread, a settlement number that is positive on tick-rule sides (+0.38 c, n = 45 windows, CI spans zero), and flat short-horizon markouts. Second is the NFL and CFB game-winner moneylines, which carry most non-crypto volume and are calm, but have no fair value model and almost no settled outcomes measured yet. Third is the many small NFL and NBA spread and total markets, which are mostly pre-game. BTC 5m stays the baseline: it has the best-measured tick-rule settlement number (+0.18 c, CI [-0.01, +0.36], 547 windows), and it is the market where we already know we lose the race.

Two caveats change how to read everything below. First, every side is inferred from the tick rule (PRIOR: 77% right on BTC 5m), which biases the numbers. Second, print-based markouts on wide books are inflated by bid-ask bounce, so only settlement numbers are free of that bias. Most of the short-horizon markouts in the tables are bounce-contaminated and should not be read as edge.

## Ranking

| Rank | Candidate | Why it ranks here | The one number | Status |
|---|---|---|---|---|
| 1 | BTC 1h Up/Down | 1 c quoted spread, 69% of frames at one tick, touch about 200 contracts, low latency sensitivity by construction | Settlement +0.38 c, CI [-0.32, +1.07], n = 45 windows (CONFIRMED, tick-rule) | Gate A of `docs/plan_1h_test.md` still open |
| 2 | NFL and CFB game-winner moneylines | Largest non-crypto volume ($15.1M and $6.5M a day), 30 s markouts flat, pre-jump volume only 4 to 6% | 30 s markout NFL -0.03 c, CFB +0.09 c (CONFIRMED, prints); settlement unmeasured (6 to 13 games) | No fair value; no books recorded |
| 3 | NFL and NBA spread and total markets | Many small markets, mostly pre-game (12 to 19% in-play), Roll 0.9 to 1.2 c | Roll 0.93 c on 1,447 NFL spread markets (CONFIRMED, prints) | Settlement unmeasured; per-market volume about $2k to $3k a day |
| baseline | BTC 5m | Best-measured tick-rule settlement, but thin and already tested live | Settlement +0.18 c, CI [-0.01, +0.36], n = 547 windows (CONFIRMED, tick-rule) | Known: we lose the race (PRIOR) |

## Top three in detail

### 1. BTC 1h Up/Down

**What would need to be true.** The 1 c spread is real and stable, makers earn it at settlement, and we can rest at the touch without being picked off in the first minute. Hourly settlement makes the 65 ms race matter far less than on 5m.

**Evidence for.** $837k a day, 1,623 fills an hour, median 10 contracts a fill. Quoted spread median 1.0 c, 69% of recorded frames at one tick, touch 210 bid and 202 ask (median L1). Settlement +0.38 c [-0.32, +1.07] on 77,817 fills over 45 windows (CONFIRMED, tick-rule). 30 s markout -0.06 c and 5 s +0.05 c (bounce is small at 1 c, so these are close to informative). PRIOR: the 1h census on Nov 22 to Dec 6 gave +0.32 c [-0.12, +0.75] (`docs/results/census_1h_20261207.md`), consistent with this.

**Evidence against.** Settlement interval spans zero. Out-of-sample on Nov 8 to 21 the ETH 1h edge did not replicate (PRIOR, `docs/results/conclusion_20261208.md`). Pre-jump share of volume is 29%, so a move arrives before about a third of fills. 1d and 1h books were recorded for only 14 windows.

**Cheapest next test.** Gate A on Dec 9 to 10 Time & Sales (quote-rule sides from the 1h books recorded since Dec 7 23:35 UTC), then the calibrated replay of our own quotes (Gate B). Power (CONFIRMED, window-level, settlement SD 2.08 c per window): 136 windows detect +0.5 c at 80% power and 5% two-sided; 34 windows detect +1 c. At 24 windows a day that is about 6 days for +0.5 c and about 1.4 days for +1 c.

**Build cost.** Low. `--horizon 1h` already exists in the app; the open items are the 1h window lookup and params (in the plan) and the book recording, which is already running. Gate A needs no new code.

### 2. NFL and CFB game-winner moneylines

**What would need to be true.** We have a fair value that beats the market's price on these games (a model or a licensed odds feed), and the maker spread is captured faster than a sports move is repriced. Tick-rule settlement needs to be positive on many more games than we have.

**Evidence for.** NFL $15.1M a day across 40 games (5,029 fills an hour, median 30 contracts, 93% of notional in fills of 100 or more). Roll spread 0.60 c on NFL (median tick 0.25 c), 1.29 c on CFB. 30 s markouts: NFL -0.03 c, CFB +0.09 c. Only 4% (NFL) and 6% (CFB) of volume prints just before a 3 c move (CONFIRMED). Tick 0.25 c (NFL) and 0.5 c (CFB) are rules from the listing, not regime fields.

**Evidence against.** In-play share is 80% (NFL) and 93% (CFB), so most fills happen while the game moves; an in-play maker pays for information it does not have. Settled outcomes are known for only 13 NFL and 6 CFB games, so the settlement numbers (NFL -0.30 c, CI [-2.97, +2.37]; CFB +1.10 c, CI [-0.36, +2.57]) are not evidence. Fees are 0.11 times p times (1 - p) on the taker side (listing), so makers pay none, but a fair value needs a source.

**Cheapest next test.** Record books for the NFL and CFB moneylines through a Sunday and a Saturday (needs the sports markets added to `us-record`; the markets WebSocket is keyed, so this is a user decision). Pair each book with a licensed odds reference and measure the maker P&L at settlement. Power (CONFIRMED, per game): settlement SD 2.86 c for CFB, so 65 games detect +1 c and 257 games detect +0.5 c. CFB had 27 games over two days, about 13 a day, so about 5 days for +1 c and about 19 days for +0.5 c. NFL has a settlement SD of 6.8 c per game (13 games, unstable): roughly 367 games for +1 c, about 18 days at 20 a day.

**Outside reference and terms (checked, not legal advice).** The listing shows the providers behind these markets as SportsDataIO, Sportradar and OpticOdds. The Odds API terms (fetched Dec 8): research and analytical dashboards are permitted, storing data is permitted, commercial use is allowed when the data is not the product being sold, and reselling the raw data as a standalone product is prohibited; the key can be revoked on suspected resale. SportsDataIO's terms (fetched Dec 8): modelling is allowed, but betting analytics and any business-run product require a commercial licence (personal use only under its Discovery Lab product). Sportradar and OpticOdds terms were not checked. Sportsbook lines scraped from websites are excluded here.

**Build cost.** High. No fair value model exists for sports, so this is a new project: an in-play-aware model, an event feed, a sports risk layer (halts, delays, late scores), and a recorder for sports books. Not a parameter change to the existing app.

### 3. NFL and NBA spread and total markets

**What would need to be true.** Many small lines, each with a spread of about one to two ticks and calm prices, earn the spread pre-game, and a line-level fair value can be produced from a parent game model. Adverse selection stays small when fills come before the game starts.

**Evidence for.** NFL spreads $5.2M a day over 1,767 markets; NFL totals $2.5M over 2,408 markets; NBA spreads $2.1M over 1,461 markets. In-play share is 12 to 19% for NFL spreads and totals, which is far lower than the moneylines. Roll 0.93 c (spreads) and 1.19 c (totals). Only 11% (NFL spreads) and 16% (NFL totals) of volume prints before a 3 c move (CONFIRMED).

**Evidence against.** Per-market volume is small: about $2.9k a day on an NFL spread market and $1.0k on a total. Settled outcomes exist for 8 to 13 games, so the total's -9.2 c settlement (CI [-25.6, +7.2]) is not usable. The outcome mapping is correct on every decided record we checked (125 game winners, 59 spreads, 28 totals, 25 soccer: agreement 100%, `data/scan/out/outcome_agreement.csv`), so that number is a real tick-rule result on few games, not a bug.

**Cheapest next test.** Record books on the top 20 NFL spread and total lines for two Sundays, then the same Time & Sales check. Power (CONFIRMED, per game): the NFL spread settlement SD is 15.5 c on 13 games, which is not usable; the 30 s markout SD is 0.28 c, so 3 games detect +0.5 c and 1 game detects +1 c, but these are bounce-biased markouts, not settlement. Realistically, settlement power needs 1,887 games for +1 c, which is not reachable in this season.

**Build cost.** High, and larger than rank 2: one fair value per line, many lines, and per-line risk limits.

## Ruled out, with the number

| Instrument | Number | Reason |
|---|---|---|
| BTC 15m | Settlement -0.08 c, CI [-0.42, +0.27], n = 183 windows; 96% of frames at one tick | No spread to earn; no edge |
| SOL 15m | 5 s markout -0.24 c, 30 s -0.51 c (prints, bounce would make these more positive, not less) | Negative after bounce |
| Tennis ITF and esports (itfwo, itfme, cs2) | 30 s markout SD 11 to 13 c per game (ITF); 17% to 23% of ITF volume and 33% of CS2 volume printed just before a 3 c move | Thin and jumpy; the positive ITF markouts (+0.23, +0.42 c) are print-based and bounce-inflated, so they do not count as edge |
| Soccer winners (LaLiga, EPL, Serie A) | 30 s markouts +0.12, -0.14, +0.02 c; 5 min -0.88, -0.34, -0.19 c (prints); settlement on 2 to 5 games | Not ruled out and not evidenced either: no settlement sample |
| Hashed `crossd-` markets | 16% of notional, 661k distinct slugs, 132 contracts median a fill; 10 of 10 sampled slugs return 404 from the public market endpoint | Cannot classify; not tradable on public metadata; not a standing quote market as far as we can see |
| XRP 1h and ETH 1h | Quoted spread 5 c, touch 40 contracts, $7k and $27k a day, about 63 and 140 fills an hour | Wide, but thin: 100 contracts at 50 c is a large share of an hour's volume. Settlement numbers are PRIOR only (XRP +2.8 c, ETH +1.1 c) and the out-of-sample check failed to replicate (`conclusion_20261208.md`). Kept as a variant of rank 1, not a separate candidate |

## Crypto Up/Down family (16 instruments)

Volume and fills from the two full Time & Sales days (CONFIRMED). Quoted spread and touch from recorded books, open frames with both sides (CONFIRMED, Dec 6 to 8). AT touch is the share of fills printed exactly at the best bid or ask on a book-covered frame; the rest of the covered sample is BEHIND the touch (15% to 31%); 31% to 50% of fills have no book frame in the 2 s window. Settlement is tick-rule, from settled records for BTC only. Fee coefficient 0.11 in every record (listing and BTC records).

| Instrument | $/day | Fills/hr | Contracts/fill | Roll c | Quoted c (median) | One tick | L1 touch bid/ask | AT touch | Contracts/window (median) | 5 s mkt | 30 s mkt | Settlement c (n windows) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC 5m | 22,951k | 52,579 | 9.1 | 0.89 | 1.0 | 87% | 314 / 315 | 36% | 154,781 | +0.29 | +0.23 | +0.18 [-0.01, +0.36] (547) |
| BTC 15m | 7,052k | 78,543 | 0.3 | 0.35 | 1.0 | 96% | 322 / 303 | 34% | 140,459 | +0.10 | +0.04 | -0.08 [-0.42, +0.27] (183) |
| BTC 1h | 837k | 1,623 | 10.1 | 1.11 | 1.0 | 69% | 210 / 202 | n/a | n/a | +0.05 | -0.06 | +0.38 [-0.32, +1.07] (45) |
| BTC 1d | 117k | 167 | 3.4 | 0.97 | 1.0 | 85% | 261 / 500 | n/a | n/a | +0.07 | -0.08 | no record |
| ETH 5m | 646k | 7,023 | 0.5 | 1.19 | 2.0 | 49% | 40 / 40 | 29% | 3,893 | +0.30 | +0.19 | not measured |
| ETH 15m | 604k | 7,100 | 1.4 | 0.56 | 1.0 | 85% | 63 / 62 | 38% | 15,379 | +0.19 | +0.05 | not measured |
| ETH 1h | 27k | 140 | 5.0 | 1.86 | 5.0 | 3% | 40 / 40 | n/a | n/a | +0.19 | +0.08 | not measured |
| ETH 1d | 14k | 31 | 3.0 | 1.56 | 2.0 | 40% | 250 / 496 | n/a | n/a | +0.03 | +0.02 | not measured |
| SOL 5m | 281k | 5,122 | 0.3 | 1.02 | 2.0 | 32% | 16 / 15 | 26% | 1,646 | +0.58 | +0.72 | not measured |
| SOL 15m | 90k | 1,146 | 0.6 | 1.14 | 2.0 | 41% | 12 / 15 | 37% | 1,343 | -0.24 | -0.51 | not measured |
| SOL 1h | 11k | 85 | 2.3 | 2.30 | 5.0 | 3% | 40 / 40 | n/a | n/a | +0.11 | -0.01 | not measured |
| SOL 1d | 1k | 17 | 0.0 | 2.59 | 3.0 | 9% | 350 / 2,175 | n/a | n/a | +0.07 | -0.08 | not measured |
| XRP 5m | 298k | 2,840 | 0.6 | 1.32 | 2.0 | 36% | 26 / 26 | 30% | 1,789 | +0.22 | +0.45 | not measured |
| XRP 15m | 80k | 1,236 | 1.0 | 1.16 | 2.0 | 34% | 15 / 15 | 43% | 1,523 | +0.28 | +0.45 | not measured |
| XRP 1h | 7k | 63 | 5.0 | 2.76 | 5.0 | 1% | 40 / 27 | n/a | n/a | +1.34 | +2.37 | not measured |
| XRP 1d | 2k | 13 | 0.2 | 3.22 | 3.0 | 2% | 2,000 / 2,025 | n/a | n/a | +0.09 | -0.63 | not measured |

Reading. Ticks are 0.01 for every crypto market. Price-ladder markets (`cpc-btc-above-...`, 1,535 markets, $0.32M a day) were not analysed beyond volume. The alt markets' markouts at 2c to 5c spreads are mostly bounce (a print at the bid after a print at the ask shows a 2c to 5c markout with no information), so none of the alt markouts count as edge here. Settlement for ETH, SOL and XRP on these days is not in the records (the settle fetch stopped at Nov 21 for those coins); a final-print proxy was computed but is self-referential and not reported.

Latency (PRIOR, not re-run). BTC 5m book moves 0.5 to 1.5 s before every external feed (`docs/results/leadlag_fair_filter_20261207.md`). Alt 5m mids show 45% to 67% of BTC's 1 s move at t0 and 82% to 94% by +100 ms (`notes.md`, 2026-12-07). 99.5% of our live price improvements were beaten within about 240 ms (`conclusion_20261208.md`). For 1h and 1d there is no lead test yet; the markout evidence above (flat 5 s and 30 s on BTC 1h) is consistent with a slower race but is not a test of it.

Competition and queue. The share of fills at the touch is in the table. Back-of-queue fill rates: PRIOR for BTC 5m and 15m (`docs/results/e3_first_run_20261206.md`): a back-of-queue phantom filled 164 contracts a window on 5m and 91 on 15m, with edge +0.35 c [-3.45, +3.44] and +0.73 c [-1.62, +3.41]. Not computed for the other instruments (queue simulator not run on them).

Capacity at $10 to $100 risk. BTC 5m and 15m touch depth (about 300 contracts on each side) and window volume (140k to 155k contracts a window) exceed any size we would quote. BTC 1h: about 16k contracts an hour, enough. ETH 1h and XRP 1h: 700 and 300 contracts an hour, so a $100 maker (about 100 contracts at 50 c) would be a large share of the market. Alt 5m and 15m: 1,300 to 15,000 contracts a window, enough at $10 to $100.

## Structural and relative-value checks (Q2)

1. 15m versus its third 5m window (same settlement number, PRIOR: all 2,125 settled pairs in `notes.md`). Re-run of the existing parity check on the recorded books (`scripts/r7_w3_parity.py`, CONFIRMED on Dec 6 to 8): BTC 73 windows (about 6.1 h of the third 5m window), 3 windows with a net-positive strict inversion, 58 frames at 100 ms; ETH 70 windows, 3 windows, 49 frames; SOL 71 windows, 4 windows, 774 frames; XRP 72 windows, 6 windows, 109 frames. Net edge median per window 0.27 to 0.82 c. These net figures use the script's 70% rebate. The configured gross fee is 0.11 times p times (1 - p) per leg, which is 2.75 c a leg at p = 0.5 with no rebate credited (`config/live_us.toml`). Using the script's own maximum net edge (3.39 c) plus its rebate-era fee (1.04 c for two legs at 0.5) gives a gross inversion of about 4.4 c, below the 5.5 c two-leg gross fee at p = 0.5 (HYPOTHESIS: the arithmetic is right, a full re-run at the gross fee is the proper check, not done). Both legs must be taken, so it is a taker strategy anyway. Verdict: ruled out for a maker.

2. 1h versus its 5m and 15m sub-windows. The first 5m window shares the 1h window's K, but the 1h settles on the hour-end print, and the 5m settles on its own end print. Outcomes are not identical, so there is no deterministic bound (CONFIRMED by construction). Any consistency test needs synchronous books on the 1h and 5m markets; not run here.

3. 1d versus 1h. The 1d and the last 1h window (21:00 to 22:00 UTC) share the 22:00 UTC print. The outcomes are correlated, not identical. Not tested.

4. BTC versus alts. PRIOR (above): the alts reprice with BTC 5m at the same time, so there is no lead for a 65 ms maker to trade.

## Non-crypto markets (Q3)

Volume by category, two days, CONFIRMED (`scripts/instrument_scan/daily_split.py`, `bucket_scan.py`):

| File | Total notional | Sports | Crypto | Hashed `crossd-` | Other |
|---|---|---|---|---|---|
| 20261206 (Dec 6 Sunday NFL) | $147.7M | 61% | 22% | 17% | 0.1% |
| 20261207 (Dec 7 Monday) | $101.5M | 51% | 34% | 15% | 0.7% |

Sports dominates volume but not on every day: the Sunday NFL load shifts toward crypto on Monday. The two-day average by bucket (per day):

| Bucket | $/day | Markets | Fills/hr | Contracts/fill | Fills at or under 10 contracts | Roll (c) | Tick (c) | In-play | Pre-jump share | 30 s markout (c, prints) | Settlement (c, games) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| NFL game winner | 15.1M | 40 | 5,029 | 30.4 | 27% | 0.60 | 0.25 | 80% | 4% | -0.03 | -0.30 (13 games, unstable) |
| CFB game winner | 6.5M | 27 | 2,547 | 41.4 | 25% | 1.29 | 0.5 | 93% | 6% | +0.09 | +1.10 (6) |
| NBA game winner | 5.4M | 44 | 1,586 | 33.0 | 28% | 0.99 | 1.0 | 85% | 8% | +0.08 | +0.28 (12) |
| ATP game winner | 4.7M | 207 | 2,760 | 17.0 | 43% | 0.98 | 1.0 | 78% | 13% | +0.07 | +0.84 (41) |
| CBB game winner | 2.9M | 237 | 2,757 | 20.0 | 36% | 0.93 | 1.0 | 68% | 21% | +0.21 | +1.01 (23) |
| NFL spread | 5.2M | 1,767 | 9,895 | 0.5 | 84% | 0.93 | 0.5 | 19% | 11% | +0.07 | -0.11 (13, unstable) |
| NFL total | 2.5M | 2,408 | 8,509 | 0.3 | 89% | 1.19 | 0.5 | 12% | 16% | +0.06 | -9.20 (8, unstable) |
| NBA spread | 2.1M | 1,461 | 4,099 | 0.1 | 84% | 0.97 | 1.0 | 6% | 20% | +0.09 | +9.93 (3, unusable) |
| NBA total | 2.0M | 2,161 | 5,048 | 0.1 | 89% | 1.35 | 1.0 | 3% | 23% | +0.27 | -3.83 (3, unusable) |
| ITF women game winner (itfwo) | 1.4M | 280 | 1,696 | 4.0 | 61% | 1.75 | 1.0 | 36% | 17% | +0.23 | +2.49 (9) |
| ITF men game winner (itfme) | 1.0M | 417 | 1,407 | 1.9 | 66% | 3.97 | 1.0 | 44% | 23% | +0.42 | -1.05 (7) |
| LaLiga winner (soccer) | 0.9M | 169 | 713 | 10.9 | 49% | 1.47 | 1.0 | 62% | 8% | +0.12 | +1.98 (5) |

Tick is in cents and differs by market (0.25, 0.5 or 1 c in the fetched sample), so it is a per-market rule, not a constant. Settlement column: mean maker P&L per contract at settlement on tick-rule sides; "games" is the number of games with a settled outcome, and anything under about 20 is not usable. Fee coefficient is 0.11 on every fetched sports record.

Per-market power, not per-category. Settlement SD per game (CONFIRMED): NFL 6.8 c, CFB 2.9 c, NBA 14.4 c (12 games, unstable). Windows to detect +0.5 c and +1 c at 80% power, 5% two-sided: CFB 257 and 65 games; NFL 1,466 and 367 games (settlement) or 264 and 66 games (30 s markout SD 2.9 c). Settlement needs a sample that does not exist yet for sports.

Price jumpiness and time to resolution. Calm sports are the NFL and CFB game winners (4% and 6% of volume before a 3c move), then the NBA. Thin tennis and esports are the most jumpy (17% to 33%). Median listed life from start to end is long for the winner markets (about 150 to 350 hours, because they list days ahead), so time to resolution is not the constraint; the in-play window is.

Outside reference prices. See the terms paragraph under rank 2. Sports lines are the only obvious outside fair value; for crypto the reference is the index itself.

## Rule and listing facts

- Fee coefficient: 0.11 in every record fetched (sports and crypto, Dec 6 to 7). The fee is taker-only in our accounting; we do not know the maker fee from the listing alone.
- Tick: 0.01 for crypto; 0.0025, 0.005 or 0.01 for sports by market (the old 0.001 on the Nov listing is not used for December).
- Halts and delays: not observable from Time & Sales. The only timing field is `gameStartTime`, which gives the in-play share. No halt data was collected.
- Crypto: window lengths 5m, 15m, 1h, 1d; the hashed `crossd-` markets are not on the public market endpoint (404).

## Coverage: what could not be computed, and why

- Quote-rule sides and books for sports and all non-crypto: no sports books are recorded (the markets WebSocket is keyed), so spreads come from prints only (Roll), and touch position is unknown. Sides are tick-rule everywhere outside the crypto book days.
- Markouts at 5 s to 30 min are print-based. On wide books they include bid-ask bounce. Only settlement is free of that bias.
- Settled outcomes: BTC records (all dates), the 280 fetched non-crypto and ladder records (all resolved: 250 sports, 30 crypto ladder), and no ETH, SOL or XRP up/down records after Nov 21. Only 13 NFL and 6 CFB games have an outcome in the fetched set for the moneylines, so settlement numbers for sports are mostly missing or unusable; they are marked.
- Hashed `crossd-` markets (16% of notional): all 10 sampled lookups returned 404 from the public market endpoint, so their nature is unverified.
- Listing pagination: the public listing is ascending by start date and does not reach December 2026 within reasonable request counts (about 125 pages cached, through May 2026, not used). Per-market metadata came from 290 targeted lookups instead (1.2 s apart).
- Queue and back-of-queue fill rates for anything except BTC 5m and 15m: not run (PRIOR only).
- Price-ladder markets (`cpc-btc-above-...`): volume only.
- Two days only. Dec 6 was a Sunday with heavy NFL; Dec 7 was a Monday. The day split is the only variation we have.
- Relative value: no consistency test on 1h, 1d or ladder markets; the 15m versus 5m check is the existing script re-run, and the fee arithmetic is a hand calculation on its output.

## Scripts and outputs

- `scripts/instrument_scan/tns_profile.py`: family profile of one full day.
- `scripts/instrument_scan/tns_ingest.py`: both raw files to parquet (`data/scan/tns_fills/`).
- `scripts/instrument_scan/fetch_listing.py`: the cached listing pages (`data/scan/listing/`; superseded, not used by the scan).
- `scripts/instrument_scan/fetch_slugs.py`: 290 per-market lookups (`data/scan/slug_meta/`, `data/scan/slug_list.txt`).
- `scripts/instrument_scan/bucket_scan.py`: buckets, Roll, markouts, settlement, jumps, in-play (`data/scan/out/bucket_summary.csv`, `fills_annotated.parquet`).
- `scripts/instrument_scan/crypto_books.py`: quoted spread and touch depth (`data/scan/out/crypto_books.json`).
- `scripts/instrument_scan/crypto_touch.py`: share at the touch and contracts per window (`data/scan/out/crypto_touch.json`).
- `scripts/instrument_scan/check_outcomes_power.py`: outcome-mapping agreement and window power (`outcome_agreement.csv`, `power_by_bucket.csv`).
- `scripts/instrument_scan/daily_split.py`: day-to-day category split.
- Existing script run: `scripts/r7_w3_parity.py` (output in this report, Q2).
- Raw downloads: `data/scan/tns_raw/` (two full CSVs, about 1.27 GB).

## Lead's check (Dec 8)

- **The power numbers describe the market-wide census, not our own P&L.** `check_outcomes_power.py` takes the SD of each window's mean maker P&L per contract over all makers' fills, which nets buys against sells (BTC 1h: 2.08 c). Our own book holds a few contracts with a net direction, and its per-window SD is tens of cents (live BTC 5m: settle intervals of ±3 to ±10 c on 2 to 5 windows). "136 windows for +0.5 c" is therefore a Gate A census budget. A live or paper test of our own quoting needs far more windows.
- **Tick-rule sides** carry a known downward bias on BTC 5m (-1.13 c, `e2_e3_bias_and_attribution.md`). The crypto settlement numbers are probably lower bounds; the sports ones have no bias estimate at all.
- **Ranking accepted as a shortlist, not a finding.** BTC 1h is #1 because it is the cheapest to test (code and recorder exist; Gate A needs no new code), not because its +0.38 c [-0.32, +1.07] is evidence. Its touch is about 200 contracts at one tick 69% of the time, so the queue race is the same kind as on 5m, only slower. Sports would be a new project (fair value, licensed odds, a sports recorder) and is a user decision.
- **Unverified:** BTC 15m shows more fills per hour than 5m with a median of 0.3 contracts per fill (fractional fills); plausible but not checked. The `crossd-` markets (16% of notional) remain unidentified.
