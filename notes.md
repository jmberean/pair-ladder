# Notes: what we've learned

A running record of things learned along the way: venue behaviour seen on the wire,
gotchas, operating lessons and decisions. Newest first within each section, each with a
date and a pointer to the evidence. When an entry turns out wrong, strike it through and
say what replaced it. Longer write-ups live in `docs/results/`; the plan's status table
tracks state, this file tracks knowledge.

## Handoff (2026-12-07, ~22:20 UTC, third session)

**Where we are.** BTC 5m market making at our speed looks structurally adverse: Polymarket's
book leads every feed we have (fastest exchange book by ~100 to 200 ms), so our resting quotes
fill mainly when stale (live 30 s markout -5 to -7c over 71 fills). The edge on every product
goes to the maker at the front of the touch. An alt-coin mode (`--asset eth|sol|xrp`) was built
and paper-tested for an hour per coin: inconclusive per contract with 7 to 8 windows (30 s:
XRP -6.1c, ETH -2.0c, SOL +1.3c, intervals ±6 to 12c), and mechanically we still fill behind one
fast maker, so no live alt test on that design. PR #3 merged to `main`; branch `alt-coin-test`
holds 6 commits since (not pushed): stream unsubscribe fix, z-space spot shift, gamma p(1 - p)
skew and exits (`inv_gamma = 0.02`), cluster-t run intervals, Student-t link (null), alt paper
results. 815 unit tests and 71 fault drills pass. Recorders running detached: `us-record`,
`stream-brti`, `record-signals` (now also ETH/SOL/XRP-USD). chrony fixed (polls 16 to 64 s).

**Open decision (the user's):** one more narrow paper attempt ("quote only when we'd be first":
step inside 3c+ spreads or only with ~0 queue ahead), or adopt Gemini's stop criteria and stop
market making on these products. Gemini round 7 (our problem and conclusion, asking for
solutions) is drafted for the user to paste; its answer lands in `gemini_resp.md`; vet every
claim against code and data before acting (rounds 1 to 6 verdicts in
`docs/results/gemini_review_assessment_20261207.md`; it made checkable errors in rounds 2, 5, 6).

**Next.** Push `alt-coin-test` and open a PR when the user asks. A live run to confirm the
netting fix on the wire (any live run under the $10 guard; netting caused both Dec 7 K11
trips). Resume the alt settle fetch only if the alt census still matters. Pending smaller items:
pause calibration by marginal markout (needs a strict trade-through replay), Crypto.com alt
books, the BTC-jump cross trigger for alts.

## Handoff (2026-12-07, ~17:30 UTC, second session)

**Done this session (merged to `main` as PR #3; now on `alt-coin-test`):** K7 times the venue wire only;
moneyness band float-edge fix and 2c keep hysteresis (`band_hysteresis = 0.02`); paper order
ids unique per session; `analytics/tape.py`, `analytics/leadlag.py`, `analytics/fair_filter.py`
with tests. Results: Polymarket's book leads all our feeds (fastest single book by ~100 to 200 ms,
the median nowcast by 0.5 s+), venue-only moves don't revert, so deep quotes on BTC 5m are
filled by information (`docs/results/leadlag_fair_filter_20261207.md`). ETH/SOL/XRP books are
thin and wide with flow: the leading candidate (round 4 in
`docs/results/gemini_review_assessment_20261207.md`). 789 unit tests and 71 fault drills pass.

**Update ~19:20 UTC:** pilot ran twice (rows below); both stops were K11 false trips from venue
netting, now fixed (`position_flow`). Gemini round 5 moved the alt plan: census on recorded-book
days only (~5 days, decide around Dec 11 to 12), record each alt's spot first. Next: restart
`record-signals` to pick up ETH/SOL/XRP; a short live run to confirm the netting fix; a census
mode that drops tick-rule sides; daily census reruns as Time & Sales files land (~23:30 UTC).

