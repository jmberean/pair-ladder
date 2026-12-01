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
  VERIFY which applies to API orders. Makers pay no fee per the docs; the first fills
  will show it (`commissionNotionalCollected`).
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
   `uv run pl us-check`
4. Lifecycle probes. These are post-only orders far from the touch; worst case is one
   contract filled if post-only were ignored:
   `uv run pl us-probe --live`
   Then set `[us] short_price_convention` to what the probe reports ("yes" or "no").
   Until then, the maker never opens a short.
5. Maker, for a few windows first:
   `uv run pl us-maker --live --duration 900`
   Events go to `data/live_us/events_<date>.jsonl`.

## Still to VERIFY on the wire

- Short-side price convention (the probe checks it).
- Whether resting bids reduce `currentBalance`. The guard is conservative either way.
- Sign of `netPositionDecimal` for a short (assumed negative).
- Cancel-on-disconnect: none documented. The maker cancels on exit, but a crash or
  network loss leaves orders resting until the next run or a manual cancel-all.
- Private WebSocket message format (the docs mix camelCase and snake_case).
- Rate limit: 20 or 25 req/s. The client runs at 10.
