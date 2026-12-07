"""Dashboard server: serves the page and state; buttons need the per-run token."""
import asyncio
import json

import pytest

from metadata.monitor import ProductMonitor
from strategy.live.ui import Dashboard, rule_change_view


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


async def _req(port, method, path, token=None, body: bytes | None = None):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    hdr = f"X-Token: {token}\r\n" if token else ""
    if body is not None:
        hdr += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    else:
        hdr += "Content-Length: 0\r\n"
    w.write(f"{method} {path} HTTP/1.1\r\nHost: x\r\n{hdr}\r\n".encode() + (body or b""))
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
                       "/api/approve-rule", "/api/reset-recon", "textEl(", "esc("):
            assert needle in html, needle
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

    def reset_recon_freeze(self):
        if self.fail:
            raise ValueError("open orders not reconciled")
        self.resets += 1


def test_reset_recon_is_token_guarded_and_guarded_by_getattr():
    app = FakeApp()   # no reset_recon_freeze: the endpoint is harmless

    async def check(ui, port):
        code, _ = await _req(port, "POST", "/api/reset-recon", ui.token)
        assert code == 404
    serve(app, check)

    app = ReconApp()

    async def check2(ui, port):
        code, _ = await _req(port, "POST", "/api/reset-recon")
        assert code == 403 and app.resets == 0
        code, _ = await _req(port, "POST", "/api/reset-recon", "wrong")
        assert code == 403 and app.resets == 0
        code, out = await _req(port, "POST", "/api/reset-recon", ui.token)
        assert code == 200 and json.loads(out)["ok"] and app.resets == 1
        assert ("operator", {"action": "reset_recon"}) in app.logged
    serve(app, check2)


def test_reset_recon_refusal_is_reported():
    app = ReconApp(fail=True)

    async def check(ui, port):
        code, out = await _req(port, "POST", "/api/reset-recon", ui.token)
        assert code == 409 and "reconciled" in json.loads(out)["error"] and app.resets == 0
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
