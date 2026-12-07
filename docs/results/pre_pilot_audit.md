# Pre-pilot audit: Polymarket US BTC 5m maker, $10 live pilot

Audit of commit `09644a2` (branch `pre-pilot-audit`, clean tree), Dec 6, 2026. The roles were quant, trading-systems engineer and security engineer. No source file was edited, no order was placed and no keyed connection was opened.

**Baseline:** `uv run pytest` gives 602 passed in 22 s, and `uv run ruff check .` reports "All checks passed!", as expected.

**Evidence labels:**

- **[ran]**: reproduced with a scratch drill on the `tests/fault` harness. The drill code is in Appendix A; run it with `uv run pytest -q -s --rootdir=. <file>`.
- **[read]**: read in the code, with the cited lines.
- **[suspect]**: reasoned but not reproduced. It usually depends on a venue behaviour that is still VERIFY.

---

## 1. Verdict

**GO WITH FIXES. As committed, `09644a2` is not ready for a live order.**

The guard is sound within one process. Every create and modify goes through `risk/guard.py`, the worst case counts resting and in-flight orders, creates are never retried, and every exit path tries to cancel everything. Money risk per run is therefore bounded near $10.

The pilot exists to produce evidence the business can trust, and five defects stop it from doing that:

1. **The commonest live event breaks reconciliation.** That event is a fill that lands while a requote cancel is in flight. Depending on how the venue answers that cancel, either the fill goes unbooked for up to 60 s and then latches kill switch 9 (a manual freeze, with a ghost fill booked), or the app sends about 20 cancels a second until the next reconcile. **[ran]**
2. **The $10 cap does not survive a restart.** It is anchored to each process's starting cash, so every restart (after an unknown order state, a K11 latch, a crash) gets a fresh $10. **[ran]**
3. **Markouts are measured at the wrong horizons.** Fills are detected up to 5 s late, and the 1 s and 5 s markouts are taken at detection time. These markouts are the pilot's main evidence and also drive the markout breaker. **[read]**
4. **The live app is not the strategy the backtest scored.** The Phase 3 "plan_mid" result relies on a spot-propagated fair value (`backtest/sim.py:826-838`). The live app quotes on the raw venue mid, so it does not react to spot at all between book moves. **[read]**
5. **The dead-man protection can fail open.** If the good-till-date check fails, quotes silently become good-till-cancel (`app.py:1276`, `config/live_us.toml:145`). A hung REST read can then block the loop for up to about 40 s with those quotes resting. **[read]**

Each fix is contained and has a drill that proves it (section 2). With the blockers fixed and the High items 3.1 to 3.3 done, a short supervised run (`--duration 900`) is reasonable.

**What the pilot can and cannot show.** It cannot show P&L edge at $10 size. At about 3 contracts per window, settle-markout noise of about 45c per contract needs on the order of 100,000 contracts to resolve 0.3c. The pilot can show operational reliability, fill rates and short-horizon markouts against the simulator and the shadow ladder. Section 7 spells this out.

---

## 2. Blockers (fix before any live order)

### B1. The fill and cancel race is mishandled: missed fills, a false K9 freeze, or a cancel storm

**[ran: drills A and B]**

**Where.** `strategy/live/app.py:1346-1365` (`_cancel`), `app.py:492-501` (`_recon_read` only walks `self.orders`), and `app.py:516-520` (positions are read only when something changed or every 60 s).

**What happens.** A requote cancels a resting quote with a single-order cancel. If the quote filled after the last reconcile, there are two outcomes, depending on the venue's answer, which is VERIFY:

- **The venue answers the cancel with 200 (drill A).** `_cancel` adds the id to `cancelled` and drops it from `orders` (`app.py:1361-1362`), so no reconcile ever looks it up. Nothing marks the reconcile as changed, so positions are not read until the 60 s cadence. For up to 60 s the app believes q = 0 while the venue holds +1 (drill A prints "after 10 s: app q 0.0 venue q 1.0"). It then finds a gap, books a ghost fill at `last_px` and latches K9. Quoting stays frozen until a manual reset.
- **The venue refuses the cancel with a 4xx (drill B).** `_cancel` logs it and keeps the order (`app.py:1354-1358`). The quote is still unwanted, so every 50 ms loop sends the cancel again. The drill counts **80 refused cancels in 4 s**. Each one takes a cancel-lane token: at 10 req/s this drains the bucket, makes non-cancel reads wait, and can trip K8's cancel level.
- **PaperClient refuses with 404** (`venues/pm_us/paper.py:367-373`), so paper runs will storm too.

**Why it is common.** Fills and requotes are correlated: a sweep that fills us also moves the mid, which triggers the requote. Expect this on the first adverse fill of the pilot. It also happens at every window close, because the "last seconds" rule cancels quotes 5 s before the end.

