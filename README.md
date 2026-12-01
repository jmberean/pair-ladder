# Pair Ladder

[![ci](https://github.com/jmberean/pair-ladder/actions/workflows/ci.yml/badge.svg)](https://github.com/jmberean/pair-ladder/actions/workflows/ci.yml)

Research pipeline for a possible maker-only quoting strategy on Polymarket US Bitcoin Up/Down markets.

**Status: research, plus a $10 plumbing test.** The strategy itself waits on the research gates in [`docs/plan_v2.md`](docs/plan_v2.md). The one exception is a capped live test on Polymarket US that proves the order path end to end; its worst-case loss is limited to $10 ([`docs/mvp_live_us.md`](docs/mvp_live_us.md)). Nothing here is investment advice.

## What it does

The plan ([`docs/plan_v2.md`](docs/plan_v2.md)) asks one question before any trading code gets written: do passive quotes at the touch earn more spread than they lose to adverse selection? The evidence behind the plan is in [`docs/Pair Ladder v2 Adversarial Review.md`](docs/Pair%20Ladder%20v2%20Adversarial%20Review.md). This repo builds the tools to answer that question from public data.

| Module | Purpose |
|---|---|
| `venues/pm_intl_ro/` | Read-only client for Polymarket International public data: Gamma market metadata, CLOB order books, Data API v2 trades. No keys. Adaptive rate limit with throttling counters. |
| `recorder/` | Idempotent Parquet backfill of resolved windows (one UTC day at a time), and a 1 s live book recorder. |
| `metadata/` | Rule-regime keys and market-to-market diffs. Statistics are never pooled across regimes. |
| `census/` | Maker census: maker P&L per contract by time in window, distance from 50c and hour, with window-clustered confidence intervals, the E2/E8 decision readouts and a maker-wallet split. |
| `model/` | Exact fair value of Up on the venue's discrete sampling grid (plan section 7.3), plus continuous-averaging formulas as checks. |
| `index/` | BRTI proxy: the CME CF Real Time Index methodology (v17.0) applied to the public order books of the 7 constituent exchanges, with a recorder and validation against published BRTI. |
| `venues/pm_us/` | Polymarket US client for the $10 MVP: Ed25519 request signing, keys from the macOS Keychain, orders mapped from Up terms, private WebSocket, lifecycle probes. |
| `risk/guard.py` | Pre-trade guard: worst-case loss budget, size, position and open-order caps, kill file. |
| `strategy/mvp_maker.py` | Join-the-touch maker that exercises the plumbing; no fair value. |
| `ledger/fees.py` | Taker fees from market metadata; Polymarket US cent rounding (banker's). |
| `analytics/power.py` | Window counts needed to detect a given edge. |

## Setup

Requires [uv](https://docs.astral.sh/uv/). Python 3.12 and pinned dependencies are installed by:

```sh
uv sync
uv run pytest          # tests
uv run ruff check .    # lint
```

## Commands

All parameters live in `config/research.toml`. Data is written under `data/` (not committed).

```sh
# Backfill resolved BTC 5m windows (markets, taker trades, all trades) into Parquet
uv run pl backfill --product btc-5m --start 2026-11-29T16:25 --end 2026-11-30T16:25 -v

# Maker census for a range, per rule regime; optional JSON dump
uv run pl census --product btc-5m --start 2026-11-29T16:25 --end 2026-11-30T16:25 --json reports/census.json

# Windows missing from the store
uv run pl coverage --product btc-5m --start 2026-11-01T00:00 --end 2026-12-01T00:00

# Live 1 s snapshots of every active market's book
uv run pl record-books --product btc-5m --duration 3600

# BRTI proxy from the constituent exchanges, then compare with published BRTI
uv run pl record-brti --duration 3900          # REST polling
uv run pl stream-brti --duration 3900          # WebSocket books, 200 ms grid
uv run pl validate-brti --table brti_proxy_ws

# Polymarket US $10 MVP (docs/mvp_live_us.md); key in macOS Keychain
uv run pl us-check --public                    # market data only, no key
uv run pl us-probe --live                      # post-only lifecycle probes
uv run pl us-maker --live --duration 900
```

## Checks against known numbers

- **Census:** on the review's day (BTC 5m windows starting 2026-11-29 16:25 to 2026-11-30 16:20 UTC), the pipeline reproduces the review exactly. That's 288 windows, 141 Up wins, 430,792 taker fills, $6.56M taker notional and +$57,314 maker gross P&L (+0.43c per share), with every time-bucket and moneyness-bucket edge matching. Maker P&L computed from maker records equals minus taker P&L to the cent.
- **Fair value:** `tests/unit/test_model_review_numbers.py` reproduces the review's formula audit, covering variance and delta tables, discrete vs continuous averaging ratios, fees and power.

## Data sources and caveats

- **Polymarket International data is research context only.** It covers a different venue, oracle (Chainlink) and fee schedule from Polymarket US. The decision gates run on Polymarket US data.
- **Maker records:** Data API v2 `taker_only=false` has no maker/taker flag. Maker records are all records minus taker records, matched as a multiset on transaction hash, wallet, token, side, size and price.
- **Tick is not a rule on the international venue.** Gamma's `orderPriceMinTickSize` narrows to 0.001 near 0 or 1, so after resolution it reflects the final price.
- **BRTI proxy:** built from public order books per the CME CF Real Time Indices Methodology Guide v17.0 (21 Sep 2026) and Constituent Exchanges List v13.7 (24 Aug 2026). Where the document leaves a detail open, the code marks the choice `ASSUMPTION` in `index/brti.py`. Validation uses the roughly one hour of one-second prints on the public CF Benchmarks BRTI page. That page is not a licensed data feed: nothing live may depend on it, and it should be fetched rarely. BRTI is a trademark of its owners; this project is not affiliated with CF Benchmarks, CME Group or Polymarket.

## Layout

```
config/      parameters per environment (research.toml)
venues/      pm_intl_ro/ read-only international collectors
recorder/    Parquet store, backfill, live book recorder
metadata/    rule regimes and diffs
census/      maker census and statistics
model/       discrete-grid fair value, continuous checks
index/       BRTI proxy, exchange parsers, recorder, validation
ledger/      fees
analytics/   power calculations
tests/       unit tests and fixtures
docs/        plan and adversarial review
cli.py       `pl` entry point
```

See [`CLAUDE.md`](CLAUDE.md) for the design rules that span modules.

## License

[MIT](LICENSE)
