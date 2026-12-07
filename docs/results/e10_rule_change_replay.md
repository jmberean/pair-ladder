# E10: Rule-change monitor replay (Intl Oct 31–Nov 30 and US Nov 21–Dec 6, 2026)

**Verdict: PASS on offline replay (within 1 window).** Across **19,115 recorded windows**
(11,777 International, 7,338 Polymarket US) and **7 historical/synthetic rule-change scenarios**,
`metadata/monitor.py` caught **100%** of metadata-visible rule changes on the exact first window
where the change took effect (**0 extra windows of lag**, immediate pause latch) with **0 false
positives** (0 / 19,103 unchanged non-baseline windows).

Code: `metadata/monitor.py` (`ProductMonitor`, `DocPageMonitor`, `replay_e10`).
Reproduce:

```sh
uv run pytest tests/unit/test_metadata_monitor.py -v
```

## 1. Real recorded markets replayed

Snapshot taken 2026-12-06 ~23:55 UTC (the live US recorder continues adding windows).

| Venue / Product | Window range (UTC) | Windows | Regimes | Real diffs caught | Lag (windows) | False positives |
|---|---|---:|---:|---:|---:|---:|
| `intl/btc-5m` | 2026-10-31 00:00 to 2026-11-30 18:45 | 8,838 | 2 | 1 | 0 | 0 |
| `intl/btc-15m` | 2026-10-31 00:00 to 2026-11-30 16:45 | 2,939 | 2 | 1 | 0 | 0 |
| `us/btc-5m` | 2026-11-21 22:00 to 2026-12-06 23:50 | 4,318 | 1 | 0 | 0 | 0 |
| `us/btc-15m` | 2026-11-21 22:00 to 2026-12-06 23:30 | 1,440 | 1 | 0 | 0 | 0 |
| `us/eth-15m` | 2026-11-21 22:00 to 2026-12-06 23:30 | 1,357 | 1 | 0 | 0 | 0 |
| `us/eth-5m` | 2026-12-06 18:50 to 2026-12-06 23:50 | 61 | 1 | 0 | 0 | 0 |
| `us/sol-15m` | 2026-12-06 18:45 to 2026-12-06 23:30 | 20 | 1 | 0 | 0 | 0 |
| `us/sol-5m` | 2026-12-06 18:50 to 2026-12-06 23:50 | 61 | 1 | 0 | 0 | 0 |
| `us/xrp-15m` | 2026-12-06 18:45 to 2026-12-06 23:30 | 20 | 1 | 0 | 0 | 0 |
| `us/xrp-5m` | 2026-12-06 18:50 to 2026-12-06 23:50 | 61 | 1 | 0 | 0 | 0 |
| **Total** | | **19,115** | | **2** | **0 max** | **0 / 19,103 (0.00%)** |

### Real diffs found

1. **`intl/btc-5m` — `2026-11-20 16:15:00 UTC`** (`window_start=1795191300`, index 5,930, slug
   `btc-updown-5m-1795191300`, regime `e4a1ede5d71e` -> `d08e446f9b77`):
   - `fee_schedule`: `{"exponent":1,"rate":0.01,"rebateRate":0.2,"takerOnly":true}` ->
     `{"exponent":1,"rate":0.05,"rebateRate":0.2,"takerOnly":true}`
   - `fee_type`: `"crypto_fees_v2"` -> `"crypto_btc_5m_15m_fees"`
   - Latched `paused = True` on window 5,930 (0 extra windows of lag).
2. **`intl/btc-15m` — `2026-11-20 16:15:00 UTC`** (`window_start=1795191300`, index 1,976, slug
   `btc-updown-15m-1795191300`, regime `1b8f74566cbe` -> `919868d696f0`):
   - Exact same `fee_schedule` (`rate` 0.01 -> 0.05) and `fee_type` diff.
   - Latched `paused = True` on window 1,976 (0 extra windows of lag).

### What the recorded replay proved about venue schemas

- **Per-market metadata caught the Nov 20 fee hike 7 h 44 m ahead of the documented time.**
  Polymarket International's fee-change page listed "Effective Nov 20, 2026 23:59 UTC", but Gamma
  switched both BTC 5m and BTC 15m at `16:15:00 UTC`. Daily docs checks alone would have traded
  nearly 8 hours under the wrong fee regime.
- **`tick` must be diffed on US and ignored on International.** In the recorded Intl data, Gamma's
  `orderPriceMinTickSize` flipped **216 times** on BTC 5m and **36 times** on BTC 15m (narrowing
  `0.01 -> 0.001` near 0/1 after resolution). Excluding `tick` on Intl yielded 0 false positives.
  On Polymarket US, `orderPriceMinTickSize` stayed fixed at `0.01` across all 7,338 windows, so
  diffing `tick` on US catches real tick changes with 0 false positives.