**The fakes hide it.** `FakeVenue.cancel` silently succeeds on an order that is already gone (`tests/fault/conftest.py:268-275`). No existing drill sends a single-order cancel after a fill.

**Fix:**

```diff
# app.py _cancel: never forget an order on a cancel ack; verify it at the next reconcile
-        self.cancelled.add(oid)
-        self.orders.pop(oid, None)
+        o.cancel_acked = now          # still tracked; the next reconcile looks it up
+        self._force_reconcile = True  # next tick reconciles (orders + positions)
 ...
     except ApiError as e:
         self._cancel_sent[oid] = send_t
+        o.cancel_failed = now          # do not resend; the next reconcile settles it
+        self._force_reconcile = True
# _act: skip orders with cancel_acked/cancel_failed (they are not resting quotes any more,
#        but they still count in `own` until reconciled, so no duplicate same-side quote)
# _recon_read: for an order with cancel_acked that left the book, call self._gone(o, now)
#        (cumQuantity decides), and only then add it to `cancelled`.
```

**Tests:** drills A and B, inverted. After the race, `stats["fills"] == 1` with `t_src != "ghost"`, K9 armed, and at most one cancel sent per order. Also run each variant against a FakeVenue whose cancel of a gone order returns 200, then 404.

### B2. The $10 worst case is per process, not per pilot, day or account

**[ran: drill F]**

**Where.** `risk/guard.py:58-62`: `start_cash` is set at the first `sync` of each process. The day-loss anchor has the same problem (`app.py:1049-1053`: `_day_cash` is set on the first tick).

**What happens.** A run loses $8 and ends with `OrderStateUnknown`. That is designed to end the run (`app.py:1609-1613`), and a K11 latch or a crash also needs a restart. The restart reads the lower cash as its new anchor and gets a full $10 again (drill F: start_cash 25.0, loss_used 0.66). Kill switch 14's day limit resets too.

**Why it matters.** With $35 deposited, the true bound is the deposit, not $10. Restarts are routine because a 502, 503 or 504 on any create ends the run.

**Fix.** Persist the anchor: `[guard] anchor_cash_usd` and `anchor_day` in a state file written at the start of the first run of a trading day. Alternatively, derive it from the ledger's first balance snapshot of the day. `Guard.sync` uses that anchor instead of the first cash it sees. The day-loss anchor (`_day_cash`) reads the same file.

**Test:** a two-run drill. Run 1 loses $9.50. Run 2, started at once on the same venue, must have every create blocked by the guard with "loss budget".

### B3. Fills are detected late and markouts use the wrong horizon

**[read]**

**Where:**

- Fills are inferred only from REST reconciles every `reconcile_orders_s = 5` (`app.py:1494-1496`). The private socket is passive: `on_private_frame` only records timestamps (`app.py:1726-1733`).
- `_markouts` (`app.py:873-892`) marks every horizon already elapsed at detection, using the current mid. A fill estimated at the midpoint of the reconcile interval is first marked about 2.5 s after the fill, so its "1 s" markout is really a 1 to 5 s markout.
- Even with an exact private-frame time, any horizon shorter than the detection delay is marked late.
- `scripts/pilot_report.py:105-117` (`fills_of`) uses every mark and ignores the `lag_s` each mark row carries.

**What happens:**

- The 1 s and 5 s markouts are a blur of horizons. They are the KPI the pilot is most likely to resolve (section 7), the Phase 4 and 5 comparison metric, and the input to the markout breaker (`risk.py:51`).
- Inventory q, and so the skew, is up to 5 s stale.
- After a fill the app can still place a same-side quote from a stale q, or a `SELL_LONG` for a position it no longer holds.

**Fix:**

1. Keep a per-slug ring buffer of `(recv_t, mid)` from `VenueBooks.on_frame`, and compute each mark as the mid at `f.t + h`. If the fill time is `estimated`, mark it as such and exclude it from the 1 s and 5 s KPIs and from the breaker.
2. Treat any private frame that names a tracked order id as a trigger for an immediate reconcile on the next tick. REST stays the source of truth, so a wrong guess about the private format costs one extra read and never a wrong booking.
3. In `pilot_report.fills_of`, drop marks with `lag_s > 0.25 + 0.1*h`, or report them apart.

**Tests:**

- Drill: a fill at t, detected at t+4 s, with the mid path known. The 1 s mark must equal `mid(t+1) - price`.
- Drill: a private frame naming our order makes the next tick call `open_orders`.
- Report test: a mark with `lag_s = 3` is excluded from the 1 s table.

### B4. Order-state edge cases end in a latched K9

**[ran: drills C and G]**

**Two causes:**

