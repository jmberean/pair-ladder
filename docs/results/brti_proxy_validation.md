# BRTI proxy validation

Plan rule (B4): the proxy's error at one second must have an sd of at most 0.5 bp. Otherwise there's no quoting in the last 120 s near 50c, or the project stops if that's where the edge is.

**Current status: PASS.** With streaming books (run 3), the 1 s error sd is 0.297 bp over a full hour.

Reference: one-second BRTI prints from the public CF Benchmarks BRTI page (about one hour per pull). Proxy: `index/brti.py`, fed either by REST polls once a second from the 7 constituent exchanges (runs 1 and 2: `uv run pl record-brti`) or by their WebSocket books on a 200 ms clock grid (run 3: `uv run pl stream-brti`). Score with `uv run pl validate-brti [--table brti_proxy_ws]`.

## Run 1: 2026-11-30, 3,543 matched seconds

| Offset | Bias | sd | p95 abs | p99 abs | max abs |
|---|---|---|---|---|---|
| -1 s (best) | +0.390 bp | **0.585 bp** | 1.34 bp | 2.12 bp | 4.97 bp |
| 0 s | +0.397 bp | 0.731 bp | 1.70 bp | 2.55 bp | 7.75 bp |

**Result: FAIL, narrowly (0.585 bp against a 0.5 bp limit).** The proxy best matches the BRTI print stamped one second before our request time.

### Where the error comes from

| Measure | Value | Reading |
|---|---|---|
| corr(error, next 1 s BRTI move) | +0.47 | Our books are sampled part-way between BRTI prints |
| corr(error, previous move) | -0.37 | Same |
| sd after removing the timing effect | 0.465 bp | Under the limit |
| sd in quiet seconds (both moves < 0.3 bp) | 0.356 bp | Under the limit |
| Bias in quiet seconds | +0.422 bp | A persistent offset, not timing |
| sd of 60 s moving-average error | 0.235 bp | A slow component that survives averaging |

Two separate problems:

1. **Timing noise.** REST polls take about 330 ms and land at uneven points in the second. Streaming books (exchange WebSockets), sampled at the top of each second, should remove most of it.
2. **A +0.4 bp offset.** To find it, we re-ran the calculation on the 59 book snapshots that matched a BRTI print, leaving out each exchange and swapping each interpretation:

| Variant | Bias (se 0.08) |
|---|---|
| Baseline | +0.43 bp |
| Without Bullish | **+0.13 bp** |
| Without Kraken | -0.80 bp |
| Without Coinbase | +1.30 bp |
| No size cap | +0.79 bp |
| Spacing fixed at 0.01, 0.1 or 1.0 BTC, or computed on the uncapped book | +0.43 bp (no change) |

The spacing interpretation doesn't matter. The size cap does, and our implementation of it fits better than no cap. Leaving out Bullish removes most of the offset.

**Cause found:** we were reading Bullish's **BTCUSDC** book. Bullish also lists **BTCUSD**, whose mid was 2.35 bp lower at the same moment. That's USDC's discount to the dollar (0.9997 to 0.9998 on Kraken). The methodology counts USDC 1:1 only where the exchange itself treats USDC as interchangeable with USD. The config now reads Bullish BTCUSD.

## Run 2: Bullish on BTCUSD, 2026-11-30, 2,608 matched seconds

The reference hour overlapped the last 902 seconds of run 1, so the two are scored separately, both at offset -1 s.

| | Run 1 tail (BTCUSDC) | Run 2 (BTCUSD) |
|---|---|---|
| Bias | +0.258 bp | **-0.109 bp** |
| sd | 0.539 bp | 0.666 bp |
| sd after removing the timing effect | 0.405 bp | 0.508 bp |
| Quiet seconds: sd / bias | 0.305 / +0.250 bp | **0.297 / -0.125 bp** |
| sd of 60 s moving-average error | 0.192 bp | **0.168 bp** |
| BRTI one-second move sd in the hour | 0.787 bp (run 1 hour) | 0.999 bp |

