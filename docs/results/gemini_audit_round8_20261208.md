# Deep audit, round 8 (Dec 8, 2026)

Lead: Claude (Opus 5.5) in Claude Code, read-only on code. Seven workstream subagents (Haiku for W1 to W4, W6 and W7; Sonnet for W5, the correctness review), at most three at a time. None failed on quota. Every CONFIRMED item below was rechecked by the lead from code or by re-running its script; the lead's checks are listed under each finding as "Lead check". Scripts are in `scripts/audit_r8/` (`w<N>_c_*.py` are this round's; the `w<N>_*.py` without `_c_` were written earlier today by another model and are unverified, see "Checked and fine" for which ones were checked).

Test status (working tree, Dec 8 ~11:00 local): `uv run pytest tests/unit -q` 858 passed; `uv run pytest tests/fault -q` 71 passed; `uv run ruff check .` 491 errors, all in untracked scratch scripts (`scripts/audit_r8/` 484, `scripts/instrument_scan/` 7); project code passes (`ruff check . --exclude scripts/audit_r8,scripts/instrument_scan`).

## 1. Summary

- **Fix before the next live run (W5-1):** an order the venue does not yet show (lookup 404 about 1 s after create) is booked as a full fill on absence alone (`strategy/live/app.py:886-891`). This is the real root cause of the K9/K11 halt in run 51490 (order E6FR032G15P2); notes.md's "REST positions lag" reading is wrong. A second case (77893) left a live quote untracked for 8 s. Also fix the roll orphan (W5-2) and WIND DOWN + `--flatten-on-stop` sending a taker (W5-3).
- **Cheapest execution win (W4-3, W4-4, W4-5):** 61% of `GET /v1/orders/open` reads return empty. Not forcing a reconcile on NEW-ack frames, skipping idle periodic reads, and dropping a cancel-acked order on its terminal private frame would remove about 63% of listing reads (create limiter p95 154 to ~1 ms in replay), end the 19 to 23% duplicate cancels, and cut the ~1 s one-sided gap after each requote.
- **Model bias (W3-7):** fair value uses the venue K but our proxy's close prints. The proxy sits +0.12 to +0.16 bp above the venue K, which overstates Up by about 1 to 1.5c in the last minute (0.6c at 60 to 120 s). Use our own K when present.
- **Uptime:** the real pooled figure is 16.9% [13.3, 20.6] (53 windows), and two-sided only 9.5%. Most lost time is correct (outside the band, one-sided books at the extremes). The actionable pieces are small: requote cooldown 1500 to 500 ms (+2.2%), K3 2.0 to 2.5 bp (+2.1%, plan kill switch: user decision), warm-up seeding (+2.7%), and auto-release of K11 on tiny cash gaps (6.7% lost to latched halts).
- **Security:** no credential leak in any log. Two small guard gaps to close: `preview` is a keyed POST that skips the guard (W6-6), and the guard accepts NaN prices (W6-5, unreachable today).
- **Edge:** no change has demonstrated edge. The best candidate for the next A/B arm is "block the side whose index is on the wrong side of K" (W1-1): 5 s markout gap ~1.9c, settle lift +9c on a 20-window holdout, but a 17-day calibration shows no favourite/longshot structure, so the settle lift is mostly window outcomes. End the trend-guard A/B: it shows nothing and needs ~160 windows per arm to show 1.9c.

## 2. Coverage

| WS | Tier | Coverage | Skipped |
|---|---|---|---|
| W1 profitability | Haiku | partial | last-60 s test on prints, not books; population fill model not rerun; K not checked against official index for live fills (index ends Dec 6 22:00) |
| W2 uptime | Haiku | partial | no quoter replay under alternative parameters; ~1,370 side-s of cooldown remainder not traced |
| W3 fair value | Haiku | partial | hot logs unused; no CF validation of a weighted composite (no overlapping CF prints) |
| W4 execution | Haiku | partial | competitor reaction only at tick resolution; 85164 has 2 windows, so its intervals are not informative |
| W5 correctness | Sonnet | partial | ws.py, paper.py, quoter.py, fair.py, portfolio.py only skimmed |
| W6 security | Haiku | partial | Keychain never read (by rule); parquet checked by schema sample only (300 of 63,658 files); clickjacking not tested in a browser |
| W7 KPIs and gates | Haiku | partial | candidates (b) to (e) designed, not replayed; shadow ladder not re-analysed |

## 3. Findings

Ranked by expected value and risk. Effort: S under an hour, M a few hours, L a day or more.

