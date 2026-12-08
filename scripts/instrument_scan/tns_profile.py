"""Profile one full daily Time & Sales CSV: slug families, notional and fills by family.

Usage: uv run python scripts/instrument_scan/tns_profile.py <csv path> [--top 40]
Reads the raw public file (Transaction Time, Symbol, Last Price, Last Quantity). Prints
the family split (prefix before the date-like or hash part) with fill counts, contract
volume and dollar notional, plus the number of distinct slugs per family.
"""

from __future__ import annotations

import argparse
import re

import polars as pl

FAMILY_RE = re.compile(r"^([a-z]+)-([a-z]+)")


def family(slug: str) -> str:
    # 'cpc-btc-updown-5m-...' -> 'cpc-btc-updown-5m'; 'astatc-nba-...' -> 'astatc-nba';
    # 'crossd-<hash>' -> 'crossd'
    if slug.startswith("cpc-"):
        m = re.match(r"^(cpc-[a-z]+-updown-[0-9a-z]+)", slug)
        return m.group(1) if m else "cpc-other"
    m = FAMILY_RE.match(slug)
    return m.group(0) if m else slug[:12]


def load(path: str) -> pl.LazyFrame:
    lf = pl.scan_csv(path, schema_overrides={
        "Transaction Time": pl.String, "Symbol": pl.String,
        "Last Price": pl.Float64, "Last Quantity": pl.Float64})
    return lf.rename({"Transaction Time": "ts", "Symbol": "slug", "Last Price": "price",
                      "Last Quantity": "qty"})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--top", type=int, default=40)
    a = ap.parse_args()
    df = load(a.csv).select("slug", "price", "qty").with_columns(
        (pl.col("price") * pl.col("qty")).alias("notional")).collect()
    fams = df.with_columns(
        pl.col("slug").map_elements(family, return_dtype=pl.String).alias("family"))
    tot_n, tot_q = df.height, df["notional"].sum()
    print(f"rows {tot_n:,}  distinct slugs {df['slug'].n_unique():,}  "
          f"notional ${tot_q:,.0f}  contracts {df['qty'].sum():,.0f}")
    g = (fams.group_by("family").agg(
        pl.len().alias("fills"), pl.col("notional").sum().alias("usd"),
        pl.col("qty").sum().alias("contracts"), pl.col("slug").n_unique().alias("slugs"))
        .sort("usd", descending=True))
    print(f"{'family':36s} {'fills':>9s} {'usd':>13s} {'share':>7s} {'slugs':>7s}")
    for r in g.head(a.top).iter_rows(named=True):
        print(f"{r['family']:36s} {r['fills']:>9,d} {r['usd']:>13,.0f} "
              f"{r['usd'] / tot_q:>7.1%} {r['slugs']:>7,d}")
    print(f"families {g.height:,}; top-{a.top} share of notional "
          f"{g.head(a.top)['usd'].sum() / tot_q:.1%}")


if __name__ == "__main__":
    main()
