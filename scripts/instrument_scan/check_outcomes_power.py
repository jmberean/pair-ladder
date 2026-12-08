"""Sanity checks on settlement mapping, and window-level power for the top buckets.

1. Outcome mapping: for each settled market (record or BTC up_won), does the last print sit on
   the side the outcome says? Agreement share by family (a long-side mapping error shows up as
   agreement well below 1). Markets with a last print between 0.10 and 0.90 are unresolved here.
2. Power: per bucket, the cluster-level SD of the tick-rule maker P&L per contract at 30 s and
   at settlement (clusters = games for sports, markets otherwise), and the number of clusters
   (windows) needed to detect +0.5c and +1c per contract at 5% two-sided, 80% power.
   Days = windows / windows per day, using the bucket's market count over the two days.

Usage: uv run python -W ignore scripts/instrument_scan/check_outcomes_power.py
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import polars as pl
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "scan" / "out"
Z = stats.norm.ppf(0.975) + stats.norm.ppf(0.80)


def outcome_check(f: pl.DataFrame) -> pl.DataFrame:
    s = (f.filter(pl.col("y").is_not_null())
         .sort("ts_ns").group_by("slug")
         .agg(pl.col("price").last().alias("last_px"), pl.col("y").first().alias("y"),
              pl.col("fam").first().alias("fam"), pl.col("cat").first().alias("cat"),
              pl.col("y_src").first().alias("src")))
    s = s.filter(pl.col("last_px").is_not_null())
    s = s.with_columns(
        pl.when(pl.col("last_px") >= 0.9).then(1.0).when(pl.col("last_px") <= 0.1).then(0.0)
        .otherwise(None).alias("decided"))
    s = s.filter(pl.col("decided").is_not_null())
    s = s.with_columns((pl.col("decided") == pl.col("y")).alias("agree"))
    return (s.group_by(["cat", "fam", "src"]).agg(
        pl.len().alias("decided_markets"),
        pl.col("agree").mean().alias("agree_share")).sort(["cat", "fam"]))


def power(f: pl.DataFrame) -> pl.DataFrame:
    rows = []
    for (cat, sub), g in f.group_by(["cat", "sub"]):
        if g.height < 200:
            continue
        row = {"cat": cat, "sub": sub}
        for label, col in [("30s", "mk30"), ("settle", "settle_pnl")]:
            v = g.filter(pl.col(col).is_not_null())
            if v.height < 50:
                row[f"sd_{label}_c"] = None
                row[f"clusters_{label}"] = v["cluster"].n_unique() if v.height else 0
                continue
            cl = (v.with_columns((pl.col(col) * pl.col("qty")).alias("num"))
                  .group_by("cluster").agg(pl.col("num").sum(), pl.col("qty").sum()))
            per = (cl["num"] / cl["qty"]).to_numpy() * 100
            sd = float(np.std(per, ddof=1)) if per.size > 1 else float("nan")
            row[f"sd_{label}_c"] = sd
            row[f"clusters_{label}"] = cl.height
            for delta in (0.5, 1.0):
                n = (Z * sd / delta) ** 2 if sd == sd else float("nan")
                row[f"windows_{label}_d{delta}c"] = float(np.ceil(n))
        rows.append(row)
    return pl.DataFrame(rows, infer_schema_length=None)


def main() -> None:
    f = pl.read_parquet(OUT / "fills_annotated.parquet")
    oc = outcome_check(f)
    with pl.Config(tbl_rows=80, tbl_width_chars=200, float_precision=3):
        print(oc)
    oc.write_csv(OUT / "outcome_agreement.csv")
    pw = power(f)
    pw.write_csv(OUT / "power_by_bucket.csv")
    top = pw.sort("sd_settle_c", descending=True, nulls_last=True).head(5)
    print("power table written:", OUT / "power_by_bucket.csv", pw.height, "buckets")


if __name__ == "__main__":
    main()
