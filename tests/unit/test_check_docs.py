"""Venue docs and notices check (plan 7.2): `pl check-docs` and the `pl us-live` pre-flight.

Offline throughout: pages come from fake fetchers or httpx.MockTransport, never the network.
The live client is stubbed so a passing pre-flight stops before any order code can run.
"""

import argparse
import json

import httpx
import pytest

import cli
from config import loader
from metadata.monitor import US_DOC_PAGES

NOTICES_V1 = "<ul><li><a href='/n/0'>Nov 15, 2026 - Launch</a></li></ul>"
NOTICES_MAINT = ("<ul><li><a href='/n/0'>Nov 15, 2026 - Launch</a></li>"
                 "<li><a href='/n/m'>Dec 8, 2026 - Scheduled maintenance</a></li></ul>")


def pages_v1() -> dict[str, str]:
    bodies = {name: f"<html><body><h1>{name}</h1><p>version one</p></body></html>"
              for name in US_DOC_PAGES if name != "notices"}
    bodies["notices"] = f"<html><body>{NOTICES_V1}</body></html>"
    return bodies


def with_page(bodies: dict[str, str], name: str, text: str) -> dict[str, str]:
    out = dict(bodies)
    out[name] = f"<html><body><h1>{name}</h1><p>{text}</p></body></html>"
    return out


class Fetch:
    """Fake page fetcher: serves `bodies` except failing pages, and counts calls."""

    def __init__(self, bodies, errors=None):
        self.bodies = dict(bodies)
        self.errors = dict(errors or {})
        self.calls = 0

    def __call__(self, pages):
        self.calls += 1
        served = {n: b for n, b in self.bodies.items() if n in pages and n not in self.errors}
        failed = {n: e for n, e in self.errors.items() if n in pages}
        return served, failed


class Reached(Exception):
    """Raised by a stubbed client to prove the pre-flight let the start continue."""


def raise_reached(*a, **kw):
    raise Reached


def live_cfg(tmp_path):
    cfg = loader.load("live_us")
    return {**cfg,
            "data_root": str(tmp_path / "live"),
            "guard": {**cfg["guard"], "kill_file": str(tmp_path / "KILL")}}


def live_args(**kw):
    base = dict(env="live_us", live=True, duration=None, ui_port=8765, no_browser=True,
                verbose=False, skip_doc_check=False)
    base.update(kw)
    return argparse.Namespace(**base)


# ---- the check itself ------------------------------------------------------------------------


def test_first_run_is_a_new_baseline_that_needs_approval(tmp_path):
    # Gemini audit #20: a page with no approved version is never accepted silently.
    path = tmp_path / "docs.json"
    rep = cli.run_doc_check(path, fetch=Fetch(pages_v1()))
    assert rep.first_run == sorted(US_DOC_PAGES)
    assert rep.pending and not rep.ok and rep.exit_code == 1
    assert any("new baseline, needs --approve" in ln for ln in cli.format_doc_check(rep))
    saved = json.loads(path.read_text())
    assert saved["baselines"] == {} and saved["notices_baseline"] is None

    # Still unapproved on the next run, and the approval makes it the baseline.
    again = cli.run_doc_check(path, fetch=Fetch(pages_v1()))
    assert again.first_run == sorted(US_DOC_PAGES) and again.exit_code == 1
    acc = cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    assert acc.accepted and acc.ok and acc.exit_code == 0
    saved = json.loads(path.read_text())
    assert set(saved["baselines"]) == set(US_DOC_PAGES) and saved["notices_baseline"]
    assert cli.run_doc_check(path, fetch=Fetch(pages_v1())).ok


def test_unchanged_pages_stay_ok(tmp_path):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    rep = cli.run_doc_check(path, fetch=Fetch(pages_v1()))
    assert rep.ok and rep.first_run == [] and rep.changed == {} and rep.notices is None


def test_changed_page_stays_pending_until_approved(tmp_path):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    changed = with_page(pages_v1(), "fees", "version two, new fee")

    rep = cli.run_doc_check(path, fetch=Fetch(changed))
    assert set(rep.changed) == {"fees"}
    assert rep.pending and not rep.ok and rep.exit_code == 1
    assert any(ln.startswith("+") and "version two" in ln for ln in rep.changed["fees"].diff_lines)
    lines = cli.format_doc_check(rep)
    assert any(ln.startswith("  CHANGED fees") for ln in lines)
    assert any("PENDING" in ln for ln in lines)

    # The baseline has not moved, so the change is reported again on the next run.
    again = cli.run_doc_check(path, fetch=Fetch(changed))
    assert again.exit_code == 1 and set(again.changed) == {"fees"}

    # Back to the approved content: clean again.
    assert cli.run_doc_check(path, fetch=Fetch(pages_v1())).exit_code == 0


