"""Category split of notional and fills for each full Time & Sales day (day-to-day view).

Uses the slug prefix only (cpc = crypto, crossd = hashed, sports families, other), so it runs
without metadata. Prints USD and fills by file and category, and the in-play share of sports
fills where gameStartTime is known is left to bucket_scan.py.

Usage: uv run python -W ignore scripts/instrument_scan/daily_split.py
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
FILLS = ROOT / "data" / "scan" / "tns_fills"
SPORTS = ["aec-", "asc-", "tsc-", "astatc-", "atc-", "aadc-", "aqc-", "tec-"]


def cat(slug: str) -> str:
    if slug.startswith("cpc"):
        return "crypto"
    if slug.startswith("crossd-"):
        return "hashed-crossd"
    if any(slug.startswith(p) for p in SPORTS):
        return "sports"
    return "other"


def main() -> None:
    rows = []
    for p in sorted(FILLS.glob("*.parquet")):
        df = pl.read_parquet(p, columns=["slug", "notional", "qty"])
        df = df.with_columns(pl.col("slug").map_elements(cat, return_dtype=pl.String).alias("cat"))
        g = df.group_by("cat").agg(pl.col("notional").sum().alias("usd"), pl.len().alias("fills"),
                                   pl.col("slug").n_unique().alias("slugs"))
        tot = df["notional"].sum()
        for r in g.iter_rows(named=True):
            rows.append({"file": p.stem, "cat": r["cat"], "usd": r["usd"],
                         "share": r["usd"] / tot, "fills": r["fills"], "slugs": r["slugs"]})
        print(f"{p.stem}: total ${tot:,.0f}, fills {df.height:,}")
    out = pl.DataFrame(rows).sort(["file", "usd"], descending=[False, True])
    with pl.Config(tbl_rows=40, float_precision=3):
        print(out)


if __name__ == "__main__":
    main()