- **Listing lag.** `_recon_read` deletes a tracked order from `self.orders` before looking it up (`app.py:496-500`). `_gone` then books only the change in cumQuantity (`app.py:591-612`) and never puts the order back if its state is still live (`ORDER_STATE_NEW` or `PARTIALLY_FILLED`). An order missing from one listing is therefore no longer tracked. The next listing shows it as an "orphan", so K9 latches and the sweep cancels it. Drill G shows this with one stale listing.
- **HTTP 500 on a create.** A 500 is classified as a definite refusal: `UNKNOWN_STATUS = {408, 502, 503, 504}` (`venues/pm_us/client.py:32`, `262-265`), and `_place` logs it as "rejected" (`app.py:1294-1316`). If the venue placed the order anyway, the next reconcile sees an untracked order and K9 latches (drill C). The existing test `test_k6_a_5xx_burst...` uses a 500 that never places, so it cannot catch this.

**Fixes:**

- In `_gone`, if the looked-up state is not terminal, restore the order with leaves = qty - cumQuantity and do not count it as gone.
- Add 500 to `UNKNOWN_STATUS` for creates and modifies (`retry=False` calls only). Better still, before raising, look the order up by client order id, if the venue offers idempotent client ids (plan 7.7: "idempotent client order IDs"). No client id is sent today: `orders.py:76-86` has no such field.

**Tests:** drill G inverted (K9 armed, order still tracked), and drill C inverted (the 500 becomes an unknown state and is reconciled; no K9).

### B5. The live strategy is not the strategy the backtest scored

**[read]**

**Where:**

- `strategy/live/fair.py:40-53`, with `model_weight = 0.0` (`config/live_us.toml:127`), gives `p_fair = mid` exactly.
- `backtest/sim.py:826-838` runs `plan_mid` with `spot_cancel_first=True`: the fair value is the venue mid shifted by the model's logit change since that book (`_spot_propagated_mid`, `sim.py:428-439`). No live code does this (grep "propagat" in `strategy/live/`).
- The sim does not model the live order loop either: no 5 s fill detection, no good-till-date cancel-and-replace every 7 s, and none of the live cancel-race handling (`sim.py` has no reconcile or gtd logic). Plan 7.10 says "same strategy code in sim, paper and live", but only `fair`, `quoter`, `exits` and `risk` are shared; `app.py`'s order loop is not.

**What happens.** In the live app, a quote reacts to spot only through the 4-sigma spot-shock halt and the delta/latency no-quote rule. `keep_resting` compares `p_fair` with `p_at_quote` (`quoter.py:89-106`), and `p_fair` is the mid, which moves only after takers have already traded through us.

The backtest's own table shows that most plan fills are sweep and race fills (49 to 57% race share at 150 to 250 ms). That is the population this defence targets. The pilot would test a strategy with no supporting simulation, and its results could not be compared with Phase 3.

**Fix.** Choose one, and record the choice in the plan:

- (a) Port `_spot_propagated_mid` into `strategy/live/fair.py`. Keep the model's p at the last book frame, plus the shift. Then rerun the Phase 3 comparison so the sim and live share the function.
- (b) Rerun Phase 3 with `spot_cancel_first=False` and state that the pilot tests that variant.

I recommend (a). It is plan 7.4 ("on every index, spot or book update: recompute p_fair ... cancel first").

**Test:** a unit test that the live `fair()` and the sim give the same p for a recorded `(book_mid, p_model_now, p_model_at_book)` triple. Also a drill: the spot moves 2 sigma with no book frame, and the resting bid is cancelled within one tick.

### B6. The dead-man protection fails open to good-till-cancel, and the loop can block on reads

**[read]**

**Where:**

- `app.py:1276` and `1419`: if `check_good_till` fails for any reason (a minimum expiry above 5 s, a field-format reject, a slow listing), `gtd_on = False` and every quote is good-till-cancel for the run. A 400 mentioning "goodtill" mid-run also turns it off (`app.py:1311-1313`).
- The loop is serial, and REST reads run inside it: the reconcile (up to 3 reads, plus a lookup per order), the K lookup and settlements. The timeout is 10 s with 3 retries (`config/live_us.toml:17-19`, `client.py:245-271`), so a hung read blocks `_decide` and `_act` for roughly 40 s.
- The watchdog measures only sleep drift (`app.py:1592-1599`), not the length of a tick.

**What happens.** A network stall or a slow venue leaves GTC quotes resting with no cancel-first for tens of seconds, which is exactly when markets move. Money stays bounded by the guard, but those fills are the most adverse possible and contaminate the evidence.

**Fixes:**