def test_approve_accepts_the_current_versions(tmp_path):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    changed = with_page(pages_v1(), "fees", "version two")

    rep = cli.run_doc_check(path, approve=True, fetch=Fetch(changed))
    assert set(rep.changed) == {"fees"}          # still shown for this run
    assert rep.accepted and not rep.pending and rep.ok and rep.exit_code == 0
    assert set(rep.approved) == set(US_DOC_PAGES)
    assert any("ACCEPTED fees" in ln for ln in cli.format_doc_check(rep))

    after = cli.run_doc_check(path, fetch=Fetch(changed))
    assert after.ok and after.changed == {}


def test_notices_change_is_pending_and_flags_maintenance(tmp_path):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    v2 = dict(pages_v1())
    v2["notices"] = f"<html><body>{NOTICES_MAINT}</body></html>"

    rep = cli.run_doc_check(path, fetch=Fetch(v2))
    assert rep.notices is not None and len(rep.notices.maintenance_added) == 1
    assert "notices" in rep.changed                # the notices page is also hashed
    assert rep.pending and rep.exit_code == 1
    assert any("[MAINTENANCE]" in ln for ln in cli.format_doc_check(rep))

    acc = cli.run_doc_check(path, approve=True, fetch=Fetch(v2))
    assert acc.accepted and acc.ok
    assert cli.run_doc_check(path, fetch=Fetch(v2)).ok


def test_failed_fetch_is_not_verified_and_keeps_the_old_baseline(tmp_path):
    path = tmp_path / "docs.json"
    cli.run_doc_check(path, approve=True, fetch=Fetch(pages_v1()))
    before = cli.load_doc_monitor(path).baseline_snapshot("fees").sha256
    changed = with_page(pages_v1(), "fees", "version two")

    rep = cli.run_doc_check(path, approve=True,
                            fetch=Fetch(changed, errors={"fees": "HTTPStatusError: 503"}))
    assert set(rep.errors) == {"fees"} and "fees" not in rep.changed
    assert "fees" not in rep.approved
    assert not rep.ok and rep.exit_code == 2
    assert any("FETCH FAILED fees" in ln for ln in cli.format_doc_check(rep))
    assert cli.load_doc_monitor(path).baseline_snapshot("fees").sha256 == before

    # A clean fetch later shows the change that was never approved.
    nxt = cli.run_doc_check(path, fetch=Fetch(changed))
    assert set(nxt.changed) == {"fees"} and nxt.exit_code == 1


def test_injected_monitor_is_used_and_saved(tmp_path):
    class FakeMonitor:
        pages = {"fees": "https://docs.example.test/fees"}

        def baseline_snapshot(self, name):
            return None

        def check_page(self, name, body, url=None):
            return None

        def check_notices(self, body, url=None):
            return None

        def pending_page_diffs(self):
            return {}

        def pending_notices_diff(self):
            return None

        def approve_page(self, name, body, url=None):
            return None

        def approve_notices(self, body):
            return []

        has_notices_baseline = False

        def discard_unapproved(self, names, notices=False):
            return None

        def to_dict(self):
            return {"fake": True}

    path = tmp_path / "fake.json"
    rep = cli.run_doc_check(path, fetch=Fetch({"fees": "x"}), monitor=FakeMonitor())
    assert rep.pending and rep.exit_code == 1 and rep.first_run == ["fees"]  # no baseline yet
    assert json.loads(path.read_text()) == {"fake": True}


def test_state_file_pages_do_not_override_the_configured_pages(tmp_path):
    path = tmp_path / "docs.json"
    path.write_text(json.dumps({"pages": {"retired": "https://old.example.test"},
                                "baselines": {}, "notices_baseline": None}))
    assert cli.load_doc_monitor(path).pages == dict(US_DOC_PAGES)


# ---- the fetcher -----------------------------------------------------------------------------


def test_fetch_reports_failures_per_page_and_identifies_the_client():
    seen_ua = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers["user-agent"])
        if request.url.path.endswith("/fees"):
            return httpx.Response(503)
        if request.url.path.endswith("/down"):
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(200, text=f"<p>{request.url.path}</p>")

    pages = {"fees": "https://docs.example.test/fees",
             "changelog": "https://docs.example.test/changelog",
             "down": "https://docs.example.test/down"}
    bodies, errors = cli.fetch_doc_pages(pages, pause_s=0,
                                         transport=httpx.MockTransport(handler))
    assert set(bodies) == {"changelog"}
    assert "503" in errors["fees"] and "ConnectError" in errors["down"]
    assert set(seen_ua) == {cli.DOC_CHECK_UA}
    assert "pair-ladder" not in cli.DOC_CHECK_UA


# ---- `pl check-docs` -------------------------------------------------------------------------


