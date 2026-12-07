"""Kalshi KXBTC15M maker census pilot: context for E2, not a gate (Kalshi is not our venue).

Public, unauthenticated endpoints only (trade-api v2: /markets, /markets/trades). Each
Kalshi print names the taker's side (taker_outcome_side), so maker P&L per print is
c * (y - Y) when the taker bought Yes and c * (Y - y) otherwise, at Yes price y and
settlement Y. KXBTC15M charges makers nothing (fee_type "quadratic"), so this is maker
net of fees, before any incentive payment. Block trades are excluded. Kalshi prints carry
no account IDs, so there is no wallet split.

Buckets, bootstrap and the E2 rule are the international census's own (census/,
config/research.toml, product btc-15m), so the numbers compare like for like.

  uv run python scripts/kalshi_pilot.py markets --days 30
  uv run python scripts/kalshi_pilot.py trades --tickers scripts/kalshi_pilot_tickers.txt
  uv run python scripts/kalshi_pilot.py census [--json reports/kalshi_pilot.json]

Data goes to <data root>/kalshi/btc-15m/: markets.json and trades/<ticker>.json.gz,
each trade stored as [created_time, count_fp, yes_price_dollars, taker_outcome_side,
is_block_trade]. Results: docs/results/kalshi_pilot_btc15m.md.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from census.maker_census import (  # noqa: E402
    CensusParams,
    block_table,
    bucket_table,
    e2_decision,
    hour_block,
    moneyness_bucket,
    moneyness_order,
    stat_for,
    target_filter,
    time_bucket,
    time_bucket_order,
)
from config import loader  # noqa: E402

API = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"
UA = {"User-Agent": "pair-ladder/0.1 (research)"}
MIN_GAP_S = 0.11  # one client stays under Kalshi's Basic read budget


class Http:
    def __init__(self) -> None:
        self.requests, self.retries, self._last = 0, 0, 0.0

    def get(self, path: str, q: dict) -> dict:
        url = f"{API}{path}?{urllib.parse.urlencode(q)}"
        for attempt in range(12):
            wait = MIN_GAP_S - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.requests += 1
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                            timeout=30) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code != 429 and e.code < 500:
                    raise
            except (urllib.error.URLError, TimeoutError, OSError, ValueError,
                    http.client.HTTPException):
                pass
            self.retries += 1
            time.sleep(min(30, 2**attempt))
        raise RuntimeError(f"gave up on {url}")


def cmd_markets(a: argparse.Namespace, root: Path) -> None:
    h, rows, cur = Http(), [], None
    lo = int(time.time() - a.days * 86400)
    while True:
        q = {"series_ticker": SERIES, "status": "settled", "min_close_ts": lo, "limit": 1000}
        if cur:
            q["cursor"] = cur
        d = h.get("/markets", q)
        rows += d.get("markets", [])
        cur = d.get("cursor")
        if not cur or not d.get("markets"):
            break
    root.mkdir(parents=True, exist_ok=True)
    (root / "markets.json").write_text(json.dumps(rows))
    print(f"{len(rows)} settled {SERIES} markets, {h.requests} requests")


def cmd_trades(a: argparse.Namespace, root: Path) -> None:
    h = Http()
    out = root / "trades"
    out.mkdir(parents=True, exist_ok=True)
    tickers = [t.strip() for t in Path(a.tickers).read_text().split() if t.strip()]
    for t in tickers:
        p = out / f"{t}.json.gz"
        if p.exists():
            continue
        rows, cur = [], None
        while True:
            q = {"ticker": t, "limit": 1000}
            if cur:
                q["cursor"] = cur
            d = h.get("/markets/trades", q)
            rows += d.get("trades", [])
            cur = d.get("cursor")
            if not cur or not d.get("trades"):
                break
        cols = [[x["created_time"], x["count_fp"], x["yes_price_dollars"],
                 x["taker_outcome_side"], int(x["is_block_trade"])] for x in rows]
        tmp = p.with_suffix(".tmp")
        with gzip.open(tmp, "wt") as f:
            json.dump(cols, f)
        os.replace(tmp, p)
        print(f"{t}: {len(rows)} trades ({h.requests} requests, {h.retries} retries)",
              flush=True)


def _ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def load_fills(root: Path) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Fills in the census frame's terms (window_start, sec, p_up, size, maker_pnl) and
    one row per settled window in the sample."""
    mk = {m["ticker"]: m for m in json.loads((root / "markets.json").read_text())}
    frames, wins = [], []
    for p in sorted((root / "trades").glob("*.json.gz")):
        m = mk[p.name.removesuffix(".json.gz")]
        if m["result"] not in ("yes", "no"):
            continue
        t0, t1 = _ts(m["open_time"]), _ts(m["close_time"])
        if t1 - t0 != 900:
            raise ValueError(f"{m['ticker']}: window is {t1 - t0} s, expected 900")
        y_won = 1.0 if m["result"] == "yes" else 0.0
        with gzip.open(p, "rt") as f:
            rows = json.load(f)
        wins.append({"window_start": t0, "ticker": m["ticker"], "up_won": y_won == 1.0,
                     "volume": float(m["volume_fp"])})
        if not rows:
            continue
        df = pl.DataFrame(rows, schema=["created", "c", "y", "taker", "block"], orient="row")
        frames.append(df.with_columns(window_start=pl.lit(t0), Y=pl.lit(y_won)))
    raw = pl.concat(frames)
    n_block = int(raw["block"].sum())
    fills = (
        raw.filter(pl.col("block") == 0)
        .with_columns(
            size=pl.col("c").cast(pl.Float64),
            p_up=pl.col("y").cast(pl.Float64),
            ts=pl.col("created").str.to_datetime(time_zone="UTC").dt.epoch("ms") / 1000,
        )
        .with_columns(
            sec=pl.col("ts") - pl.col("window_start"),
            maker_pnl=pl.when(pl.col("taker") == "yes")
            .then(pl.col("size") * (pl.col("p_up") - pl.col("Y")))
            .otherwise(pl.col("size") * (pl.col("Y") - pl.col("p_up"))),
        )
    )
    bad = fills.filter(~pl.col("taker").is_in(["yes", "no"]))
    if bad.height:
        raise ValueError(f"{bad.height} prints with unknown taker side")
    print(f"{len(wins)} windows, {raw.height:,} prints ({n_block:,} block prints excluded)")
    return fills, pl.DataFrame(wins).sort("window_start")


