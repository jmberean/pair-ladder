"""Dashboard server: serves the page and state; buttons need the per-run token."""
import asyncio
import json
import re
import shutil
import subprocess

import pytest

import strategy.live.ui as ui_module
from metadata.monitor import ProductMonitor
from strategy.live.app import LiveApp
from strategy.live.ui import (
    HALT_RESETS,
    PORTFOLIO_SCRIPT,
    Dashboard,
    page_html,
    rule_change_view,
)


class FakeApp:
    def __init__(self):
        self.stop_request = self.manual_pause = self.cancel_request = False
        self.logged = []

    def snapshot(self):
        return {"now": 1.0, "stats": {}}

    def log(self, kind, **kw):
        self.logged.append((kind, kw))


def us_market(*, slug="cpc-btc-updown-5m-2026-11-29-1013z", tick=0.01, fee=0.11):
    """A US market record with only the rule fields the monitor diffs, plus per-window slug."""
    return {
        "slug": slug, "status": "MARKET_STATUS_OPEN", "orderPriceMinTickSize": tick,
        "minimumTradeQty": 0.01, "feeCoefficient": fee, "outcomes": ["Yes", "No"],
        "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                            "asset": {"symbol": "btc"}, "horizon": "5m"},
    }


class RuleApp(FakeApp):
    """A FakeApp with the real ProductMonitor and the same approve signature as LiveApp."""

    def __init__(self):
        super().__init__()
        self.rule_monitor = ProductMonitor(venue="us")
        self._last_rule_market = None
        self.approvals = []

    def observe(self, market):
        self._last_rule_market = market
        return self.rule_monitor.observe(market, product="btc-5m")

    def approve_rule_change(self, approved_by, note="", market=None):
        m = market if market is not None else self._last_rule_market
        rec = self.rule_monitor.approve("btc-5m", m, approved_by=approved_by, note=note)
        self.approvals.append(rec)
        return rec

    def snapshot(self):
        return {"now": 1.0, "stats": {}, "rule_paused": self.rule_monitor.is_paused("btc-5m")}


def paused_app():
    """Baseline (tick 0.01), then a market with tick 0.001 and fee 0.0695: paused."""
    app = RuleApp()
    assert app.observe(us_market()) is None
    ev = app.observe(us_market(slug="cpc-btc-updown-5m-2026-11-29-1018z", tick=0.001, fee=0.0695))
    assert ev is not None and app.rule_monitor.is_paused("btc-5m")
    return app, ev


