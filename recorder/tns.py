"""Polymarket Exchange daily Time & Sales: every fill, without side.

Public files (docs.polymarket.us/faqs/execution-tape):
  manifest  https://www.polymarketexchange.com/files/time-and-sales/manifest.json
  files     .../YYYYMMDD-time-and-sales.csv, one trading day (17:00 to 17:00 ET), about
            650 MB for all markets, published about 23:30 UTC the same day
  columns   Transaction Time (ns, ET offset), Symbol (market slug), Last Price, Last Quantity

Checked 2026-12-06 on 24 BTC windows of Dec 5: per-window sums equal the final
sharesTraded and notionalTraded exactly. The retail trade stream misses 32 to 43% of
that volume, so this file is the complete record of fills; only the side is missing.

Each file is streamed and only Up/Down rows of the wanted products are kept:
  us/<product>/tns/date=<trading day>/<YYYYMMDD>.parquet
  columns ts_ns (UTC epoch ns), slug, price, qty, seq (row number in the file)
A sidecar <YYYYMMDD>.etag holds the manifest eTag; a changed eTag means a corrected file
and triggers a refetch. The product is read from the slug here, for filtering only;
window times and outcomes come from settled market records (pl us-settle).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
import polars as pl

log = logging.getLogger(__name__)

BASE = "https://www.polymarketexchange.com/files/time-and-sales/"
SYMBOL = re.compile(
    r"^cpc[a-z]*-(?P<asset>[a-z]+)-updown-(?P<h>\d+[mhd])-\d{4}-\d{2}-\d{2}-\d{4}z$")
TS_FORMAT = "%Y-%m-%dT%H:%M:%S%.f%:z"
SCHEMA = {"ts_ns": pl.Int64, "slug": pl.String, "price": pl.Float64, "qty": pl.Float64,
          "seq": pl.Int64}


def product_of_symbol(sym: str) -> str | None:
    m = SYMBOL.match(sym)
    return f"{m.group('asset')}-{m.group('h')}" if m else None


def day_of(filename: str) -> str:
    """'20261205-time-and-sales.csv' -> '2026-12-05' (the trading day)."""
    d = filename[:8]
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}"


def path_for(root: Path, product: str, filename: str) -> Path:
    return (Path(root) / "us" / product / "tns" / f"date={day_of(filename)}"
            / f"{filename[:8]}.parquet")


def fetch_manifest(client: httpx.Client) -> list[dict]:
    # Ask for the uncompressed manifest: on Dec 6 the gzip copy CloudFront served was
    # still the Dec 5 object (Last-Modified a day old) while the plain copy listed the
    # new file. The query string does not change CloudFront's cache key.
    r = client.get(BASE + "manifest.json", headers={"Accept-Encoding": "identity"})
    r.raise_for_status()
    m = r.json()
    files = m.get("files", m) if isinstance(m, dict) else m
    return sorted((f for f in files if f.get("filename", "").endswith("-time-and-sales.csv")),
                  key=lambda f: f["filename"])


def parse_rows(rows: list[tuple[str, str, str, str, int]]) -> pl.DataFrame:
    if not rows:
        return pl.DataFrame(schema=SCHEMA)
    ts, sym, px, q, seq = zip(*rows, strict=True)
    return pl.DataFrame({
        "ts_ns": pl.Series(ts).str.to_datetime(format=TS_FORMAT, time_unit="ns")
        .dt.epoch("ns"),
        "slug": pl.Series(sym, dtype=pl.String),
        "price": pl.Series(px).cast(pl.Float64),
        "qty": pl.Series(q).cast(pl.Float64),
        "seq": pl.Series(seq, dtype=pl.Int64),
    })


@dataclass
class DayResult:
    filename: str
    skipped: bool = False
    rows: dict[str, int] = field(default_factory=dict)
    lines: int = 0


def _etag_path(root: Path, filename: str) -> Path:
    return Path(root) / "us" / "tns_etags" / f"{filename[:8]}.etag"


def is_current(root: Path, entry: dict, products: list[str]) -> bool:
    e = _etag_path(root, entry["filename"])
    return (e.exists() and e.read_text().strip() == entry.get("eTag", "")
            and all(path_for(root, p, entry["filename"]).exists() for p in products))


def download_day(client: httpx.Client, entry: dict, root: Path, products: list[str],
                 refetch: bool = False) -> DayResult:
    fn = entry["filename"]
    res = DayResult(fn)
    if not refetch and is_current(root, entry, products):
        res.skipped = True
        return res
    want = set(products)
    rows: dict[str, list] = {p: [] for p in products}
    with client.stream("GET", BASE + fn, timeout=httpx.Timeout(60.0, read=300.0)) as r:
        r.raise_for_status()
        first = True
        for line in r.iter_lines():
            if first:
                first = False
                if not line.startswith("Transaction Time"):
                    raise ValueError(f"{fn}: unexpected header {line[:80]!r}")
                continue
            res.lines += 1
            if "-updown-" not in line:
                continue
            parts = line.split(",")
            if len(parts) != 4:
                continue
            prod = product_of_symbol(parts[1])
            if prod in want:
                rows[prod].append((parts[0], parts[1], parts[2], parts[3], res.lines))
    for prod, rs in rows.items():
        df = parse_rows(rs)
        p = path_for(root, prod, fn)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".parquet.tmp")
        df.write_parquet(tmp, compression="zstd", statistics=True)
        os.replace(tmp, p)
        res.rows[prod] = df.height
    e = _etag_path(root, fn)
    e.parent.mkdir(parents=True, exist_ok=True)
    e.write_text(entry.get("eTag", ""))
    return res


def select_days(manifest: list[dict], start: str | None, end: str | None,
                last: int | None) -> list[dict]:
    """Manifest entries for trading days start..end (inclusive, YYYY-MM-DD), or the
    `last` most recent ones."""
    if start or end:
        lo = start or "0000-00-00"
        hi = end or "9999-99-99"
        return [f for f in manifest if lo <= day_of(f["filename"]) <= hi]
    return manifest[-(last or 1):]


def load(root: Path, product: str, start_day: str | None = None,
         end_day: str | None = None) -> pl.DataFrame:
    """Fills of one product over trading days start..end inclusive."""
    base = Path(root) / "us" / product / "tns"
    files = []
    for d in sorted(base.glob("date=*")):
        day = d.name[5:]
        if (start_day and day < start_day) or (end_day and day > end_day):
            continue
        files += sorted(d.glob("*.parquet"))
    if not files:
        return pl.DataFrame(schema=SCHEMA)
    return pl.concat([pl.read_parquet(f) for f in files])


def trading_day_of(ts: float) -> str:
    """Trading day (YYYY-MM-DD) of an instant: the day ends at 17:00 ET."""
    from zoneinfo import ZoneInfo

    et = datetime.fromtimestamp(ts, ZoneInfo("America/New_York"))
    if et.hour >= 17:
        from datetime import timedelta
        et = et + timedelta(days=1)
    return et.strftime("%Y-%m-%d")