**Result: still FAIL on the raw 1 s sd (0.666 bp), but the cause is now isolated.**

- Switching to BTCUSD removed the offset: bias went from +0.39 to -0.11 bp, and the slow error fell.
- The calculation itself now matches BRTI closely. In quiet seconds the sd is 0.30 bp, with almost no bias.
- The raw sd rose because the market was 27% more volatile during run 2. Timing noise grows with volatility, so 1 s sd from REST polling depends on the hour being measured.

## Run 3: streaming WebSocket books, 2026-11-30, 3,595 matched seconds

Proxy recorded 22:01 to 23:12 UTC with `pl stream-brti --duration 3900`. The reference covers 22:11:35 to 23:11:29. All seven feeds stayed synced for the whole run, with zero resyncs, zero late ticks and zero calculation failures in 19,501 ticks. The slowest calculation took 133 ms, inside the 200 ms step.

| | Run 2 (REST, offset -1 s) | **Run 3 (streaming, offset 0 s)** |
|---|---|---|
| Bias | -0.109 bp | +0.099 bp |
| sd | 0.666 bp | **0.297 bp** |
| sd after removing the timing effect | 0.508 bp | 0.293 bp |
| Quiet seconds: sd / bias | 0.297 / -0.125 bp | 0.209 / +0.095 bp |
| sd of 60 s moving-average error | 0.168 bp | 0.113 bp |
| p99 / max abs error | | 1.146 / 3.618 bp |
| BRTI one-second move sd in the hour | 0.999 bp | 1.028 bp |

**Result: PASS. The sd of 0.297 bp is under the 0.5 bp B4 limit, in an hour slightly more volatile than run 2.**

- The best offset is now 0 s. The proxy's 200 ms grid lines up with BRTI's own calculation times, so the one-second shift that REST polling needed is gone. Neighbouring offsets score above 1 bp, which confirms the alignment.
- Timing noise is mostly gone. The correlation of error with the next move is +0.18, and removing it changes the sd only from 0.297 to 0.293 bp.
- What remains is a small positive bias (+0.10 bp) and slow error (0.11 bp over 60 s). Those come from inputs or from the methodology choices marked ASSUMPTION, not from timing. Possible sources are the shallow Crypto.com and LMAX books: even with the once-a-second REST top-up, Crypto.com reaches only 1.2% from the mid, and LMAX reaches 3.6%, against about 6% for the others and the same-price consolidation rule.

Two bugs found while scoring this run, both fixed with regression tests:

1. The tick clock added a float 0.2 s to itself, and after about half an hour the stamps drifted to ...001 ms. The second-by-second selection (`calc_ms % 1000 == 0`) then dropped every later second, so the first score used only 1,854 seconds (sd 0.266 bp). The clock now counts integer milliseconds, and `proxy_seconds` snaps stamps to the nearest 100 ms, so this recording scores in full.
2. Scanning the recorder's files failed when one file held an all-null column, from a feed that hadn't synced yet when the file was written. Live recorder tables are now scanned with relaxed schemas.

## Conclusions and next step

1. **B4 passes with streaming books:** 0.297 bp at 1 s and 0.113 bp over 60 s, against a 0.5 bp limit. One hour is one sample. Repeat the run in a high-volatility hour before relying on it, because timing and depth errors grow with volatility.
2. **REST polling isn't good enough for the 1 s nowcast.** It passes only in quiet hours. The live system should keep books from WebSocket feeds, as `index/ws_feeds.py` does.
3. For settlement, what matters is the error in the 60-print averages (K and the close). Those are about 0.11 bp off, and a constant bias cancels in close minus K.
4. Next: if the bias persists across runs, try deeper Crypto.com and LMAX books, then recheck the ASSUMPTION choices in `index/brti.py`. Rerun whenever the methodology or the constituent list changes version.
