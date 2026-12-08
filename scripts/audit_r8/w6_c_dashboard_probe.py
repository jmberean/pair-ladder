"""W6 audit: probe strategy/live/ui.py (Dashboard) over in-memory socket pairs.

No port is bound and nothing leaves the process: each request runs through Dashboard._handle on
an AF_UNIX socketpair. The app is a stub with the attributes the routes touch. Prints the HTTP
status for each probe so the Host, Origin, token and framing rules can be checked one by one.

Run: uv run python scripts/audit_r8/w6_c_dashboard_probe.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import socket
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from strategy.live import ui  # noqa: E402

PORT = 8765


class StubApp:
    def __init__(self) -> None:
        self.stop_request = False
        self.manual_pause = False
        self.wind_down = False
        self.cancel_request = False
        self.flatten_request = False
        self.actions: list[str] = []
        self.latched = True

    def reset_loss_halt(self, *, approved_by: str, note: str) -> None:
        # Stub of the halt reset: a latched halt is cleared; raises ValueError when none is.
        if not self.latched:
            raise ValueError("no daily loss halt is latched")
        self.latched = False

    def snapshot(self) -> dict:
        # Shape only: the real snapshot has no key, signature or header fields (app.py:3190+).
        return {"now": 0, "cash": 0.0, "position": 0.0, "stats": {}, "fills": [], "events": []}

    def log(self, kind: str, **kw) -> None:
        self.actions.append(kind)


async def send(dash: ui.Dashboard, raw: bytes) -> tuple[int | None, dict[str, str], bytes]:
    s1, s2 = socket.socketpair()
    sr, sw = await asyncio.open_connection(sock=s1)
    cr, cw = await asyncio.open_connection(sock=s2)
    task = asyncio.create_task(dash._handle(sr, sw))
    cw.write(raw)
    await cw.drain()
    data = await asyncio.wait_for(cr.read(), 10)
    cw.close()
    await task
    if not data:
        return None, {}, b""
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    hdrs = {k.strip().lower(): v.strip()
            for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
    return status, hdrs, body


def req(method: str, path: str, headers: dict[str, str], body: bytes = b"") -> bytes:
    lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers.items()]
    if body or method == "POST":
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


async def main() -> None:
    logging.getLogger("strategy.live.ui").setLevel(logging.CRITICAL)
    # Why a non-ASCII X-Token gets no answer: compare_digest refuses non-ASCII str operands.
    try:
        secrets.compare_digest("\xe9" * 4, "abcd")
        print("compare_digest with non-ASCII str: no error")
    except TypeError as e:
        print(f"compare_digest with non-ASCII str raises TypeError: {e}")
    app = StubApp()
    dash = ui.Dashboard(app, host="127.0.0.1", port=PORT)
    tok = dash.token
    good = f"127.0.0.1:{PORT}"

    print(f"default bind host: {dash.host!r}; cli.py:636 builds Dashboard(app, port=port) "
          "so the host stays 127.0.0.1")

    print("\n1. Host header on GET / and GET /api/state")
    for host in (good, f"localhost:{PORT}", "127.0.0.1", f"evil.com:{PORT}",
                 f"127.0.0.1:{PORT}.evil.com", f"LOCALHOST:{PORT}", f"[::1]:{PORT}", None):
        h = {"Host": host} if host is not None else {}
        st, _, _ = await send(dash, req("GET", "/", h))
        st2, _, _ = await send(dash, req("GET", "/api/state", h))
        print(f"  Host={host!r:<28} GET / -> {st}   GET /api/state -> {st2}")

    print("\n2. Origin on POST /api/pause with the right token and a good Host")
    for origin in (None, f"http://{good}", f"http://localhost:{PORT}", "null",
                   f"https://{good}", "http://evil.com", f"http://{good}.evil.com"):
        h = {"Host": good, "X-Token": tok}
        if origin is not None:
            h["Origin"] = origin
        app.manual_pause = False
        st, _, _ = await send(dash, req("POST", "/api/pause", h))
        print(f"  Origin={origin!r:<32} -> {st}  manual_pause set={app.manual_pause}")
    app.manual_pause = False
    await send(dash, req("POST", "/api/resume", {"Host": good, "X-Token": tok}))

    print("\n3. Token on POST /api/pause (good Host, no Origin)")
    wrong_same_len = "A" * len(tok)
    cases = {
        "no X-Token": {"Host": good},
        "wrong token, same length": {"Host": good, "X-Token": wrong_same_len},
        "empty X-Token": {"Host": good, "X-Token": ""},
        "token in query string only": None,
        "non-ASCII token (latin-1 byte 0xE9)": {"Host": good, "X-Token": "\xe9" * 4},
        "right token": {"Host": good, "X-Token": tok},
    }
    for label, h in cases.items():
        if h is None:
            raw = req("POST", f"/api/pause?X-Token={tok}", {"Host": good})
        else:
            raw = req("POST", "/api/pause", h)
        app.manual_pause = False
        st, _, _ = await send(dash, raw)
        print(f"  {label:<38} -> HTTP {st}  manual_pause set={app.manual_pause}")
    app.manual_pause = False
    await send(dash, req("POST", "/api/resume", {"Host": good, "X-Token": tok}))

    print("\n4. A local process (no Origin, no browser) fetching the token from GET /")
    st, hdrs, body = await send(dash, req("GET", "/", {"Host": good}))
    m = re.search(rb'const TOKEN = "([^"]+)"', body or b"")
    leaked = m.group(1).decode() if m else None
    print(f"  GET / -> {st}; token present in page without any credential: {leaked == tok}")
    st2, _, _ = await send(dash, req("POST", "/api/pause",
                                     {"Host": good, "X-Token": leaked or ""}))
    print(f"  POST /api/pause with that token -> {st2}")
    app.manual_pause = False
    await send(dash, req("POST", "/api/resume", {"Host": good, "X-Token": tok}))

    print("\n5. Browser cross-origin: CORS and framing headers on responses")
    st, hdrs, _ = await send(dash, req("GET", "/", {"Host": good}))
    for name in ("access-control-allow-origin", "x-frame-options", "content-security-policy",
                 "x-content-type-options", "referrer-policy", "cache-control"):
        print(f"  GET / header {name!r}: {hdrs.get(name)!r}")
    st, hdrs, _ = await send(dash, req("OPTIONS", "/api/pause", {
        "Host": good, "Origin": "http://evil.com",
        "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-token"}))
    print(f"  preflight OPTIONS /api/pause from evil.com -> {st}, "
          f"ACAO={hdrs.get('access-control-allow-origin')!r}")

    print("\n6. Malformed framing and bodies (must not hang or crash the server)")
    cases2 = {
        "Content-Length: abc": (f"POST /api/pause HTTP/1.1\r\nHost: {good}\r\n"
                                f"X-Token: {tok}\r\nContent-Length: abc\r\n\r\n").encode(),
        "Content-Length: -5": (f"POST /api/pause HTTP/1.1\r\nHost: {good}\r\n"
                               f"X-Token: {tok}\r\nContent-Length: -5\r\n\r\n").encode(),
        "no Host header": (b"GET /api/state HTTP/1.1\r\n\r\n"),
        "reset-loss with body that is not JSON": req(
            "POST", "/api/reset-loss", {"Host": good, "X-Token": tok}, b"{not json"),
        "reset-loss without note": req(
            "POST", "/api/reset-loss", {"Host": good, "X-Token": tok}, b"{}"),
        "reset-loss with note, halt latched": req(
            "POST", "/api/reset-loss", {"Host": good, "X-Token": tok},
            b'{"note": "checked the ledger"}'),
        "approve-rule with non-object JSON": req(
            "POST", "/api/approve-rule", {"Host": good, "X-Token": tok}, b"[1,2]"),
    }
    for label, raw in cases2.items():
        st, _, body = await send(dash, raw)
        detail = body[:80].decode(errors="replace") if body else ""
        print(f"  {label:<46} -> HTTP {st} {detail}")

    print("\n7. Information in GET /api/state (names only, no values printed)")
    st, _, body = await send(dash, req("GET", "/api/state", {"Host": good}))
    keys = sorted(json.loads(body).keys()) if st == 200 else []
    print(f"  top-level keys served to any client that passes the Host check: {len(keys)}")
    print("  any key name containing key/secret/token/signature/account/wallet: "
          f"{[k for k in keys if re.search(r'key|secret|token|sig|account|wallet', k, re.I)]}")

    print("\n8. Exception text returned on a failing action (500)")
    class Boom(StubApp):
        def __init__(self) -> None:
            super().__init__()

    boom = ui.Dashboard(Boom(), host="127.0.0.1", port=PORT)
    boom.app.log = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("venue said: x"))
    st, _, body = await send(boom, req("POST", "/api/pause", {"Host": good, "X-Token": boom.token}))
    print(f"  action raising RuntimeError -> HTTP {st}, body={body[:80].decode(errors='replace')}")


if __name__ == "__main__":
    asyncio.run(main())
