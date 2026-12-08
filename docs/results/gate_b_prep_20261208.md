# 1h plan, Gate B preparation: fill-model calibration and the quote replay (Dec 8, 2026)

Part of `docs/plan_1h_test.md`.

## Fill model calibrated on our own live orders

`scripts/calibrate_fill_model.py` (`reports/fill_model_calibration_20261207.json`): 404 live BTC
5m quote orders from Dec 7, fills simulated from recorded books and the complete Time & Sales
tape (35 ms to live, 65 ms to cancel).

| Queue model | Simulated fills (actual 68) | Both / actual only / sim only | 30 s markout (actual -3.48c) |
|---|---|---|---|
| strict: only prints at our price consume the queue | 54 (0.79x) | 54 / 14 / 0 | -3.44c |
| half: also half of each unexplained drop in displayed size | 70 (1.03x) | 61 / 7 / 9 | -2.90c |

The half model passes the plan's calibration rule (0.8 to 1.2x fills, markout within 1.5c);
strict is a lower bound. The displayed queue at our level churns by 100 to 900 contracts
between frames with no prints, which is why strict under-fills. All 68 live fills have a
matching print in the tape. Short-intent order prices are Up prices (confirmed on the wire).
Calibrated on BTC 5m only: using it on alt 1h books is an assumption.

## Replay of our alt quoting rule

`scripts/replay_alt_quotes.py` calls the live quoter (`target_quotes`, `keep_resting`,
`no_quote_reason`, `half_spread`, `Risk.blocked_sides`) with `[live]` + `[live_alt]` (+
`[live_1h]` for 1h), and replays pauses, cooldowns and staleness gates. Not replayed: rules that
need the coin's spot (delta/latency, spot shock), so it is slightly optimistic there.

First run, trading day Dec 7 (145 of 288 windows covered by books), 5m alt rule:

| Run | Fills per window | Settlement c/contract | 30 s markout |
|---|---|---|---|
| XRP 5m, half | 4.21 | -2.35 [-5.06, +0.35] | -1.13 [-2.07, -0.20] |
| XRP 5m, strict | 3.81 | -1.40 [-4.34, +1.53] | -0.93 [-1.97, +0.10] |
| ETH 5m, half | 4.86 | -1.47 [-3.56, +0.62] | -1.32 [-2.23, -0.42] |
| ETH 5m, strict | 4.34 | -1.52 [-3.75, +0.62] | -1.64 [-2.62, -0.66] |

Joining the touch on the 5m alt books lost on Dec 7, as the alt paper hour did. The 1h replay
needs 1h books plus Time & Sales: books since Dec 7 23:35 UTC, the first usable tape is the
Dec 8 file (~23:30 UTC Dec 8). Gate B runs then on all recorded 1h windows.
