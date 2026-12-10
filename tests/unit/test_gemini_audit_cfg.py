"""Gemini audit #13, #20, #21: config inheritance, doc-check approval and LiveParams defaults.

Offline: the doc pages come from a fake fetcher, and the live config is read from config/.
"""

import json

import pytest

import cli
from config import loader
from metadata.monitor import US_DOC_PAGES
from strategy.live.params import LiveParams

NOTICES = "<ul><li><a href='/n/0'>Nov 15, 2026 - Launch</a></li></ul>"


def pages_v1() -> dict[str, str]:
    bodies = {name: f"<html><body><h1>{name}</h1><p>version one</p></body></html>"
              for name in US_DOC_PAGES if name != "notices"}
    bodies["notices"] = f"<html><body>{NOTICES}</body></html>"
    return bodies


class Fetch:
    def __init__(self, bodies, errors=None):
        self.bodies = dict(bodies)
        self.errors = dict(errors or {})

    def __call__(self, pages):
        served = {n: b for n, b in self.bodies.items() if n in pages and n not in self.errors}
        failed = {n: e for n, e in self.errors.items() if n in pages}
        return served, failed


@pytest.fixture(scope="module")
def cfg():
    return loader.load("live_us")


# ---- #13: [live_alt] and [live_1h] do not inherit BTC 5m's settings -------------------------


@pytest.mark.parametrize("asset,horizon", [("eth", "5m"), ("eth", None), ("btc", "1h"),
                                           ("sol", "1h")])
def test_alt_and_1h_params_do_not_inherit_btc_5m_knobs(cfg, asset, horizon):
    p = cli._asset_params(cfg, asset, horizon)
    assert p.ab == ()
    assert p.flatten_at_s == 0.0
    assert p.lock_win_c == 0.0
    assert p.close_ramp_c == 0.0
    assert p.reduce_outside_band is False
    assert p.fast_nowcast == "off"


def test_alt_keeps_its_own_settings_and_asset(cfg):
    p = cli._asset_params(cfg, "eth", "5m")
    assert p.asset == "eth" and p.horizon == "5m"
    assert p.q_max == 5.0 and p.stop_quoting_s == 60.0


def test_ab_block_still_applies_to_btc_5m_and_an_explicit_5m(cfg):
    btc = cli._asset_params(cfg, "btc")
    assert dict(btc.ab) == {"min_abs_moneyness": 0.28, "max_abs_moneyness": 0.44}
    # --horizon 5m on BTC names no section of its own, so nothing is dropped
    assert cli._asset_params(cfg, "btc", "5m").ab == btc.ab


def test_ab_block_is_kept_when_a_section_sets_its_own(cfg):
    cfg2 = {**cfg, "live_alt": {**cfg["live_alt"], "ab": {"trend_guard_c": 0.0}}}
    p = cli._asset_params(cfg2, "eth", "5m")
    assert p.ab == (("trend_guard_c", 0.0),)


# ---- BTC 5m is unchanged by the inheritance fix --------------------------------------------


def test_btc_5m_params_are_the_config_values(cfg):
    p = LiveParams.from_config(cfg)
    assert p.flatten_at_s == 90.0
    assert p.lock_win_c == 1.0 and p.close_ramp_c == 8.0
    assert p.reduce_outside_band is True
    assert p.fast_nowcast == "main"
    assert p.model_weight == 0.0 and p.taker_rebate == 0.0 and p.l_w_usd == 3.0
    assert p.c0 == 0.005 and p.size == 1.0 and p.inv_gamma == 0.02
    assert p.min_abs_moneyness == 0.20 and p.max_abs_moneyness == 0.40
    assert p.late_inv_start_s == 180.0 and p.late_gamma_mult == 4.0


def test_btc_5m_through_asset_params_equals_from_config(cfg):
    assert cli._asset_params(cfg, "btc") == LiveParams.from_config(cfg)


def test_btc_5m_ab_block_reaches_the_params(cfg):
    p = cli._asset_params(cfg, "btc")
    assert dict(p.ab) == {"min_abs_moneyness": 0.28, "max_abs_moneyness": 0.44}


# ---- #21: LiveParams defaults match the config -----------------------------------------------


def test_liveparams_defaults_match_the_safety_config():
    d = LiveParams()
    assert d.model_weight == 0.0
    assert d.taker_rebate == 0.0
    assert d.l_w_usd == 3.0


# ---- #20: check-docs approval -----------------------------------------------------------------


def test_approve_is_refused_when_a_page_failed_to_fetch(tmp_path):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    before = json.loads(path.read_text())

    changed = {**pages_v1(), "fees": "<html><body>version two</body></html>"}
    rep = cli.run_doc_check(path, approve=True,
                            fetch=Fetch(changed, errors={"rate_limits": "HTTPStatusError: 503"}))
    assert rep.refused and not rep.accepted
    assert rep.approved == [] and rep.exit_code == 2 and not rep.ok
    assert any("APPROVE REFUSED" in ln for ln in cli.format_doc_check(rep))
    # The approved baselines did not move, the changed page is still pending on a clean fetch.
    assert json.loads(path.read_text())["baselines"] == before["baselines"]
    nxt = cli.run_doc_check(path, fetch=Fetch(changed))
    assert set(nxt.changed) == {"fees"} and nxt.exit_code == 1


def test_check_docs_approve_with_a_fetch_error_exits_2(tmp_path, monkeypatch, capsys):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    monkeypatch.setattr(cli, "fetch_doc_pages",
                        Fetch(pages_v1(), errors={"fees": "ConnectError: down"}))
    assert cli.main(["check-docs", "--state", str(path), "--approve"]) == 2
    out = capsys.readouterr().out
    assert "APPROVE REFUSED" in out and "FETCH FAILED fees" in out


def test_first_run_with_approve_and_no_errors_is_accepted(tmp_path):
    path = tmp_path / "docs.json"
    rep = cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    assert rep.accepted and rep.ok and rep.exit_code == 0 and not rep.refused
    assert set(rep.approved) == set(US_DOC_PAGES)


def test_first_run_with_a_fetch_error_is_not_accepted(tmp_path):
    path = tmp_path / "docs.json"
    rep = cli.run_doc_check(path, fetch=Fetch(pages_v1(), errors={"fees": "down"}))
    assert rep.pending and rep.exit_code == 1 and not rep.ok  # new baseline outranks the error
    assert "fees" not in json.loads(path.read_text())["baselines"]
