# Round 8: implementation and verification (Dec 8, 2026)

Every finding in `docs/results/gemini_audit_round8_20261208.md` and every verdict in
`docs/results/round8_replays_20261208.md`, with what was done, where, and the test that covers it.
Checked by the lead (Claude) against the code, not against agent reports. Wave 1 and wave 2 were
built earlier today (Claude agents, then Codex repaired wave 2 after the agent hit its quota); this
pass vetted both and built what was still missing (marked **new**).

Status: done (in code, tested) · built, off (in code behind a switch that defaults off) ·
decision (not a code item: the user's or the plan's call) · rejected (the evidence says no).

## Safety and correctness

| id | status | where | test |
|---|---|---|---|
| W5-1 absent new order booked as a fill | done | `app.py` `YOUNG_ORDER_S`, `_young_absent` | `test_live_round8.py::test_w51_*` (4) |
| W5-2 old-window orders not reconciled after roll | done | `app.py` roll reconcile | `test_w52_*` (2) |
| W5-3 WIND DOWN + flatten-on-stop sends a taker | done; the FLATTEN button still works during a wind-down (an explicit operator act, kept) | `app.py` `_shutdown_steps` | `test_w53_*` (4) |
| W5-4 refill after a bust dropped | done | `app.py` `_on_bust` | `test_w54_*` |
| W5-5 K14 ignores a carried position | **new**, done: a position this run did not open counts at the venue mid (a long pays 0, a short pays 1 in the worst case), $1 a contract with no mid | `app.py` `_carried_loss` | `test_w55_*` (3) |
| W5-6 settlement waits for the next window | done | `app.py` no-window work | `test_live_wave2.py::test_resolution_without_successor_*` |

## Model

| id | status | where | test |
|---|---|---|---|
| W3-7 venue K with our close prints | done: our K when present, else venue K plus the rolling median of ours minus venue, else venue K; BTC only | `app.py` `_fair_k` | `test_live_wave2.py::test_k_source_and_rolling_median`, `test_k_side_*` |
| W3-9 `close_ours` off by one | done | `app.py` `mean_prints(end - 1)` | `test_w39_*` |
| W2-8 / W3-4 / W3-5 cold-start sigma | done: seeded from `brti_proxy_ws` at the first live print when coverage ≥ 90% and fresh | `index_feed.py` `seed`, `arm_seed`, `_settle_seed` | `test_live_seed.py` (4) |
| W3-6 weighted composite nowcast | built as a **shadow** (**new**): R2 weights, a second Kalman nowcaster; decision rows carry `s_e_comp_bp`, `nowcast_resid_comp_bp`; quoting keeps the median | `index_feed.py` `composite`, `shadow_*`; `[live] nowcast_shadow_weights` | `test_live_shadow_composite.py` (12) |
| W2-4 `s_e_max_bp` | decided (user, Dec 8): keep 0.5 and the median; decide from shadow composite logs and markouts | | |

## Execution speed

| id | status | where | test |
|---|---|---|---|
| W4-3 listing reads that change nothing | done | `app.py` NEW acks don't force; idle reads only as an orphan backstop | `test_w43_*` (3) |
| W4-4 duplicate cancels | done | `app.py` `_act` keeps a cancel ack while a terminal frame stands | `test_w44_*` |
| W4-5 (i) one-sided after a requote | done; `cooldown_skips` counted apart from `throttled` | `app.py` `_settle_acked` | `test_w44_*`, `test_w44_cooldown_skips_*` |
| W4-5 (ii) `min_requote_ms` 500 | budget checked twice (`pl rate-budget` sweep and paper): fits; run it as arm B of R2 (it is an AB key) | paper `20261208T184424Z-31156` (500 ms) vs `20261208T180604Z-30171` (1500 ms), 8 min each | see below |
| W4-2 event-driven tick | **new**, built, off: `tick_floor_ms` (0 = the fixed 50 ms sleep) | `app.py` `_wait_next`; `VenueBooks.updated` | `test_live_speed_switches.py` |
| W4-6 second side waits behind the first | **new**, built, off: `parallel_sides` (an A/B key); the guard check runs before each create's first await | `app.py` `_act` | `test_live_speed_switches.py` |

## Edge and uptime

| id | status | where | test |
|---|---|---|---|
| W1-1 index-vs-K side block | done: AB key `k_side_block`, uses the fair-value K | `app.py` `_decide`; `[live.ab]` commented line | `test_live_wave2.py::test_k_side_*`, `test_aa_and_boolean_r1_override` |
| Trend guard A/B | ended: `[live.ab]` holds the A/A (B equals A) | `config/live_us.toml` | |
| W2-11 latched K11 on cent gaps | done: releases at ≤ $0.10 held for `balance_lag_s`, re-anchors on that observed gap only; K9 untouched | `app.py` `_k11_auto_release` | `test_live_wave2.py::test_k11_*` (2) |
| W2-5 K3 at 2.5 bp | rejected by the replay (Q1): quotable gain 0.38% [0.01, 0.75], and the one break-like episode would have passed; stays 2.0 | `kill_nowcast_bp = 2.0` | |

## KPIs and reports

