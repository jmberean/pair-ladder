"""E4 latency report from the Polymarket US raw log (plan_v2.md section 11).

  book lag    receive time minus the frame's transactTime, counting only frames with a
              new transactTime (the venue also resends unchanged books at intervals,
              which carry the old time) and only while the market is open (books of
              windows that have not opened are frozen)
  print lag   receive time minus the print's tradeTime
  clock       NTP offsets the recorder logged (lags above include this offset)
  gaps        connects, disconnects and sleep gaps the recorder logged
  rest        round-trip times of public GETs, measured now

Lags mix network, venue publishing and clock offset; the Phase 1 gate wants the clock
offset p99 under 5 ms, so read lags together with the clock lines.
"""

from __future__ import annotations

import gzip
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import numpy as np

from recorder.us_stream import iso_ms


def _pct(x: list[float]) -> dict[str, float] | None:
    if not x:
        return None
    a = np.asarray(x, dtype=float)
    return {"n": int(a.size), "p50": float(np.percentile(a, 50)),
            "p90": float(np.percentile(a, 90)), "p99": float(np.percentile(a, 99)),
            "max": float(a.max())}


@dataclass
class LatencyReport:
    files: int = 0
    book_lag_ms: dict | None = None
    print_lag_ms: dict | None = None
    clock_offset_ms: dict | None = None
    events: dict[str, int] = field(default_factory=dict)
    gap_s_total: float = 0.0
    rest_rtt_ms: dict | None = None


def from_raw(root: Path, day: str, book_every: int = 10) -> LatencyReport:
    """Lags from one UTC day of raw log (every `book_every`-th book frame)."""
    rep = LatencyReport()
    books, prints, clock = [], [], []
    nb = 0
    last_tt: dict[str, int] = {}
    for f in sorted((Path(root) / "us" / "raw_ws" / f"date={day}").glob("*.jsonl.gz")):
        rep.files += 1
        with gzip.open(f, "rt") as fh:
            for line in fh:
                if '"marketData"' in line:
                    nb += 1
                    if nb % book_every:
                        continue
                r = json.loads(line)
                recv = r["recv_ms"]
                if "event" in r:
                    ev = r["event"]
                    k = ev.get("event", "?")
                    rep.events[k] = rep.events.get(k, 0) + 1
                    if k == "clock":
                        clock.append(ev["offset_ms"])
                    elif k == "gap":
                        rep.gap_s_total += ev.get("seconds", 0.0)
                    continue
                m = r.get("msg") or {}
                if "trade" in m:
                    t = iso_ms(m["trade"].get("tradeTime"))
                    if t is not None:
                        prints.append(recv - t)
                elif "marketData" in m:
                    md = m["marketData"]
                    t = iso_ms(md.get("transactTime"))
                    slug = md.get("marketSlug")
                    if (t is not None and last_tt.get(slug) != t
                            and md.get("state") == "MARKET_STATE_OPEN"):
                        last_tt[slug] = t
                        books.append(recv - t)
    rep.book_lag_ms, rep.print_lag_ms = _pct(books), _pct(prints)
    rep.clock_offset_ms = _pct(clock)
    return rep


def rest_rtt(url: str, n: int = 20, user_agent: str = "pair-ladder/0.1 (research)") -> dict:
    """Round trips of a public GET over one kept-alive connection (first one dropped)."""
    out = []
    with httpx.Client(headers={"User-Agent": user_agent}, timeout=10.0) as c:
        for i in range(n + 1):
            t0 = time.perf_counter()
            c.get(url)
            if i:
                out.append((time.perf_counter() - t0) * 1000)
            time.sleep(0.2)
    return _pct(out)
