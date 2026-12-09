"""Passive RFQ log for Polymarket US: read-only, our own key, no orders, no RFQs, no quotes.

Answers three questions (Dec 8, 2026): does a retail key get the RFQ channel, does it see the
market's RFQs or only its own, and is there single-leg BTC Up/Down RFQ flow or only combos.

1. REST snapshot (once): GET /v1/rfqs/trades and GET /v1/rfqs (each limited to 1 req/s by the
   venue; we make one call each, 2 s apart).
2. Private WebSocket, subscribed ONLY to SUBSCRIPTION_TYPE_RFQ; only crypto RFQs, their closes
   and all RFQ trade prints are kept (sports parlays are dropped) (no marketSlugs, per
   docs.polymarket.us/api-reference/websocket/private.md). Every frame is kept raw with its
   receive time. Protocol pings every 20 s; reconnect with backoff.

Writes data/us/rfq/rest_<ts>.json and data/us/rfq/ws_<date>.jsonl. Sends nothing but the
subscribe message and pings. Run under caffeinate:

    uv run python scripts/rfq_passive_log.py [--duration 86400] [--rest-only]
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from websockets.asyncio.client import connect

from config.loader import load
from venues.pm_us.auth import load_signer
from venues.pm_us.client import UsClient, UsSettings
from venues.pm_us.ws import PRIVATE_PATH

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "us" / "rfq"
SUB = {"subscribe": {"requestId": "pl-rfq-log", "subscriptionType": "SUBSCRIPTION_TYPE_RFQ"}}


async def rest_snapshot(client: UsClient) -> dict:
    out: dict = {"t": time.time()}
    for i, path in enumerate(("/v1/rfqs/trades", "/v1/rfqs")):
        if i:
            await asyncio.sleep(2.0)          # venue limit: 1 req/s per endpoint
        try:
            out[path] = await client._call("GET", path, retry=False)
        except Exception as e:  # a permission error is itself an answer
            out[path] = {"error": repr(e)[:800]}
    return out


def keep_frame(text: str, kept: set[str]) -> bool:
    """Keep crypto RFQs (single-leg or any Up/Down leg), their closes, and every RFQ trade print.
    Sports parlays are ~99% of the flow (about 1 GB an hour) and are dropped."""
    if '"rfqEvent"' not in text:
        return True                       # errors, acks, anything unexpected
    if '"rfqTrade"' in text:
        return True
    if '"rfqCreated"' in text:
        if "updown" not in text:
            return False
        with contextlib.suppress(Exception):
            kept.add(json.loads(text)["rfqEvent"]["rfqCreated"]["rfq"]["id"])
        return True
    if '"rfqClosed"' in text:
        return any(i in text for i in kept) if kept else False
    return "updown" in text


async def ws_log(ws_base: str, signer, duration: float) -> None:
    end = time.monotonic() + duration
    kept: set[str] = set()
    backoff = 1.0
    while time.monotonic() < end:
        day = datetime.now(UTC).strftime("%Y%m%d")
        path = OUT / f"ws_{day}.jsonl"
        try:
            async with connect(ws_base + PRIVATE_PATH,
                               additional_headers=signer.headers("GET", PRIVATE_PATH),
                               open_timeout=10, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(json.dumps(SUB))
                with path.open("a") as f:
                    f.write(json.dumps({"t": time.time(), "event": "connected+subscribed"}) + "\n")
                print(f"{datetime.now():%H:%M:%S} connected, subscribed to RFQ", flush=True)
                backoff = 1.0
                while time.monotonic() < end:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), max(1.0, end - time.monotonic()))
                    except TimeoutError:
                        break
                    text = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
                    if not keep_frame(text, kept):
                        continue
                    with path.open("a") as f:
                        f.write(json.dumps({"t": time.time(), "raw": text}) + "\n")
        except Exception as e:  # rejected, closed or dropped: log it and retry
            with path.open("a") as f:
                rec = {"t": time.time(), "event": "error", "err": repr(e)[:500]}
                f.write(json.dumps(rec) + "\n")
            print(f"{datetime.now():%H:%M:%S} socket error: {e!r}"[:300], flush=True)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=86400)
    ap.add_argument("--rest-only", action="store_true")
    a = ap.parse_args()
    cfg = load("live_us")
    signer = load_signer(cfg)
    settings = UsSettings.from_config(cfg)
    OUT.mkdir(parents=True, exist_ok=True)
    async with UsClient(settings, signer) as client:
        snap = await rest_snapshot(client)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (OUT / f"rest_{stamp}.json").write_text(json.dumps(snap, indent=1))
    for k, v in snap.items():
        if k != "t":
            print(k, "->", json.dumps(v)[:600], flush=True)
    if not a.rest_only:
        with contextlib.suppress(KeyboardInterrupt):
            await ws_log(settings.ws_base, signer, a.duration)


if __name__ == "__main__":
    asyncio.run(main())