def _fmt(lab: str, s) -> str:
    return (f"  {lab:22s} {s.edge_c:+.3f} [{s.lo_c:+.3f}, {s.hi_c:+.3f}]  "
            f"contracts/window {s.shares / s.n_windows:>11,.0f}")


def cmd_census(a: argparse.Namespace, root: Path, cfg: dict) -> None:
    prod = loader.product(cfg, "btc-15m")
    p = CensusParams.from_config(cfg)
    rng = np.random.default_rng(p.bootstrap_seed)
    fills, wins = load_fills(root)
    windows = wins["window_start"].to_numpy()
    fills = fills.with_columns(
        time_bucket=time_bucket(prod), mny_bucket=moneyness_bucket(p.moneyness_edges),
        hour_block=hour_block(p.hour_block_h), target=target_filter(prod, p),
        notional=pl.col("size") * pl.col("p_up"))
    allstat = stat_for(fills, windows, p, rng)
    tgt = fills.filter(pl.col("target"))
    tstat = stat_for(tgt, windows, p, rng)
    verdict = e2_decision(tstat, p)
    per_w = fills.group_by("window_start").agg(P=pl.col("maker_pnl").sum())
    pos = float((per_w["P"] > 0).mean())
    print(f"window starts {datetime.fromtimestamp(windows.min(), UTC):%Y-%m-%d %H:%M} to "
          f"{datetime.fromtimestamp(windows.max(), UTC):%Y-%m-%d %H:%M} UTC")
    print(f"yes-notional/window ${fills['notional'].sum() / len(windows):,.0f}; "
          f"windows with maker P&L > 0: {pos:.0%}; up won {wins['up_won'].mean():.3f}")
    print(_fmt("ALL makers", allstat))
    print(_fmt("E2 TARGET", tstat), f" -> {verdict.decision}: {'; '.join(verdict.reasons)}")
    tables = {
        "moneyness |p-0.5|": bucket_table(fills, "mny_bucket", moneyness_order(
            p.moneyness_edges), windows, p, rng),
        "seconds into window": bucket_table(fills, "time_bucket", time_bucket_order(prod),
                                            windows, p, rng),
        "UTC block (window start)": bucket_table(
            fills, "hour_block", sorted(fills["hour_block"].unique().to_list()), windows, p,
            rng),
        "E2 target by block": block_table(tgt, windows, p, rng, block_s=86400 * 3),
    }
    for title, rows in tables.items():
        print(title)
        for lab, s in rows:
            print(_fmt(lab, s))
    if a.json:
        out = {"windows": len(windows), "all": allstat.__dict__, "e2": tstat.__dict__,
               "e2_decision": verdict.decision, "windows_positive": pos,
               "tables": {k: {lab: s.__dict__ for lab, s in v} for k, v in tables.items()}}
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps(out, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default="research")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("markets", help="list settled KXBTC15M markets")
    m.add_argument("--days", type=float, default=30)
    t = sub.add_parser("trades", help="fetch every print of the listed tickers")
    t.add_argument("--tickers", default=str(Path(__file__).with_name(
        "kalshi_pilot_tickers.txt")))
    c = sub.add_parser("census", help="maker census over the fetched windows")
    c.add_argument("--json")
    a = ap.parse_args()
    cfg = loader.load(a.env)
    root = Path(cfg["data"]["root"]) / "kalshi" / "btc-15m"
    if a.cmd == "markets":
        cmd_markets(a, root)
    elif a.cmd == "trades":
        cmd_trades(a, root)
    else:
        cmd_census(a, root, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