**Next, in order (as written at 17:30).**
1. Pilot run (operator launches in a terminal, nothing else using the API from this IP):
   `caffeinate -dims uv run pl us-live --live --duration 3600 --ui-port 8765 --flatten-on-stop`
   then `uv run python scripts/collect_run.py` and add the row below from `report.txt`.
   What to check against runs 3 and 4: cancels by reason (band cancels should fall from ~1/3);
   K7 trips (should be ~0, ack stats now venue-only, `wait_ms` logged on placed/canceled);
   quote life and req/s; fills, 5 s and 30 s markouts, cancel races; and whether each fill
   came within ~2 s of a 2c venue jump (`analytics/leadlag.find_jumps` on the run's window).
2. Resume the alt census (settle fetch was stopped at ETH Nov 24 to free the IP; idempotent):
   `uv run pl us-settle --start 2026-11-22 --end 2026-12-06 --products eth-5m,sol-5m,xrp-5m --rps 4`
   then `uv run pl us-census --product eth-5m --start 2026-11-22T00:00 --end 2026-12-07T00:00`
   (and sol-5m, xrp-5m). Sides before Dec 6 are tick-rule (77%, known bias).
3. Decisions for the user: adopt Gemini's 14-day stop clock for BTC 5m (gate 1, a free feed that
   beats our cancel to a venue jump, already fails); buy CME BTC futures history (a few dollars)
   for the last feed-rescue check; commit and push the branch.

## Handoff (2026-12-07, ~16:40 UTC)

**Where we are.** Four short live pilot runs today on BTC 5m under the $10 guard: 12 fills, P&L
-$0.18, cash $34.8236, account flat with no open orders. Mechanically sound after six live-found
fixes (expiry-check lag, quote churn, rate limit, cancel-all race, short-margin cash, halt vs
flatten). Profitability unknown: too few fills; 5 s markouts lean negative (adverse selection in
trends). Branch `pre-pilot-audit`, 14 commits ahead of `main`, not pushed. All 758 unit tests
and 71 fault drills pass.

**Next, in order.**
1. A 1-hour live run to get fills:
   `caffeinate -dims uv run pl us-live --live --duration 3600 --ui-port 8765 --flatten-on-stop`
   (no clock step needed now: chrony). Watch it with `python3 -u ops/watch/watch_live.py`
   (fills, rejects, latched halts, crashes; K1/K3 noise only in a 2-min heartbeat) and
   `python3 -u ops/watch/watch_rate.py` (requests/s per minute, any 429). After it:
   `uv run python scripts/collect_run.py`, read `data/live_us/runs/live/<run>/report.txt`, add
   the row below.