| id | area | title | label | impact | effort | fix |
|---|---|---|---|---|---|---|
| W5-1 | safety | Absent new order booked as a full fill | CONFIRMED | false K9/K11 halts, ledger drift, untracked quote; 2 of 1,369 creates | S-M | keep a young absent order tracked; never book from absence |
| W5-2 | safety | Old-window orders never reconciled after roll | CONFIRMED (demo) | unbooked fill, WIND DOWN never ends; not yet seen (0 of 57 rolls) | S | one forced reconcile of the old slug at roll |
| W5-3 | safety | WIND DOWN then STOP with `--flatten-on-stop` sends a taker | CONFIRMED | policy breach | S | `and not self.wind_down` in the flatten condition |
| W3-7 | model | K from venue, close from proxy: +0.12 to 0.16 bp basis | CONFIRMED | p overstated 1 to 1.5c in last minute | S | use `k_ours` in `fair()` when present |
| W4-3 | speed | 63% of open-order reads removable | CONFIRMED counts; wait effect PLAUSIBLE | create p95 wait 154 to ~1 ms (replay) | S | don't force on NEW acks; skip idle periodic reads |
| W4-4 | speed | Duplicate cancels 19 to 23% (pre-fix runs) | CONFIRMED | cancel-lane tokens | S | no timer re-cancel when a terminal private frame exists |
| W4-5 | uptime | ~1 s one-sided after each requote | CONFIRMED | 6 to 16% of quoting time | M | drop cancel-acked order on terminal frame; then A/B cooldown 500 ms |
| W1-1 | edge | Block the side whose index is wrong side of K | PLAUSIBLE | 5 s gap ~1.9c; settle mostly luck | M | new AB key; arm B |
| W2-11 | uptime | Latched K11 on cent-level cash gaps | CONFIRMED | 6.7% of live time | S | auto-release under 0.10 USD after `balance_lag_s` |
| W2-8 / W3-4 / W3-5 | uptime, model | Cold-start sigma: 31 s warm-up then ±50% noise for 3 min | CONFIRMED | +2.7% uptime, steadier early quotes | M | seed EWMA/HAR from `brti_proxy_ws` at start |
| W2-5 | uptime | K3 2.0 bp halts with no 5 s harm at 2 to 3 bp | PLAUSIBLE | +2.1% uptime | S | `kill_nowcast_bp` 2.5: user decision (plan kill switch 3) |
| W3-6 | model | Weighted 7-venue composite cuts s_e median to ~0.49 bp out of sample | CONFIRMED on proxy | s_e gate open 50% vs 15% of seconds | M | configurable weights; validate on CF first |
| W2-4 | quote | s_e gate closed 78%, widen on 84% of quoting rows | CONFIRMED | quotes ~1c further back | S | A/B `s_e_max_bp` (plan rule: user decision) |
| W7-2 | KPI | pilot_report ledger P&L sums the whole ledger | CONFIRMED | wrong for 12 of 14 runs on regeneration | S | filter to run start/stop |
| W7-5 | KPI | Async post-only crosses never logged; K6 reads 0% | CONFIRMED counts | 36 crosses (2.3% of creates) unseen | S | count REJECTED frames |
| W7-1 | KPI | kpi window rows carry the next window's arm | CONFIRMED | any A/B split on kpi rows wrong | S | stamp arm on the window at roll |
| W7-4 | KPI | 30/60 s marks silently dropped on one-sided books | CONFIRMED | 17.5% of 60 s marks missing, biased subset | S | count no-mid marks |
| W7-6 / W2-14 | KPI | Uptime counts one-sided quoting | CONFIRMED | 23% headline vs 7.1% two-sided (85164) | S | report two-sided uptime |
| W2-15 | KPI | `blocked_cost` sums every ladder slot | CONFIRMED | USD figure not an edge | S | restrict to touch\|k0 size 1 |
| W7-3 | KPI | Open-window fill cash shows as app-vs-venue gap | CONFIRMED | labelling | S | label "realised" |
| W2-2 | KPI | "one-sided book" label hides out-of-band time | CONFIRMED | relabels ~2,100 s | S | band check first |
| W3-9 | KPI | `close_ours` uses grid end, K uses start-1 | CONFIRMED | `close_err_bp` only | S | `mean_prints(end - 1)` |
| W4-2 | speed | 50 ms poll sets book age at decision | CONFIRMED delay; gain HYPOTHESIS | book-to-wire p50 44 to ~20 ms | M | event-driven tick, 10 ms floor; A/B |
| W4-6 | speed | Second side's create waits behind first side | CONFIRMED | p95 decision-to-send 69 to ~5 ms | M | gather across sides |
| W5-4 | safety | Refill after a bust dropped by dedupe | CONFIRMED (demo) | latent; 0 busts so far | S | discard fid on bust |
| W5-5, W5-6 | safety | K14 ignores carried position; settle waits for next window | PLAUSIBLE | latent | S | see below |
| W7-7 | gates | Gates are set by window count | CONFIRMED arithmetic | P5.net at 3,000 windows is a coin flip at +0.5c | n/a | plan decision |
| W2-12 | data | Recorder gaps ~16 of 48 h Dec 7 to 8; subscription cap rejects | CONFIRMED | census/fit inputs | S | prevent sleep; split subscriptions |