async def _req(port, method, path, token=None, body: bytes | None = None, *,
               host: str | None = None, origin: str | None = None):
    """One request. Host defaults to 127.0.0.1:<port>; host="" sends no Host header at all."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    if host is None:
        host = f"127.0.0.1:{port}"
    hdr = f"Host: {host}\r\n" if host else ""
    if origin is not None:
        hdr += f"Origin: {origin}\r\n"
    hdr += f"X-Token: {token}\r\n" if token else ""
    if body is not None:
        hdr += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    else:
        hdr += "Content-Length: 0\r\n"
    w.write(f"{method} {path} HTTP/1.1\r\n{hdr}\r\n".encode() + (body or b""))
    await w.drain()
    data = await r.read()
    w.close()
    head, _, payload = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), payload


def serve(app, check):
    """Run `check(ui, port)` against a dashboard bound to a free port."""
    async def go():
        ui = Dashboard(app, port=0)
        await ui.start()
        try:
            port = ui.server.sockets[0].getsockname()[1]
            return await check(ui, port)
        finally:
            await ui.close()
    return asyncio.run(go())


def approve_body(regime, note=""):
    return json.dumps({"regime_id": regime, "note": note}).encode()


def test_dashboard_serves_and_guards_buttons():
    async def go():
        app = FakeApp()
        ui = Dashboard(app, port=0)
        await ui.start()
        port = ui.server.sockets[0].getsockname()[1]
        code, page = await _req(port, "GET", "/")
        assert code == 200 and ui.token.encode() in page and b"__TOKEN__" not in page
        code, body = await _req(port, "GET", "/api/state")
        assert code == 200 and json.loads(body)["now"] == 1.0
        code, _ = await _req(port, "POST", "/api/stop")              # no token
        assert code == 403 and not app.stop_request
        code, _ = await _req(port, "POST", "/api/stop", "wrong")
        assert code == 403 and not app.stop_request
        code, body = await _req(port, "POST", "/api/pause", ui.token)
        assert code == 200 and app.manual_pause
        code, body = await _req(port, "POST", "/api/stop", ui.token)
        assert code == 200 and app.stop_request and json.loads(body)["ok"]
        await ui.close()
    asyncio.run(go())


def test_page_has_banner_and_switch_hooks():
    app = FakeApp()

    async def check(ui, port):
        code, page = await _req(port, "GET", "/")
        assert code == 200
        html = page.decode()
        for needle in ('id="rulebanner"', 'id="reconbanner"', 'id="switches"',
                       "/api/approve-rule", "/api/reset-recon", "textEl(", "esc(",
                       'id="halt-k11"', 'id="halt-ledger"', 'id="halt-k10"', 'id="halt-k14"',
                       'id="halt-reject"', "k11_balance", "ledger_write", "k10_fill_busted",
                       "k14_day_loss", "reject latch", "esc(winLabel(r.slug"):
            assert needle in html, needle
        for path in HALT_RESETS:
            assert path in html, path
        assert "__TOKEN__" not in html
    serve(app, check)


def test_state_carries_pending_rule_change_for_banner():
    app, ev = paused_app()

    async def check(ui, port):
        code, body = await _req(port, "GET", "/api/state")
        assert code == 200
        st = json.loads(body)
        assert st["rule_paused"] is True
        rc = st["rule_change"]
        assert rc["product"] == "btc-5m"
        assert rc["slug"] == "cpc-btc-updown-5m-2026-11-29-1018z"
        assert rc["diff"]["tick"] == [0.01, 0.001]
        assert rc["diff"]["fee_coefficient"] == [0.11, 0.0695]
        assert rc["old_regime_id"] == ev.old_regime_id
        assert rc["new_regime_id"] == ev.new_regime_id
        assert rc["detected_at"] is not None
        assert rc["baseline_regime_id"] == ev.old_regime_id
        assert rc["latest_regime_id"] == ev.new_regime_id       # the live rules are the change
    serve(app, check)


def test_state_has_no_rule_change_when_not_paused():
    app = RuleApp()
    app.observe(us_market())

    async def check(ui, port):
        _, body = await _req(port, "GET", "/api/state")
        st = json.loads(body)
        assert st["rule_paused"] is False and st["rule_change"] is None
    serve(app, check)


def test_snapshot_rule_change_takes_precedence_over_monitor_view():
    app = FakeApp()
    app.snapshot = lambda: {"now": 1.0, "stats": {}, "rule_change": {"new_regime_id": "snap"}}

    async def check(ui, port):
        _, body = await _req(port, "GET", "/api/state")
        assert json.loads(body)["rule_change"] == {"new_regime_id": "snap"}
    serve(app, check)


def test_rule_change_view_reports_pause_without_diff():
    app = RuleApp()
    app.observe(us_market())
    app.rule_monitor.state("btc-5m").paused = True   # latched with no recorded event
    view = rule_change_view(app)
    assert view["product"] == "btc-5m" and view["new_regime_id"] is None and view["diff"] == {}
    assert view["latest_regime_id"] == view["baseline_regime_id"]


def test_approve_rule_requires_token_and_the_pending_regime():
    app, ev = paused_app()

    async def check(ui, port):
        path = "/api/approve-rule"
        body = approve_body(ev.new_regime_id, "checked against the venue")
        code, _ = await _req(port, "POST", path, None, body)          # no token
        assert code == 403 and app.approvals == [] and app.rule_monitor.is_paused("btc-5m")
        code, _ = await _req(port, "POST", path, "wrong", body)       # wrong token
        assert code == 403 and app.approvals == []
        code, out = await _req(port, "POST", path, ui.token, approve_body("not-the-regime"))
        assert code == 409 and not json.loads(out)["ok"] and app.approvals == []
        code, _ = await _req(port, "POST", path, ui.token, b"{}")    # no regime sent
        assert code == 409 and app.approvals == []
        code, _ = await _req(port, "POST", path, ui.token, b"[1, 2]")  # not an object
        assert code == 400 and app.approvals == []
        code, _ = await _req(port, "POST", path, ui.token, b"{not json")
        assert code == 400 and app.approvals == []
        assert app.rule_monitor.is_paused("btc-5m")

        code, out = await _req(port, "POST", path, ui.token, body)
        res = json.loads(out)
        assert code == 200 and res["ok"] and res["product"] == "btc-5m"
        assert len(app.approvals) == 1
        rec = app.approvals[0]
        assert rec.approved_by == "dashboard" and rec.note == "checked against the venue"
        assert rec.new_regime_id == ev.new_regime_id
        assert not app.rule_monitor.is_paused("btc-5m")

        code, out = await _req(port, "POST", path, ui.token, body)   # nothing pending now
        assert code == 409 and "no rule change is pending" in json.loads(out)["error"]
        _, state = await _req(port, "GET", "/api/state")
        st = json.loads(state)
        assert st["rule_paused"] is False and st["rule_change"] is None
    serve(app, check)


def test_revert_to_the_approved_baseline_can_be_approved():
    app, ev = paused_app()
    # The live window is back on the approved rules: the pause stays latched (kill switch 4)
    # and the operator can resume by adopting those live rules.
    app.observe(us_market(slug="cpc-btc-updown-5m-2026-11-29-1028z"))

    async def check(ui, port):
        _, body = await _req(port, "GET", "/api/state")
        rc = json.loads(body)["rule_change"]
        assert rc["latest_regime_id"] == rc["baseline_regime_id"] != rc["new_regime_id"]
        # The page's old pending regime is no longer the live one: refused.
        code, _ = await _req(port, "POST", "/api/approve-rule", ui.token,
                             approve_body(ev.new_regime_id))
        assert code == 409 and app.rule_monitor.is_paused("btc-5m")
        code, out = await _req(port, "POST", "/api/approve-rule", ui.token,
                               approve_body(rc["latest_regime_id"], "back on baseline"))
        assert code == 200 and json.loads(out)["ok"]
        assert not app.rule_monitor.is_paused("btc-5m")
        rec = app.approvals[0]
        assert rec.new_regime_id == rc["baseline_regime_id"] and rec.note == "back on baseline"
    serve(app, check)


def test_approve_rule_refuses_when_latest_market_differs_from_the_pending_change():
    app, ev = paused_app()
    # The latest window now shows yet another rule set: approving the pending regime would
    # record a baseline the operator did not review.
    app._last_rule_market = us_market(slug="cpc-btc-updown-5m-2026-11-29-1023z", tick=0.05)

    async def check(ui, port):
        code, out = await _req(port, "POST", "/api/approve-rule", ui.token,
                               approve_body(ev.new_regime_id))
        assert code == 409 and "reload" in json.loads(out)["error"]
        assert app.approvals == [] and app.rule_monitor.is_paused("btc-5m")
    serve(app, check)


def test_approve_rule_without_monitor_is_not_available():
    app = FakeApp()

    async def check(ui, port):
        code, _ = await _req(port, "POST", "/api/approve-rule", ui.token, approve_body("x"))
        assert code == 404
    serve(app, check)


def test_approve_rule_failure_answers_500_instead_of_hanging_up():
    app, ev = paused_app()

    def boom(*a, **kw):
        raise RuntimeError("venue metadata unreadable")
    app.approve_rule_change = boom

    async def check(ui, port):
        code, out = await _req(port, "POST", "/api/approve-rule", ui.token,
                               approve_body(ev.new_regime_id))
        assert code == 500 and "unreadable" in json.loads(out)["error"]
    serve(app, check)


class ReconApp(FakeApp):
    def __init__(self, fail: bool = False):
        super().__init__()
        self.resets = 0
        self.fail = fail
        self.notes = []

    def reset_recon_freeze(self, approved_by="operator", note=""):
        if self.fail:
            raise ValueError("open orders not reconciled")
        self.resets += 1
        self.notes.append((approved_by, note))


def test_reset_recon_is_token_guarded_and_guarded_by_getattr():
    app = FakeApp()   # no reset_recon_freeze: the endpoint is harmless

    async def check(ui, port):
        code, _ = await _req(port, "POST", "/api/reset-recon", ui.token, note_body("checked"))
        assert code == 404
    serve(app, check)

    app = ReconApp()

    async def check2(ui, port):
        code, _ = await _req(port, "POST", "/api/reset-recon", None, note_body("checked"))
        assert code == 403 and app.resets == 0
        code, _ = await _req(port, "POST", "/api/reset-recon", "wrong", note_body("checked"))
        assert code == 403 and app.resets == 0
        code, out = await _req(port, "POST", "/api/reset-recon", ui.token, note_body("checked"))
        assert code == 200 and json.loads(out)["ok"] and app.resets == 1
        assert app.notes == [("dashboard", "checked")]
        assert ("operator", {"action": "reset_recon"}) in app.logged
    serve(app, check2)


def test_reset_recon_needs_a_note_like_the_halt_resets():
    app = ReconApp()

    async def check(ui, port):
        code, out = await _req(port, "POST", "/api/reset-recon", ui.token)     # no body
        assert code == 400 and "note" in json.loads(out)["error"]
        code, out = await _req(port, "POST", "/api/reset-recon", ui.token, b"{}")
        assert code == 400 and "note" in json.loads(out)["error"]
        code, _ = await _req(port, "POST", "/api/reset-recon", ui.token, note_body("   "))
        assert code == 400
        code, _ = await _req(port, "POST", "/api/reset-recon", ui.token, b"[1, 2]")
        assert code == 400
        assert app.resets == 0 and app.notes == []
    serve(app, check)


def test_reset_recon_refusal_is_reported():
    app = ReconApp(fail=True)

    async def check(ui, port):
        code, out = await _req(port, "POST", "/api/reset-recon", ui.token, note_body("checked"))
        assert code == 409 and "reconciled" in json.loads(out)["error"] and app.resets == 0
    serve(app, check)


async def _head(port, method, path, token=None):
    """The status line and headers of one response, as text."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    hdr = f"Host: 127.0.0.1:{port}\r\nContent-Length: 0\r\n"
    hdr += f"X-Token: {token}\r\n" if token is not None else ""
    w.write(f"{method} {path} HTTP/1.1\r\n{hdr}\r\n".encode())
    await w.drain()
    data = await r.read()
    w.close()
    return data.partition(b"\r\n\r\n")[0].decode("latin-1")