2. Small fixes queued: ~~K7 should time the venue only~~ (done Dec 7: wire time from the
   client, limiter wait logged as `wait_ms`); the dashboard's old "Session P&L"
   marks a position with no mid at 0 (use the Portfolio strip's marking); K3 trips several times
   a run (in-process nowcast residual 0.8 to 0.9 bp vs 0.67 bp in research): find out why.
3. Decision for the operator: raise K12 from 5 ms to ~20 ms (plan parameter; acks are ~65 ms).
4. Tape studies (Dec 7): Polymarket leads all our feeds by 0.5 to 1.5 s and venue-only moves do
   not revert (`docs/results/leadlag_fair_filter_20261207.md`): the overshoot idea is dead and
   the strongest evidence yet against quoting from our feeds. Round 4 to Gemini drafted.
   Gemini's review came back (`gemini_resp.md`); verdict per item in
   `docs/results/gemini_review_assessment_20261207.md`. Its main premise (we join a 450-deep
   touch) is wrong: we rest 2 to 3 ticks back. Accepted items become offline tests on recorded
   data; nothing changes live settings until one passes.
5. Push the branch and open a PR when the user asks.

**How the user wants to work.** Short prose updates like a colleague in a meeting (global
CLAUDE.md "Communication"); stay quiet while monitoring unless something needs them; ask before
stopping a live run unless they have said to stop if needed; build risky order-path code
yourself, delegate only isolated work to subagents and review it; run a short paper session
after any order-path change.

## Current performance and KPIs

Updated after every run from its `report.txt` (`scripts/collect_run.py`). The first table is
the running total for live; the run tables keep one row per run, newest first. Gate
thresholds are in `scripts/pilot_report.py`; at pilot sizes most read `insufficient-n`.

**Live totals (as of 2026-12-07, 6 runs):** 408 quotes placed, 71 fills (incl. 1 recovered by
K9 and 2 operator flattens), venue cash $34.4736 (-$0.54 since the first run's $35.0136), 0
rejects, 0 post-only rejects, 0 429s since the rate fix. Halts: K9 once (cancel-all bug,
fixed), K11 three times (short margin, then venue netting twice; both fixed).

| Run (live) | Code | Min | Placed | Fills | Uptime | Quote life p50 | Ack p50/p95 ms | Req/s | P&L | Stop |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261207T174826Z-19848` | band fix, dirty | 4.5 | 31 | 12 | 21% | - | 69 / 84 | - | +$0.28 cash | dashboard stop; K11 latched 17:51:50 (venue netting, fixed) |
| `20261207T172759Z-18009` | band + K7 fix, dirty | 18 | 181 | 47 (incl. flatten) | 23% | - | 69 / 91 | - | -$0.63 cash (app -$0.32) | Ctrl-C + flatten; K11 latched 17:45:21 (venue netting, fixed). 5 s markout +1.0c [0.7, 1.5], 30 s -5.7c [-11.7, +3.2]; one whipsaw window -$1.22 |
| `20261207T161708Z-8647` | `748c565` | 7.6 | 66 | 7 (incl. flatten) | 15% | 1.0 s | 63 / 85 | 1.1 avg, 2.7 peak 60 s | -$0.19 | Ctrl-C; K11 latched 16:22 (short margin) |
| `20261207T153637Z-2854` | `8066cdb` | 15 | 48 | 4 + 1 ghost | 9% | 2.5 s | 71 / 92 | 0.55 avg, 2.4 peak 60 s | +$0.01 | duration; K9 latched 15:46:51 |
| `20261207T151459Z-356` | `4d97414` | 3.6 | 82 | 0 | 14% | 0.33 s | 75 / 110 | 2.4 avg, 5.7 peak 60 s | $0.00 | kill file (429s, K7/K8) |
| `20261207T151029Z-99286` | `de5d114` | 1.4 | 0 | 0 | 0% | - | 73 / 95 (checks) | - | $0.00 | Ctrl-C (GTD check bug) |

| Run (paper) | Code | Min | Placed | Fills | Uptime | Quote life p50 | 5 s markout c | Net c/contract | P&L | Note |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261207T164228Z-13124` | K7 wire-time change | 4 | 20 | 4 | - | - | - | - | +$0.18 app | smoke: clean for K7; 1 fill unbooked (paper id collision, fixed) |
| `20261207T205730Z-32366` | alt mode, SOL | 60 | 356 att | 15 | - | - | -1.9 | -10.9 settle | -$0.28 | clean hour; jump pause 6c/40c |
| `20261207T205728Z-32352` | alt mode, ETH | 60 | 180 att | 17 | - | - | +0.1 | -7.9 settle | -$0.99 | clean hour |
| `20261207T205726Z-32338` | alt mode, XRP | 60 | 215 att | 14 | - | - | -1.5 | -3.5 settle | -$0.73 | clean hour |
| `20261207T160827Z-7706` | `5bc99f8` | 4 | 6 | 2 | - | - | - | - | - | smoke: clean, flat at stop |
| `20261207T160030Z-6669` | `1310211` | 4 | - | 2 | - | - | - | - | - | smoke: spurious late_fill (fixed) |
| `20261207T152043Z-1421` | `f620d03` | 10 | 166 | 20 (19 ct) | 29% | 1.06 s | +2.2 [1.9, 2.6] | +2.9 [1.2, 5.9] | +$0.55 app | 2 windows; paper fills optimistic |

## Polymarket US venue (seen on the wire)

- **2026-12-07 · The venue nets opposite positions in a market, releasing short margin.** A bid
  (BUY_LONG) that fills while we are short moves `currentBalance` by -p and releases $1 of
  `marginRequirement` per contract, so cash moves +(1 - p), not -p; likewise an ask that fills
  while long is +p. Both K11 latches on Dec 7 were this (runs `20261207T172759Z-18009`: short 1,
  bid filled at 0.79, margin 1 to 0; `20261207T174826Z-19848`: short 2, bid at 0.10, margin 2 to
  1), each exactly +1.00. Fixed: fill cash flows follow the position before the fill
  (`position_flow` in `strategy/live/cash.py`; the paper venue nets the same way; a bust
  reverses exactly the flow its fill booked). Gemini round 1 flagged netting (item 9.4).
- ~~2026-12-07 · The venue credits a settlement before our lookup books it (K11 on run
  `20261207T172759Z-18009`).~~ Wrong: that trip was netting (above); the settlement 280 ms
  later was a coincidence. The cash model still accepts a payout of an ended, unbooked window as
  pending (harmless; the case itself is unverified).

- **2026-12-07 · A short is booked as a sale plus margin.** BUY_SHORT at 0.21 credited +0.21 to
  `currentBalance` and set `marginRequirement` to 1.00; `buyingPower` = balance - margin.
  Closing it (SELL_SHORT at 0.01) released the margin. Our cash is now `currentBalance -
  marginRequirement`, which moves by -(1 - p) on a short as the models assume. Run
  `20261207T161708Z-8647` tripped K11 on the old reading (+1.00 unexplained).

- **2026-12-07 · Cancel-all lists orders that already filled.** `POST /v1/orders/open/cancel`
  returned `canceledOrderIds: ["E6831VF055PA"]` 14 ms after that order had filled (private
  `EXECUTION_TYPE_FILL` at 15:46:49.005). Never treat that list as "no fill": look up
  `cumQuantity`. Live run 3 missed the fill until K9 caught it. Fixed: listed orders stay
  tracked as cancel-acked, a 404 lookup falls back to the private frames' `cumQuantity`, and
  dropped orders are kept 30 s so a trailing fill report is still booked (a K9 ghost covers
  them, so nothing is booked twice).
- **2026-12-07 · A short shows as negative `netPositionDecimal`** (`-1.0000`, `qtySold` 1) in
  `GET /v1/portfolio/positions`. Settles the VERIFY.
- **2026-12-07 · Settlement P&L in the ledger and on the venue agree to the cent** (run 3:
  -$0.04 and +$0.05 by window, venue balance +$0.01).

- **2026-12-07 · The rate limit that bites is Cloudflare's, at about 5 req/s sustained.**
  `429` "Error 1015: You are being rate limited" on `GET /v1/orders/open` after ~345
  requests in 60 s and ~100 in 10 s; the docs say 20 to 25 req/s. Window and scope (per
  key or per IP) unknown. Client now capped at 4 req/s. `docs/results/pilot_live_20261207.md`
- **2026-12-07 · `GET /v1/order/{id}` lags the book.** It returns 404 right after a create and
  right after a cancel, and read `ORDER_STATE_NEW` 160 ms after the order had expired. The
  private WebSocket is timely (it carried `EXECUTION_TYPE_EXPIRED` 2 ms after expiry). Never
  judge an order's final state from one REST read.
- **2026-12-07 · Good-till-date orders expire by themselves,** about 2 ms after `goodTillTime`
  (state `ORDER_STATE_EXPIRED`). Dead-man quotes work.
- **2026-12-07 · Short orders carry the Up price** (convention "yes"): post-only BUY_SHORT at
  0.97 rested with the book at 0.91/0.92, at 0.03 was rejected; the echo shows
  `ORDER_SIDE_SELL`, `OUTCOME_SIDE_NO`.
- **2026-12-07 · Resting bids do not reduce `currentBalance`.**
- **2026-12-07 · Another maker improves on our quote within milliseconds,** 81 of 82 times in
  live run 2. Chasing the touch is a losing game at our latency.
- **2026-12-07 · Order acks are ~75 ms p50, ~110 ms p95** from this Mac when not throttled;
  they degraded to ~700 ms p95 while we were being rate limited.
- **2026-12-06 · `priceToBeat` is a money object** (`{"value": "46616.35", "currency": "USD"}`),
  not a number. Test fakes must use wire shapes.
- **2026-12-06 · The REST book served one stale snapshot for minutes;** books come from the
  markets WebSocket only.
- **2026-12-06 · Crypto Up/Down markets can halt without notice** (all of them from 22:44:50
  UTC on Dec 6).

## Our app (lessons from runs)

- **2026-12-07 · Fat tails don't show in settled windows: keep Phi.** A Student-t link
  p = F_t(z / c; nu) against Phi(c z), leave-one-day-out on 54,307 samples (4,293 BTC 5m windows,
  Nov 21 to Dec 6): t-link 0.00013 nats better, 95% window-clustered interval [-0.00043,
  +0.00010]; fitted nu ~13 (10.6 to 18.3 across folds). Gemini's round 6 Student-t correction
  is not supported. Side finding: the best normal scale is c = 1.06 (z slightly too wide, live
  p slightly too flat), worth ~0.0002 nats; not applied. `scripts/fit_t_link.py`, `model/t_link.py`

- **2026-12-07 · Run-level intervals are now cluster-t, not a pairs bootstrap** (`kpi.ratio_ci`,
  `census.stats.cluster_t_ratio`; round 6). With 3 to 15 windows the bootstrap under-covered
  (3 windows of +1, +2, +3 gave about [+1, +3] against the t interval [-0.5, +4.5]). Reports
  mark fewer than 10 windows as descriptive. `pilot_report.py`'s P5.net gate reads the lower
  bound, so small runs now fail it more often (intended). A Webb wild bootstrap was added too
  but is not wider than the pairs bootstrap here; the t interval is the one to use.

- **2026-12-07 · Spot propagation now shifts in z, not logit** (round 6 math audit, checked): on a
  probit model the logit shift over-amplified moves whenever the model sat further in the tail
  than the mid (mid 0.90, model 0.995, a 0.3 z move: 0.796 vs 0.837). Also from round 6: our
  run-level intervals from a pairs cluster bootstrap over 3 to 15 windows were too narrow (use a
  cluster t or wild bootstrap; treat under 10 windows as descriptive); exits and skew should use
  gamma p(1 - p) per the plan, not h. Verdicts in `docs/results/gemini_review_assessment_20261207.md`.

- **2026-12-07 · Alt paper hour, corrected: per contract and with honest intervals it is
  inconclusive, not "negative on all three".** The entry below averaged markouts per fill; some
  paper fills were fractional. Per contract, with a cluster-t 95% interval over 7 to 8 windows
  (descriptive only): 30 s markout XRP -6.1c [-17.8, +5.7], ETH -2.0c [-7.5, +3.6], SOL +1.3c
  [-5.2, +7.7]; settlement XRP -6.6c, ETH -6.9c, SOL -2.3c (intervals ±15 to 30c). Leaning
  negative on XRP and ETH, nothing for SOL. The decision against a live alt test on this design
  still stands on the mechanism (we fill behind the fast maker), not on these numbers.
- ~~**2026-12-07 · Alt paper hour (clean, 20:57 to 21:57 UTC): negative on all three, even on paper**~~
  (`scripts/alt_fingerprints.py`; paper is optimistic). XRP 14 fills: 5 s -1.5c, 30 s -4.3c,
  settle -3.5c/ct, -$0.73. ETH 17: +0.1c, -1.9c, -7.9c/ct, -$0.99. SOL 15: -1.9c, -5.2c,
  -10.9c/ct, -$0.28. 57 to 76% of fills within 2 s of placement. Small samples (30 s sd ~5c,
  so roughly ±2.5c), but every coin is negative at 30 s and at settlement, and XRP and SOL
  fail Gemini's 5 s kill rule outright. The stream screen's +1 to +2c belongs to the maker at
  the front (one ~20-contract maker repricing with spot); a joiner behind it fills when prints
  exceed the queue ahead, i.e. on the bigger, informed trades, the same pattern as BTC. No live
  alt test on this design.
- **2026-12-07 · Stream subscriptions piled up until the venue stopped sending frames.** The app
  subscribed every window's book and trades and never unsubscribed. In the hour-long alt paper
  runs (`20261207T195506Z-27624` and two others) the count reached 12 per connection by 20:20
  UTC; from then on every connection stalled 60 s after connecting while the recorder (same key)
  kept receiving. Only the first ~25 minutes counted. Fixed: ended windows are unsubscribed 120 s
  after their end. It would have broken any live run longer than ~25 minutes; Dec 7 BTC runs
  were 18 minutes or less. Paper reruns started 20:57 UTC (`20261207T205726Z-32338` XRP,
  `...205728Z-32352` ETH, `...205730Z-32366` SOL).
- **2026-12-07 · First alt paper read (19:55 to 20:20 only, too few fills to judge):** XRP 9
  fills, 5 s markout +1.2c, 30 s -0.2c; ETH 8, +2.1c, +2.2c; SOL 7, -1.9c, -3.9c. 75 to 100% of
  fills came within 2 s of placement (Gemini's sniping fingerprint, though paper fills on prints
  at our price may inflate it). Quoting time 8 to 19% of decisions. `scripts/alt_fingerprints.py`

- **2026-12-07 · Alt books move several cents a second; BTC-style jump pauses fire nonstop.** On
  XRP/ETH/SOL 5m in band, a 2c move within 300 ms is 15% of frames, the median 10 s mid range
  ~10c (p99 6c and ~40c). One maker quotes ~20 contracts a level and reprices with spot; 0.5-
  contract dust sometimes sets the touch. Gemini's 2c/8c pauses held the first paper runs
  ~always; reset to 6c/300 ms and 40c/10 s.
- **2026-12-07 · Alt mode built (user-approved ETH/SOL/XRP 5m test, paper first, $10 cap).**
  `pl us-paper|us-live --asset xrp|eth|sol`: `[live_alt]` on top of `[live]`, the coin's
  Coinbase ticker as the index feed (`strategy/live/spot_feed.py`; heartbeats keep a quiet coin
  fresh; residuals zero so K3 cannot trip; K match off: Coinbase K is within ~1.4 bp of the
  venue's on XRP), join the touch (h = 1 tick), out of the last 60 s, 15 s same-side pause
  after a fill, 15 s both-sides pause after a 2c/300 ms venue jump or an 8c/10 s range, q_max 5.
  Guard allows the alt prefixes. BTC params unchanged. Not built: Crypto.com alt books, the
  BTC-jump cross trigger, a per-contract skew.

- **2026-12-07 · The venue's lead is real but smaller than first measured; our median nowcast is
  slow.** Receive lag is small (Coinbase 9 ms p50, Polymarket books 45 ms p50) and the lead
  survives on exchange time. But the Coinbase ticker updates only on trades (~140 ms) and BIP
  every ~500 ms, and the 7-exchange median lags its fastest member. Share of a 2.35c venue jump
  shown at t0 by each exchange's own book mid: Crypto.com 55%, Coinbase 36%, Gemini 31%, Kraken
  23%, Bitstamp 20%, Bullish 12%. At -100 ms the best is 22%: no free feed we have can beat our
  ~65 ms cancel to a venue jump. `docs/results/gemini_review_assessment_20261207.md` round 4
- **2026-12-07 · Touch makers earn ~+1 to +2c against stream-visible flow on every 5m product, and
  hold it at 30 s** (screen, not a gate: `scripts/stream_maker_screen.py`, stream prints with
  taker sides, books era Dec 6 18:50 to Dec 7 ~19:30, ~138 windows per 5m product; markouts on
  the book mid, window-clustered). 30 s markout: BTC 5m +1.11c [+0.48, +1.82], ETH 5m +1.21c
  [+0.07, +2.44], XRP 5m +1.69c [+0.12, +3.15], SOL 5m +2.05c [-0.04, +4.49]; ETH 15m -0.57c.
  The stream misses 45 to 85% of alt volume (likely the informed fills), so this overstates the
  edge. Reading: the edge belongs to whoever sits at the front of the touch; on BTC that is never
  us (we rest 2 to 3 ticks back and fill on informed moves), on the thin alt books it could be.
  The exact-sides census (`pl us-census --sides exact`, Dec 6 evening): XRP 5m +3.3c [-1.8,
  +8.3], ETH 5m -1.7c [-7.1, +4.2], ETH 15m -6.8c [-14.6, +3.5].
- **2026-12-07 · Alt census first look is inconclusive** (Dec 6 18:50 to 24:00 only, books
  recorded; `reports/census_*_dec6_7.json`): target band ETH 5m -0.95c [-5.0, +2.5], ETH 15m
  -3.96c [-8.8, +0.3] (30 s markout -4.0c [-7.0, -1.1]), XRP 5m +1.68c [-2.0, +5.4]. The tick
  rule still sided 32 to 57% of contracts at 56 to 70% accuracy; per Gemini round 5 the decision
  waits for ~5 days of books with quote-rule and stream sides only. Coinbase ETH/SOL/XRP-USD
  added to `[signals]` (recorder restart needed).
- **2026-12-07 · ETH, SOL and XRP books are thin and wide, with flow.** In band: median spread 2c,
  2 to 12 contracts at the touch, 180 to 1,000 contracts printed per window (BTC 5m: 1c, ~81 at
  the touch, ~22,000 per window). A 1-contract maker could sit at the front there. Edge unknown
  until the E2 census runs on them. BTC 5m itself is less saturated than assumed (touch open
  52% of in-band time).
- **2026-12-07 · No venue-only reversion; a lagged-mid fair value helps only through spot.** A
  complementary filter (fair follows the nowcast at once, the venue mid with tau = 2 to 4 s)
  beats today's tau = 0 by ~2% MSE on the spot-hedged mid 30 s ahead, but only with a 3c clamp,
  and a venue-only EWMA is worse at every tau. Small refinement, not a priority.
  `docs/results/leadlag_fair_filter_20261207.md`
- **2026-12-07 · Polymarket's BTC 5m book leads all our feeds by ~0.5 to 1.5 s.** Around 683 venue
  mid jumps of 2c+ within 300 ms (71 clean windows, `analytics/leadlag.py`,
  `reports/leadlag_20261207.json`): at the jump our feeds show ~23% of it; the 20 ms nowcast,
  Coinbase spot and the BIP future reach the full 2.35c within 1 to 2 s (nowcast 2.30c at
  +2 s). "Spot-flat" jumps (n = 93) are the same: feeds reach 60 to 75% within 1 s, then venue
  and spot drift back together. So venue-only moves are moves we see late, not overshoots, and
  the overshoot idea is dropped. Our spot-cancel-first protection cannot lead the venue. The
  model's delta converts spot moves to the venue's size almost exactly (a check on delta).
- **2026-12-07 · Next two tape studies, decidable on today's 169 windows** (Gemini round 3,
  vetted in `docs/results/gemini_review_assessment_20261207.md`): (A) does Polymarket's mid lead
  our fast feeds (nowcast, Coinbase spot, BIP) around 2c jumps? If our feeds catch up after the
  jump, venue-only moves are a blind spot, not overshoots. (B) Does a fair value that follows
  spot at once but the venue mid with time constant tau (complementary filter; today's
  propagation is tau = 0) predict the spot-hedged mid 30 s ahead better than tau = 0? The
  Keep/Pull deep-arrival rule waits for ~1,000 windows.
- **2026-12-07 · Our keep rule makes us flee on a drift; we only fill on jumps.** A bid at
  floor(r - h) is cancelled once r comes within h/2 of it, and with `model_weight = 0` r follows
  the venue mid, so we leave venue-only overshoots (the fills we want) as fast as spot-driven
  moves. Candidate: keep through venue-only moves, cancel at once on spot-driven ones (to test
  on tape). From Gemini round 2, checked in `keep_resting`;
  `docs/results/gemini_review_assessment_20261207.md`
- **2026-12-07 · US books cover only 169 BTC 5m windows so far** (recorded since Dec 6). Any
  tape study of resting depth has that much data until the recorder runs longer; the 4,000+
  windows are settled records and Time & Sales without books.
- **2026-12-07 · Our quotes rest 2 to 3 ticks behind the touch, not at it.** On a 1c-spread
  book r is at mid and h is ~2 to 3c, so `floor(r - h)` is 2 to 3 ticks back (decision rows,
  runs 3 and 4). The "~450 ahead" is the size at our own level. Fills come when the market
  travels 2 to 3c to us. `docs/results/gemini_review_assessment_20261207.md`
- **2026-12-07 · A third of our cancels were the moneyness band toggling** ("outside moneyness
  band": 10 of 47 cancels in run 3, 23 of 65 in run 4). 15 of 19 band exits in runs 2 to 4 were
  back to quoting within 10 s. Two causes: a float bug (`abs(0.70 - 0.5)` is
  0.19999999999999996, so a 0.70 mid was outside the 0.20 edge while 0.30 was inside) and no
  hysteresis. Fixed: the band test rounds, and resting quotes stay until 0.18..0.42
  (`band_hysteresis = 0.02`); new quotes still need 0.20..0.40.
- **2026-12-07 · Paper order ids collided across runs.** They restarted at `paper-1` each run,
  and the paper ledger persists, so a fill matching an earlier run's id was refused
  ("recorded with other terms") and left unbooked (runs `20261207T160827Z-7706` and
  `20261207T164228Z-13124`). Ids now carry a per-session tag. Still open: the paper ledger
  holds positions in old windows that never settled there (`start_position_mismatch` at start).
- **2026-12-07 · Decision rows show the book and our orders after acting, not the decision's
  inputs** (`_write_decision` reads `self.books` and `self.orders` at write time, and rows are
  deduplicated by signature). A band exit logged with an in-band mid is usually a whipsaw
  between the decision and the write (paper run `20261207T165150Z-14580`: fair 0.33 at the
  decision, venue logged 0.29/0.30). Don't infer decision inputs from `venue` or `own`.
- **2026-12-07 · Band fix checked on paper** (`20261207T165150Z-14580`, 4 min): no ledger errors,
  7 fills booked; remaining band cancels were genuine moves beyond the 2c margin.
- **2026-12-07 · K7 now times the venue only.** Its old timer started before the rate limiter
  released the request (253 ms p95 vs ~68 ms on the wire). The client records each request's
  wire time; the limiter wait is logged as `wait_ms`.

- **2026-12-07 · First live flatten worked:** FLATTEN under the K11 halt closed a short at 1c in
  under a second (run 4). The halt's per-tick cancel-all would have killed a flatten order
  that did not fill at once; exits now get `exit_cancel_after_s` before a halt cancels them.
- **2026-12-07 · Adverse selection shows in the 16:20 window of run 4:** in a falling market we
  bought at 69c, sold at 23c, bought at 19c, sold at 14c (-51c before the short). 5 s
  markout over the run -4.6c per contract. Too few fills to conclude; the main thing to watch.

- **2026-12-07 · Paper smoke runs catch what unit fakes miss.** The 4-minute paper run with
  `--flatten-on-stop` (`20261207T160030Z-6669`) showed booked fills being re-reported as
  `late_fill` (the dropped record kept stale leaves; deduplicated by fill id, so no double
  count). Fixed with a regression test. Run a short paper session after every change to the
  order path.

- **2026-12-07 · Stops and halts leave positions open to settle; the operator can flatten.**
  Halts never trade (K9, stale book and rate limits are when the position or book is in
  doubt). Dashboard FLATTEN and `--flatten-on-stop` (Ctrl-C, STOP, duration; never the kill
  file or a crash) send one taker order at the touch after a fresh reconcile, and refuse
  otherwise.
- **2026-12-07 · K7 may be counting our own rate-limiter wait** as venue latency (it read 253 ms
  p95 while the venue answered in ~68 ms). To check.
- **2026-12-07 · With the rate fixes, quotes live ~2.5 s and the account ran at 0.55 req/s
  average, 2.4 req/s peak minute,** no 429s (run 3).

- **2026-12-07 · Every request we trigger multiplies.** Before the fix, each place/cancel cycle
  cost 7 to 9 requests because cancel acks and private frames forced a full reconcile almost
  every tick. Forced reconciles are now spaced to one a second (`force_reconcile_min_s`),
  except unknown creates, failed cancels and private frames showing a fill.
- **2026-12-07 · Fair value is pinned to the venue mid** (`model_weight = 0`), so it moves ~1c
  whenever anyone pennies the touch. That drives requotes through the wrong-side-of-r rule
  even with `theta = 1.5`. Open question whether to smooth it.
- **2026-12-07 · Paper fills are optimistic:** 20 fills in 10 min on paper against 0 in live
  run 2 at similar quoting. Treat paper fill counts as an upper bound.
- **2026-12-07 · Venue startup checks block the loop for ~6 s,** which trips the tick watchdog
  once at startup with nothing resting. Expected.

## Operations

- **2026-12-07 · chrony with default polling let the clock drift ~10 ms in an hour.** Default
  maxpoll 10 (1024 s); the selected Apple source went 64 min without a sample while `chronyc
  tracking` still read 0.0005 ms. Five NTP servers agreed on -8 to -10 ms; K12 held the first
  XRP paper run all along. Fixed in `ops/chrony/chrony.conf` (minpoll 4, maxpoll 6); reinstall
  with `sudo bash ops/chrony/install.sh`, then `sudo chronyc makestep`. Don't trust
  `chronyc tracking` alone: compare with `sntp time.apple.com`.

- **2026-12-07 · Most of our ack latency is behind Cloudflare, not our line.** Ping to the edge
  (EWR) 9 ms, TCP connect 12 ms, an unauthenticated 401 answered at ~58 ms. A VPS near the
  venue saves maybe 10 to 25 ms of ~65, not the 2 to 3× an external review suggested; measure
  from a VM before deciding.

- **2026-12-07 · chrony now disciplines the clock** (`ops/chrony/`, launchd daemon at boot,
  macOS network time off). First reading: 0.0002 ms from NTP, Apple's server within 1.4 ms.
  Gotcha: macOS wipes `/var/run` at boot, so the daemon creates `/var/run/chrony` before
  starting chronyd. Before this, the Mac drifted 5 to 7 ms and needed `sudo sntp -sS` before
  each run (K12 halts at 5 ms; `sntp` readings carry 6 to 10 ms of error).
- **2026-12-07 · After each run, `uv run python scripts/collect_run.py`** gathers the run's
  rows, ledger and report into `data/live_us/runs/<env>/<run>/`.
- **2026-12-07 · The kill file stops a run cleanly** (`touch data/live_us/KILL`) and must be
  removed before the next start.

## Open questions

- Cloudflare limit window and scope (per key or per IP); does `us-record` on the same IP
  count against it?
- Post-only reject text (none seen yet) and whether `postonly_reject_re` matches it.
- Why other makers improve on us so fast, and whether resting behind the touch still fills.
