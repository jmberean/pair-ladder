# $10 plumbing MVP on Polymarket US

**What this is:** a capped live test that proves the trading plumbing end to end:
authentication, market discovery, order create, modify and cancel, post-only behaviour,
the private WebSocket, fills, settlement, reconciliation and the event log.

**What it is not:** Phase 5 of the plan, or evidence about edge. The quotes join the touch
with no fair value model. The plan's research gates (sections 11 and 12) still decide
whether the real strategy gets built. This exception to the gate order was agreed on
2026-11-30 and is limited to the caps below.

## Findings before the first order (2026-11-30)

- **BTC Up/Down is live on Polymarket US production** in 5m, 15m, 1h and 1d windows, plus
  ETH, SOL and XRP. The docs still said 15m and 1h were "preprod" only. This answers
  plan blocker B1 for listing; API trading permission (B2) is still to confirm.
- Markets report `feeCoefficient` 0.11, against the documented API taker Theta of 0.0695.
  The fees page (read 2026-12-04) gives 0.11 as the app/web Tier 1 rate and 0.0695 for
  API orders, with 70% of API taker fees rebated Nov 21 to Dec 31, 2026. Still VERIFY on
  the first taker fill (`commissionNotionalCollected`). Makers pay no fee per the docs.
  Filled resting orders on straights earn tiered maker rebates of up to about 15% of the
  standard fee (gross, before the taker rebate). Combos use a different fee formula and
  their fills earn no maker rebate (quickstart and fees pages, 2026-12-06).
- Upcoming Up/Down windows already exist with status `MARKET_STATUS_CLOSED` and appear
  in the open listing only once they open (seen 2026-12-06). `pl us-record` looks them up
  ahead by slug and checks their fields.
- Tick 0.01 and minimum size 0.01 contracts, read from market metadata.
- BTC 5m book at 01:05 UTC: 2c wide, hundreds of contracts per level.

## Caps (config/live_us.toml `[guard]`)

| Cap | Value |
|---|---|
| Worst-case loss (cash drop + every resting order filled at its worst) | $10 |
| Contracts per order | 5 |
| Net position per market | 10 |
| Open orders | 4 |
| Markets | `cpc-btc-updown-*` only |
| Kill switch | create `data/live_us/KILL`; the maker cancels all and stops |

The guard counts cash in open positions as lost until settlement credits it, so the
budget bounds the session's loss without tracking cost basis.

## Runbook

1. Create an API key at polymarket.us/developer. The secret is shown once.
2. Store it in the macOS Keychain. Each command prompts for the value, so nothing lands in
   shell history:
   ```sh
   security add-generic-password -U -a pair-ladder -s pair-ladder.pm-us.prod.key-id -w
   security add-generic-password -U -a pair-ladder -s pair-ladder.pm-us.prod.secret -w
   ```
