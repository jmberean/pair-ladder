# Live band A/B readout, Dec 10, 2026

**Result: arm B (moneyness band 0.28 to 0.44) beat arm A (the base band) in all 5 runs. B averaged +2.9c per traded window, A -2.0c. The difference is +4.9c, with a run-block 95% CI of +2.2 to +7.4c. B's own mean is just above zero (CI +0.05 to +5.0c), so it is positive but not yet tight.**

Design: one live app, arms by window parity (odd 5-minute windows, `int(ws)//300 % 2 == 1`, are arm B), `[live.ab]`. Both arms run the same lock + close ramp, T-90 flatten and $10 guard. The rule came from the room bench (explore Dec 7, confirm Dec 8, pre-registered holdout Dec 9 passed, `docs/results/brainstorm_room_v3_20261209.md`). Readout point set in advance: 60 traded windows per arm.

Runs (Dec 9 6:55 PM ET to Dec 10 5:15 AM ET): `20261209T235533Z-50290`, `20261210T015556Z-60511`, `20261210T035649Z-83681`, `20261210T061405Z-94567`, `20261210T081456Z-97689`. Windows are scored by the app's own window P&L, and windows left open at a stop are rebuilt from the recorded outcome (`scripts/pilot_report.py`). Windows carried in from an earlier run are excluded. Every window is scored (rerun after the last window's outcome was recorded; the first pass had A at 58 windows and +5.0c).

| Arm | Windows | Mean c/window | 95% CI (iid) | sd c | Worst 10% mean c | Win share | Total |
|---|---|---|---|---|---|---|---|
| A (base band) | 59 | -2.02 | -6.52 to +1.86 | 16.4 | -42.5 | 75% | -$1.19 |
| B (0.28 to 0.44) | 61 | +2.91 | +0.05 to +4.99 | 9.9 | -15.6 | 90% | +$1.77 |

Difference B minus A: +4.93c per window. iid bootstrap CI +0.27 to +9.88c. Resampling whole runs (2-hour blocks, 5 of them): +2.22 to +7.42c.

| Run | A n | A mean | B n | B mean |
|---|---|---|---|---|
| 50290 | 12 | +0.1c | 11 | +5.9c |
| 60511 | 12 | -2.4c | 13 | +2.5c |
| 83681 | 12 | +4.1c | 13 | +4.3c |
| 94567 | 12 | -2.7c | 12 | +2.8c |
| 97689 | 11 | -9.9c | 12 | -0.7c |

Worst windows: A -74, -47 and -41c; B -59, -18 and -17c. Without its single worst window, B is +3.9c.

Caveats. Windows are not paired (each window is in one arm), and the arms trade different windows, though interleaved in time. Five runs make a coarse block bootstrap. B's own lower bound is about zero, so "mean > 0" is not yet robust on its own: a run like 97689 (B -0.7c) pulls it to the edge. All runs were at night ET.

Decision (overnight, autonomous): the A/B keeps running unchanged. B is the clear recommendation for both arms, but switching both arms to B is a live strategy change and stays with the user. The cost of waiting is small (about 5c on half the windows). Script: `scripts/band_ab_diff.py`; per-arm stats: `scripts/band_ab_readout.py`.
