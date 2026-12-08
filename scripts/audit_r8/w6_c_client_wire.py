"""W6 audit: what UsClient puts on the wire, checked with an in-process httpx.MockTransport.

No socket is opened: every request is captured by the mock and answered locally. A throwaway
Ed25519 key (generated here, never the Keychain key) signs the requests, and the signature is
verified with its public key to confirm the signing string (timestamp, method, path without
query). Checks:
  - a create or modify with a guard that refuses, or with no guard, sends nothing
  - a create that gets HTTP 500 is sent once (OrderStateUnknown, no blind retry)
  - public market calls carry no X-PM-* headers; keyed calls carry all three
  - a 307 redirect is not followed (signed headers are not forwarded to another host)
  - preview() is a keyed POST that the guard does not see (reported, not a placed order)

Run: uv run python scripts/audit_r8/w6_c_client_wire.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from venues.pm_us.auth import Signer  # noqa: E402
from venues.pm_us.client import OrderStateUnknown, UsClient, UsSettings  # noqa: E402

SLUG = "cpc-btc-updown-5m-audit"
REQ = {"marketSlug": SLUG, "intent": "ORDER_INTENT_BUY_LONG", "type": "ORDER_TYPE_LIMIT",
       "price": {"value": "0.50", "currency": "USD"}, "quantity": 1.0}


def settings(max_retries: int = 0) -> UsSettings:
    return UsSettings(api_base="https://api.test.invalid", gateway_base="https://gw.test.invalid",
                      ws_base="wss://ws.test.invalid", requests_per_second=1000.0,
                      max_concurrency=4, timeout_s=5.0, max_retries=max_retries,
                      user_agent="audit/0")


class Recorder:
    def __init__(self, status: int = 200, body: dict | None = None,
                 redirect: str | None = None) -> None:
        self.seen: list[httpx.Request] = []
        self.status, self.body, self.redirect = status, body or {}, redirect

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.redirect:
            return httpx.Response(307, headers={"Location": self.redirect})
        return httpx.Response(self.status, json=self.body)


def make(rec: Recorder, signer: Signer | None, guard=None, retries: int = 0) -> UsClient:
    return UsClient(settings(retries), signer, guard,
                    transport=httpx.MockTransport(rec))


async def expect_refusal(label: str, coro) -> None:
    try:
        await coro
        print(f"  {label}: NO ERROR")
    except Exception as e:  # noqa: BLE001 - print the type only
        print(f"  {label}: raised {type(e).__name__}")


def refuse_guard(req: dict) -> None:
    raise RuntimeError("audit guard refused")


async def main() -> None:
    key = Ed25519PrivateKey.generate()
    signer = Signer("audit-test-key", key)
    pub = key.public_key()

    print("1. Writes with a refusing guard or no guard: nothing reaches the transport")
    rec = Recorder(body={"order": {"id": "x"}})
    async with make(rec, signer, refuse_guard) as c:
        await expect_refusal("create, guard refuses", c.create(dict(REQ)))
        await expect_refusal("modify, guard refuses", c.modify("o1", dict(REQ), REQ["intent"]))
    async with make(rec, signer, None) as c:
        await expect_refusal("create, no guard configured", c.create(dict(REQ)))
        await expect_refusal("modify, no guard configured", c.modify("o1", dict(REQ),
                                                                     REQ["intent"]))
    print(f"  requests that reached the transport: {len(rec.seen)} (expect 0)")

    print("\n2. Writes with a passing guard: one request each, guard sees the request")
    seen_by_guard: list[dict] = []
    rec = Recorder(body={"order": {"id": "o-1"}})
    async with make(rec, signer, seen_by_guard.append) as c:
        await c.create(dict(REQ))
        await c.modify("o-1", dict(REQ), REQ["intent"])
    print(f"  guard calls: {len(seen_by_guard)} (create, modify); transport calls: {len(rec.seen)}")
    print(f"  modify guard request carries intent: {'intent' in seen_by_guard[-1]}")

    print("\n3. A create answered with HTTP 500 is sent once and raises OrderStateUnknown")
    rec = Recorder(status=500, body={"error": "boom"})
    async with make(rec, signer, lambda r: None, retries=3) as c:
        try:
            await c.create(dict(REQ))
            print("  no error raised")
        except OrderStateUnknown:
            print("  OrderStateUnknown raised")
    print(f"  create transport calls with max_retries=3: {len(rec.seen)} (expect 1)")
    rec = Recorder(status=500, body={"error": "boom"})
    async with make(rec, signer, None, retries=2) as c:
        try:
            await c.market(SLUG)
        except Exception as e:  # noqa: BLE001
            print(f"  public GET after 500s raised {type(e).__name__}")
    print(f"  public GET transport calls with max_retries=2: {len(rec.seen)} (retries, expect 3)")

    print("\n4. Headers: public calls carry no credentials, keyed calls carry all three")
    rec = Recorder(body={"markets": []})
    async with make(rec, signer, None) as c:
        await c.markets(limit=1)
    h = rec.seen[-1].headers
    print("  public GET /v1/markets X-PM-* present:",
          sorted(k for k in h if k.lower().startswith("x-pm-")) or "none")
    rec = Recorder(body={"balances": []})
    async with make(rec, signer, None) as c:
        await c.balances()
    h = rec.seen[-1].headers
    names = sorted(k for k in h if k.lower().startswith("x-pm-"))
    print("  keyed GET /v1/account/balances X-PM-* present:", names)
    print("  Idempotency-Key sent on creates only (checked in step 5)")

    print("\n5. Signature verifies over timestamp + METHOD + path, query excluded")
    rec = Recorder(body={"orders": []})
    async with make(rec, signer, None) as c:
        await c.open_orders([SLUG])
    r = rec.seen[-1]
    ts = r.headers["X-PM-Timestamp"]
    sig = base64.b64decode(r.headers["X-PM-Signature"])
    path = r.url.path
    msg_path = f"{ts}GET{path}".encode()
    try:
        pub.verify(sig, msg_path)
        print(f"  signature over '{{ts}}GET{path}' verifies (query excluded): True")
    except InvalidSignature:
        print("  signature over path does NOT verify")
    try:
        pub.verify(sig, f"{ts}GET{r.url.raw_path.decode()}".encode())
        print("  signature also verifies with the query string included (unexpected)")
    except InvalidSignature:
        print("  signature with query included: does not verify (as the docstring says)")
    rec = Recorder(body={"order": {"id": "o-1"}})
    async with make(rec, signer, lambda r: None) as c:
        await c.create(dict(REQ))
    r = rec.seen[-1]
    print("  create headers:", sorted(k for k in r.headers if k.lower().startswith(
        ("x-pm-", "idempotency"))))
    print("  create body keys:", sorted(json.loads(r.content).keys()))

    print("\n6. Redirects are not followed (a 307 to another host is not re-sent signed)")
    rec = Recorder(redirect="https://evil.test.invalid/steal")
    async with make(rec, signer, None) as c:
        try:
            await c.balances()
        except Exception as e:  # noqa: BLE001
            print(f"  keyed GET with 307: raised {type(e).__name__}")
    print(f"  transport calls: {len(rec.seen)} (expect 1; hosts: "
          f"{sorted({str(x.url.host) for x in rec.seen})})")

    print("\n7. preview() is a keyed POST that the guard never sees")
    guard_calls: list[dict] = []
    rec = Recorder(body={"preview": {}})
    async with make(rec, signer, guard_calls.append) as c:
        await c.preview(dict(REQ))
    print(f"  preview transport calls: {len(rec.seen)}, guard calls: {len(guard_calls)}, "
          f"path: {rec.seen[-1].url.path} (no order is placed by its name; the venue's semantics "
          "are not in the repo)")

    print("\n8. cancel and cancel-all are unguarded by design (they only reduce exposure)")
    rec = Recorder(body={"canceledOrderIds": ["o-1"]})
    async with make(rec, signer, refuse_guard) as c:
        await c.cancel("o-1", SLUG)
        ids = await c.cancel_all([SLUG])
    print(f"  cancel and cancel_all sent with a refusing guard: {len(rec.seen)} requests, "
          f"cancel_all returned {ids}")


if __name__ == "__main__":
    asyncio.run(main())