### W5-1. A new order absent from the venue's views is booked as a full fill

Failure sequence: create returns 200; within ~1 s the open listing omits the order and `GET /v1/order/<id>` 404s; no private frame has a cumQuantity yet; `cancel_acked` is None. `_gone` (`strategy/live/app.py:886-891`) then calls `_on_fill(o, o.leaves)` with `t_src=estimated` and drops the order. When the order really fills later, `_late_fills` sees cum equal to what was already booked and books nothing; when it rests or is cancelled, the phantom stays booked.

Evidence: run 20261208T002653Z-51490, order E6FR032G15P2: POST 00:41:49.151 (venue log t=1796690509.21); lookup 404 at +1.0 s; event `fill ... t_src:"estimated"` at 510.200; the order is back in the open listing at 511.21 and 511.97. This produced the first `position_mismatch` (ghost), then a second mismatch and the K11 latch; net ledger error +$0.05 (the -$0.05 correction pending in notes.md). Run 77893, order E6KM2RTG15PA: lookup 404, private NEW frame cum 0, dropped as `order_gone`, still resting on the venue for ~8 s untracked (could not be cancelled; a second ask could be placed beside it). Rate: 2 of 1,369 creates (0.15%), both Dec 8.

Lead check: traced `_gone` lines 867-918 in the working tree; read both orders' raw venue and event lines (`grep -h E6FR032G15P2 data/live_us/live/raw/venue_2026-12-08.jsonl data/live_us/live/events_2026-12-08.jsonl`).

Reproduce: `uv run python scripts/audit_r8/w5_c_listing_lag.py`.

Fix: in `_recon_read`, an order with `v is None`, no cancel ack and age under ~2 s stays tracked and sets `rc.changed`; in `_gone`, the `cum is None` branch must not book `o.leaves` from absence alone (keep tracking and let the positions gap decide). Test: FakeVenue hides a new order from both views for 1 s, then fills it; assert no estimated fill, no mismatch, one fill booked with `t_src=private`. Risk: an instantly-cancelled post-only stays tracked a little longer (the guard still counts it, which is the safe side). Also update the notes.md entry on the 51490 ghosts.

### W5-2. Old-window orders are never reconciled after the roll

`_windows` (~519) cancel-alls the old slug; afterwards `_recon_read` only reads `w.slug`, and `_drop` is the only remover, so an old order stays in `app.orders` forever. A fill racing the roll cancel would never be booked, `settle_pos` would be captured before it, and `_wind_down_wait()` returns "waiting: 2 open orders" for ever. Not seen live (0 of 57 rolls had a resting order, because `stop_quoting_s` is 60 to 120 s). Demo: `uv run python scripts/audit_r8/w5_c_roll_orphan.py`. Fix: one forced reconcile of the old slug after `_cancel_all` and before `settle_pos`, or make `_recon_read` cover the slugs of all tracked orders. Test: rest a quote, jump past the end, tick, assert no old-slug order remains.

### W5-3. WIND DOWN is not taker-free when the operator then stops

