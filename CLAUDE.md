# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

MVP1 (research pipeline on read-only international data) is built: `venues/pm_intl_ro/` client (adaptive rate limit, 429 counters), `recorder/` Parquet backfill and live book recorder, `metadata/regime.py`, `census/` maker census, `model/` discrete-grid fair value with continuous checks, `ledger/fees.py`, `analytics/power.py`. Tests in `tests/unit/test_model_review_numbers.py` reproduce the review's F-numbers. Nothing that trades exists, and none should until the plan's gates pass.

Commands (uv, Python 3.12; parameters in `config/research.toml`):

- `uv sync`: install pinned deps. `uv run pytest`: tests. `uv run ruff check .`: lint.
- `uv run pl backfill --product btc-5m --start 2026-11-29T16:25 --end 2026-11-30T16:25 -v`: fetch resolved windows into `data/intl/<product>/` (idempotent; `--refetch` to redo).
- `uv run pl census --product btc-5m --start ... --end ... [--json reports/x.json] [--no-wallets]`: maker census per rule regime, with E2/E8 readouts and the wallet split.
- `uv run pl coverage --product btc-5m --start ... --end ...`: list missing windows.
- `uv run pl record-brti [--duration 3600]`: BRTI proxy (`index/brti.py`) from the 7 constituent exchanges' public books, written to `data/index/btc-usd/`. Every 60 s it also saves trimmed books, so the calculation can be re-run later.
- `uv run pl stream-brti [--duration 3600]`: the same proxy from the exchanges' public WebSocket books (`index/ws_feeds.py`), computed every 200 ms on the clock grid, into `brti_proxy_ws`. Crypto.com and Bitstamp streams are shallower than the index needs and get REST books for levels beyond the stream. Each feed resyncs on a sequence gap or a bad checksum.
- `uv run pl validate-brti [--table brti_proxy_ws] [--page-file f.html | --reference ref.parquet]`: compare the recorded proxy with the ~1 h of one-second BRTI prints on the public CF Benchmarks page (saved to `brti_reference/` on each pull). B4 rule: error sd at most 0.5 bp; the streaming proxy passed at 0.297 bp over one hour (docs/results/brti_proxy_validation.md, run 3). The page is a validation aid, not a licensed feed: nothing live may depend on it, and fetch it rarely.
- `uv run pl us-check [--public]`, `pl us-probe --live`, `pl us-maker --live [--duration 900]`: Polymarket US $10 MVP (env `live_us`). See `docs/mvp_live_us.md`.
- `uv run pl record-books --product btc-5m [--duration 3600]`: 1 s snapshots of the Up book for every active market into `books/`. Long-running; belongs on a server for Phase 1.

Backfill runs one UTC day at a time, newest first, and ends with a request/429/slow-down summary. Census on the review's day (2026-11-29T16:25 to 2026-11-30T16:25) matches the review exactly; use it as a regression check.

BRTI proxy follows the CME CF Real Time Indices Methodology v17.0 (21 Sep 2026) and the Constituent Exchanges List v13.7 (24 Aug 2026): Bitstamp, Coinbase, Kraken, Gemini, Bullish (BTC-USD; its BTC-USDC book is priced in USDC, about 2.5 bp off the dollar, and biased the proxy), Crypto.com and LMAX Digital. Parameters live in `config/research.toml [brti]`. Interpretations the document leaves open are marked ASSUMPTION in `index/brti.py`. Recheck the proxy whenever either document changes version.

Tick is not a regime field for international data: Gamma's `orderPriceMinTickSize` narrows to 0.001 near 0 or 1, so after resolution it reflects the final price. On Polymarket US, tick is a rule to diff.

Data API v2 `taker_only=false` records carry no maker/taker flag. Maker records are all records minus taker records (a multiset on tx hash, wallet, token, side, size, price). The census checks that maker P&L equals minus taker P&L.

