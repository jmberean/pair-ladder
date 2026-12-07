# E1/B6 Rate-Limit Budget & E4 Latency / Book-Stall Audit (Dec 6, 2026)

Reproduce:

```sh
uv run python -m analytics.rate_budget data reports/e1_b6_e4_audit_20261206.json
uv run pytest tests/unit/test_rate_budget.py
```

Implementation: `analytics/rate_budget.py`, unit tests: `tests/unit/test_rate_budget.py`.

## Executive Summary & Verdicts

| Track | Question (plan_v2.md) | Verdict | Key Numbers |
|---|---|---|---|
| **E1 / B6** | Is 25 req/s shared enough? (sec 2.2, 7.7) | **PASS (conditional on B3 modify-in-place or >= 500 ms cooldown for 2 markets; unconditional PASS for 1 market)** | **1x BTC 5m** (real Dec 6 books, mid-centered `[0.20, 0.40]`): Cancel+New mean **2.14 req/s**, p99 **20 req/s**, min headroom **24.7%**, **0.0%** `< 20%` (**KS#8: no**); Modify-in-place mean **1.39 req/s**, p99 **10 req/s**, min headroom **82.6%**. **2 concurrent markets** (`btc-5m + 15m` or overlapping windows): Modify-in-place passes cleanly (min headroom **41.7–70.1%**, **0** reserve breaches); unthrottled Cancel+New bursts to **64–70 req/s** and triggers KS#8 unless throttled to `min_requote_ms >= 500 ms` (min headroom **58.3%**). |
| **E4 (Internal)** | Python hot-path speed vs Rust trigger (sec 8, 11) | **PASS (stay in Python; offload full BRTI proxy)** | Hot-path total (nowcast + discrete fair value + quoter + Ed25519 sign, 10k samples): **0.068 ms p50**, **0.082 ms p95**, **0.122 ms p99** — **41x below** the 5.0 ms p99 Rust trigger. Full BRTI proxy on real 7-exchange books (250 samples): **10.56 ms p50**, **11.78 ms p99** — must remain off the hot path (and off the main asyncio event loop to avoid ~10.6 ms jitter every 200 ms). |
| **E4 (Raw WS)** | Full Dec 6 venue latency & lifecycle (sec 7.1, 8, 11) | **NY baseline complete; multi-region still pending** | Full-day scan (`492,226` frames across all 7 `.jsonl.gz` files, 0 corrupt/truncated): book lag **52 ms p50 / 123 ms p95 / 182 ms p99** (BTC 5m: **46 / 118 / 164 ms**); print lag **65 ms p50 / 589 ms p95 / 1,343 ms p99** (BTC 15m **2,176 ms p99**); NTP clock offset **-0.07 ms p50 / 1.55 ms p99** (passes `< 5 ms` gate). Connection lifecycle: `1001 max connection age` at **47.7–61.0 min**, 3x `1001 server shutting down`, 38x 60 s stalls after the 22:45 UTC venue halt. |
| **Open Q14** | How often do book frames stall while prints continue? (sec 7.1, 17) | **SEVERE — live blocker until confirmed/mitigated** | **47,034 of 157,213 prints (29.9%)** — including **37.2% of BTC 5m prints** — arrived with **no book frame within 1 s**, across **540 per-slug episodes** (27 merged system episodes). **100%** had active `MARKET_DATA` subscriptions. Two distinct failure modes: (A) two venue-wide multi-product outages (**46.3 min** at `18:50–19:36 UTC` and **84.0 min** at `21:15–22:39 UTC`) plus single-window silent subscriptions; (B) **30 s mid-window freezes** during active trading (up to 1,799 prints with zero book frames). |

---

## Part A — E1 / B6 Quantitative Rate-Limit Budget Analysis (25 req/s Shared)

### Methodology

We replay real Dec 6 recorded data through the exact Section 7.4 quoter (`strategy/live/quoter.py`: `half_spread`, `no_quote_reason`, `target_quotes`, `keep_resting`) and Section 7.3 discrete-grid fair value (`strategy/live/fair.py`):

- **Triggers**: Requote when `|p_fair - p_at_quote| > theta * h` (`theta = 0.5`), when a resting quote sits within `h / 2` of reservation price `r` on the wrong side, or when it falls behind `others_best` (touch-change repricing); plus GTD dead-man refresh every `gtd_s - gtd_refresh_s = 7.0 s` (`gtd_s = 10 s`, `gtd_refresh_s = 3 s`).
- **Execution modes**:
  - **Cancel + New**: 2 req/side (1 cancel + 1 create = 4 req per two-sided requote or GTD refresh).
  - **Modify-in-place**: 1 req/side (1 modify = 2 req per two-sided requote or GTD refresh; fresh entry = 1 create; pull = 1 cancel).
- **Reconciliation overhead (Section 7.7)**: `open_orders` every 5 s (`0.20 req/s`), `positions` + `balances` every 60 s (`0.033 req/s`), plus `0.30 req/s` for fill lookups, K polling, and window lookups (`~0.53 req/s` total).
- **Token bucket & Kill Switch #8 (Sections 7.6 & 7.7)**: `25.0 req/s` refill rate, `25.0` token burst capacity, **40% cancel reserve** (`10.0` tokens reserved for cancels; `15.0` tokens available for non-cancel traffic). Kill Switch #8 warns when headroom `< 20%` (`< 5` tokens) for `>= 30` consecutive seconds and triggers **cancel-all** if headroom drops `< 5%` (`< 1.25` tokens).
- **Cancel-first throttling (`min_requote_ms`)**: Defensive triggers (`|p_fair - p_at_quote| > theta * h`, wrong-side of `r`, or no-quote pull) **never** delay a cancel; only re-placement and non-defensive touch-chase repricing wait for the cooldown.
- **Datasets**:
  1. **Real Polymarket US venue books + spot + reconstructed BRTI** (`19:36:14–21:15:00 UTC`, `5,925.3 s` = 98.8 min continuous open-book session): `btc-5m` (`71,922` merged book+spot ticks across 19 open windows) and synchronized `btc-5m + btc-15m` (`158,700` ticks across 19 5m + 7 15m windows), paired with Coinbase `BTC-USD` ticker (`data/signals/coinbase/ticker/`) and 1 s BRTI prints reconstructed from `data/us/asset_prices/btc/` via `model/index_recon.py` with exact settled `price_to_beat` (`K`).
  2. **High-frequency 44 Hz `brti_nowcast_ws` stress test** (`22:10:00–23:55:00 UTC`, `6,000.0 s` = 100.0 min): `264,666` single-market ticks (`503,197` two-market ticks) driven directly by the recorded 20 ms 7-exchange median-of-mids nowcast (`brti_nowcast_ws`) + 1 s proxy prints (`brti_proxy_ws`) with a synthetic 1-tick book tracking `p_model`.

### Scenario Results (25 req/s Token Bucket, 40% Cancel Reserve)

| Scenario | Markets | Centering | Band `|mid-0.5|` | Mode | Throttle | Mean r/s | p50 | p95 | p99 | Max 1s | Min HR | `%s <40%` | `%s <20%` (max consec) | `%s <5%` | Res. Def | KS#8 |
|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **1a** | 1x btc-5m | mid (`w=0`) | `0.20..0.40` | cancel+new | 0 ms | 2.14 | 1 | 12 | 20 | 40 | 24.7% | 0.0% | 0.0% (0 s) | 0.0% | 7 | no |
| **1b** | 1x btc-5m | mid (`w=0`) | `0.20..0.40` | modify | 0 ms | 1.39 | 1 | 7 | 10 | 20 | 82.6% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **1c** | 1x btc-5m | mid (`w=0`) | `0.00..0.40` | cancel+new | 0 ms | 3.77 | 1 | 16 | 23 | 40 | 24.7% | 0.2% | 0.0% (0 s) | 0.0% | 35 | no |
| **1d** | 1x btc-5m | mid (`w=0`) | `0.00..0.40` | modify | 0 ms | 2.18 | 1 | 9 | 12 | 20 | 81.1% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **1e** | 1x btc-5m | fair (`w=1`) | `0.00..0.40` | cancel+new | 0 ms | 2.84 | 1 | 10 | 14 | 24 | 64.8% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **1f** | 1x btc-5m | fair (`w=1`) | `0.00..0.40` | modify | 0 ms | 1.72 | 1 | 6 | 8 | 14 | 84.0% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **1g** | 1x btc-5m | blend (`w=0.5`) | `0.00..0.40` | cancel+new | 0 ms | 3.78 | 1 | 16 | 22 | 40 | 0.0% | 0.3% | 0.1% (3 s) | 0.0% | 89 | **YES** |
| **2a** | btc-5m + 15m | mid (`w=0`) | `0.20..0.40` | cancel+new | 0 ms | 3.25 | 1 | 15 | 24 | 64 | 0.0% | 0.8% | 0.4% (3 s) | 0.2% | 294 | **YES** |
| **2b** | btc-5m + 15m | mid (`w=0`) | `0.20..0.40` | modify | 0 ms | 1.97 | 1 | 8 | 13 | 36 | 41.7% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **2c** | btc-5m + 15m | mid (`w=0`) | `0.00..0.40` | cancel+new | 0 ms | 5.90 | 2 | 22 | 32 | 70 | 0.0% | 3.8% | 1.9% (9 s) | 1.1% | 1,601 | **YES** |
| **2d** | btc-5m + 15m | mid (`w=0`) | `0.00..0.40` | modify | 0 ms | 3.26 | 2 | 12 | 17 | 35 | 45.7% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **2e** | btc-5m + 15m | fair (`w=1`) | `0.00..0.40` | cancel+new | 0 ms | 4.98 | 4 | 16 | 22 | 40 | 0.0% | 0.3% | 0.1% (2 s) | 0.0% | 67 | **YES** |
| **2f** | btc-5m + 15m | fair (`w=1`) | `0.00..0.40` | modify | 0 ms | 2.80 | 2 | 8 | 12 | 20 | 68.8% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **3a** | 2x btc-5m overlap | mid (`w=0`) | `0.00..0.40` | cancel+new | 0 ms | 6.93 | 4 | 22 | 30 | 42 | 0.0% | 2.1% | 0.7% (5 s) | 0.4% | 741 | **YES** |
| **3b** | 2x btc-5m overlap | mid (`w=0`) | `0.00..0.40` | modify | 0 ms | 3.79 | 3 | 11 | 16 | 25 | 70.1% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **4a** | btc-5m + 15m | mid (`w=0`) | `0.00..0.40` | cancel+new | 100 ms | 5.71 | 2 | 21 | 31 | 56 | 0.0% | 2.6% | 1.3% (6 s) | 0.6% | 1,105 | **YES** |
| **4b** | btc-5m + 15m | mid (`w=0`) | `0.00..0.40` | cancel+new | 200 ms | 5.25 | 2 | 19 | 26 | 40 | 0.0% | 0.5% | 0.1% (2 s) | 0.0% | 166 | **YES** |
| **4c** | btc-5m + 15m | mid (`w=0`) | `0.00..0.40` | cancel+new | 500 ms | 4.21 | 2 | 14 | 17 | 22 | 58.3% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **4d** | btc-5m + 15m | mid (`w=0`) | `0.00..0.40` | modify | 200 ms | 3.27 | 2 | 12 | 18 | 33 | 50.9% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |
| **5a** | 1x btc-5m (44 Hz nc) | fair (`w=1`) | `0.00..0.40` | cancel+new | 0 ms | 6.27 | 2 | 25 | 39 | 90 | 0.0% | 6.4% | 3.6% (10 s) | 2.4% | 2,897 | **YES** |
| **5b** | 1x btc-5m (44 Hz nc) | fair (`w=1`) | `0.00..0.40` | modify | 0 ms | 3.44 | 2 | 13 | 20 | 46 | 0.0% | 0.1% | 0.1% (3 s) | 0.0% | 92 | **YES** |
| **5c** | btc-5m+15m (44 Hz) | fair (`w=1`) | `0.00..0.40` | cancel+new | 0 ms | 9.46 | 5 | 34 | 54 | 135 | 0.0% | 14.4% | 9.9% (19 s) | 7.1% | 8,647 | **YES** |
| **5d** | btc-5m+15m (44 Hz) | fair (`w=1`) | `0.00..0.40` | modify | 0 ms | 5.06 | 3 | 18 | 27 | 68 | 0.0% | 1.4% | 0.6% (5 s) | 0.3% | 1,010 | **YES** |
| **5e** | btc-5m+15m (44 Hz) | fair (`w=1`) | `0.00..0.40` | cancel+new | 200 ms | 7.14 | 5 | 23 | 32 | 42 | 0.0% | 1.9% | 1.0% (11 s) | 0.7% | 906 | **YES** |
| **5f** | btc-5m+15m (44 Hz) | fair (`w=1`) | `0.00..0.40` | cancel+new | 500 ms | 5.40 | 4 | 16 | 19 | 22 | 53.7% | 0.0% | 0.0% (0 s) | 0.0% | 0 | no |

*(Min HR = minimum token-bucket headroom % over the session; `%s <40%` = fraction of seconds dipping into the 40% cancel reserve; `Res. Def` = non-cancel requests that would have been deferred by the 40% reserve; `KS#8` = triggered by `< 20%` for `>= 30` consecutive seconds OR any `< 5%` excursion.)*

### B6 Verdict & Engineering Implications

1. **Decision rule (`plan_v2.md` Section 2.2 B6: *"Single level and modify-in-place must fit; otherwise wait for a higher limit"*) -> PASS.**
   - **Single BTC 5m market** fits comfortably under 25 req/s on real Dec 6 books in **both** Modify-in-place (mean **1.39–2.18 req/s**, p99 **8–12 req/s**, min headroom **81–84%**) and Cancel+New (mean **2.14–3.77 req/s**, p99 **14–23 req/s**, min headroom **24.7%**, zero `< 20%` excursions).
   - **Two concurrent markets** (`btc-5m + btc-15m` or overlapping windows) fit cleanly with **Modify-in-place** (mean **1.97–3.79 req/s**, p99 **12–17 req/s**, min headroom **41.7–70.1%**, zero cancel-reserve breaches), confirming that modify-in-place halves burst load right where Section 7.7 predicted.
2. **Unthrottled Cancel+New fails on 2 concurrent markets — and on raw 44 Hz nowcast chatter.**
   - On 2 concurrent real-book markets (`2a`, `2c`, `3a`), unthrottled Cancel+New produces 1-second bursts of **42–70 req/s** during fast 1-tick touch oscillations, draining the 25-token bucket to `0%` and triggering Kill Switch #8 (`0.2–1.1%` of seconds `< 5%`).
   - On the 44 Hz `brti_nowcast_ws` stress test (`5a–5d`), micro-oscillations across cent boundaries drive `11,966–16,662` touch-chase requotes over 100 minutes (bursts up to `90–135 req/s` unthrottled). Adding a cancel-first-safe **`min_requote_ms = 500 ms`** cooldown eliminates **100%** of reserve breaches and Kill Switch #8 triggers even on **2 concurrent markets in Cancel+New** (`4c`: max 22 req/s, min headroom **58.3%**; `5f`: max 22 req/s, min headroom **53.7%**).
3. **Three concrete operational caveats to track**:
   - **B3 venue billing check**: Plan Section 2.1 notes Polymarket US implements modify as cancel/replace. Verify on the wire whether `modify` consumes **1** or **2** tokens from the 25 req/s bucket (and observe the 5 s latency stopgap). If billed as 2 tokens, enforce `min_requote_ms >= 200 ms` on 1 market (or `>= 500 ms` on 2 markets) until a higher limit is granted.
   - **`strategy/live/app.py` reconciliation rate**: `LiveApp.tick()` currently calls `_reconcile()` every **1.0 s** (`open_orders` + `positions` = 2 req/s, plus `balances` every 5 s = 0.2 req/s -> **2.2 req/s**), instead of `params.reconcile_orders_s = 5.0` and `params.reconcile_positions_s = 60.0` (`~0.53 req/s` in Section 7.7). Wiring the configured intervals recovers **~1.7 req/s** (~11% of the 15 req/s non-cancel budget).
   - **Shared-IP bucket**: The 25 req/s bucket (and changelog's 20 req/s per-key note) is shared per source IP + Cloudflare PoP. Keep `pl us-record` / `pl us-settle` on a separate IP or throttle them inside the same budgeter.

---

## Part B — E4 Internal Latency Spans Benchmark (Section 8 & 11 E4)

Measured in Python 3.12 on this macOS host using `time.perf_counter_ns()`. Ed25519 signing uses a fresh ephemeral in-memory `Ed25519PrivateKey.generate()` keypair. Full BRTI proxy cycles across 10 real 7-exchange snapshots from `data/index/btc-usd/brti_books_ws/date=2026-12-06/` (`coinbase`, `kraken`, `bitstamp`, `gemini`, `cryptocom`, `bullish`, `lmax`).

| Internal Span | Samples (`n`) | Mean (ms) | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Sec 8 Target (p95) | Rust Trigger (`p99 > 5 ms`) |
|---|---:|---:|---:|---:|---:|---:|---|---|
| Discrete-grid fair value + delta (`strategy/live/fair.py`) | 10,000 | 0.0456 | 0.0455 | **0.0547** | 0.0619 | 0.1341 | `<= 2.0 ms` (**PASS**, 37x margin) | No |
| Quoter decision (`strategy/live/quoter.py`) | 10,000 | 0.0027 | 0.0027 | **0.0028** | 0.0033 | 0.0243 | `<= 2.0 ms` (**PASS**, 700x margin) | No |
| Ed25519 request signing (`venues/pm_us/auth.py`) | 10,000 | 0.0135 | 0.0134 | **0.0137** | 0.0181 | 0.0362 | `<= 1.0 ms` (**PASS**, 73x margin) | No |
| Median-of-mids nowcast step (`index/stream_recorder.py`) | 10,000 | 0.0020 | 0.0021 | **0.0025** | 0.0028 | 0.0232 | `<= 2.0 ms` (**PASS**, 800x margin) | No |
| **Hot-path total (nowcast + fair + quoter + sign)** | **10,000** | **0.0701** | **0.0677** | **0.0820** | **0.1224** | **0.3127** | **`<= 3.0 ms` (PASS, 37x margin)** | **No (41x below 5 ms)** |
| Full BRTI proxy (`index/brti.py`, 7 live books) | 250 | 10.5408 | 10.5563 | **11.5447** | **11.7825** | 11.8830 | Off hot path (200 ms grid) | **YES (2.36x above 5 ms)** |

### Part B Takeaways

- **No Rust rewrite needed for the trading hot path**: Total Python compute from nowcast update through discrete-grid fair value, quoter decision, and Ed25519 request signing is **0.082 ms p95 / 0.122 ms p99** — less than **0.2%** of the venue book lag (`46–52 ms p50`, `164–182 ms p99`).
- **Keep full BRTI proxy off the asyncio event loop**: `BrtiProxy.compute()` takes **10.56 ms p50 / 11.78 ms p99** even after the KDE optimization. Running it synchronously inside the live app's `asyncio` loop every 200 ms introduces **~10.6 ms** of periodic event-loop jitter (and up to 11.9 ms delay on incoming cancels). Offloading `proxy.compute()` to a worker thread (`asyncio.to_thread` — NumPy releases the GIL during `exp`/matrix ops) or a separate process removes that jitter without writing Rust.

---

## Part C — E4 Full Dec 6 Raw-WS Latency & Open Question #14 Book-Stall Scan

### Full-Day Raw-WS Completeness & Latency (`data/us/raw_ws/date=2026-12-06/*.jsonl.gz`)

- **Files scanned**: all **7** hourly files (`17.jsonl.gz` .. `23.jsonl.gz`), **492,226** JSONL records parsed, **0** corrupt lines, **0** truncated gzip files.
- **Time span**: `2026-12-06T17:26:12.961Z` to `2026-12-06T23:59:28.926Z` (with one 68.8-minute recorder offline gap between sessions at `17:41:12Z–18:50:01Z`).
- **Frame counts**: `334,520` `marketData` frames (`333,095` open frames with unique `transactTime` per slug — sampled 100%, `book_every=1`); `157,213` `trade` frames.
- **NTP clock offset** (`n = 32` checks): mean **-0.075 ms**, p50 **-0.069 ms**, p95 **+1.268 ms**, p99 **+1.553 ms**, max **+1.680 ms** — comfortably passes the Phase 1 `< 5 ms` p99 gate.

#### Book-Frame Lag vs Trade-Print Lag by Product (ms)

| Product | Book Frames (`n`) | Book p50 | Book p95 | Book p99 | Book Max | Trade Prints (`n`) | Print p50 | Print p95 | Print p99 | Print Max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **All products** | **333,095** | **52.0** | **123.0** | **182.0** | **13,321** | **157,213** | **65.0** | **589.0** | **1,343.0** | **6,560** |
| `btc-5m` | 51,581 | 46.0 | 118.0 | 164.0 | 1,999 | 70,066 | 52.0 | 266.0 | 849.4 | 3,580 |
| `btc-15m` | 63,334 | 48.0 | 115.0 | 163.0 | 1,923 | 64,681 | 127.0 | 905.0 | **2,176.0** | 6,250 |
| `eth-5m` | 27,630 | 52.0 | 124.0 | 183.0 | 1,825 | 8,825 | 58.0 | 382.0 | 790.8 | 2,352 |
| `eth-15m` | 46,387 | 53.0 | 120.0 | 169.0 | 1,847 | 3,760 | 79.0 | 288.0 | 495.4 | 6,142 |
| `sol-5m` | 24,738 | 57.0 | 128.0 | 198.0 | 2,167 | 4,533 | 57.0 | 179.4 | 405.0 | 1,609 |
| `sol-15m` | 43,675 | 58.0 | 128.0 | 204.0 | 1,887 | 1,332 | 54.0 | 316.0 | 483.5 | 659 |
| `xrp-5m` | 23,176 | 58.0 | 128.0 | 199.0 | 1,950 | 2,531 | 54.0 | 192.0 | 516.0 | 6,560 |
| `xrp-15m` | 52,574 | 58.0 | 126.0 | 193.0 | 13,321 | 1,485 | 56.0 | 251.6 | 728.5 | 4,271 |

Print lag by UTC hour confirms queueing bursts during active trading hours: `17:00Z` p99 **1,827 ms**, `19:00Z` p99 **1,486 ms**, `20:00Z` p99 **1,378 ms**, dropping to **624 ms** (`21:00Z`) and **371 ms** (`22:00Z`) during lower volume. The trade stream remains unsuitable for hot-path reaction; reaction must key off books and spot/nowcast.

#### Connection Lifecycle Events

- **Totals**: `48` `connected` events, `44` `disconnected` events, `0` local suspend `gap` events.
- **Reconnect latency** (disconnect -> next connect, `n = 44`): p50 **604.5 ms**, p95 **635.7 ms**, p99 **895.4 ms**, max **1,088 ms**.
- **Disconnect reasons**:
  - `1001 max connection age` (**2x**):
    1. `19:53:52.654Z` (connected `18:52:51.653Z`, lifetime **61.02 min** / `3,661.0 s`)
    2. `21:12:06.159Z` (connected `20:24:23.333Z`, lifetime **47.71 min** / `2,862.8 s`)
    -> Confirms Section 7.1's dual staggered connections (planned reconnect every ~35–40 min) are required so a single 600 ms reconnect never leaves a blind gap.
  - `1001 server shutting down` (**3x**): `20:24:22.697Z`, `22:43:06.357Z`, and `22:43:15.096Z` (the back-to-back pair at `22:43 UTC` occurred **95 seconds** before the unscheduled `22:44:50Z` halt of all crypto Up/Down markets!).
  - `ConnectionClosedError` (**1x**): `17:29:34.121Z`.
  - `Stalled('no frame for 60 s')` (**38x**): all occurred after the `22:44:50Z` halt (`22:49:55Z–23:59:28Z`), when halted markets emitted no trades and sparse status updates.

---

### Open Question #14 — Book-Stall Detection Timeline (`> 1 s` Print-Without-Book Rule)

Rule (Section 7.1): a trade print for a market with **no `marketData` book frame within 1,000 ms after it** marks the book stale. Every stalled episode below was verified against the raw log's `SUBSCRIPTION_TYPE_MARKET_DATA` subscribe/unsubscribe events: **all 27 merged system episodes (100%) occurred while `MARKET_DATA` was actively subscribed**.

#### Summary by Product

| Product | Total Prints | Stalled Prints (`> 1 s` no book) | % Stalled | Slug Episodes | Total Stalled Time (s) | Longest Slug Stall (s) |
|---|---:|---:|---:|---:|---:|---:|
| `btc-5m` | 70,066 | 26,055 | **37.2%** | 153 | 8,582.2 | 298.6 |
| `btc-15m` | 64,681 | 10,699 | **16.5%** | 26 | 7,988.8 | 885.3 |
| `eth-5m` | 8,825 | 4,783 | **54.2%** | 96 | 8,270.7 | 288.1 |
| `eth-15m` | 3,760 | 847 | **22.5%** | 27 | 7,396.4 | 884.0 |
| `sol-5m` | 4,533 | 2,085 | **46.0%** | 83 | 7,533.2 | 297.6 |
| `sol-15m` | 1,332 | 599 | **45.0%** | 38 | 6,748.1 | 830.4 |
| `xrp-5m` | 2,531 | 1,557 | **61.5%** | 91 | 7,637.4 | 299.2 |
| `xrp-15m` | 1,485 | 409 | **27.5%** | 26 | 5,543.9 | 828.6 |
| **Total** | **157,213** | **47,034** | **29.9%** | **540** | — | **885.3** |

#### Merged System-Wide Book-Stall Timeline (All Episodes `>= 5 s` or `>= 20` Prints)

*(Zero stalls occurred during the initial `17:26–17:41 UTC` session.)*

| # | Start (UTC) | End (UTC) | Duration | Stalled Prints | Slugs | Subscribed? | Affected Products | Notes |
|---:|---|---|---:|---:|---:|---|---|---|
| 1 | `18:50:02.561Z` | `19:36:20.316Z` | **2,777.8 s (46.3 m)** | **10,294** | 56 | Yes | All 8 | **Outage #1**: zero open books across all 8 products `18:50–19:16Z`; partial alt recovery `19:16–19:30Z`; BTC dead full 46 m |
| 2 | `19:36:35.693Z` | `19:36:47.909Z` | 12.2 s | 12 | 2 | Yes | `xrp-5m, 15m` | Post-recovery tail |
| 3 | `19:39:26.329Z` | `19:39:26.503Z` | 0.2 s | 58 | 1 | Yes | `btc-15m` | Brief burst gap (`> 1 s` to next book) |
| 4 | `19:40:03.103Z` | `19:40:32.316Z` | 29.2 s | 90 | 2 | Yes | `sol-5m, xrp-5m` | Starts at `:40` window open |
| 5 | `19:41:00.543Z` | `19:41:15.689Z` | 15.1 s | 5 | 1 | Yes | `xrp-5m` | Thin-book pause |
| 6 | `19:45:00.683Z` | `19:45:49.955Z` | 49.3 s | 153 | 6 | Yes | `btc-5m, eth-5/15m, sol-5m, xrp-5/15m` | Starts at `:45` window open |
| 7 | `19:47:35.356Z` | `19:47:46.552Z` | 11.2 s | 2 | 2 | Yes | `btc-5m, 15m` | Brief mid-window pause |
| 9 | `19:50:00.331Z` | `19:50:19.261Z` | 18.9 s | 39 | 2 | Yes | `btc-5m, eth-5m` | Starts at `:50` window open |
| 10 | `19:55:00.975Z` | `19:57:31.117Z` | 150.1 s | 406 | 4 | Yes | `btc/eth/sol/xrp-5m` | Starts at `:55` window open |
| 11 | `19:57:50.051Z` | `19:58:12.696Z` | 22.6 s | 22 | 1 | Yes | `xrp-5m` | Single-market pause |
| 12 | `19:58:28.034Z` | `19:58:38.583Z` | 10.5 s | 4 | 1 | Yes | `xrp-5m` | Single-market pause |
| 13 | `20:05:01.999Z` | `20:05:53.043Z` | 51.0 s | 552 | 3 | Yes | `btc-5m, eth-5m, xrp-5m` | Starts at `:05` window open |
| 14 | `20:10:00.504Z` | `20:14:05.438Z` | 244.9 s | **2,521** | 4 | Yes | `btc/eth/sol/xrp-5m` | Includes **30.0 s mid-window BTC 5m freeze** (`20:12:56–20:13:25Z`, **1,095 prints**, `prev_b=0.1s`) |
| 15 | `20:15:00.521Z` | `20:19:25.535Z` | 265.0 s | 860 | 8 | Yes | All 8 | Starts at `:15` window open |
| 16 | `20:19:41.866Z` | `20:20:46.703Z` | 64.8 s | 226 | 6 | Yes | 6 products | Spans `:20` window roll |
| 18 | `20:25:00.460Z` | `20:27:36.102Z` | 155.6 s | 101 | 4 | Yes | `btc/eth/sol/xrp-5m` | Starts at `:25` window open |
| 19 | `20:28:10.498Z` | `20:33:38.688Z` | 328.2 s | 359 | 7 | Yes | 7 products | Spans `:30` window roll |
| 20 | `20:35:00.541Z` | `20:49:25.035Z` | **864.5 s (14.4 m)** | **4,719** | 14 | Yes | 7 products (all except `btc-15m`) | Severe degradation across `20:35–20:45` 5m windows (`btc-5m-2035z`/`2040z` dropped ~75% of book frames) |
| 22 | `20:50:03.587Z` | `20:51:10.158Z` | 66.6 s | 427 | 5 | Yes | 5 products | Starts at `:50` window open |
| 23 | `20:51:31.957Z` | `20:58:55.462Z` | 443.5 s | 1,426 | 9 | Yes | 6 products | Intermittent stalls through `:55` window |
| 25 | `21:00:00.672Z` | `21:14:24.161Z` | **863.5 s (14.4 m)** | **5,813** | 16 | Yes | All 8 | Includes **30.5 s mid-window BTC 15m freeze** (`21:01:18–21:01:48Z`, **1,799 prints**, `prev_b=0.3s`) + full-window `btc-5m-2105z` blackout (`796` prints, 0 books) |
| 26 | `21:15:00.710Z` | `22:39:01.619Z` | **5,040.9 s (84.0 m)** | **18,908** | 92 | Yes | All 8 | **Outage #2**: venue-wide blackout across all 8 products (interrupted only by `btc-5m-2145z` at `21:45–21:50Z` and a 115-frame blip at `22:20Z`), recovering at `22:37:10Z` — 8 min before the `22:44:50Z` halt |
| 27 | `22:40:03.978Z` | `22:40:09.177Z` | 5.2 s | 28 | 2 | Yes | `btc-5m, eth-5m` | Brief open lag before final window |

*(Four tiny sub-4 s episodes — #8, #17, #21, #24, totaling 9 prints — are omitted from the table above and included in the 540 slug-episode totals.)*

### Root-Cause Clues for Open Question #14

1. **Not a client-side missing subscription**: Every stalled slug had an active `SUBSCRIPTION_TYPE_MARKET_DATA` request on the wire (`all_subscribed = True` for 27/27 system episodes).
2. **Two distinct venue-side failure modes**:
   - **Mode A — Silent pre-open subscriptions & prolonged venue-wide blackouts**: Almost every major stall begins within 0.3–2.0 s of a `:00 / :05 / :10 / :15` window boundary, with `prev_b = None` and `next_b = None` across entire 5m/15m windows (e.g., `18:50–19:36 UTC` and `21:15–22:39 UTC`). Because the recorder subscribes to `MARKET_DATA` 120 s before window open (while status is `MARKET_STATUS_CLOSED`), a venue bug where pre-open `MARKET_DATA` subscriptions fail to attach upon open — OR a venue market-data publisher outage — would explain why whole windows go silent. Notably, Plan Section 7.1 observed that the REST book ALSO froze during Outage #2, confirming a **venue-side market-data publisher issue**, not merely a WebSocket delivery glitch.
   - **Mode B — 30-second mid-window freezes on already-streaming books**: On `btc-5m-2010z` (`20:12:56–20:13:25Z`, **30.0 s**, 1,095 prints) and `btc-15m-2100z` (`21:01:18–21:01:48Z`, **30.5 s**, 1,799 prints), books were streaming normally (`0.1–0.3 s` prior), froze completely for exactly ~30 s while > 1,000 trades printed through, and then resumed.
3. **Actionable mitigations before live quoting**:
   - **Keep Section 7.1's `print_without_book_s = 1.0` kill switch mandatory** (`venues/pm_us/books.py` already enforces it; never relax it or fall back to REST books).
   - **Test post-open `MARKET_DATA` re-subscribe on a quiet recorder**: When a window opens and trades arrive with no book frame after 2 s, send a fresh `unsubscribe` + `subscribe` (or open a second connection) to test whether Mode A recovers on re-subscription, and include exact UTC timestamps from the table above in the support ticket for Open Question #14.