`_shutdown_steps` (`app.py:3092`) only skips the flatten when `exit_reason == WIND_DOWN_DONE`. With `--flatten-on-stop`, STOP, Ctrl-C or the duration ending during a wind-down sends a taker SELL at the touch; the FLATTEN button also still works during a wind-down. Demo: `uv run python scripts/audit_r8/w5_c_winddown_flatten_on_stop.py`. Fix: add `and not self.wind_down`; decide whether FLATTEN should be refused while winding down (the user's call). Lead check: line 3092 read.

### W3-7. Fair value mixes the venue K with our proxy's close prints

`app.py:1563` takes K from the venue (`priceToBeat`) and passes it to `fair()` at 1573, which reads observed close prints from our proxy (`self.feed.print_at`). Own-minus-venue K: +0.155 bp (tape, 167 windows, sd 0.144), +0.080 [+0.021, +0.139] (live `k_ours`, 28 windows), +0.122 [+0.060, +0.184] (disk, 29 windows). Effect on p (0.2 to 0.8, K own vs venue): 20 to 60 s left -1.45c [-2.35, -0.54] (40 windows, 574 obs); 60 to 120 s -0.61c [-0.76, -0.46]; 120 to 200 s -0.38c. The B4 note's "bias cancels in close minus K" holds only if both come from the proxy. Reproduce: `uv run python scripts/audit_r8/w3_c_k_bias_effect.py`, `w3_c_k_handling.py` part 5. Lead check: lines 1563-1575 read. Fix: use `k_ours` in `fair()` when present, venue K otherwise (or subtract a rolling own-minus-venue offset). Risk: `k_ours` is missing for mid-window starts (13 of 41 windows) and drifts between hours (B4 runs saw +0.10 and -0.11 bp), so a rolling offset is the sturdier version.

### W4-3. Most open-order reads change nothing

Run 85164: 652 requests; `GET /v1/orders/open` 267, of which 164 (61%) returned empty. Triggers: `_force_reconcile = True` on every private frame carrying a tracked order including each NEW ack (`app.py:2492`), after each cancel (`app.py:1886`), and the 5 s periodic read (`app.py:2155-2166`, `reconcile_orders_s`). Rules: R1 empty listing and nothing placed since (81 reads), R3 after-cancel reads where the only news is our terminal frames (54), R4 trigger frames all NEW acks (34); union 168 (63%). Token-bucket replay (validated: as-run create p95 153.7 vs hot log 153.6 ms): create limiter p95 153.7 to 1.0 ms. Same replay removes 464 reads in 81211 and 400 in 77893. Reproduce: `uv run python scripts/audit_r8/w4_c_requests.py`. Lead check: re-ran; counts match; line 2492 read. Fix, in order of safety: (a) force only on frames with a cumQuantity increase, a terminal state or a reject; (b) skip the periodic read when nothing is tracked and nothing was placed since the last read, keeping a 60 s backstop for orphans (K9); (c) R3 only after W4-5(i). Interaction with W5-1: a young order can be missing from the listing, so (b) must apply only when nothing is tracked.

### W4-4. Duplicate cancels

81211: 46 of 196 cancels (23%) were second cancels; 77893: 34 of 181 (19%); 85164: 0. Every second cancel was sent after the private CANCELED frame had arrived (34/34) while the REST record still said NEW (REST terminal p50 897 ms vs private 50 ms). Mechanism: `_act` resets `cancel_acked` after `cancel_retry_s` 1.0 s (`app.py:1721-1723`) and re-cancels. 85164 had none because the uncommitted `_priv_final` path in `_gone` (`app.py:873`) now reads the terminal state from the frame, but the timer path still exists. Reproduce: `uv run python scripts/audit_r8/w4_c_dup_cancel.py` (lead re-ran: 34 of 181 in 77893). Fix: no timer re-cancel while `_priv_final` holds a terminal state. This is not the rejected "add own cancels to `cancelled`": fills still come from cumQuantity.

### W4-5. About 1 s one-sided after each requote

Cancel ack to the next create on the same side: p50 0.85 s (85164, n 96), 1.53 s (81211, n 144), 1.44 s (77893, n 118). Two gates: the side is held while a cancel-acked order is still tracked, which only a reconcile clears (`app.py:1726, 1763`), and the 1.5 s cooldown (`app.py:1761-1770`, `min_requote_ms`). Cooldown alone costs 2.6% of live time (W2-7); shadow fills in cooldown gaps are not worse (+0.36 [-0.1, +0.9] at 5 s, 237 fills, 35 windows). Fix: (i) drop a cancel-acked order on its terminal private frame (keeps late fills via `_priv_final`; needs a fault drill); (ii) then A/B `min_requote_ms` 500 (already in AB_KEYS) after checking the 4 req/s budget, which W4-3 frees. Also rename `stats["throttled"]` (727 in 85164, these are cooldown skips, not 429s). Reproduce: `w4_c_requote_gap.py`, `w2_c_candidates.py` (a).

### W1-1. Block the side whose index is on the wrong side of K

Rule: no bid when index < K, no ask when index > K. On 315 maker fills (39 windows; 249 with index and trend), it skips 46%: kept +10.3c, skipped -9.3c per contract at settle. Holdout after 03:52 UTC Dec 8 (187 fills, 20 windows): lift +9.04 [+2.90, +15.18]; before (128 fills, 19 windows): +7.95 [+1.80, +14.09]. 5 s markout: against K -1.11c [-2.0, -0.2] (145 fills, 36 windows) vs with K +0.75c [-0.2, +1.7] (170 fills). Lead check: re-ran `uv run python scripts/audit_r8/w1_c_holdout_kz.py`, numbers match.

Why this is PLAUSIBLE, not an edge: on our fills the rule is the same set as "favourite side" (0 disagreements), and W1-4 finds no favourite/longshot structure over 17 days. The settle lift is therefore mostly which way ~20 windows ended (all 21 windows with bids above 0.70 resolved Up). The 5 s gap (~1.9c) is the part that is not outcome, and it points to stale quotes being hit after a K crossing. Plan on 0 to 4c, not 9c. Fix: new AB key (e.g. `k_side_block`) next to the trend guard (~`app.py:1623`); missing index means no block; arm B in place of the trend guard. Test both sides and the missing-index case.

### W2-11. Latched halts on tiny cash gaps

K11 (`app.py:109`) latched 855 s (6.7% of live time) in 5 runs; triggers were -$0.05 (51490, the W5-1 phantom) and +$1.00 (40866, the netting bug since fixed). K9 cost 379 s in 51490 (also W5-1). Breaker 835 s in 66676 under the old -1.0c/900 s setting (now -2.0c, 120 s). Fixing W5-1 removes the 51490 case. Proposed: K11 auto-releases when |gap| ≤ $0.10 for `balance_lag_s`; keep K9 latched. This is a kill-switch change: the user's decision.

### W2-8, W3-4, W3-5. Cold start

Warm-up costs 16 to 33 s per run (`app.py:1554`, `sigma_min_obs` 30), 2.7% of live time; then the cold EWMA is noisy: ratio to warm sigma at +60 s 0.68 (p10/p90 0.33/1.71), at +300 s 0.89 (0.63/1.39), unbiased in variance (0.997). HAR (`vol_model="har5"`, `live_us.toml:140`) never activates because no run exceeded 29.9 min. The recorded proxy (`data/index/btc-usd/brti_proxy_ws`) would cover the last 30 min for 11 of 15 run starts. Fix: `IndexFeed.seed(prints)` updating prints, EWMA and HAR state only (`index_feed.py:228-254` minus the nowcaster branches), fall back when coverage < 90%. Test: seeded EWMA equals `model/volatility.py: ewma_variance` on the same prints. Note W3-3: live EWMA is not biased low against market-implied vol (mean log ratio -0.000 [-0.099, +0.099], 41 windows), and HAR runs higher than EWMA, so seeding HAR widens quotes; it fixes noise, not a bias. Reproduce: `w3_c_vol_implied.py cold|start`, `w3_c_har_seed.py`, `w2_c_open_and_startup.py`.

### W2-5. K3 at 2.0 bp

122 trips in 13 runs, ~3 s each, 395 s (3.1%); residual at trip p50 2.29 bp. Shadow touch|k0, 5 s by last |e|: 2 to 3 bp +0.05 [-1.6, +1.7] (80 fills, 24 windows), 1 s -0.33 [-0.8, +0.2]. 2.5 bp leaves 2.1% quotable. PLAUSIBLE: the 1 s point estimate is negative and K3 is the only 1 s guard against a proxy break. Kill switch 3 is a plan parameter: user decision. Reproduce: `w2_c_nowcast_gates.py`.

### W3-6 and W2-4. The s_e gate

The nowcast spot input is the unweighted median of fresh mids (`index/stream_recorder.py:108-130`); s_e is the sd of the last 60 residuals (`model/nowcast.py:287-293`). The gate (`s_e < 0.5`, `app.py:1588`) is closed 78% of decision time and the widen is on for 84% of quoting rows (median widen 0.97c). Out of sample, NNLS weights (Coinbase 0.30 to 0.38, Crypto.com 0.43 to 0.50, small Bullish, Kraken, Gemini; Bitstamp and LMAX 0) give s_e p50 0.480 (test Dec 8) and 0.486 (test Dec 6 to 7) vs 0.652 and 0.682 for the median; share under 0.5: 56% and 54% vs 17% and 13%. p95 stays 0.69 to 0.76. Shadow markouts show no ordering by s_e. Reproduce: `w3_c_nowcast_composite.py`, `w2_c_nowcast_gates.py`. Caveat: no CF prints overlap the recorded books, so the weights are validated on the proxy only; run `validate-brti` before any live use. Changing `s_e_max_bp` instead is a plan 7.3 rule: user decision.

### KPI defects (W7-1, W7-2, W7-3, W7-4, W7-5, W7-6, W2-2, W2-14, W2-15, W3-9)

- W7-1: the kpi window row is written at settlement, after `_arm` has been set for the next window (`app.py:526` vs `2897`); 38 of 41 rows carry the next window's arm. Decision and event rows are right. Lead check: code read. Fix: stamp the arm on the window at the roll.
- W7-2: `pilot_report.py:315` sums every ledger row ever, so a regenerated report is wrong for every run but the latest (77893 shows 3.04, in-run 0.88). Lead check: code read. Fix: filter rows to the run's start and stop.
- W7-3: the app's P&L line is realised only; an open window at stop shows as a gap (73487: 1.22). Label it.
- W7-4: `app.py:1238` writes no mark when `mid_at` is None (one-sided book); 60 s marks missing for 54 of 308 fills, 30 s for 18 of 316, not counted. Fills without a 30 s mark had 5 s -0.93c vs -0.04c, so the dropped subset is worse.
- W7-5: private frames show 36 orders `ORDER_STATE_REJECTED` "may participate but not initiate" (2.3% of 1,534 creates); `postonly_reject` events: 0; K6.postonly reads 0.0% everywhere. The new `_async_postonly` handler is in the working tree only; confirm it logs in the next run. `w7_c_postonly_async.py`.
- W7-6 / W2-14: "quoting" is any resting order (`app.py:2640-2650`). Pooled two-sided 9.5%, one-sided 7.4%; 85164 two-sided 7.1% vs headline 23.2%.
- W2-2: the one-sided check (`quoter.py:69`) runs before the band check, so 16.5% of time labelled one-sided is all outside the band.
- W2-15: `pilot_report.py:343-352` sums every shadow row (every anchor, offset and size), so `blocked_cost` USD is not an edge. Lead check: code read.
- W3-9: `close_ours = mean_prints(end)` (`app.py:2889`) but K is `mean_prints(start - 1)` (`app.py:573`). KPI only.

### W4-2 and W4-6. Faster decisions

The loop sleeps a fixed 50 ms (`app.py:2341`); 85164 averaged 57.9 ms per cycle, so book-to-decision mean is 34 ms. Mean book-to-wire: 85164 63 ms (poll 53%, serial 15%, limiter 32%); 81211 233 ms (limiter 66%). An event-driven tick with a 10 ms floor would take book-to-wire p50 from ~44 to ~20 ms (estimate). What it buys is small: about 1 pp fewer creates meeting a ≥1c adverse move per 10 ms (PLAUSIBLE, not significant), and the venue's 0.5 to 1.5 s lead is over our spot feeds, which no order path recovers. W4-6: 12.5% of creates (85164) wait behind the other side's request (p50 65 ms); gather across sides. Do W4-3 first, which removes the limiter tail for free. Reproduce: `w4_c_waterfall.py`.

### W5-4, W5-5, W5-6. Latent

- W5-4: `_on_bust` never releases the fill's dedupe key, so a refill to the same cumulative quantity is dropped (demo `w5_c_bust_refill.py`; 0 busts live). Fix: `self._booked.discard(fid)` on bust.
- W5-5: K14 window loss counts only this run's fills, so a restart inside a window with a carried position understates it (PLAUSIBLE).
- W5-6: with no next window listed, `_tick` returns early, so the settlement of the old window and the wind-down end wait (PLAUSIBLE).

### W7-7. The gates are set by window count

Per-window settle sd 17.2c (33 windows), per-window 5 s sd 3.6c (39 windows). At 3,000 windows the P5.net SE is 0.32c, so the lower-bound rule needs a point estimate ≥ +0.53c: pass probability 0.15 at +0.2c, 0.46 at +0.5c, 0.80 at +0.8c, and kill criterion 8 (point < 0) fires half the time at zero edge. This is a plan decision (state P5 as a power target). Reproduce: `w7_c_gate_arithmetic.py`, `w7_c_gate_power_curve.py`.

Note on the two power figures: W1-7 used an effective per-contract sd of 7.1c from a paired within-window comparison (kept vs skipped fills in the same window), which removes the window outcome. An odd/even A/B is unpaired, so use W7's 17.2c (settle) and 3.6c (5 s) for live A/B sizing. The brief's 7c and 1.7c are too small by 2 to 5 times.

### W2-12. Recorder gaps

Dec 6 stream-brti 19:06 to 22:09; Dec 7 BTC trades 05:47 to 14:01 with gaps of 17 to 155 min and Coinbase signals gaps of up to 155 min; Dec 8 all three recorders down 01:31 to 04:29, then raw_ws 0 to 5 KB/h and no BTC trades 10:00 to 14:18. Log lines show macOS sleep despite `caffeinate -i`. Subscription rejects ("max subscriptions per connection reached") at Dec 8 00, 01, 05, 14, 15 UTC, still occurring, and `recorder/us_stream.py:401` uses one connection by design, so the rejected subscriptions are lost. About 16 of 48 hours Dec 7 to 8 have no or sparse BTC trade chunks. Reproduce: `w2_c_recorder_gaps.py`, `w2_c_recorder_timeline.py`. Fix: `caffeinate -is` or power settings; split subscriptions below the cap; log the slug with each rejected request.

## 4. Rejected or unproven

- Spot propagation overshoot (the open question): beta of the venue mid's z move on the model's is 1.002 [0.973, 1.030] at 1 s and 1.014 [0.994, 1.035] at 5 s (167 windows, 27,711 pairs, mid-change pairs only). Overshoot of 10 to 30% only for wide z gaps or when the market implies more vol than the model (2 to 5% of pairs). The brief's example (model vol above market) predicts undershoot, and the tape shows ~1.0. No change. The live-log beta (0.65) is attenuated by logging, not a model fact (W3-2). `w3_c_spot_beta.py tape`.
- EWMA biased low: no (W3-3). HAR is not the fix for a bias.
- Favourite/longshot as an edge: direction-neutral D = +0.31c [-2.46, +3.08] over 17 days, 60 to 240 s left; calibration within 2.3c in every cell (W1-4). Drop "buy favourites". The last-60 s residual (+9.3c [+4.6, +14.1] on prints) is a HYPOTHESIS that stale last prints could explain, and we don't quote there (W1-5).
- Trend guard 3c/60s: live arms 8 and 9 fill windows; 5 s B -0.44 vs A -0.77c, intervals overlapping; fill-free effect +0.4c per placement at most (W1-3). End the A/B.
- Tail taker at fee 0.11: 26 of 26 wins at mean 0.949 needs a 95.6% break-even rate; P(26/26 | break-even) = 0.31; EV at the 95% lower bound -8.8c. At most +0.8c per contract at 0.99 and 1 contract (W1-6).
- Fill speed and queue position at quote: no pattern in markouts (W1-8).
- Shadow markouts as live costs: shadow fills are more adverse than live ones in the same state (fair|k2 5 s -1.45 [-2.4, -0.5] vs live -0.10 [-0.7, +0.5]), so the shadow ladder overstates harm (W2-10). Calibrate the ShadowBook queue rule before using it to price changes.
- Requote churn that buys nothing: only 4 to 13% of requotes see the mid come back within 0.5c in 5 s (W4). Not worth a rule.
- The 50c band (31.5% of live time): shadow 5 s markouts near 50c are about zero (fair|k2 <0.1 from 50c: -0.27 [-1.8, +1.2], 182 fills, 28 windows). This is no case for removing it either; 1c needs ~200 fill windows per arm (W2-3, HYPOTHESIS).
- Tightening K3 or the "too early" block: the 3 s block is right; 3 to 10 s after open is mildly adverse at 1 s (-0.47 [-0.9, -0.0], 344 fills, 41 windows). A 10 s block is a weak A/B candidate (W2-9).

## 5. Next live runs (W7 design, adjusted by the lead)

All after fixing W5-1, W5-2, W5-3, and the KPI fixes W7-1, W7-2, W7-4, W7-5, W7-6 (so the runs measure what we think). Only one `ab` block exists, so one test at a time. Sizes use 3.6c (5 s) and 17.2c (settle) per window.

1. **R0, A/A, 2 h.** `ab = [["trend_guard_c", 0.0]]` (B equals A). Expect B minus A at 5 s within ±2c; otherwise fix the instrument first. Also the first live check of the W5-1 fix and of the async post-only count.
2. **R1, index-vs-K side block on arm B** (W1-1, new AB key). Primary: 5 s markout per fill window, cluster-t B minus A; 56 fill windows per arm for a 1.9c gap at sd 3.6c (about 10 h in 1 h runs), 160 if B's sd exceeds 5c. Guard: revert B if its 5 s mean is below -2c after 20 fill windows. Adopt if the lower bound is above +0.5c; drop if the upper bound is below +0.5c. Settle is secondary (a 3c settle gap needs ~517 fill windows per arm).
3. **Replays during R1 (no live time):** cooldown 500 ms through `pl rate-budget` after W4-3; `s_e_max_bp` 0.9 or the weighted composite (W3-6) from decision rows; K3 2.5 bp from halt rows. These decide R2.
4. **R2, uptime arm** (cooldown 500 ms, or the s_e change if the user signs it off) on B. Primary: fills per quote-minute and 5 s markout; 60 fill windows per arm.
5. **R3, conditional:** settle confirmation of R1 only if its 5 s gap is ≥ +1.5c with the interval above zero.

Not as live A/B: the moneyness band (not in AB_KEYS; needs ~200 fill windows per arm and a de-duplicated shadow case first), K3 (kill limit, replay only).

## 6. Checked and fine

- Fill coverage: 319 filled orders on the venue vs 318 booked; the only miss is the known Dec 7 cancel-all bug (since fixed). No double-booking; 313 fills `t_src=private` (`w5_c_fill_coverage.py`).
- Every create and modify goes through `UsClient._check`, which raises with no guard (`venues/pm_us/client.py` ~364); the guard counts resting orders at worst case and charges pending ones; release only on a definite 4xx.
- `OrderStateUnknown` ends the run and cancels all; shutdown cancels per slug, reconciles, writes the summary in a `finally`.
- Carryover settlement worked in 3 of 3 live cases. WIND DOWN otherwise behaves as specified (no quotes, holds through the roll, stops when flat), apart from W5-3 and W5-6.
- Markout signs, horizons and the timely rule; cluster-t is CR1 with t(G-1); 85164 headline reproduced to 3 dp (5 s 0.111c, settle 2.944c [-3.566, 9.454]); app = ledger = venue for 85164 and 77893.
- Live EWMA matches its offline twin; the live in-process proxy equals the recorded proxy (K -0.002 bp, close -0.001 bp); venue K is stable across polls (0 changes, 53 slugs); Kalman residual and s_e match plan 7.3.
- Hot log and raw venue log agree within 0.5 ms on 563 creates; NTP offsets within 2 ms; venue-to-receipt 38 ms p50; no client-side wire tail to cut.
- Dashboard: bound to 127.0.0.1; Host must be the loopback address (blocks DNS rebinding before the page and its token are served); POST Origin checked when sent; per-run token compared in constant time (`strategy/live/ui.py:291-330`).
- Earlier scripts checked by the workstreams: `w1_live_fills.py`, `w1_flb_17d.py` (not direction-neutral), `w1_tail_taker.py` (its Stage B t interval on zero losses is invalid), `w3_k_midwindow.py` correct; `w3_vol_check.py` §3/§4, `w3_nowcast_se.py` (in-sample weights) and `w3_spot_prop.py` carry caveats (W3-10); `w4_*.py` reproduce; `w5_check_order_lifecycle.py` mislabels FILLED.

## 7. Security (W6)

No credential leak found: 863 plain log files plus all gzip archives scanned (`w6_c_log_scan.py`) show 0 `X-PM-*` headers, 0 PEM blocks, 0 credential-shaped values (the 11 long base64 tokens are pagination cursors). Lead check: `grep -rli X-PM-Signature data/live_us data/logs` finds 0 files; `uv.lock` is tracked; `data/` and `.env` are gitignored. Every create and modify calls the guard before any HTTP (zero transport calls with a refusing or absent guard). No withdrawal or transfer endpoint exists in the client.

| id | title | label | fix |
|---|---|---|---|
| W6-6 | `UsClient.preview` is a keyed POST outside the guard (`venues/pm_us/client.py:357-359`, used by `probe.py:198`) | CONFIRMED no guard call; harm PLAUSIBLE | call `self._check(req)`, or confirm from the venue docs that preview never places and record it |
| W6-5 | `Guard.check` accepts NaN and negative prices (`risk/guard.py:157-172`); NaN poisons `loss_used` so later orders pass | CONFIRMED in isolation; unreachable today (`order_request` refuses them) | `math.isfinite` and 0.01 ≤ px ≤ 0.99, finite qty |
| W6-7 | 3xx and empty 2xx count as success; a create answered 3xx is logged `placed_without_id` and not tracked | CONFIRMED (fake transport) | success only for 2xx; a write with any other code raises `OrderStateUnknown` |
| W6-3 | Dashboard sends no `X-Frame-Options` or CSP (clickjacking onto FLATTEN/STOP) | CONFIRMED headers absent; exploit PLAUSIBLE | add `X-Frame-Options: DENY`, `frame-ancestors 'none'`, `nosniff` in `_send` (`ui.py:349`) |
| W6-8 | `reset-recon` clears K9 with no note, unlike the other halt resets (`ui.py:251-260`) | CONFIRMED | require a note |
| W6-2 | llama subagent jail: `data/` and `.git/` readable by direct path (skip list applies only to walks); `--url` accepts any host | CONFIRMED | apply the skip check in `_safe_path`; restrict `--url` to loopback |
| W6-1 | llama subagent jail: a directory grep follows a file symlink outside the repo (`llama_subagent.py:84-95`) | CONFIRMED (scratch probe; repo has 0 symlinks) | skip symlinks and resolved paths outside the root |
| W6-12 | pip-audit: pyarrow 22.0.0 CVE-2026-25087 (IPC reading; not imported by our code), pytest 9.0.1 CVE-2025-71176 (dev) | CONFIRMED | pytest 9.0.3 now; pyarrow 23.0.1 after a polars check |
| W6-10 | 125 account-data files are mode 644; home dir 750 | CONFIRMED | `os.umask(0o077)` in `cli.py` main; `chmod -R go-rwx data/live_us` |
| W6-13 | `websockets` logs signed handshake headers at DEBUG; nothing sets DEBUG today | PLAUSIBLE, latent | pin the `websockets` logger to WARNING |
| W6-11 | `.gitignore` misses `*.pem`, `*.key`, `credentials*`, `secrets.toml`, `.env.*`; nothing secret is tracked or in history | CONFIRMED | add the patterns |
| W6-9 | Non-ASCII `X-Token` makes `compare_digest` raise; no response, no bypass | CONFIRMED | compare bytes |
| W6-16 | Runbook puts the key ID on a grep command line (`docs/pilot_runbook.md:196`) | CONFIRMED nit | `grep -rlF -f <(security ...)` |

Accepted risks to record (not defects): a same-user local process can read the page token and drive every POST (W6-4), and can read the Keychain items with `security` (W6-15). Unverifiable from the repo (W6-14, HYPOTHESIS): the API key's scope (no withdrawal), IP allowlist and rotation (plan section 15); the operator should confirm at the venue's developer page and note it.

Reproduce: `scripts/audit_r8/w6_c_{jail_probe,dashboard_probe,order_paths,client_wire,guard_edges,log_scan,deps,perms_git}.py`. Lead check: `client.py:357-359` and `guard.py:157-172` read.