- **US descriptions embed per-window timestamps.** Every US window puts its own ET start/end time
  into `raw["description"]` (4,318 unique raw strings on BTC 5m). Hashing raw descriptions would
  trigger a false pause on every window. `normalize_us_description` replaces only the clock/date
  stamp (`5:15PM ET on Nov 21, 2026` -> `<WINDOW_TIME>`), collapsing all 7,338 US windows to 1
  template per product while preserving every settlement-rule term (index name, URL, `>=` tie
  rule, 60-print count, rounding decimals).
- **Dec 6 unscheduled halt did not trigger spurious rule pauses.** During the Dec 6 halt (from
  22:44:50 UTC), 14 BTC 5m and 4 BTC 15m windows recorded `price_to_beat = null`. Because
  per-window dynamic fields (`price_to_beat`, outcomes, timestamps, status) are excluded from the
  rule snapshot, `ProductMonitor` stayed clean; halts are handled by kill switch #5 and the
  missing-K quote gate rather than kill switch #4.
- **Critical blind spot confirmed on Polymarket US:** across all 4,318 BTC 5m, 1,440 BTC 15m, and
  1,357 ETH 15m windows spanning Nov 21 22:00 UTC to Dec 6 23:50 UTC, **no instrument metadata
  field changed** — `feeCoefficient` remained `0.11` (the app/web rate, not API Theta `0.0695`)
  throughout, including across the Nov 25 21:45 ET fee-page update (plan open question 13) and the
  Nov 21 70% API taker rebate. Instrument diffing alone cannot see fee-page or rebate changes on
  Polymarket US; daily page hashing (`DocPageMonitor`) and manual `config/live_us.toml` fee-program
  regime boundaries are required alongside it.

## 2. Historical and synthetic injected scenarios

All scenarios were executed offline through `replay_e10` and `DocPageMonitor`
(`tests/unit/test_metadata_monitor.py`):

| Scenario | Venue | Layer | Injected change | Caught | Lag (windows) | False positives |
|---|---|---|---|---|---:|---:|
| Intl Sep 4, 2026 taker-delay change | `intl` | `ProductMonitor` + `DocPageMonitor` | `taker_delay_ms` 50 -> 150 ms; changelog text diff | Yes | 0 | 0 |
| Intl Nov 20, 2026 fee hike (with tick noise) | `intl` | `ProductMonitor` | `fee_schedule` rate 0.01 -> 0.05, `fee_type` change | Yes | 0 | 0 |
| US tick size change | `us` | `ProductMonitor` | `tick` 0.01 -> 0.001 | Yes | 0 | 0 |
| US fee Theta & schedule change | `us` | `ProductMonitor` | `fee_coefficient` 0.11 -> 0.0695, then `fee_schedule` added | Yes (2/2) | 0 | 0 |
| US rules text wording change | `us` | `ProductMonitor` | `>=` -> `strictly greater than` & `60` -> `30 BRTI prices` | Yes | 0 | 0 |
| US cadence / duration change | `us` | `ProductMonitor` | `window_duration_s` 300 -> 600 s, `horizon` `5m` -> `10m` | Yes | 0 | 0 |
| US off-schedule maintenance notice | `us` | `DocPageMonitor` | New maintenance row on `polymarketexchange.com/notices.html` | Yes | n/a (daily) | 0 |
| Pause latch persistence & flicker test | `us` | `ProductMonitor` | Rule reverts to baseline before manual `approve()` | Stays paused | 0 | 0 |

Negative control: when an expected change is injected into `expected_changes` without any metadata
diff (simulating an unmonitored off-metadata change), `replay_e10` reports `passed = False` and
lists the missed window.

## 3. E10 Verdict and what remains before Phase 5

- **Offline E10 gate: PASS.** Every metadata-visible change (real and injected) latches
  `paused = True` on the exact first affected window (0 extra windows of lag, satisfying "must
  pause within one window"), stays latched even on baseline flicker until manual `approve()`, and
  produced 0 false positives across 19,115 recorded windows.
- **What remains for live operation (before Phase 5 sign-off):**
  1. **Wire `ProductMonitor` into `strategy/live/app.py`** so every new market instrument fetched
     before quoting runs through `observe()`, halts quoting on any diff (kill switch #4), and
     persists baseline + latch state (`to_dict` / `from_dict`) across restarts.
  2. **Deploy daily `DocPageMonitor.fetch_and_check` job** with persistent snapshots and phone
     alerts covering `docs.polymarket.us` (`fees`, `crypto_faq`, `crypto_schema`, `rate_limits`,
     `trading_hours`, `changelog`) and `polymarketexchange.com/notices.html`. Verify live fetch
     reliability for `notices.html` (which failed to load during the Dec 6 manual check) and alert
     on fetch errors rather than silently skipping.
  3. **Track off-metadata fee programs** — specifically the Dec 31, 2026 / Jan 1, 2027 end or
     extension of the 70% API taker rebate — via `DocPageMonitor` on the fees page plus manual
     regime boundaries in `config/live_us.toml`, and run a live kill-switch #4 drill before
     Phase 5.
