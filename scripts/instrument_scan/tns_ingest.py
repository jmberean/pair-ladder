"""Ingest the raw daily Time & Sales CSVs (all markets) into compact parquet, one per file.

Usage: uv run python scripts/instrument_scan/tns_ingest.py
Reads data/scan/tns_raw/<YYYYMMDD>/<YYYYMMDD>-time-and-sales.csv and writes
data/scan/tns_fills/<YYYYMMDD>.parquet with ts_ns (UTC epoch ns), slug, family, price, qty,
notional (price x qty, dollars). Timestamp parsing matches recorder/tns.py.
File YYYYMMDD covers trading 17:00 ET the previous day to 17:00 ET on YYYYMMDD.
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from tns_profile import family  # same directory

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "data" / "scan" / "tns_raw"
OUT = ROOT / "data" / "scan" / "tns_fills"
TS_FORMAT = "%Y-%m-%dT%H:%M:%S%.f%:z"


def ingest(csv: Path, out: Path) -> pl.DataFrame:
    lf = pl.scan_csv(csv, schema_overrides={
        "Transaction Time": pl.String, "Symbol": pl.String,
        "Last Price": pl.Float64, "Last Quantity": pl.Float64})
    df = (lf.select(
        pl.col("Transaction Time").str.to_datetime(format=TS_FORMAT, time_unit="ns")
        .dt.epoch("ns").alias("ts_ns"),
        pl.col("Symbol").alias("slug"),
        pl.col("Last Price").alias("price"),
        pl.col("Last Quantity").alias("qty"))
        .with_columns((pl.col("price") * pl.col("qty")).alias("notional"))
        .sort("ts_ns")
        .collect())
    df = df.with_columns(pl.col("slug").map_elements(family, return_dtype=pl.String)
                         .alias("family"))
    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out, compression="zstd")
    return df


def main() -> None:
    for d in sorted(RAW.glob("2026*")):
        csvs = list(d.glob("*-time-and-sales.csv"))
        for csv in csvs:
            day = csv.name[:8]
            df = ingest(csv, OUT / f"{day}.parquet")
            print(f"{day}: rows {df.height:,} slugs {df['slug'].n_unique():,} "
                  f"first {df['ts_ns'].min()} last {df['ts_ns'].max()} "
                  f"notional ${df['notional'].sum():,.0f}")


if __name__ == "__main__":
    main()
