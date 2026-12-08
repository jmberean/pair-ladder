"""W1-c: direction-neutral favourite-minus-longshot residual in the last 60 s (BTC 5m).

Read-only. Run: uv run python scripts/audit_r8/w1_c_flb_last60.py
Same statistic as w1_c_flb_direction.py section 1 (D = mean(up - p | fav band) - mean(up - p |
longshot band), per day, equal weight per day), on a 5 s grid from 55 s to 5 s before close.
Prices are the last Time & Sales print (age <= 10 s). Prints can be stale late in a window:
this is a lead to check on books (Dec 6 to 8 only), not a result.
"""

from __future__ import annotations

import glob
import sys
from pathlib import Path

import numpy as np
import polars as pl
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "audit_r8"))

import w1_c_flb_direction as m  # noqa: E402


def main() -> None:
    mk = m.load_markets()
    tns = pl.concat([pl.read_parquet(f).select("ts_ns", "slug", "price") for f in sorted(glob.glob(m.TNS))],
                    how="diagonal_relaxed").with_columns(t=pl.col("ts_ns").cast(pl.Float64) / 1e9).sort(["slug", "t"])
    pm = {s: (g["t"].to_numpy(), g["price"].to_numpy()) for (s,), g in tns.group_by(["slug"], maintain_order=True)}
    rows = []
    for r in mk.iter_rows(named=True):
        if r["slug"] not in pm:
            continue
        ts, ps = pm[r["slug"]]
        ws, we, up = r["ws"], r["we"], r["up"]
        grid = np.arange(we - 55, we - 5 + 1, 5, dtype=float)
        idx = np.searchsorted(ts, grid, side="right") - 1
        ok = (idx >= 0) & ((grid - ts[np.maximum(idx, 0)]) <= 10.0)
        for p in ps[idx[ok]]:
            rows.append((r["slug"], ws // 86400, float(p), up))
    d = pl.DataFrame(rows, schema=["slug", "day", "p", "up"], orient="row").with_columns(resid=pl.col("up") - pl.col("p"))
    band = d.filter(((pl.col("p") >= 0.7) & (pl.col("p") <= 0.9)) | ((pl.col("p") >= 0.1) & (pl.col("p") <= 0.3)))
    band = band.with_columns(fav=pl.col("p") >= 0.5)
    print(f"last-60 s snapshots in band: {band.height} in {band['slug'].n_unique()} windows")
    Ds = []
    for (_dd,), sub in band.group_by(["day"], maintain_order=True):
        f = sub.filter(pl.col("fav"))["resid"]
        lg = sub.filter(~pl.col("fav"))["resid"]
        if f.len() and lg.len():
            Ds.append(f.mean() - lg.mean())
    Ds = np.array(Ds) * 100
    n = len(Ds)
    se = Ds.std(ddof=1) / np.sqrt(n)
    tc = stats.t.ppf(0.975, n - 1)
    print(f"D fav minus long, last 60 s, equal weight per day: {Ds.mean():+.2f}c "
          f"[{Ds.mean()-tc*se:+.2f}, {Ds.mean()+tc*se:+.2f}] days={n}, positive on {int((Ds > 0).sum())}/{n}")
    print(f"pooled residuals: fav {band.filter(pl.col('fav'))['resid'].mean()*100:+.2f}c, "
          f"long {band.filter(~pl.col('fav'))['resid'].mean()*100:+.2f}c")


if __name__ == "__main__":
    main()