def test_every_response_carries_the_framing_and_sniffing_headers():
    app = FakeApp()

    async def check(ui, port):
        for method, path, token in (("GET", "/", None), ("GET", "/api/state", None),
                                    ("POST", "/api/stop", None), ("POST", "/api/stop", ui.token),
                                    ("GET", "/nope", None)):
            head = await _head(port, method, path, token)
            assert "X-Frame-Options: DENY" in head, (method, path)
            assert "Content-Security-Policy: frame-ancestors 'none'" in head, (method, path)
            assert "X-Content-Type-Options: nosniff" in head, (method, path)
    serve(app, check)


def test_a_non_ascii_token_is_refused_with_403_not_an_exception():
    app = HaltApp()

    async def check(ui, port):
        # the request is sent as UTF-8; the server reads headers as latin-1 and compares bytes
        code, _ = await _req(port, "POST", "/api/stop", "tökén-\u00e9\u4e2d", note_body("x"))
        assert code == 403
        code, _ = await _req(port, "POST", "/api/stop", ui.token)
        assert code == 200
    serve(app, check)


def test_recon_frozen_and_kill_switch_fields_pass_through_state():
    app = FakeApp()
    app.snapshot = lambda: {
        "now": 1.0, "stats": {}, "recon_frozen": {"reason": "position mismatch"},
        "kill_switches": [{"name": "9 recon", "tripped": True, "detail": "q 3 vs 2"}],
        "breakers": {"markout": "ok", "streak": {"state": "tripped"}}, "unknown": [None, 2],
    }

    async def check(ui, port):
        code, body = await _req(port, "GET", "/api/state")
        assert code == 200
        st = json.loads(body)
        assert st["recon_frozen"] == {"reason": "position mismatch"}
        assert st["kill_switches"][0]["tripped"] is True
        assert st["breakers"]["streak"] == {"state": "tripped"}
    serve(app, check)