3. Read-only check (balances, positions, open orders, current BTC 5m window):
   `uv run pl us-check`. `buyingPower` must cover the run: deposit at least $10 (the
   guard's cap), better $15 to $20 so fees and rounding never block an order. On Dec 6 the
   account held $0.0036.
4. Lifecycle probes. These are post-only orders far from the touch; worst case is one
   contract filled if post-only were ignored. The probe aborts if the book snapshot is
   more than `[maker] max_book_age_s` old, because its post-only and convention checks
   price against the touch:
   `uv run pl us-probe --live`
   It also checks that a good-till-date order expires by itself, and settles the
   short-side convention with two post-only BUY_SHORT orders (0.97 and 0.03: the one that
   rests says which price the venue reads). Then set `[us] short_price_convention` to
   what it reports ("yes" or "no"). `pl us-live` runs the same two checks itself at its
   first open window and uses the answers for that run. Until a check settles the
   convention, no maker opens a short.
5. Maker, for a few windows first:
   `uv run pl us-maker --live --duration 900`
   Events go to `data/live_us/events_<date>.jsonl`. The maker quotes nothing while the
   book snapshot is more than 3 s old (`why: "stale book"` in the tick events), and only
   while |mid - 0.5| is 0.20 to 0.40 (`[maker]` band; the census's best band, untested).

## Still to VERIFY on the wire

- ~~Short-side price convention~~ **Settled Dec 7, 2026: "yes" (the Up price).** Run
  `20261207T151029Z-99286`, Up book 0.91/0.92: post-only BUY_SHORT at 0.97 rested (echoed
  as SELL, OUTCOME_SIDE_NO), at 0.03 rejected. `[us] short_price_convention = "yes"`.
- ~~Whether resting bids reduce `currentBalance`~~ **Settled Dec 7, 2026: they do not**
  (run `20261207T151459Z-356`: balance unchanged with a 26c bid resting).
- Sign of `netPositionDecimal` for a short: negative per the portfolio overview and the
  v2 orders overview ("A NO holding has a negative `netPositionDecimal`"). Confirm on
  the first short fill.
- Cancel-on-disconnect: none documented. The makers cancel on exit. Since Dec 6,
  `pl us-live` quotes good-till-date orders 10 s ahead (`goodTillTime`, sent as RFC 3339
  UTC; the v1 request schema says only "string", and v2 takes `expiration_time_ms`).
  Each is replaced 3 s before it lapses, so a crash or network loss leaves a quote
  resting at most about 10 s. With `[live] require_gtd = true` (default), quoting begins
  only once the run's on-the-wire check has seen the venue expire one; if the GTD check fails
  or the venue rejects GTD mid-run, quoting stops rather than falling back to GTC. Minimum expiry: not
  documented. **Dec 7, 2026 (run `20261207T151029Z-99286`): the venue expires GTD orders
  by itself**, 2 ms after `goodTillTime` (private frame `EXECUTION_TYPE_EXPIRED`, order
  state `ORDER_STATE_EXPIRED`). `GET /v1/order` lags: 160 ms after expiry it still read
  `ORDER_STATE_NEW` with `leavesQuantity` 1, and right after create it returned 404. The
  check now re-reads the order for up to 3 s until a final state. An order that leaves the book without our cancel is looked up, and only
  its `cumQuantity` counts as a fill. Expiries and venue cancels, as in a halt, are
  not fills.
- Private WebSocket message format (the docs mix camelCase and snake_case).
- Rate limit: 20 or 25 req/s per the docs. The client runs at 10. **Dec 7, 2026: Cloudflare
  returned 429 "Error 1015" on `GET /v1/orders/open` after about 345 requests in 60 s (5.7
  req/s) and about 100 in 10 s** (`docs/results/pilot_live_20261207.md`). Window and scope
  (per key or per IP) still VERIFY; plan on about 5 req/s sustained.
- Markets WebSocket (`pl us-record`). Settled on the first live run (2026-12-06, 407
  prints, 878 book frames): camelCase subscribe with string enums works; trade price is
  the Up price for every intent and `side` is the Up-book side (maker and taker always
  opposite); quantity is contracts despite its USD label; prints carry `id`, `state`,
  `outcomeSide` and `action`, and one party's intent is sometimes UNDEFINED; book frames
  are full books (95 to 99 levels) about every 100 ms; prints arrive a median 47 ms
  after `tradeTime`. Unsubscribe is `{"unsubscribe": {"requestId"}}`, acknowledged with
  `{"requestId", "unsubscribed": true}`. No heartbeat arrived in 15 minutes.
  Still open, and it blocks E2 on these prints: **the trade stream misses 32 to 43% of
  volume.** On five 5m windows recorded start to finish, prints summed to 0.572 to 0.675
  of the window's final `sharesTraded` (the public REST book gives the same final
  value). What was ruled out (2026-12-06):
  - Our connection: a trades-only connection (no books) covered the same share.
  - Double counting: about 75% of `sharesTraded` steps equal the prints inside them,
    mint (buy/buy) prints included, so a print counts once.
  - RFQ fills: the unseen volume trades at or through the touch, and the visible book
    shrinks by about 74% of it; `GET /v1/rfqs/trades` returned combo instruments
    (`crossd-...`) only. That endpoint hit a Cloudflare 1015 rate limit after about six
    calls: use it sparingly.
  Leading hypothesis (VERIFY): the retail stream omits fills where neither party is a
  retail-API or app order. Of 23,937 prints, one party's `action` was UNSPECIFIED on
  20,827 and both were known on 3,110, but **none had both UNSPECIFIED**. If so, the
  unseen fills are mostly direct-access taker against direct-access maker, probably the
  better-informed flow, and an E2 on prints alone would overstate maker edge. Ways
  forward: reconstruct unseen fills from `sharesTraded` steps and book depletion
  (side from the side consumed); ask Polymarket whether the stream omits fills and
  whether the daily time-and-sales file has them all; or direct-access market data.
  **Live view of the unseen fills (Dec 6, 19:00 to 21:16 UTC, `scripts/hidden_fills.py`):**
  book frames carry `stats.sharesTraded` with `lastTradeSetTime`. Steps with no print in
  their exchange-time interval hold 45% of BTC 5m volume (15m: 51%) and arrive 77 ms p50,
  about 220 ms p99 after the trade. That beats the print stream's tail (0.9 s and 2.2 s
  p99), so book stats are a complete live volume tape, unsigned. Side comes from the touch.