- `docs/plan_v2.md` is the source of truth: the design for an automated maker on Polymarket US BTC Up/Down markets. Its Appendix A maps each review issue to the section that addresses it. Section 18 lists v1 ideas that were removed on purpose, so don't bring them back without a new argument.
- `docs/Pair Ladder v2 Adversarial Review.md` is the evidence behind the plan, which was rewritten after it. Issue numbers (#1 to #33), source tags ([S1] to [S40]) and experiment numbers in the plan refer to this file. Sections that help when writing code:
  - 0b and 0c: verified claims and market data findings (one mirrored book, spreads and depth, the one-day maker census).
  - 3: formula audit (F1 to F24) with worked numbers. Use these as test cases for `model/` and `risk/`.
  - Appendix A: public international endpoints (Gamma, CLOB `/book` and `/books`, Data API `/v2/trades` with `taker_only=false`; v1 returns 410) and the census logic in JavaScript. It is the starting point for `venues/pm_intl_ro/` and `census/`.
  - Appendix B: Python Monte Carlo for TWAP variance, discrete sampling, delta, copula covariance and power. Use it as a reference implementation and check values.
- The review's data covers one day of BTC 5m on the international venue. Treat its numbers as priors, not as facts about Polymarket US.

## Order of work

The plan is gated: research comes before any quoting code (section 11, experiments E1 to E10; section 12, phases 0 to 6). Don't write quoter, exit manager or live gateway code until the gates before it pass. **One agreed exception (2026-11-30): the $10 plumbing MVP** (`docs/mvp_live_us.md`): `venues/pm_us/` (client, Ed25519 auth, private WebSocket, probes), `risk/guard.py` and `strategy/mvp_maker.py`, a join-the-touch maker on BTC Up/Down with a $10 worst-case loss cap. Keep it within those caps; raising them, adding a fair value quoter or an exit manager still waits for the gates. Every order goes through the guard; `UsClient` refuses to send without one. Creates and modifies are never retried blindly (`OrderStateUnknown` means reconcile first). Credentials live only in the macOS Keychain (`[us.keychain]` in `config/live_us.toml`). Expected build order: data layer, recorder and metadata monitor (Phase 1), census analytics (1b), fair value model (2), backtester (3), then paper and live. Section 13 lists the kill criteria that stop the project.

## Planned stack and layout (section 14)

- Python 3.12 + asyncio (uvloop). A Rust hot path comes later, only when internal p99 exceeds 5 ms.
- Parquet + DuckDB for research data; Postgres for live state and the ledger; Prometheus + Grafana.
- Research libraries: numpy, polars, scipy, scikit-learn (isotonic calibration), arch or statsmodels.
- Top-level packages: `config/`, `venues/pm_us/`, `venues/pm_intl_ro/`, `index/`, `metadata/`, `model/`, `strategy/`, `risk/`, `ledger/`, `recorder/`, `census/`, `backtest/`, `analytics/`, `tests/` (unit, replay, fault injection).

## Design rules that span modules

- **One contract, quoted in Up terms.** Buying Down at d is selling Up at 1 - d. Strategy, risk and backtest all use one book per market: a bid and an ask on Up. International research data merges the Up and Down token streams into one book first.
- **Only Polymarket US trades.** The international venue is read-only research data. No order, signing or wallet code goes in `venues/pm_intl_ro/`.
- **Maker-only.** Post-only quotes at one level, at or behind the touch. The only taker orders are risk exits from the exit manager (section 7.5).
- **No entry-price logic.** Inventory control is the reservation price `r = p - gamma*q*p*(1-p)`. Exit decisions compare risk-adjusted values and never look at average cost.
- **Risk limits use the worst case,** counting every resting order as filled (section 7.6). Every order goes through a pre-trade risk check.
- **Fees, ticks, delays and rules are runtime data,** read from market metadata, never hard-coded. US fees are rounded to the cent per order with banker's rounding. A metadata diff on a new market pauses the product.
- **Settlement is a discrete average** (60 one-second BRTI prints) at open (K) and at close. Fair value uses the exact discrete-grid formula in section 7.3, and K must be reproduced exactly (E5).
- **Same strategy code in sim, paper and live;** only the execution gateway changes.
- **The window is the statistical unit** for validation: one outcome per window, window-clustered errors, walk-forward and CPCV, no pooling across rule regimes.
- **Every parameter in section 9 is a starting guess** to be set from Phase 1 data. Keep parameters in `config/` per environment, not in code.
- Venue facts marked VERIFY in the plan are unconfirmed. Don't treat them as established in code or docs.

## Security (section 15)

API keys go in a secrets manager, never in code or config, with one set per environment and no withdrawal rights on trading hosts. Pin dependency and SDK versions. Never add third-party bot code.
