"""Polymarket US private WebSocket (orders, positions, balances).

Handshake: the same three auth headers as REST, signing "GET" and the WebSocket path.
Subscribe: {"subscribe": {"requestId", "subscriptionType", "marketSlugs"}} (SDK 2.4.1).
The server sends {"heartbeat": {}}; the docs give no reply format, so heartbeats are
counted and otherwise ignored. Messages are kept raw with receive times: field names on
the wire are VERIFY (the docs mix camelCase and snake_case).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field

from websockets.asyncio.client import connect

from venues.pm_us.auth import Signer

log = logging.getLogger(__name__)

PRIVATE_PATH = "/v1/ws/private"


@dataclass
class PrivateStream:
    ws_base: str
    signer: Signer
    slugs: list[str]
    messages: list[tuple[float, dict]] = field(default_factory=list)
    heartbeats: int = 0
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    error: str | None = None
    _task: asyncio.Task | None = None

    async def _run(self) -> None:
        headers = self.signer.headers("GET", PRIVATE_PATH)
        try:
            async with connect(self.ws_base + PRIVATE_PATH, additional_headers=headers,
                               open_timeout=10) as ws:
                for i, kind in enumerate(("SUBSCRIPTION_TYPE_ORDER",
                                          "SUBSCRIPTION_TYPE_POSITION",
                                          "SUBSCRIPTION_TYPE_ACCOUNT_BALANCE")):
                    sub = {"requestId": f"pl-{i}", "subscriptionType": kind}
                    if kind != "SUBSCRIPTION_TYPE_ACCOUNT_BALANCE" and self.slugs:
                        sub["marketSlugs"] = self.slugs
                    await ws.send(json.dumps({"subscribe": sub}))
                self.connected.set()
                async for raw in ws:
                    msg = json.loads(raw)
                    if "heartbeat" in msg:
                        self.heartbeats += 1
                        continue
                    self.messages.append((time.time(), msg))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # recorded for the probe report
            self.error = repr(e)
            self.connected.set()
            log.warning("private stream ended: %r", e)

    async def __aenter__(self) -> PrivateStream:
        self._task = asyncio.create_task(self._run())
        await asyncio.wait_for(self.connected.wait(), 15)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def mentions(self, order_id: str) -> list[tuple[float, dict]]:
        return [(t, m) for t, m in self.messages if order_id in json.dumps(m)]