- Add `[live] require_gtd = true`. While the GTD check has not passed, `_decide` returns "dead-man not verified" and nothing is placed. Never fall back to GTC silently.
- Give in-loop reads a short deadline, e.g. `asyncio.wait_for(..., 1.5)` around `_stage("reconcile")`, `_k` and `_settlements`. Better, move reconcile and settlement to their own task that publishes results.
- Make the watchdog trip on tick duration as well (e.g. above 1 s), cancelling through the cancel lane.

**Tests:**

- Drill: with `gtd_ok=False` and `require_gtd=True`, nothing is created.
- Drill: `open_orders` sleeps 5 s, the decision path still cancels the resting quote within one tick of `feed.stale_reason` being set, and the watchdog logs a tick stall.

---

## 3. High (makes the evidence untrustworthy or wastes the pilot's time)

**3.1 A transport error on a cancel crashes the run.** **[ran: drill D]**

- The client retries cancels and then raises `httpx.TransportError` (`client.py:255-271`).
- `_cancel` catches only `ApiError` (`app.py:1354`), and `_act` is not a staged step (`app.py:1524-1526`), so `run()` treats the error as a crash (`app.py:1614-1625`).
- The watchdog's `cancel_all` (`app.py:1596-1599`) sits outside the `ApiError` handler, so a transient 5xx there also ends the run.

Fix: catch `httpx.TransportError` in `_cancel` and `_cancel_all`, mark the order as "cancel unknown" (B1 handling), and let the next tick retry.

**3.2 There are no dashboard resets for K11, the ledger halt, K10 or K14.** **[read]**

- `strategy/live/ui.py:107-172` exposes only stop, pause, resume, cancel, approve-rule and reset-recon.
- `reset_balance_halt`, `reset_ledger_halt`, `reset_bust_halt` and `reset_loss_halt` exist (`app.py:580-589`, `713-744`) but cannot be reached.
- A K11 latch is likely on the first resting bid if the venue reserves balance (3.3). Today the only remedy is a restart, which resets the guard (B2).

Fix: add four token-protected POST endpoints and banners, as for reset-recon, each with a required note.

**3.3 `balance_reserves_resting = false` latches K11 within a minute if the venue does reserve.** **[ran: drill E]**

With the venue holding back the cost of a resting bid, the first balance read with a quote up is "unexplained change -0.67 USD" and K11 latches. The runbook calls `false` "the conservative guard". It is conservative for the guard but halting for K11.

Fix: classify it on the first quiet reconcile with a resting bid. If `cash0 - bal` equals the reserved cost to the cent, set the flag for the run and log it. Otherwise keep the config value. Also say in the runbook that a K11 within the first minute most likely means this.

**3.4 Fills between the last reconcile and the end of a run are never booked.** **[read]**

- `_shutdown` (`app.py:2086-2129`) cancels and lists orders but does not reconcile. A fill in the final seconds, or at a crash, is missing from the ledger, the fills stream and the window rows.
- At the next start nothing backfills it: `_start_capture` (`app.py:2030-2041`) records positions but does not book them. Positions left by an earlier run also settle without a ledger settlement row.

The three-way P&L check (app, ledger, venue) will not close, and a reviewer will see unexplained cash.

Fixes:

- After cancel-all in `_shutdown`, run one `_reconcile(w, now, force_positions=True)`.
- At start, compare the venue positions and `/v1/portfolio/activities` since the ledger's last row, and book or flag the difference.

**3.5 Shutdown does not retry with a cancel-all across every market.** **[read]**

`app.py:2099-2105` only warns when orders are left. Fix: call `cancel_all([])` (all markets) once more, then list again, and print the ids.

**3.6 Background task failures are silent.** **[read]**

`app.py:1572-1575` starts the stream, feed, loop-probe and private tasks and never awaits them. If `IndexFeed.run` raises (for example a proxy compute error), the feed task dies. The app then sits halted on "index print stale" (kill switch 1) indefinitely, with no event and no exit.

Fix: add a done-callback on each task that logs `task_died` and sets `stop_request`, except the private recorder, which only logs.

**3.7 The paper run cannot do the Phase 4 or Phase 5 comparison.** **[read]**

- `cmd_us_paper` builds the app without `capture=` (`cli.py:713`): no fills, decisions, shadow or KPI streams, and no `pilot_report`.
- The paper and live runs also share the dashboard port and the kill file.

The report's `P5.mk5` row says "compare with pl us-paper on the same windows", which cannot be done today. Fix: give paper its own `DurableLog` under `data/live_us/paper/` and make `pilot_report --root` take either.

**3.8 Good-till-date refresh is cancel-and-new every 7 s, so the quote keeps going to the back of the queue.** **[read]**

