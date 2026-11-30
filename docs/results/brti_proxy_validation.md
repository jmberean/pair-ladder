# BRTI proxy validation

Plan rule (B4): the proxy's error at one second must have an sd of at most 0.5 bp. Otherwise there's no quoting in the last 120 s near 50c, or the project stops if that's where the edge is.

Reference: one-second BRTI prints from the public CF Benchmarks BRTI page (about one hour per pull). Proxy: `index/brti.py`, polled by REST once a second from the 7 constituent exchanges. Reproduce with `uv run pl record-brti` and then `uv run pl validate-brti`.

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

## Conclusions and next step

1. **The methodology implementation is good enough.** Without timing noise, the error is about 0.3 bp at 1 s and about 0.17 bp over 60 s.
2. **The binding problem is sampling time.** REST polls take 250 to 330 ms and land at uneven points in the second. Next: maintain each exchange's book from its public WebSocket feed and compute the proxy at fixed sub-second times, as CF Benchmarks does (every 200 ms from streaming books). Then re-run this validation, aiming for under 0.5 bp at 1 s in a normal-volatility hour.
3. For settlement, what matters is the error in the 60-print averages (K and the close). Those averages are about 0.17 bp off, and a constant bias cancels in close minus K. The B4 rule is about the 1 s nowcast used for late quoting, so it stays the test.