@pytest.mark.parametrize("path", ["/api/approve-rule?x=1", "/api/unknown"])
def test_post_paths_are_token_guarded(path):
    app = FakeApp()

    async def check(ui, port):
        code, _ = await _req(port, "POST", path)
        assert code == 403
        code, out = await _req(port, "POST", path, ui.token)
        assert code in (200, 404, 409) and "ok" in json.loads(out)
    serve(app, check)


class HaltApp(FakeApp):
    """Every halt reset the LiveApp exposes, recording its calls; `fail` names one that refuses."""

    def __init__(self, fail: str | None = None):
        super().__init__()
        self.calls, self.fail = [], fail

    def _reset(self, name, approved_by, note):
        if self.fail == name:
            raise ValueError(f"{name}: nothing latched")
        self.calls.append((name, approved_by, note))

    def reset_balance_halt(self, approved_by="operator", note=""):
        self._reset("reset_balance_halt", approved_by, note)

    def reset_ledger_halt(self, approved_by="operator", note=""):
        self._reset("reset_ledger_halt", approved_by, note)

    def reset_bust_halt(self, approved_by="operator", note=""):
        self._reset("reset_bust_halt", approved_by, note)

    def reset_loss_halt(self, approved_by="operator", note=""):
        self._reset("reset_loss_halt", approved_by, note)

    def reset_reject_latch(self, approved_by="operator", note=""):
        self._reset("reset_reject_latch", approved_by, note)


