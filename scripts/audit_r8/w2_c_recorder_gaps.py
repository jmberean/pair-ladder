"""W2-6: recorder coverage, Dec 6 18:00 to now (UTC), from file names and hourly partitions.

us-record writes data/us/raw_ws/date=D/HH.jsonl.gz (hourly) and the parquet tables
data/us/btc-5m/{trades,books,markets}/date=D/<epoch_ms>.parquet; stream-brti writes
data/index/btc-usd/brti_proxy_ws|brti_nowcast_ws|brti_books_ws/date=D/<epoch_ms>.parquet;
record-signals writes data/signals/raw/date=D/HH.jsonl.gz and data/signals/coinbase/{trades,ticker}/.
Epoch-ms names are the chunk's write time, so gaps between consecutive names are gaps in writing.
Log times in data/logs/*.log are local (EST); file names are UTC.
Run: uv run python scripts/audit_r8/w2_c_recorder_gaps.py
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
START = dt.datetime(2026, 12, 6, 18, 0, tzinfo=dt.UTC).timestamp()
GAP_S = 180.0

PARQUET_SOURCES = {
    "us btc-5m trades": "data/us/btc-5m/trades",
    "us btc-5m books": "data/us/btc-5m/books",
    "us btc-5m markets": "data/us/btc-5m/markets",
    "stream-brti proxy_ws": "data/index/btc-usd/brti_proxy_ws",
    "stream-brti nowcast_ws": "data/index/btc-usd/brti_nowcast_ws",
    "stream-brti books_ws": "data/index/btc-usd/brti_books_ws",
    "signals coinbase trades": "data/signals/coinbase/trades",
    "signals coinbase ticker": "data/signals/coinbase/ticker",
}
HOURLY_SOURCES = {
    "us raw_ws (us-record)": "data/us/raw_ws",
    "signals raw (record-signals)": "data/signals/raw",
}


def fmt(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%m-%d %H:%M:%S")


def gaps(times: list[float], thresh: float) -> list[tuple[float, float]]:
    out = []
    for a, b in zip(times, times[1:], strict=False):
        if b - a > thresh:
            out.append((a, b))
    return out


def main() -> None:
    now = dt.datetime.now(dt.UTC).timestamp()
    print(f"window: {fmt(START)} to {fmt(now)} UTC (now)")
    for name, rel in PARQUET_SOURCES.items():
        base = ROOT / rel
        ts = []
        for p in base.glob("date=*/*.parquet"):
            try:
                ts.append(int(p.stem) / 1000.0)
            except ValueError:
                continue
        ts = sorted(t for t in ts if t >= START)
        if not ts:
            print(f"{name}: no files")
            continue
        g = gaps(ts, GAP_S)
        big = sorted(g, key=lambda x: -(x[1] - x[0]))[:6]
        print(f"\n{name}: {len(ts)} files, first {fmt(ts[0])}, last {fmt(ts[-1])} "
              f"(age {(now - ts[-1]) / 60:.1f} min); gaps > {GAP_S / 60:.0f} min: {len(g)}, "
              f"total {sum(b - a for a, b in g) / 3600:.2f} h")
        for a, b in big:
            print(f"    gap {fmt(a)} -> {fmt(b)}  ({(b - a) / 60:.1f} min)")
    for name, rel in HOURLY_SOURCES.items():
        base = ROOT / rel
        hours = []
        for p in base.glob("date=*/*.jsonl.gz"):
            d = p.parent.name.removeprefix("date=")
            h = int(p.name.split(".")[0])
            t = dt.datetime.fromisoformat(d).replace(tzinfo=dt.UTC) + dt.timedelta(hours=h)
            if t.timestamp() >= START:
                hours.append((t.timestamp(), p.stat().st_size, p.stat().st_mtime))
        hours.sort()
        have = {round(t) for t, _, _ in hours}
        first = int(START // 3600) * 3600
        missing = []
        t = first
        while t <= now - 3600:
            if round(t) not in have:
                missing.append(t)
            t += 3600
        print(f"\n{name}: {len(hours)} hourly files; missing hours (UTC): "
              f"{[fmt(m)[:8] + ' ' + fmt(m)[9:11] + 'h' for m in missing] or 'none'}")
        small = [(fmt(t), s) for t, s, _ in hours if s < 2000]
        if small:
            print(f"    very small hour files (<2 KB, likely near-empty): {small[:8]}")
        if hours:
            print(f"    last hour file {fmt(hours[-1][0])} UTC, size {hours[-1][1]} B, mtime {fmt(hours[-1][2])} UTC")
    print("\nCAVEAT: a chunk's name is its write time, so a gap means nothing was written; the recorder may have"
          " run with a logged reconnect instead (see data/logs). Processes checked separately with ps.")


if __name__ == "__main__":
    main()