`app.py:1230-1233`, with `gtd_s = 10` and `gtd_refresh_s = 3`. Behind the touch on a 1-tick book, the quote never ages into queue priority, so its fills skew toward sweeps. Section 4 (P3) has the fix. The pilot needs to log order age at fill; today it is available as `time_to_fill_s`, which is enough.

---

## 4. Profit improvements (ranked by expected effect divided by risk)

Measure every change in the pilot by alternating it with the baseline on even and odd windows (the window is the unit), so one pilot gives a paired comparison under the same market conditions.

**P1. Spot cancel-first (B5a).**

- **Effect:** removes the fills that come from spot moving before the venue book. In the sim, those are about 50% of plan fills, and near 50c they lost 6c each.
- **Pilot confirmation:** the 5 s markout split by the size of `spot_move_1s_bp` at the fill (already a fill feature). Count the share of fills where |spot move| exceeds 1 sigma, and run an A/B by window parity.
- **Risk:** more cancels, which spend rate budget (fine at 10 req/s for one market, per B6), and false cancels from nowcast error (s_e about 0.26 bp, small).

**P2. Event-driven inventory (B3, part 2).**

- **Effect:** skew and side blocking act on fills at once, with no stale same-side quote after a fill and fewer one-sided streaks.
- **Pilot confirmation:** streak breaker trips per 100 fills, and the gap between app q and venue q at each reconcile (should be zero).
- **Risk:** low, because REST stays the record.

**P3. Keep queue position.**

- **Change:** lengthen `gtd_s` to 30 s with `gtd_refresh_s = 5`, which cuts queue resets four times. Or, if the venue confirms priority survives a modify (plan 7.7 VERIFY), refresh with modify. The dead-man exposure rises from about 10 s to about 30 s, still inside the guard.
- **Effect:** more passive, non-sweep fills, whose markouts are better than sweep fills (the census population).
- **Pilot confirmation:** 5 s markout split by `time_to_fill_s` and by `queue_at_quote`, with an A/B on `gtd_s`.
- **Risk:** a longer dead-man window. Bounded once B2 and B6 are fixed.

**P4. Shadow "join the touch" anchor.**

- **Background:** with `p_fair = mid`, `h >= h_min = 1 tick` (`quoter.py:38-42`) and a 1-tick book, the quoter always sits one tick behind on both sides (worked example: book 0.74/0.75 gives quotes 0.73/0.76). Its fills are therefore mostly trade-throughs. The census edge that motivates the strategy (+0.26c, E2) belongs to makers at the touch. E3 says a naive touch-joiner loses money, but with no spot cancel-first.
- **Change:** add a `touch` anchor (offset 0 from the best bid and ask) to `research.ShadowBook`. This measures the census population with no money at risk. Promote to live only if the shadow 5 s markout with P1 on is at least 0.3c better.
- **Risk:** none (shadow only).

**P5. Toxicity pull rule from E7.**

- **Change:** `cb_spot_vol_1s` is E7's strongest lead (+0.50c 5 s lift). Use it as a no-quote rule (pull when the 1 s Coinbase realized move is in its top decile), not as `c2` in the spread, which the plan keeps at 0 until E7 passes.
- **Pilot confirmation:** shadow fills tagged "blocked: toxicity" against the fills taken, and an A/B by parity.
- **Risk:** fewer fills, and the pilot is already volume-starved.

**P6. Turn aggressive exits off at $10.**

- **Background:** the $10 sweep (`phase3_backtest_first_run.md`, exit sweep) is best at `exit_min_qty = 5` (f_exit 0%, +4.60c). With `q_max = 10`, the present `exit_min_qty = 3` and `exit_buffer = 0.01`, the exit rule almost never fires anyway: the hold value only beats the touch by about `(h/q_max)(q - x/2)`, a fraction of a cent.
- **Change:** set `exit_min_qty = 5` for clarity.
- **Effect:** small. **Risk:** none at this size; forced exits still fire.

**Not recommended for the pilot:**

- Widening the moneyness band: the band [0.20, 0.40] beat [0.00, 0.40] by 4.4c in the sim.
- Raising `model_weight`: the blend fit gives 0 out of sample.

---

## 5. Medium and low issues

