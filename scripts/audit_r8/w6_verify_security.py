"""W6 Audit: Reproduce and verify security behaviors in Dashboard, llama_subagent, Guard, and file permissions."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import socket
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from risk.guard import Caps, Guard  # noqa: E402
from strategy.live.ui import Dashboard  # noqa: E402


class DummyApp:
    def __init__(self) -> None:
        self.stop_request = False
        self.manual_pause = False
        self.wind_down = False
        self.cancel_request = False
        self.flatten_request = False
        self.logs: list[tuple[str, dict]] = []
        self.recon_cleared = False
        self.balance_cleared = False

    def snapshot(self) -> dict:
        return {"cash": 34.51, "cash0": 35.0, "position": 1.0, "pnl": -0.49, "stats": {}}

    def log(self, kind: str, **kw) -> None:
        self.logs.append((kind, kw))

    def reset_recon_freeze(self) -> None:
        self.recon_cleared = True

    def reset_balance_halt(self, *, approved_by: str, note: str) -> None:
        self.balance_cleared = True


async def raw_http_pair(ui: Dashboard, req: bytes) -> tuple[int, dict[str, str], bytes]:
    s1, s2 = socket.socketpair()
    s1.setblocking(False)
    s2.setblocking(False)
    sr, sw = await asyncio.open_connection(sock=s1)
    cr, cw = await asyncio.open_connection(sock=s2)
    srv_task = asyncio.create_task(ui._handle(sr, sw))
    cw.write(req)
    await cw.drain()
    data = await cr.read()
    cw.close()
    await srv_task
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    hdrs = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
    return status, hdrs, body


async def check_dashboard() -> None:
    app = DummyApp()
    port = 8765
    ui = Dashboard(app, host="127.0.0.1", port=port)
    print(f"=== 1. Dashboard checks (default host={ui.host!r}, port={ui.port}) ===")

    # 1a. DNS rebinding blocked by Host header check
    st, _, b = await raw_http_pair(ui, f"GET / HTTP/1.1\r\nHost: evil.com:{port}\r\n\r\n".encode())
    print(f"  DNS rebind GET / Host=evil.com:{port} -> HTTP {st} {b.decode()}")

    # 1b. Cross-origin POST with evil Origin blocked
    st, _, b = await raw_http_pair(
        ui,
        f"POST /api/flatten HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: https://evil.com\r\nX-Token: {ui.token}\r\nContent-Length: 0\r\n\r\n".encode(),
    )
    print(f"  Cross-origin POST /api/flatten Origin=https://evil.com -> HTTP {st} {b.decode()}")

    # 1c. POST without X-Token blocked
    st, _, b = await raw_http_pair(
        ui,
        f"POST /api/flatten HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 0\r\n\r\n".encode(),
    )
    print(f"  Unauthenticated POST /api/flatten (no X-Token) -> HTTP {st} {b.decode()}")

    # 1d. Local attacker: GET /api/state without auth reads balance/position
    st, hdrs, b = await raw_http_pair(ui, f"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    print(f"  Local GET /api/state (no auth) -> HTTP {st}, body={b.decode()}")
    print(f"    Security headers on /api/state: ACAO={hdrs.get('access-control-allow-origin')!r}")

    # 1e. Local attacker: GET / without auth leaks X-Token, then POST /api/flatten + /api/reset-recon
    st, hdrs, b = await raw_http_pair(ui, f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    html = b.decode("utf-8")
    m = re.search(r'const TOKEN = "([^"]+)"', html)
    extracted = m.group(1) if m else None
    print(
        f"  Local GET / (no auth) -> HTTP {st}, token_extracted={extracted == ui.token}, "
        f"X-Frame-Options={hdrs.get('x-frame-options')!r}, CSP={hdrs.get('content-security-policy')!r}"
    )

    st, _, b = await raw_http_pair(
        ui,
        f"POST /api/flatten HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Token: {extracted}\r\nContent-Length: 0\r\n\r\n".encode(),
    )
    print(
        f"  Local POST /api/flatten using extracted token (no Origin, no Content-Type) -> "
        f"HTTP {st} {b.decode()}, flatten_request={app.flatten_request}"
    )

    st, _, b = await raw_http_pair(
        ui,
        f"POST /api/reset-recon HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Token: {extracted}\r\nContent-Length: 0\r\n\r\n".encode(),
    )
    print(
        f"  Local POST /api/reset-recon (empty body, no note) -> "
        f"HTTP {st} {b.decode()}, recon_cleared={app.recon_cleared}"
    )


def check_llama_subagent_jail() -> None:
    print("\n=== 2. llama_subagent.py jail checks ===")
    spec = importlib.util.spec_from_file_location("llama_subagent", ROOT / ".agents/scripts/llama_subagent.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 2a. Path traversal blocked
    r_trav = mod.run_tool("read_file", {"path": "../../../etc/passwd", "start_line": 1, "end_line": 5})
    print(f"  read_file('../../../etc/passwd') -> {r_trav}")

    # 2b. SKIP_PARTS bypass via read_file on data/ and .git/
    r_data = mod.run_tool("read_file", {"path": "data/live_us/live/day_anchor.json", "start_line": 1, "end_line": 5})
    print(f"  read_file('data/live_us/live/day_anchor.json') -> {r_data.splitlines()[0]} | {r_data.splitlines()[1]}")
    r_git = mod.run_tool("read_file", {"path": ".git/HEAD", "start_line": 1, "end_line": 2})
    print(f"  read_file('.git/HEAD') -> {r_git.splitlines()[0]} | {r_git.splitlines()[1]}")

    # 2c. SKIP_PARTS bypass via grep_text on a file path inside data/
    r_grep = mod.run_tool("grep_text", {"path": "data/live_us/live/day_anchor.json", "needle": "anchor_cash"})
    print(f"  grep_text('data/live_us/live/day_anchor.json', 'anchor_cash') -> {r_grep}")

    # 2d. Symlink escape in _iter_files / grep_text (in isolated temp workspace)
    orig_root = mod.ROOT
    with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as ws:
        secret_file = Path(outer) / "outside_secret.txt"
        secret_file.write_text("TOP_SECRET_OUTSIDE_REPO=12345\n")
        ws_path = Path(ws).resolve()
        (ws_path / "symlink_to_outside.txt").symlink_to(secret_file)
        mod.ROOT = ws_path
        try:
            r_sym_read = mod.run_tool("read_file", {"path": "symlink_to_outside.txt", "start_line": 1, "end_line": 5})
            r_sym_list = mod.run_tool("list_files", {"dir_path": "."})
            r_sym_grep = mod.run_tool("grep_text", {"path": ".", "needle": "TOP_SECRET"})
            print(f"  symlink read_file -> {r_sym_read}")
            print(f"  symlink list_files('.') -> {r_sym_list}")
            print(f"  symlink grep_text('.', 'TOP_SECRET') -> {r_sym_grep}")
        finally:
            mod.ROOT = orig_root


def check_guard_nan() -> None:
    print("\n=== 3. risk/guard.py NaN price check ===")
    caps = Caps(
        max_loss_usd=10.0,
        max_order_contracts=5.0,
        max_position_contracts=10.0,
        max_open_orders=4,
        allowed_slug_prefixes=("cpc-btc-updown-",),
        kill_file=Path("/nonexistent/kill/file"),
    )
    g = Guard(caps, "yes")
    g.sync(cash=10.0, open_orders=[], net_up={})
    nan_req = {
        "marketSlug": "cpc-btc-updown-5m-test",
        "intent": "ORDER_INTENT_BUY_LONG",
        "price": {"value": "nan", "currency": "USD"},
        "quantity": 5.0,
    }
    try:
        g.check(nan_req)
        print(f"  Guard.check(price='nan') ACCEPTED! loss_used()={g.loss_used()}, pending={g.pending}")
        normal_req = {
            "marketSlug": "cpc-btc-updown-5m-test",
            "intent": "ORDER_INTENT_BUY_LONG",
            "price": {"value": "0.99", "currency": "USD"},
            "quantity": 5.0,
        }
        g.check(normal_req)
        print(f"  Subsequent Guard.check(qty=5, px=0.99) ALSO ACCEPTED! pending={g.pending}")
    except Exception as e:
        print(f"  Guard.check(price='nan') raised {e!r}")


def check_permissions() -> None:
    print("\n=== 4. Filesystem permissions check ===")
    paths = [
        ROOT / "data",
        ROOT / "data/live_us",
        ROOT / "data/live_us/live",
        ROOT / "data/live_us/live/day_anchor.json",
        ROOT / "data/live_us/live/raw",
        ROOT / "data/live_us/live/raw/venue_2026-12-08.jsonl",
        ROOT / "data/live_us/live/raw/private_2026-12-08.jsonl",
        ROOT / "data/live_us/ledger",
        ROOT / "data/live_us/ledger/live_us.jsonl",
        ROOT / "data/live_us/probes",
        ROOT / "data/us/raw_ws",
        ROOT / "data/logs",
    ]
    for p in paths:
        if p.exists():
            mode = stat.S_IMODE(os.stat(p).st_mode)
            print(f"  {mode:04o}  {p.relative_to(ROOT)}")


async def main() -> None:
    await check_dashboard()
    check_llama_subagent_jail()
    check_guard_nan()
    check_permissions()


if __name__ == "__main__":
    asyncio.run(main())
