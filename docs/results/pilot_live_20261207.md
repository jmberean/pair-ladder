# First live pilot runs, Dec 7, 2026 (`pl us-live`, BTC 5m, $10 guard)

Two short runs, no fills, cash unchanged at $35.0036 after both, no positions or open
orders left. Run folders: `data/live_us/runs/live/<run>/` (`scripts/collect_run.py`).

## Run 1: `20261207T151029Z-99286` (15:10 to 15:12 UTC, code `de5d114`)

- The startup good-till-date check failed, so with `require_gtd = true` the run never quoted.
  The venue had expired the test order 2 ms after `goodTillTime` (private frame
  `EXECUTION_TYPE_EXPIRED`, state `ORDER_STATE_EXPIRED`), but `GET /v1/order` 160 ms later
  still read `ORDER_STATE_NEW`, `leavesQuantity` 1. The check trusted that one read.
  Fixed in `fb6672a`: the check re-reads the order for up to 3 s until a final state.
- Short-side price convention settled on the wire: **"yes" (the Up price)**. With the Up
  book at 0.91/0.92, post-only BUY_SHORT at 0.97 rested (echoed as SELL, OUTCOME_SIDE_NO)
  and at 0.03 was rejected. Config set.
- Stopped by Ctrl-C.

## Run 2: `20261207T151459Z-356` (15:15 to 15:18 UTC, code `4d97414`)

- Good-till-date check passed (second read showed `EXPIRED`, 0.52 s after the good-till time).
- **Balance does not hold back resting bids**: `currentBalance` unchanged with a 26c bid
  resting (classifier event, `reserves: false`).
- **Quote churn.** 82 quotes placed in about 4 minutes, median life 0.33 s; 79 of 88 cancels
  were "requote". Two causes:
  1. Fair value moved about 1c per decision row (0.7 s), p90 3c, against a requote trigger of
     `theta x h` = 0.5 x ~3c = 1.5c.
  2. `keep_resting` also cancelled any quote someone improved on, and another maker improved
     on 81 of 82 quotes (`competition` rows) within milliseconds.
- **Request amplification.** Each confirmed cancel and each private frame about our order
  forces a full reconcile (open orders, positions, and a `GET /v1/order` per vanished order,
  which returns 404 right after a cancel: 33 of 107 lookups). Each place/cancel cycle cost
  about 7 to 9 requests. Mix over 217 s: 123 open-order reads, 89 position reads, 107 order
  lookups, 83 creates, 88 cancels.
- **The edge rate limit is Cloudflare's, and lower than the docs.** Three
  `GET /v1/orders/open` calls got `429` "Error 1015: You are being rate limited" (Cloudflare),
  with 344 requests in the preceding 60 s (5.7 req/s) and about 100 in the preceding 10 s. The
  docs say 20 or 25 req/s; the client runs at up to 10. Treat about 5 req/s sustained as the
  ceiling until measured (VERIFY: window and scope, per key or per IP).
- Safety held: K8 (rate headroom) tripped and cancelled all several times, K7 (ack p95 712 ms,
  5.8x baseline) cancelled all, and failed reconciles held quoting ("reconcile failed").
  Stopped with the kill file at 15:18:26 UTC on the operator's standing instruction to stop
  if needed; clean shutdown, 0 open orders.
- Two orders logged as `order_gone` with state `CANCELED` (counted as venue cancels) were our
  own requote cancels: the private frames show our cancel landing. The order's
  `cancel_acked` mark is cleared after `cancel_retry_s`, so a late-vanishing order is then
  classified as a venue cancel. Statistics only; no fill effect.

## Changes after run 2

- `config/live_us.toml [live]`: `theta` 0.5 to 1.5, `min_requote_ms` 200 to 1500,
  `chase_touch = false` (new parameter; research default stays `true`, so backtests and
  `rate_budget` are unchanged). With `chase_touch = false` a safe quote someone improved on
  stays resting behind the touch (plan 7.4 allows "at or behind"); it still goes on a
  `theta x h` move, on the wrong side of r, or at its good-till refresh.

## Paper check, then request-rate fix

Paper run `20261207T152043Z-1421` (600 s, new quoter settings): quote life rose from 0.33 s
to 1.06 s and placements per quoting second fell from about 2.6 to 1.0, but with 7 to 9
requests per cycle that is still about 8 req/s while quoting. Most remaining requotes come
from the wrong-side-of-r rule: fair is the venue mid (`model_weight = 0`) and moves ~1c
when anyone pennies. Paper booked 20 fills where live run 2 had none: paper fills are
optimistic.

Then: `[us] requests_per_second` 10 to 4 (the client's own limiter and K8 now see the real
ceiling) and `[live] force_reconcile_min_s = 1.0` (forced reconciles at most once a second;
unknown creates, failed cancels and private frames showing a fill still reconcile at once,
with positions). The post-cancel `GET /v1/order` stays: when it returns 200 it carries the
`cumQuantity` that catches a cancel-race fill, and with spacing it runs about once per
cancelled order.

## Open

- Whether to smooth fair value against touch flicker (the main remaining requote source).
- Post-only reject text: still none seen. `netPositionDecimal` sign for a short: no short yet.