| # | Sev | Where | Issue and failure scenario | Fix |
|---|---|---|---|---|
| M1 | Med | `orders.py:93-98` | `worst_case_cost` of `SELL_LONG` and `SELL_SHORT` is 0. If the venue lets a `SELL_LONG` larger than the long position open a short (VERIFY), a stale q (B3) places an uncounted short worth up to $1 per contract | Charge `max(0, qty - held) x (1 - p)` against the synced position |
| M2 | Med | `ui.py:174-200` | No `Host` header check. A DNS-rebinding page can load `/`, read the token and POST resume or approve-rule **[suspect]** | Refuse unless Host is `127.0.0.1:<port>` or `localhost:<port>`; add `Origin` checks on POST |
| M3 | Med | `app.py:1129`, `quoter.py` | The late-zone 120 s and staleness thresholds are partly hard-coded (`120` in `_decide` and `no_quote_reason`) | Move to `LiveParams` |
| M4 | Med | `params.py:125`, `config/live_us.toml` | Taker theta and the 70% rebate are config constants, not market metadata (CLAUDE.md: fees are runtime data). The rebate ends Dec 31, 2026 | Read `feeCoefficient` from the window's market record. Set a hard date check that fails start after the rebate end unless config is updated. ProductMonitor does pause on a fee diff |
| M5 | Med | `risk.py:84-105` | Kill switch 6 "manual on repeat" is not implemented: a reject storm pauses 5 min, again and again | Latch after N pauses per hour |
| M6 | Med | `app.py:943-955` | K7 uses the median create ack. The plan says p99 against baseline, measured on cancel acks | Use p95 or p99 of create and cancel acks |
| M7 | Med | `app.py` (no session switch) | Plan 7.6 #13 "lost session": a private socket down is not acted on (passive). Fine while REST is the record; once B3 uses it as a trigger, its loss should fall back to a 1 s reconcile cadence | As stated |
| M8 | Med | `app.py:1726-1733` | `on_private_frame` takes `max` of every `cumQuantity` in a frame that mentions our id. A frame with several orders gives the wrong fill time. `float()` on a regex hit like `"."` raises a `FeedCallbackError`, which kills the private task | Parse JSON and match by id |
| M9 | Med | `fair.py` and `model/discrete` | A single missing whole-second print (IndexFeed skips late ticks, `index_feed.py` "fell behind: skip") makes `fair()` raise for the rest of the window's last 60 s | Interpolate a single missing print and flag it |
| M10 | Low | `dashboard.html:243` | `r.slug` (venue data) goes into `innerHTML` unescaped | `esc(r.slug)` |
| M11 | Low | `app.py:681-711` | A bust reverses trade cash but not a taker fee | Reverse the fee share too |
| M12 | Low | `app.py:658-660`, `ledger/store.py:459` | The app rounds the taker fee per fill; the ledger rounds per order cumulatively. Small drift in the app-vs-ledger P&L | Use the ledger's formula in the app |
| M13 | Low | `pilot_report.py` `verify_items` | The "reserves" verdict compares each snapshot with the first one and ignores fills and settlements between. The netPositionDecimal "sign" counts every position, not only shorts | Use the K11 classifier from 3.3; count only shorts |
| M14 | Low | `kpi` and `pilot_report` | Ghost fills (K9) enter the markout and per-contract KPIs at an assumed price | Exclude `ghost` fills from KPIs; report them apart |
| M15 | Low | `pyproject.toml:35-36` | The wheel's `only-include` leaves out `strategy/` and `backtest/`. A non-editable install breaks `pl us-live` | Add them |
| M16 | Low | `config/live_us.toml:21` | The User-Agent `pair-ladder/0.1 (research)` names the project to the venue and to every exchange (`research.toml:16`). It carries no user identity | Generic UA if preferred |
| M17 | Low | Runbook | `caffeinate -i` does not stop lid-close sleep. There is no SIGTERM handler, and a second Ctrl-C aborts the shutdown. The runbook says deposit $15 to $20 while $35 is deposited. `macro_events = []`, so there is no macro blackout until dates are entered | Use `caffeinate -dims` with the lid open on power; add a SIGTERM handler; "press Ctrl-C once"; enter the FOMC, CPI and NFP dates before day 1 |
| M18 | Low | `ws.py` `PrivateFeed` | `stall_s = 60` with no heartbeat seen in 15 min (mvp doc) means a reconnect every minute when nothing trades. Harmless churn in the events | Raise to 300 s, or send pings |

**The fixes the fault drills cover were checked [read]:**

- race-safe reconcile for a fill between reads (`app.py:473-481`)
- stage isolation (`app.py:1529-1553`)
- clock age limit (`app.py:1014-1017`)
- 5 s feed reset (`app.py:1094-1111`)
- guard release on a 4xx create (`app.py:1296-1297`)
- reconcile before sending after an unknown create (`app.py:1491-1493`, `1270-1273`)
- K10 (`app.py:681-711`)
- K14 (`app.py:1041-1064`)

Each is correct for the case its drill builds. The gaps are in what the fakes cannot express:

- a cancel of a gone order always succeeds silently
- the open-order list never lags
- a 500 never places the order
- there is no transport error on a cancel
- there is no private stream
- fills are visible only by REST

Plan 7.6 coverage:

- **Implemented, with drills:** 1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13 (loop stall only), 14, 15, the spot shock and the calendar.
- **Kill switch 2:** exists only as staleness plus transactTime ordering. Book frames are full books (`docs/mvp_live_us.md`), so there are no deltas to corrupt, and K2's sequence-number check stays VERIFY with no venue field.
- **Kill switch 16:** "phone" does not exist. The dashboard is local, so the pilot must be attended.
- **No fail-open found in the switches:** an exception in `_kill_switches`, `_decide` or `_act` crashes the run into `_shutdown`, which cancels. That is fail-closed, but it costs uptime (3.1).

---

## 6. VERIFY items

| Assumption in code | If wrong | How the pilot settles it |
|---|---|---|
| A cancel of a filled order answers 4xx (or 200) | Either B1 failure mode | Raw I/O: the cancel response for an order whose `order()` shows FILLED. Settled on the first race |
| Post-only cross text matches `cross\|participat\|post.?only` | A cross counts as a genuine error, and the 5% breaker trips (backtest: 26% of time paused) | `pilot_report` VERIFY section lists the 400 bodies and whether the regex matches |
| Fee and rebate field names, taker fee charged gross or net of the rebate | K11 tolerance and ledger `fee_mismatch` | `verify_items.fee_fields_seen`; ledger `fee_venue_usd` vs `fee_expected_usd` |
| `currentBalance` does not hold back resting bids (`balance_reserves_resting = false`) | K11 latches on the first resting bid (drill E) | First minute of the first run (3.3 classifier) |
| GTD expires on its own, with a minimum expiry no longer than 5 s | Quotes become GTC (B6) | `venue_check` event `gone_after_gtt_s`, state EXPIRED |
| Short price convention (yes or no) | Shorts stay off for the run (safe). A wrong setting in config would invert short prices | Checked on the wire at the first window; set in config afterwards |
| `netPositionDecimal` is negative for a short | Sign error: K9 on the first short fill, with a ghost fill booked | First short fill; drill the sign before enabling shorts |
| Private frame format carries `cumQuantity` and the order id | Fill times stay "estimated" (B3) | `raw/private` frames |
| `SELL_LONG` beyond holdings is rejected, not opened as a short | M1 | One probe: `SELL_LONG` 1 with no position, post-only at 0.99 (cannot fill) |
| Open-order list consistency right after a create | B4 listing lag | Count of `order_gone` with a non-terminal lookup state |
| Modify keeps queue priority, and costs 1 or 2 rate tokens | P3 | A modify on a resting far order, then check the listing order and the rate headers |
| Rate limit 20 or 25 req/s, and per IP or per key | K8 headroom is local only | 429 counts in raw I/O (client runs at 10 req/s) |
| No sequence numbers on books (K2) | Nothing more to do while frames are full books | Already settled (full books) |

---

## 7. What a sceptical business reviewer will ask

| Question | Answered by the pilot? |
|---|---|
| "Does it make money?" | **No, not at $10.** At about 3 contracts per window (sim, $10 params) and about 45c settle sd per contract, a 0.3c edge needs about 100,000 contracts; an attended pilot trades a few hundred a day. `pilot_report` correctly prints `insufficient-n` for P5.net (min 3,000 windows). Say so up front: the pilot is evidence about operations and execution quality, not P&L |
| "Are the fills you get good or toxic?" | **Yes, once B3 is fixed.** 5 s and 30 s markouts per fill have sd of a few cents, so a few hundred to a few thousand fills resolve ±0.3c. Report them by side, by time to close, by spot move at the fill, and against the shadow ladder on the same windows |
| "Does live match the simulator?" | **Only after B5 and 3.7.** Today the sim runs a different fair value and order loop, and the paper run writes no capture. Needed: fill count per quoted minute and 5 s markout, live vs paper vs sim on the same windows (Phase 4 gate: within 25% and 0.3c) |
| "Can you trust the books?" | **Partly.** Three-way P&L exists (`summary`: venue delta, app window net, ledger status), but 3.4 (unbooked end-of-run fills, unbooked settlements across runs) will leave gaps. Also, the venue delta at stop includes cash held in open positions not yet settled, so a fair comparison needs settled positions or a mark |
| "What is the worst that can happen?" | **After B2 and B6:** $10 per trading day across restarts, with every quote a dead-man order that expires about 10 s after a crash. **Today:** $10 per process, and possibly GTC quotes |
| "How much of the time was it actually quoting, and why not?" | **Yes.** `quoting_uptime` and `no_quote_s_by_reason` per run and per window. Expect the band (about 27%), stale books (about 15%), one-sided books (about 16%) and the markout breaker (about 19%) to dominate, as in the sim. Each false K9 or K11 (B1, B4, 3.3) adds manual-reset time, which would dominate until fixed |
| "Is the edge you are chasing real?" | **No, and it is not the pilot's job.** E2 (tick-rule sides, a lower bound) and E3 are open, with 30 days needed. The pilot's P4 shadow touch anchor is the cheapest live check that the census population (touch makers) earns what E2 says |
| "Are capital costs sensible?" | **Yes.** `capital.share_mean`, `max_loss_used_usd`, `pnl_per_dollar_hour`. At $10 these say little about scale |
| "Did anything leak?" | **Yes, it can be checked.** Credentials are Keychain-only (`auth.py:59-70`). Headers are never logged. `Scrubber` removes the key ID and the last 256 signatures from every capture line (`sanitize.py`). Error bodies are scrubbed (`client.py:273-276`). The manifest config is redacted (`redact_config`). Paper holds no signer (`paper.py:164-165`). No withdrawal code exists (grep). Whether the venue key itself can withdraw is not checkable from code: confirm in the account settings that the key is trading-only (plan 15) |