| id | status | test |
|---|---|---|
| W7-1 kpi row carries the next window's arm | done | `test_w71_*` |
| W7-2 ledger P&L sums the whole ledger | done | `test_pilot_report_scope.py` |
| W7-3 open-window cash shown as a gap | **new**, done: labelled "app (realised, settled windows only) minus ledger" | label only |
| W7-4 marks dropped on one-sided books | done | `test_w74_*`, `test_live_shadow_missing.py` |
| W7-5 async post-only crosses not counted | done (`_async_postonly`); confirm it logs on the next live run | `test_live_app.py`, `test_live_risk_audit.py` |
| W7-6 / W2-14 uptime counts one-sided time | done: two-sided time reported | `test_w76_*` (2) |
| W2-2 band label after one-sided check | done | `test_w22_*` |
| W2-15 `blocked_cost` sums every slot | done: touch, offset 0, size 1 | `test_pilot_report_scope.py` |
| W7-7 gates set by window count | done (user decision, Dec 8): P5 and kill criterion 8 restated as a power target (plan 12, 13); `pilot_report.py` `p5_net_status` | `test_pilot_report_p5.py` |

## Security (W6)

W6-3 (frame headers), W6-5 (guard rejects NaN and out-of-range prices), W6-6 (preview goes through
the guard), W6-7 (only 2xx is success; else `OrderStateUnknown`), W6-8 (`reset-recon` needs a note),
W6-13 (websockets logger kept at WARNING): done in wave 1, each in code (`risk/guard.py`,
`venues/pm_us/client.py`, `strategy/live/ui.py`). `data/live_us` permissions tightened by the user.

## Data (W2-12)

Recorder sharded (up to four connections, ten requests each; refused requests logged with their
slugs and moved), restarted 16:54 UTC under `caffeinate -ims`. No cap refusals in its log since.

## Replays report

Q1 (K3 2.5 bp): rejected, see above. Q2 (weighted composite): no live change; shadow-logged as the
report asks (W3-6 row). Q3 (combined): not applicable.

## Verification

- Tests: `uv run pytest tests/unit -q` 1006 passed; `uv run pytest tests/fault -q` 72 passed;
  `uv run ruff check .` clean (excluding the scratch `scripts/audit_r8`, `scripts/instrument_scan`).
- Paper smoke `20261208T171044Z-21684` (10 min, waves 1 and 2): no mismatches, stage errors, K9 or
  K11; both A/A arms ran; K source `ours` once our grid covered K. It showed vol seeding never fired
  (newest recorded print 17 s old against a 5 s limit, while `stream-brti` flushes every 60 s):
  limit raised to 90 s, with a test.
- Paper smoke `20261208T172137Z-24070` (7 min, final code, `tick_floor_ms` 10 and `parallel_sides`
  on for this run only): seeded at start with HAR active; composite shadow s_e median 0.45 bp vs
  0.60 for the median nowcast (the replay's direction); 18 create pairs sent within 20 ms; no
  mismatches or stage errors. Config is back to both switches off for the A/A.
- Cooldown 500 ms request budget (W4-5 ii). `pl rate-budget` was the planned tool, but its
  cooldown sweep is a synthetic replay on Dec 6 books and its raw-stream scan of Dec 8 (2.7 GB) ran
  over an hour, so the current app was measured on paper instead (the paper client uses the live
  rate limiter: 4 req/s, 40% cancel reserve). 500 ms against 1500 ms: peak 4 vs 4 requests in a
  second and 15 vs 16 in ten; minimum headroom 0.35 vs 0.17; deferred sends 1 vs 10; cooldown skips
  0 vs 78; no K8 trips in either; two-sided uptime 7.7% vs 5.9%. The budget is not the constraint.
  Caveat: one 8-minute run each in different market minutes, both quoting only ~8% of the time, so
  heavy-quoting load is not tested. Whether 500 ms is worth it (fills and 5 s markout) is the R2 A/B.
- `pl rate-budget --date 2026-12-08` (audit step 3), after making its raw-stream scan stream
  records (the list version reached 85 GB). Its cooldown sweep is synthetic (Dec 6 books, two
  markets, cancel+new on every tick, venue budget 25 req/s): 500 ms keeps minimum headroom 58%
  (mid) and 54% (fair, 44 Hz nowcast) with no deferred sends and no K8; 100 and 200 ms saturate
  (headroom 0%, K8). Mean 4.2 to 5.4 req/s at 500 ms in that worst case, against our 4 req/s
  self-cap; the paper run, closer to the live app on one market, peaked at 4 in a second without
  K8. Both point the same way. Part C (Dec 8 raw stream, 3.87 M lines): 28 system-wide and 75
  per-market book stalls of 1 s or more; 52 recorder reconnects after 60 s with no frame.
- Live run `20261208T174421Z-27707` (first A/A, 8.4 min): stopped at -$4.02 by the user's new $3
  rule; see notes.md. Changes after it: `session_stop_usd = 3`, `l_w_usd` 5 to 3, BTC
  `stop_quoting_s` 5 to 60 (`scripts/r9_fill_pause_stop_replay.py`; a fill pause showed no gain).
- Next: the A/A live run (R0), then R1 with `k_side_block = true` on arm B, then R2 (cooldown).