def note_body(note):
    return json.dumps({"note": note}).encode()


def test_halt_reset_names_are_real_live_app_methods():
    assert len(HALT_RESETS) == 5
    for path, (method, _) in HALT_RESETS.items():
        assert callable(getattr(LiveApp, method, None)), method
        assert path.startswith("/api/reset-")


@pytest.mark.parametrize("path", sorted(HALT_RESETS))
def test_halt_reset_needs_token_and_a_note(path):
    method, action = HALT_RESETS[path]
    app = HaltApp()

    async def check(ui, port):
        code, _ = await _req(port, "POST", path, None, note_body("checked"))     # no token
        assert code == 403 and app.calls == []
        code, _ = await _req(port, "POST", path, "wrong", note_body("checked"))  # wrong token
        assert code == 403 and app.calls == []
        code, out = await _req(port, "POST", path, ui.token, b"{}")             # no note
        assert code == 400 and "note" in json.loads(out)["error"] and app.calls == []
        code, _ = await _req(port, "POST", path, ui.token, note_body("   "))    # blank note
        assert code == 400 and app.calls == []
        code, _ = await _req(port, "POST", path, ui.token, b"[1, 2]")           # not an object
        assert code == 400 and app.calls == []
        code, out = await _req(port, "POST", path, ui.token, note_body("balance checked"))
        assert code == 200 and json.loads(out)["ok"]
        assert app.calls == [(method, "dashboard", "balance checked")]
        assert ("operator", {"action": action}) in app.logged
    serve(app, check)


@pytest.mark.parametrize("path", sorted(HALT_RESETS))
def test_halt_reset_refusal_is_reported_as_an_error(path):
    method, action = HALT_RESETS[path]
    app = HaltApp(fail=method)

    async def check(ui, port):
        code, out = await _req(port, "POST", path, ui.token, note_body("checked"))
        assert code == 409 and "nothing latched" in json.loads(out)["error"]
        assert app.calls == [] and ("operator", {"action": action}) not in app.logged
    serve(app, check)


@pytest.mark.parametrize("path", sorted(HALT_RESETS))
def test_halt_reset_without_the_app_method_answers_501(path):
    method, _ = HALT_RESETS[path]
    app = FakeApp()   # no halt resets in this build

    async def check(ui, port):
        code, out = await _req(port, "POST", path, ui.token, note_body("checked"))
        assert code == 501 and method in json.loads(out)["error"]
    serve(app, check)


def test_bad_host_is_refused_on_every_route():
    app = FakeApp()

    async def check(ui, port):
        for host in (f"evil.example:{port}", f"127.0.0.1:{port + 1}", "127.0.0.1",
                     f"[::1]:{port}", ""):          # "" sends no Host header at all
            code, page = await _req(port, "GET", "/", host=host)
            assert code == 403 and ui.token.encode() not in page, host
            code, _ = await _req(port, "GET", "/api/state", host=host)
            assert code == 403, host
            code, _ = await _req(port, "POST", "/api/stop", ui.token, host=host)
            assert code == 403 and not app.stop_request, host
        code, _ = await _req(port, "POST", "/api/reset-recon", ui.token, host="evil.example")
        assert code == 403
    serve(app, check)


def test_good_host_names_work():
    app = FakeApp()

    async def check(ui, port):
        for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            code, page = await _req(port, "GET", "/", host=host)
            assert code == 200 and ui.token.encode() in page, host
            code, body = await _req(port, "GET", "/api/state", host=host)
            assert code == 200 and json.loads(body)["now"] == 1.0, host
        code, _ = await _req(port, "POST", "/api/pause", ui.token, host=f"localhost:{port}")
        assert code == 200 and app.manual_pause
    serve(app, check)