def test_check_docs_command_exit_codes(tmp_path, monkeypatch, capsys):
    path = tmp_path / "docs.json"
    monkeypatch.setattr(cli, "fetch_doc_pages", Fetch(pages_v1()))
    assert cli.main(["check-docs", "--state", str(path), "--approve"]) == 0  # establishes baselines

    monkeypatch.setattr(cli, "fetch_doc_pages",
                        Fetch(with_page(pages_v1(), "changelog", "new entry")))
    assert cli.main(["check-docs", "--state", str(path)]) == 1
    out = capsys.readouterr().out
    assert "CHANGED changelog" in out and "PENDING" in out

    assert cli.main(["check-docs", "--state", str(path), "--approve"]) == 0
    assert cli.main(["check-docs", "--state", str(path)]) == 0

    approved = with_page(pages_v1(), "changelog", "new entry")
    monkeypatch.setattr(cli, "fetch_doc_pages",
                        Fetch(approved, errors={"fees": "ConnectError: down"}))
    assert cli.main(["check-docs", "--state", str(path)]) == 2


def test_check_docs_default_state_is_under_the_live_data_root(tmp_path):
    cfg = live_cfg(tmp_path)
    assert cli.doc_state_path(cfg) == tmp_path / "live" / "docs_monitor.json"


# ---- the `pl us-live` pre-flight -------------------------------------------------------------


def test_us_live_refuses_to_start_while_a_doc_page_is_pending(tmp_path, monkeypatch, capsys):
    cfg = live_cfg(tmp_path)
    cli.run_doc_check(cli.doc_state_path(cfg), approve=True, fetch=Fetch(pages_v1()))
    monkeypatch.setattr(cli, "fetch_doc_pages", Fetch(with_page(pages_v1(), "fees", "v2")))

    def no_client(*a, **kw):
        raise AssertionError("no client may be built while a doc page is pending")
    monkeypatch.setattr(cli, "_us_client", no_client)

    assert cli.cmd_us_live(live_args(), cfg) == 2
    out = capsys.readouterr().out
    assert "CHANGED fees" in out and "us-live not started" in out


def test_us_live_pre_flight_refuses_when_a_page_cannot_be_checked(tmp_path, monkeypatch, capsys):
    cfg = live_cfg(tmp_path)
    cli.run_doc_check(cli.doc_state_path(cfg), approve=True, fetch=Fetch(pages_v1()))
    canned = cli.DocCheck(changed={}, notices=None, errors={"notices": "ConnectError: down"},
                          first_run=[], approved=[], accepted=False)
    monkeypatch.setattr(cli, "run_doc_check", lambda *a, **kw: canned)
    monkeypatch.setattr(cli, "_us_client", raise_reached)

    assert cli.doc_preflight(cfg, skip=False) is False
    assert "NOT VERIFIED" in capsys.readouterr().out
    assert cli.cmd_us_live(live_args(), cfg) == 2


def test_us_live_skip_flag_never_fetches(tmp_path, monkeypatch, capsys):
    cfg = live_cfg(tmp_path)
    fetch = Fetch(pages_v1())
    monkeypatch.setattr(cli, "fetch_doc_pages", fetch)
    monkeypatch.setattr(cli, "_us_client", raise_reached)

    with pytest.raises(Reached):
        cli.cmd_us_live(live_args(skip_doc_check=True), cfg)
    assert fetch.calls == 0
    assert "doc check skipped" in capsys.readouterr().out


def test_us_live_pre_flight_passes_on_clean_pages(tmp_path, monkeypatch):
    cfg = live_cfg(tmp_path)
    cli.run_doc_check(cli.doc_state_path(cfg), approve=True, fetch=Fetch(pages_v1()))
    fetch = Fetch(pages_v1())
    monkeypatch.setattr(cli, "fetch_doc_pages", fetch)
    monkeypatch.setattr(cli, "_us_client", raise_reached)

    with pytest.raises(Reached):
        cli.cmd_us_live(live_args(), cfg)
    assert fetch.calls == 1


def test_us_live_starts_once_the_change_is_approved(tmp_path, monkeypatch):
    cfg = live_cfg(tmp_path)
    cli.run_doc_check(cli.doc_state_path(cfg), approve=True, fetch=Fetch(pages_v1()))
    changed = with_page(pages_v1(), "fees", "v2")
    cli.run_doc_check(cli.doc_state_path(cfg), approve=True, fetch=Fetch(changed))
    monkeypatch.setattr(cli, "fetch_doc_pages", Fetch(changed))
    monkeypatch.setattr(cli, "_us_client", raise_reached)

    with pytest.raises(Reached):
        cli.cmd_us_live(live_args(), cfg)


def test_us_live_without_live_flag_does_not_fetch(tmp_path, monkeypatch):
    cfg = live_cfg(tmp_path)
    fetch = Fetch(pages_v1())
    monkeypatch.setattr(cli, "fetch_doc_pages", fetch)
    assert cli.cmd_us_live(live_args(live=False), cfg) == 2
    assert fetch.calls == 0
