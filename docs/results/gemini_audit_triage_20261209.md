# Gemini audit triage (2026-12-09)

Source: `gemini_resp.md` (24 findings). Each was checked against the code or data before any fix was assigned.

| # | Verdict | Evidence | Owner |
|---|---|---|---|
| 1 | Confirmed | `_retry_refused_flatten` retries only on `refused`; a send failure, stage timeout, or a remainder cancelled after 1 s leaves the position to settle | Agent A (app.py) |
| 2 | Confirmed | `auto_ok` blocks the T−90 flatten under any halt except calendar; Dec 9–10 had 90 k3_nowcast trips inside the last 90 s | Agent A |
| 3 | Partial | `window_loss` counts cancel-acked orders (conservative, under ~1 s); the gather race is latent while parallel_sides is off | No change |
| 4, 5, 12 | Confirmed (stats) | Day-block bootstrap has 1 block on explore and 2 on confirm, so the CI is degenerate | Agent E (room_bench) |
| 6 | Confirmed | The sim re-evaluates the win lock each tick; live latches `_locked` | Agent B (sim.py) |
| 7 | Refuted | Live brti_proxy_ws: 7 of 7 exchanges used in 9,320 of 9,331 rows; max exchange age 1.9 s | No change |
| 8 | Confirmed | `cashm.check` runs twice per read; the K11 auto-release does not recompute residual_over; unposted debits are reserved only while pending | Agent A |
| 9 | Confirmed | The watchers never follow the UTC day rollover; k1_feed is suppressed | Agent C |
| 10 | Plausible, small at size 1 | `_flatten` reads px once; `carried` uses the Up price | Agent A |
| 11, 14, 18 | Script defects | Hard-coded band, wrong comparison baseline, missing traded-window stats | Agent E |
| 13 | Confirmed | `_asset_params` merges [live_alt] and [live_1h] over [live], so they inherit the BTC 5m flatten, lock, ramp and A/B | Agent D |
| 15 | Confirmed | A carried window still feeds window_result, the summary and risk.on_window | A (app), F (history) |
| 16 | Confirmed | A failed roll reconcile retries every 50 ms tick | Agent A |
| 17 | Partial | The dashboard hard-codes the band and the 90 s close; a RESUME during a flatten is overwritten (app part stays with the lead) | Agent F, then lead |
| 19 | Gap | No recorder-freshness checker | Agent C |
| 20 | Confirmed | check-docs `--approve` is allowed after a fetch failure; skips are not recorded | Agent D |
| 21 | Confirmed | LiveParams defaults contradict the config (model_weight, taker_rebate, l_w_usd) | Agent D |
| 22 | Confirmed | The history cache is keyed by float mtime and never evicts | Agent F |
| 23 | To confirm | `_place` uses q.get; reduce-only sizing can go below the minimum quantity | Agent A |
| 24 | Confirmed | ruff lints `.agents/` | Agent E |

The money-path fixes (A) get a lead review and a council check once codex and agy have quota again, and do not go live before then.


## Council review of the fix (Dec 10, ~1 AM ET; codex only, agy out of quota)

Codex held the diff with 8 findings, each checked against the code.

1. A create answered with an ambiguous 5xx outside {408, 500, 502-504} (e.g. a Cloudflare 520) was an `ApiError`, so a flatten retry could sell twice. **Fixed:** any 5xx on a create or modify is `OrderStateUnknown` (`venues/pm_us/client.py`), so the run stops and reconciles.
2. The automatic-flatten halt check was read before the flatten's own reconcile. **Fixed:** `_flatten(auto=True)` refuses under any blocking halt after its reconcile and re-reads it before every later piece. The operator FLATTEN still works under a halt, by design (Dec 7). Stale feeds and the product rule pause are not checked, on purpose: the flatten takes the touch and uses no fair value, and `_place` checks `rules_ok`.
3. The cash points (late-found payout, base moved before the residual refusal, over-reservation while unexplained) all err toward a latched K11 or a blocked order, never a send. Recorded, not changed.
4. K9 latching between pieces: **fixed** (checked after each between-piece reconcile). A zero-fill terminal ack cannot burn pieces: the order stays in `orders` until a reconcile drops it, so `remaining` shrinks.
5. Carried windows are kept out of the breakers on purpose. Offline scoring of carried windows the app never closed is a reporting gap. Recorded.
6. The roll backoff adds no send path. Recorded.
7. A reducing quote could go out as BUY_SHORT when a fill since the decision left the position flat (the diff's switch to `_q_now` made this reachable). **Fixed:** `_place(reduce_only=..., exit=...)` checks that the order still reduces at send time, caps it at |q| and checks `min_qty`.
8. PAUSE then RESUME during one flatten ended paused. **Fixed:** the operator's latest press wins (`_restore_pause_after_flatten`). A press between retries clears the cached pause state.

Tests: `tests/unit/test_gemini_audit_app.py` (council section) and `tests/unit/test_us_client_guard.py`. 1270 unit and fault tests pass.