def test_bad_origin_is_refused_on_post():
    app = FakeApp()

    async def check(ui, port):
        for origin in ("http://evil.example", f"https://127.0.0.1:{port}", "null",
                       f"http://127.0.0.1:{port + 1}", ""):
            code, _ = await _req(port, "POST", "/api/stop", ui.token, origin=origin)
            assert code == 403 and not app.stop_request, origin
        code, _ = await _req(port, "POST", "/api/stop", ui.token,
                             origin=f"http://127.0.0.1:{port}")
        assert code == 200 and app.stop_request
    serve(app, check)


def test_good_origin_and_no_origin_are_accepted_on_post():
    app = FakeApp()

    async def check(ui, port):
        code, _ = await _req(port, "POST", "/api/pause", ui.token, origin=f"http://localhost:{port}")
        assert code == 200 and app.manual_pause
        code, _ = await _req(port, "POST", "/api/resume", ui.token)      # no Origin sent
        assert code == 200 and not app.manual_pause
    serve(app, check)


def test_page_places_the_portfolio_panel_before_session_pnl():
    app = FakeApp()

    async def check(ui, port):
        code, page = await _req(port, "GET", "/")
        assert code == 200
        html = page.decode()
        for needle in ('id="portfolio"', "Portfolio (USD)", 'id="pf-balance"', 'id="pf-cash"',
                       'id="pf-real"', 'id="pf-unreal"', 'id="pf-total"', 'id="pf-fills"',
                       'id="pf-since"', 'fetch("/api/state"', 'id="pnl"'):
            assert needle in html, needle
        assert html.index('id="portfolio"') < html.index("Session P&amp;L")
        assert ui.token in html and "__TOKEN__" not in html
    serve(app, check)


def test_portfolio_panel_script_is_valid_javascript(tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    script = re.search(r"<script>(.*?)</script>", PORTFOLIO_SCRIPT, re.S).group(1)
    f = tmp_path / "portfolio_panel.js"
    f.write_text(script, encoding="utf-8")
    out = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr


def test_page_without_the_session_pnl_anchor_is_served_without_the_panel(monkeypatch):
    monkeypatch.setattr(ui_module, "PORTFOLIO_ANCHOR", "no such markup")
    html = page_html("tok-123")
    assert "tok-123" in html and 'id="portfolio"' not in html and "__TOKEN__" not in html


def test_state_passes_the_portfolio_view_through():
    class PortfolioApp(FakeApp):
        def snapshot(self):
            return {"now": 1.0, "stats": {}, "portfolio": {
                "balance": 101.5, "realized": -4.0, "unrealized": 5.5, "total": 1.5,
                "fills": 1, "since": "2026-12-06", "stale": True, "positions": {}}}

    async def check(ui, port):
        code, body = await _req(port, "GET", "/api/state")
        assert code == 200
        pf = json.loads(body)["portfolio"]
        assert pf["total"] == 1.5 and pf["since"] == "2026-12-06" and pf["stale"] is True
    serve(PortfolioApp(), check)


def test_flatten_button_needs_the_token_and_sets_the_request():
    async def check(ui, port):
        app = ui.app
        code, _ = await _req(port, "POST", "/api/flatten")          # no token
        assert code == 403 and not getattr(app, "flatten_request", False)
        code, body = await _req(port, "POST", "/api/flatten", ui.token)
        assert code == 200 and app.flatten_request and json.loads(body)["ok"]
        code, page = await _req(port, "GET", "/")
        assert b'id="btnFlatten"' in page and b"/api/flatten" in page
    serve(FakeApp(), check)


def test_wind_down_needs_the_token_and_resume_cancels_it():
    app = FakeApp()

    async def check(ui, port):
        code, _ = await _req(port, "POST", "/api/wind-down")                # no token
        assert code == 403 and not getattr(app, "wind_down", False)
        code, body = await _req(port, "POST", "/api/wind-down", ui.token)
        assert code == 200 and app.wind_down is True and json.loads(body)["ok"]
        assert ("operator", {"action": "wind_down"}) in app.logged
        code, page = await _req(port, "GET", "/")
        assert b'id="btnWind"' in page and b"/api/wind-down" in page
        assert b"RESUME cancels the wind-down" in page
        code, _ = await _req(port, "POST", "/api/resume", ui.token)
        assert code == 200 and app.wind_down is False
        assert app.logged[-1] == ("operator", {"action": "resume", "wind_down_cancelled": True})
    serve(app, check)