- **Complete fills exist, without side: the daily Time & Sales file.** Checked
  2026-12-06: on 24 random BTC windows of Dec 5 (16 of 5m, 8 of 15m), the file's summed
  quantity and notional equal the final `sharesTraded` and `notionalTraded` exactly.
  The file list is at `https://www.polymarketexchange.com/files/time-and-sales/manifest.json`
  (403 daily files); each `YYYYMMDD-time-and-sales.csv` covers one trading day, 17:00 to
  17:00 ET, with 4 columns (Transaction Time with ns and ET offset, Symbol = slug, Last
  Price, Last Quantity). It appears about 23:30 UTC on the same day and is about 650 MB
  for all markets. The docs confirm the exchange has no public trade tape ("Trades are not
  disseminated via market data APIs", trader-guide/market-data), so the retail stream is
  presumably built from fills with a retail-side order (hypothesis above, still VERIFY).
  E2 path: all fills from this file; taker side exact where a stream print matches, else
  inferred from recorded books (quote rule plus depletion), with the inference
  calibrated on matched prints. First calibration (Dec 6, `pl us-match`): quote rule
  95.0% (5m) and 98.9% (15m) of stream-sided fill groups correct, tick rule 77.4% and
  76.3%, sweep about 50% (`docs/results/e3_first_run_20261206.md`). Fetch the manifest
  with `Accept-Encoding: identity`: on Dec 6 CloudFront's gzip copy still listed the
  previous day's files minutes after the new file was published.
- **Latency from New York (Dec 6, `pl us-latency`):** book frames 46 ms p50 and 152 ms
  p99 after transactTime; prints 54 ms p50 but 1.76 s p99 after tradeTime (the trade
  stream lags in bursts); public REST 17 ms p50, 85 ms p99; NTP offset under 1.1 ms.
- **Connection age limit:** the markets WebSocket closes connections with code 1001
  "max connection age" (seen after about 1 h 35 min on Dec 6); the recorder reconnects
  and resubscribes within a second.
- **Other coins:** ETH, SOL and XRP Up/Down slugs use their own prefixes
  (`cpceth-eth-updown-5m-...`, `cpcsol-...`, `cpcxrp-...`). Dec 5 volume per 5m window:
  ETH about $2.7k, SOL and XRP about $1k, against BTC's $99k.
- Two access tiers exist: the Retail API we use, and direct market access to the
  Polymarket Exchange (docs "Trader Guide": Private Key JWT, gRPC market data and
  order streaming, trade search, drop copy). Onboarding terms are unread. The fastest
  makers are likely on the direct tier.
- `POST /v1/orders` and `POST /v1/order/{id}/modify` (`UsClient.create()` and `modify()`)
  now send a fresh `uuid4` `Idempotency-Key` header per logical call (never logged or
  recorded). Creates and modifies are still never retried (`retry=False`).
