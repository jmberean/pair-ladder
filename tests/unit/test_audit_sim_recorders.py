"""Codex audit #36 (SIGTERM flush for the BRTI stream and signal recorders) and #37 (replayed
prints are parsed once). The signal tests run the recorder in a subprocess with a fake feed
and a temp directory: no network, no real recorder process."""

from __future__ import annotations

import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import polars as pl

from recorder.us_stream import RecordParams, UsRecorder, parse_trade
from venues.pm_us.ws import TRADE

REPO = Path(__file__).resolve().parents[2]

SIGNAL_CHILD = textwrap.dedent('''
    import asyncio, sys
    import httpx
    from recorder.signals import SignalParams, SignalRecorder

    root = sys.argv[1]
    p = SignalParams(data_root=root, coinbase_ws="wss://unused.invalid",
                     coinbase_products=("BTC-USD",), kalshi_api="", kalshi_series="",
                     kalshi_poll_s=1.0, kalshi_discover_s=1.0, raw_flush_s=3600.0,
                     flush_s=3600.0, stall_s=5.0, user_agent="test", kalshi_enabled=False)

    class Fake(SignalRecorder):
        async def coinbase(self):
            self.bufs[("coinbase", "trades")].append({
                "recv_ms": 1_700_000_000_000, "ts_ns": 1, "product": "BTC-USD",
                "trade_id": "t-1", "price": 50000.0, "size": 0.1, "side": "BUY",
                "taker_buys": False})
            print("ready", flush=True)
            await asyncio.sleep(3600)

    async def main():
        async with httpx.AsyncClient() as h:
            await Fake(p, h).run(None)
        print("stopped", flush=True)

    asyncio.run(main())
''')

STREAM_CHILD = textwrap.dedent('''
    import asyncio, sys, tomllib
    from pathlib import Path
    import index.stream_recorder as sr
    from recorder.store import Store

    root = Path(sys.argv[1])
    cfg = tomllib.loads(Path("config/research.toml").read_text())
    cfg["data"]["root"] = str(root)

    async def fake_task(*args):
        # the feed: no connection; it only waits for the stop event (last argument)
        print("ready", flush=True)
        await args[-1].wait()

    sr.run_feed = fake_task
    sr.run_deep_supplement = fake_task
    rec = sr.StreamRecorder(cfg, Store(root, "btc-usd", venue="index"), sample_ms=200,
                            flush_every_s=3600)
    asyncio.run(rec.run(None, warmup_s=0.2))
    print("stopped", flush=True)
''')


def _run_until_sigterm(script: str, root: Path) -> tuple[int, str]:
    proc = subprocess.Popen([sys.executable, "-c", script, str(root)], cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        time.sleep(0.5)                      # let a few samples and rows accumulate
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    return proc.returncode, err


def test_sigterm_flushes_signal_rows(tmp_path: Path) -> None:
    rc, err = _run_until_sigterm(SIGNAL_CHILD, tmp_path)
    assert rc == 0, err
    files = list((tmp_path / "signals" / "coinbase" / "trades").glob("date=*/*.parquet"))
    assert files, "the in-memory trade row was lost on SIGTERM"
    assert pl.read_parquet(files[0]).height == 1


def test_sigterm_flushes_stream_brti_rows(tmp_path: Path) -> None:
    rc, err = _run_until_sigterm(STREAM_CHILD, tmp_path)
    assert rc == 0, err
    files = list((tmp_path / "index" / "btc-usd" / "brti_proxy_ws").glob("date=*/*.parquet"))
    assert files, "the proxy rows were lost on SIGTERM"
    assert pl.read_parquet(files[0]).height > 0


# ---- #37: replayed prints ------------------------------------------------------------------


def _trade_frame(trade_id: str, price: str = "0.75") -> dict:
    return {"subscriptionType": TRADE, "requestId": "pl-t-1", "trade": {
        "marketSlug": "s5", "price": {"value": price, "currency": "USD"},
        "quantity": {"value": "6.72", "currency": "USD"},
        "tradeTime": "2026-12-06T17:26:14.223165905Z",
        "maker": {"side": "ORDER_SIDE_BUY"}, "taker": {"side": "ORDER_SIDE_SELL"},
        "id": trade_id}}


def _params(root: Path) -> RecordParams:
    return RecordParams(data_root=str(root), assets=("btc",), horizons=("5m",),
                        book_lead_s=120, lookahead_s=600,
                        slug_template="cpc-{asset}-updown-{horizon}-{t:%Y-%m-%d-%H%M}z",
                        levels=5, refresh_s=0.2, raw_flush_s=0.2, flush_s=0.5,
                        settle_delay_s=60, settle_retry_s=120, settle_per_refresh=20,
                        retire_grace_s=120, stall_s=5, max_backoff_s=0.2, rescan_days=2,
                        clock_check_s=3600, clock_server="127.0.0.1")


def _recorder(tmp_path: Path) -> UsRecorder:
    rec = UsRecorder(None, None, _params(tmp_path), "ws://unused.invalid")  # no network

    def place(row: dict) -> str:
        row["window_start"], row["sec"] = 0, 0.0
        return "btc-5m"

    rec._place_row = place  # type: ignore[method-assign]
    return rec


def test_replayed_trade_is_parsed_once(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    rec.on_frame(1_000, _trade_frame("E5MX1"), 0)
    rec.on_frame(2_000, _trade_frame("E5MX1"), 0)      # the same print after a reconnect
    assert len(rec.trades["btc-5m"]) == 1
    assert rec.stats.duplicate_trades == 1
    assert rec.stats.trades == 1


def test_distinct_trades_with_the_same_price_and_size_are_both_kept(tmp_path: Path) -> None:
    rec = _recorder(tmp_path)
    rec.on_frame(1_000, _trade_frame("E5MX1"), 0)
    rec.on_frame(1_000, _trade_frame("E5MX2"), 0)
    assert len(rec.trades["btc-5m"]) == 2
    assert rec.stats.duplicate_trades == 0


def test_loader_drops_repeated_trade_ids_and_keeps_order() -> None:
    from census.us_data import dedupe_prints

    row = parse_trade(_trade_frame("A"), 1)
    other = parse_trade(_trade_frame("B"), 2)
    df = pl.DataFrame([row, other, dict(row, recv_ms=3)])
    out = dedupe_prints(df)
    assert out["trade_id"].to_list() == ["A", "B"]
    nulls = pl.DataFrame({"slug": ["s", "s"], "trade_id": [None, None], "price": [0.5, 0.5]})
    assert dedupe_prints(nulls).height == 2             # rows without an id are kept