---

## Appendix A. Scratch drills (`tests/fault` harness)

Run with `uv run pytest -q -s --rootdir=. <file>` from the repo root. All seven pass, meaning each defect reproduces.

```python
import asyncio
import httpx
import pytest
from tests.fault.conftest import rig, rigs  # noqa: F401
from venues.pm_us.client import ApiError

def _bid(rig):
    return next(o for o in rig.venue.orders if o["intent"] == "ORDER_INTENT_BUY_LONG")

def test_A_cancel_race_cancel_ok_misses_fill_then_k9(rig):          # B1
    rig.quote(); rig.venue.fill(_bid(rig)["id"])
    for _ in range(331):                      # requote at once, then 66 s of loops
        rig.advance(0.2); rig.frame(bid=0.70, ask=0.71); rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"
    assert any(f.t_src == "ghost" for f in rig.app.fills)

def test_B_cancel_race_cancel_refused_storms(rig):                  # B1
    rig.quote(); rig.venue.fill(_bid(rig)["id"]); real = rig.venue.cancel
    async def cancel(o, slug):
        if not any(x["id"] == o for x in rig.venue.orders):
            rig.venue.calls.append("cancel_refused")
            raise ApiError(400, '{"message":"order not open"}', "/v1/order/x/cancel")
        await real(o, slug)
    rig.venue.cancel = cancel
    for _ in range(80):
        rig.advance(0.05); rig.frame(bid=0.70, ask=0.71); rig.tick()
    assert rig.venue.calls.count("cancel_refused") >= 40          # observed: 80

def test_C_500_on_a_placed_create_latches_k9(rig):                  # B4
    rig.frame(); real = rig.venue.create; n = {"k": 0}
    async def create(req):
        r = await real(req); n["k"] += 1
        if n["k"] == 1: raise ApiError(500, '{"message":"internal"}', "/v1/orders")
        return r
    rig.venue.create = create; rig.tick()
    for _ in range(30): rig.advance(0.2); rig.frame(); rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"

def test_D_transport_error_on_cancel_escapes_tick(rig):             # 3.1
    rig.quote()
    async def cancel(o, slug): raise httpx.ConnectError("network down")
    rig.venue.cancel = cancel; rig.advance(0.2); rig.frame(bid=0.70, ask=0.71)
    with pytest.raises(httpx.TransportError):
        asyncio.run(rig.app.tick(rig.clock[0]))

def test_E_reserving_balance_latches_k11(rig):                      # 3.3
    real = rig.venue.balances
    async def balances():
        r = await real()
        held = sum(float(o["price"]["value"]) * float(o["leavesQuantity"])
                   for o in rig.venue.orders if o["intent"] == "ORDER_INTENT_BUY_LONG")
        return [{"currency": "USD", "currentBalance": r[0]["currentBalance"] - held}]
    rig.venue.balances = balances; rig.quote()
    for _ in range(4): rig.advance(20.0); rig.frame(); rig.tick()
    assert rig.switch("k11_balance")["state"] == "latched"         # -0.67 USD unexplained

def test_F_guard_budget_resets_per_process(rigs):                   # B2
    rig = rigs(); rig.venue.cash = 25.0; rig.quote()                 # an earlier run lost $10
    assert rig.guard.start_cash == 25.0 and rig.guard.loss_used() < 1.0

def test_G_listing_lag_untracks_live_order_then_k9(rig):            # B4
    rig.quote(); real = rig.venue.open_orders; n = {"k": 0}
    async def open_orders(slugs=None):
        r = await real(slugs); n["k"] += 1
        return [] if n["k"] == 1 else r
    rig.venue.open_orders = open_orders
    for _ in range(60): rig.advance(0.2); rig.frame(); rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"   # "1 open order(s) this run did not place"
```
