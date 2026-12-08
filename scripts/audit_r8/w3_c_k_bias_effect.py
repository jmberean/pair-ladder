"""W3.4 (own check): what the venue-K vs own-K choice does to the fair value.

The live model takes K from the venue (`self.k`, app.py:585; it is the CF-based priceToBeat)
but the close average from our in-process proxy (`mean_prints`, index_feed.py:287). The
proxy's 60-print averages sit about +0.1 bp above the CF statistic (k_ours and close-grid
offsets, w3_c_k_handling.py parts 2 and 5). With venue K the model's E[D] inherits that
offset in full; with our own K (the same proxy's average ending at start - 1) the constant
part cancels and only the window-specific difference of the two averages' errors remains.

This script recomputes the model on recorded clean tape windows (analytics/tape.py, the same
`_model_grid` the tape uses, sigma EWMA on the proxy, nowcast 20 ms) twice: with K = venue K
(as live) and with K = our proxy's average of the 60 prints ending at start - 1. It reports
the change in p (cents) by time left, window-clustered (cluster-t).

Scope: fair value only (p_model). Not the quoting outcome, and not a test of which K is right
for settlement: the settlement K is the venue's by definition.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analytics.tape import _model_grid, load_feeds, load_tape  # noqa: E402
from census.stats import cluster_t_ratio  # noqa: E402

BUCKETS = ((20, 60, "20-60s left"), (60, 120, "60-120s left"), (120, 200, "120-200s left"),
           (200, 300, "200-300s left"))


def main() -> None:
    tape = load_tape(ROOT / "data", "btc-5m", with_model=False)
    lo = int(min(w.start for w in tape.windows)) * 1000 - 3_600_000
    hi = int(max(w.end for w in tape.windows)) * 1000
    nowcast, _cb, _bip, prints = load_feeds(ROOT / "data", lo, hi)
    per: dict[str, dict[str, list[float]]] = {lab: {} for _, _, lab in BUCKETS}
    band: dict[str, dict[str, list[float]]] = {lab: {} for _, _, lab in BUCKETS}
    dk_bp: list[float] = []
    n_used = 0
    for w in tape.windows:
        pd = dict(zip(prints.t_ms.tolist(), prints.v.tolist(), strict=True))
        vals = [pd.get(w.start - 1 - i) for i in range(60)]
        if any(v is None for v in vals):
            continue   # the live app has no own K here either (mid-window start)
        k_own = sum(vals) / 60.0
        dk_bp.append((k_own - w.k) / w.k * 1e4)
        _, p_v, _ = _model_grid(w.start, w.end, w.k, prints, nowcast, 0.7, 5, 300.0)
        _, p_o, _ = _model_grid(w.start, w.end, k_own, prints, nowcast, 0.7, 5, 300.0)
        left = w.end - np.arange(w.start, w.end, dtype=float)
        ok = np.isfinite(p_v) & np.isfinite(p_o)
        dp = (p_o - p_v) * 100.0   # cents
        n_used += 1
        for lo_s, hi_s, lab in BUCKETS:
            m = ok & (left >= lo_s) & (left < hi_s)
            if m.any():
                per[lab].setdefault(w.slug, []).extend(dp[m].tolist())
                mb = m & (p_v >= 0.2) & (p_v <= 0.8)   # the quoting band 0.2 to 0.8
                if mb.any():
                    band[lab].setdefault(w.slug, []).extend(dp[mb].tolist())
    print(f"windows with own K (60 prints before start on the proxy): {n_used} of {len(tape.windows)}")
    a = np.array(dk_bp)
    print(f"own K - venue K: mean {a.mean():+.3f} bp, sd {a.std(ddof=1):.3f} bp")
    print("change in model p when K is our own (cents, own minus venue; window-clustered):")
    for _, _, lab in BUCKETS:
        for tag, d in (("all p", per[lab]), ("p in 0.2-0.8", band[lab])):
            _report(lab + " " + tag, d)


def _report(lab: str, d: dict[str, list[float]]) -> None:
    keys = sorted(d)
    if len(keys) < 2:
        print(f"  {lab:24s}: too few windows")
        return
    num = [float(np.sum(d[k])) for k in keys]
    den = [float(len(d[k])) for k in keys]
    m, lo_c, hi_c, _ = cluster_t_ratio(num, den)
    absm = np.mean([np.mean(np.abs(d[k])) for k in keys])
    n_obs = int(sum(den))
    print(f"  {lab:24s}: mean {m:+.3f} c [{lo_c:+.3f}, {hi_c:+.3f}] "
          f"(win={len(keys)}, obs={n_obs}), mean |change| {absm:.3f} c")


if __name__ == "__main__":
    main()
