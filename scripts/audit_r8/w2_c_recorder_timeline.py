"""W2-6b: recorder health by UTC hour from the logs, next to what was written.

Log lines are local time (EST, UTC-5 in December); converted here. Per UTC hour: sleep gaps
("process did not run"), subscription rejects ("max subscriptions per connection reached"),
socket closes and opens, and the rows/bytes written (raw_ws hour file size, trades and books
parquet chunks, stream-brti proxy chunks, signals raw hour file size).
Run: uv run python scripts/audit_r8/w2_c_recorder_timeline.py
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOGS = sorted((ROOT / "data" / "logs").glob("us_record_*.log")) + sorted((ROOT / "data" / "logs").glob("signals_*.log"))
LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ (\w+) (\S+): (.*)$")
START = dt.datetime(2026, 12, 7, 18, 0)  # UTC-naive, shown from here


def utc_of_local(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S") + dt.timedelta(hours=5)


def main() -> None:
    kinds: dict[dt.datetime, Counter] = {}
    for p in LOGS:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            m = LINE.match(line)
            if not m:
                continue
            t = utc_of_local(m.group(1)).replace(minute=0, second=0)
            if t < START:
                continue
            msg = m.group(4)
            c = kinds.setdefault(t, Counter())
            if "process did not run" in msg:
                c["sleep gaps"] += 1
                m2 = re.search(r"for ([\d.]+) s", msg)
                if m2:
                    c["sleep s"] += float(m2.group(1))
            if "max subscriptions" in msg:
                c["sub rejects"] += 1
            if "socket" in msg and "open (" in msg:
                c["socket opens"] += 1
            if "ConnectionClosed" in msg:
                c["socket closes"] += 1
            if "coinbase stream" in msg:
                c["coinbase errors"] += 1
    raw = Counter()
    for p in (ROOT / "data" / "us" / "raw_ws").glob("date=*/*.jsonl.gz"):
        d = dt.datetime.fromisoformat(p.parent.name.removeprefix("date=")) + dt.timedelta(hours=int(p.name.split(".")[0]))
        if d >= START:
            raw[d] = p.stat().st_size
    trades = Counter()
    for p in (ROOT / "data" / "us" / "btc-5m" / "trades").glob("date=*/*.parquet"):
        t = dt.datetime.fromtimestamp(int(p.stem) / 1000, dt.UTC).replace(tzinfo=None).replace(minute=0, second=0, microsecond=0)
        if t >= START:
            trades[t] += 1
    proxy = Counter()
    for p in (ROOT / "data" / "index" / "btc-usd" / "brti_proxy_ws").glob("date=*/*.parquet"):
        t = dt.datetime.fromtimestamp(int(p.stem) / 1000, dt.UTC).replace(tzinfo=None).replace(minute=0, second=0, microsecond=0)
        if t >= START:
            proxy[t] += 1
    hours = sorted(set(kinds) | set(raw) | set(trades) | set(proxy))
    hdr = (f"{'UTC hour':<17}{'sleep#':>7}{'sleep s':>9}{'subrej':>8}{'opens':>7}{'closes':>8}"
           f"{'raw_ws KB':>11}{'trade chunks':>14}{'proxy chunks':>14}{'signals KB':>12}")
    print(hdr)
    for h in hours:
        c = kinds.get(h, Counter())
        raw_kb = raw.get(h, 0) / 1024
        print(f"{h:%m-%d %H:00}     {c['sleep gaps']:>7}{c['sleep s']:9.0f}{c['sub rejects']:8d}{c['socket opens']:7d}"
              f"{c['socket closes']:8d}{raw_kb:11.0f}{trades.get(h, 0):14d}{proxy.get(h, 0):14d}")
    print("\nsignals raw hour files are not in this table (see w2_c_recorder_gaps.py); coinbase error lines are in "
          "data/logs/signals_*.log. Sleep gaps are the recorder's own 'process did not run' lines (macOS suspend).")


if __name__ == "__main__":
    main()
