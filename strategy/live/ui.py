"""Local dashboard for the live maker: http://127.0.0.1:<port>/

GET  /                  the page (strategy/live/dashboard.html, with this run's token)
GET  /api/state         the app's snapshot, JSON, plus `rule_change` (the pending E10 diff)
POST /api/stop          stop: cancel every order and end the run
POST /api/pause         stop quoting (resting quotes are cancelled), keep running
POST /api/resume        quote again
POST /api/cancel        cancel all resting orders now
POST /api/approve-rule  approve the latched rule pause (kill switch 4) by adopting the live
                        rules. JSON body: {"regime_id": "<the live regime shown on the page>",
                        "note": "..."}; refused if the live rules are no longer that regime.
POST /api/reset-recon   clear the reconciliation freeze (kill switch 9), if the app has one
POST /api/reset-balance clear the balance halt (kill switch 11)
POST /api/reset-ledger  retry the failed ledger writes and clear the ledger halt
POST /api/reset-bust    review a busted fill and clear kill switch 10
POST /api/reset-loss    clear the daily loss halt (kill switch 14)
POST /api/reset-reject  clear the repeated-reject latch (kill switch 6); 501 until the app has it
                        The four halt resets take a JSON body {"note": "..."}, required and
                        non-empty, and answer 409 with the app's ValueError when nothing is latched.

Bound to 127.0.0.1 only. Every request's Host must be 127.0.0.1:<port> or localhost:<port>, else
403: a DNS-rebinding page reaches this server under its own name, so it can read neither the page
nor the token. A POST that carries an Origin must come from one of those same addresses. Every
POST must carry the per-run token embedded in the page (header X-Token), so another site open in
the browser cannot press the buttons.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from pathlib import Path
from typing import Any

from metadata.monitor import extract_rule_snapshot, snapshot_regime_id

log = logging.getLogger(__name__)
PAGE = Path(__file__).with_name("dashboard.html")
MAX_BODY = 65536
REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
           409: "Conflict", 500: "Internal Server Error", 501: "Not Implemented"}
# Latched halts the operator clears from the page: path -> (LiveApp method, operator log action).
HALT_RESETS = {
    "/api/reset-balance": ("reset_balance_halt", "reset_balance"),   # kill switch 11
    "/api/reset-ledger": ("reset_ledger_halt", "reset_ledger"),      # ledger_write
    "/api/reset-bust": ("reset_bust_halt", "reset_bust"),            # kill switch 10
    "/api/reset-loss": ("reset_loss_halt", "reset_loss"),            # kill switch 14, daily
    "/api/reset-reject": ("reset_reject_latch", "reset_reject"),     # kill switch 6, repeat latch
}


def _regime(market: dict | None, venue: str) -> str | None:
    if not market:
        return None
    return snapshot_regime_id(extract_rule_snapshot(market, venue=venue))


def rule_change_view(app: Any) -> dict | None:
    """The latched rule pause (E10, kill switch 4) as JSON data, or None if nothing is latched.

    `diff` and `new_regime_id` describe the change that latched the pause (empty or None if
    no event was recorded). `latest_regime_id` is the rules of the app's latest window, the
    ones an approval would adopt: after a revert to the approved baseline it equals
    `baseline_regime_id`, so the operator can resume on them.
    """
    mon = getattr(app, "rule_monitor", None)
    if mon is None:
        return None
    for prod in mon.paused_products():
        st = mon.state(prod)
        ev = getattr(st, "pending_event", None)
        latest = getattr(app, "_last_rule_market", None)
        return {
            "product": prod,
            "venue": mon.venue,
            "slug": ev.slug if ev is not None else None,
            "window_start": ev.window_start if ev is not None else None,
            "diff": {k: list(v) for k, v in ev.diff.items()} if ev is not None else {},
            "old_regime_id": ev.old_regime_id if ev is not None else None,
            "new_regime_id": ev.new_regime_id if ev is not None else None,
            "detected_at": ev.detected_at if ev is not None else None,
            "baseline_regime_id": st.regime_id,
            "latest_slug": latest.get("slug") if latest else None,
            "latest_regime_id": _regime(latest, mon.venue),
        }
    return None


def _parse_body(raw: bytes) -> dict | None:
    """A JSON object, an empty dict for an empty body, or None if the body is not an object."""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class Dashboard:
    def __init__(self, app, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.app, self.host, self.port = app, host, port
        self.token = secrets.token_urlsafe(16)
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, self.host, self.port)
        # The port given is cli.py's --ui-port; 0 asks the OS, so read back the port bound.
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self.server:
            self.server.close()
            with contextlib.suppress(Exception):
                await self.server.wait_closed()

    def state(self) -> dict:
        """The snapshot the page polls. `rule_change` is added here if the app does not carry it."""
        snap = dict(self.app.snapshot())
        if snap.get("rule_change") is None:
            snap["rule_change"] = rule_change_view(self.app)
        return snap

    def act(self, path: str) -> dict:
        a = self.app
        if path == "/api/stop":
            a.stop_request = True
            a.log("operator", action="stop")
        elif path == "/api/pause":
            a.manual_pause = True
            a.log("operator", action="pause")
        elif path == "/api/resume":
            a.manual_pause = False
            a.log("operator", action="resume")
        elif path == "/api/cancel":
            a.cancel_request = True
            a.log("operator", action="cancel_all")
        else:
            return {"ok": False, "error": "unknown action"}
        return {"ok": True}

    def approve_rule(self, raw: bytes) -> tuple[int, dict]:
        """Approve the latched rule pause by adopting the live window's rules, as shown on the page.

        `ProductMonitor.approve` takes the rules of the market it is given, so the approval uses
        the app's latest market and only if its regime is the `regime_id` the page displayed.
        A rule change that happened since the page loaded is refused, not silently adopted.
        The check and the approval run in one event-loop turn, so nothing can interleave.
        """
        app = self.app
        body = _parse_body(raw)
        if body is None:
            return 400, {"ok": False, "error": "body must be a JSON object"}
        approve = getattr(app, "approve_rule_change", None)
        mon = getattr(app, "rule_monitor", None)
        if approve is None or mon is None:
            return 404, {"ok": False, "error": "rule-change approval is not available"}
        view = rule_change_view(app)
        if view is None:
            return 409, {"ok": False, "error": "no rule change is pending"}
        market = getattr(app, "_last_rule_market", None)
        expected = body.get("regime_id")
        if not market or expected is None or expected != view["latest_regime_id"]:
            return 409, {"ok": False, "error": "the live rules are not the ones on this page "
                                              "(they changed or no window is loaded); reload"}
        note = str(body.get("note") or "")[:200]
        try:
            rec = approve(approved_by="dashboard", note=note, market=market)
        except ValueError as e:
            return 409, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "product": rec.product, "new_regime_id": rec.new_regime_id}

    def reset_recon(self) -> tuple[int, dict]:
        reset = getattr(self.app, "reset_recon_freeze", None)
        if reset is None:
            return 404, {"ok": False, "error": "no reconciliation freeze in this build"}
        try:
            reset()
        except ValueError as e:
            return 409, {"ok": False, "error": str(e)}
        self.app.log("operator", action="reset_recon")
        return 200, {"ok": True}

    def reset_halt(self, path: str, raw: bytes) -> tuple[int, dict]:
        """Clear a latched halt, as reset_recon does, with a required note. The app method raises
        ValueError when nothing is latched (409); a build without the method answers 501."""
        method, action = HALT_RESETS[path]
        reset = getattr(self.app, method, None)
        if reset is None:
            return 501, {"ok": False, "error": f"{method}() is not in this build"}
        body = _parse_body(raw)
        if body is None:
            return 400, {"ok": False, "error": "body must be a JSON object"}
        note = str(body.get("note") or "").strip()[:200]
        if not note:
            return 400, {"ok": False, "error": "a note is required: say what you checked"}
        try:
            reset(approved_by="dashboard", note=note)
        except ValueError as e:
            return 409, {"ok": False, "error": str(e)}
        self.app.log("operator", action=action)
        return 200, {"ok": True}

    def post(self, path: str, raw: bytes) -> tuple[int, dict]:
        if path == "/api/approve-rule":
            return self.approve_rule(raw)
        if path == "/api/reset-recon":
            return self.reset_recon()
        if path in HALT_RESETS:
            return self.reset_halt(path, raw)
        return 200, self.act(path)

    def refusal(self, method: str, headers: dict[str, str]) -> str | None:
        """Why a request is refused before any route runs, or None.

        The Host must name this server's loopback address: a DNS-rebinding page reaches it under
        its own name, and a request without a Host is refused too. A POST from another site
        carries that site's Origin, so an Origin, when sent, must be one of ours.
        """
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        origins = {f"http://{h}" for h in hosts}
        if headers.get("host") not in hosts:
            return "host not allowed"
        if method == "POST" and "origin" in headers and headers["origin"] not in origins:
            return "origin not allowed"
        return None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            path = path.split("?", 1)[0]
            headers = {k.strip().lower(): v.strip() for k, v in
                       (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
            n = min(int(headers.get("content-length", 0) or 0), MAX_BODY)
            # Bounded in time too: a refused request with a body that never arrives must not hang.
            raw = await asyncio.wait_for(reader.readexactly(n), 5) if n else b""
            if why := self.refusal(method, headers):
                await self._send(writer, 403, "application/json",
                                 json.dumps({"ok": False, "error": why}).encode())
            elif method == "GET" and path in ("/", "/index.html"):
                body = PAGE.read_text().replace("__TOKEN__", self.token).encode()
                await self._send(writer, 200, "text/html; charset=utf-8", body)
            elif method == "GET" and path == "/api/state":
                body = json.dumps(self.state(), default=str).encode()
                await self._send(writer, 200, "application/json", body)
            elif method == "POST" and path.startswith("/api/"):
                if not secrets.compare_digest(headers.get("x-token", ""), self.token):
                    await self._send(writer, 403, "application/json", b'{"ok":false}')
                else:
                    try:
                        code, payload = self.post(path, raw)
                    except Exception as e:   # an action that fails must answer, not hang up
                        log.exception("dashboard action %s failed", path)
                        code, payload = 500, {"ok": False, "error": str(e)}
                    await self._send(writer, code, "application/json",
                                     json.dumps(payload, default=str).encode())
            else:
                await self._send(writer, 404, "text/plain", b"not found")
        except Exception as e:   # a bad request must never take the bot down
            log.debug("dashboard request failed: %r", e)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    @staticmethod
    async def _send(w: asyncio.StreamWriter, code: int, ctype: str, body: bytes) -> None:
        reason = REASONS.get(code, "")
        w.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: {ctype}\r\n"
                f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                f"Connection: close\r\n\r\n".encode() + body)
        await w.drain()
