"""Pilot capture: sanitization, raw venue I/O, manifest, shutdown summary, KPI math, shadow
quotes, competitor detection, and pilot_report on a synthetic run directory."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import time
from pathlib import Path

import httpx
import polars as pl
import pytest

from census.queue_sim import SimParams, simulate_window
from strategy.live import kpi
from strategy.live.capture import CaptureError, DurableLog, new_run_id
from strategy.live.research import Competition, ShadowBook, pennied, quote_price
from tests.unit.test_live_app import SLUG, T0, K, make_app
from venues.pm_us.auth import Signer
from venues.pm_us.books import Book
from venues.pm_us.client import ApiError, OrderStateUnknown, UsClient, UsSettings
from venues.pm_us.sanitize import REDACTED, Scrubber, redact, redact_config

SECRET = base64.b64encode(bytes(range(32))).decode()
KEY_ID = "KEYID-ZZ9-PLURAL-TEST"
SETTINGS = UsSettings(
    api_base="https://api.test",
    gateway_base="https://gw.test",
    ws_base="wss://ws.test",
    requests_per_second=100.0,
    max_concurrency=4,
    timeout_s=5.0,
    max_retries=0,
    user_agent="test",
)


def signer() -> Signer:
    return Signer.from_secret(KEY_ID, SECRET)


# ---- sanitization --------------------------------------------------------------------------
def test_redact_blanks_secret_looking_keys_and_keeps_the_rest():
    out = redact(
        {
            "us": {"keychain": {"secret_service": "svc"}, "requests_per_second": 10.0},
            "rate_stats": {"tokens": 3.2},
            "access_key": "x",
            "signature": "y",
        }
    )
    assert out["us"]["keychain"] == REDACTED
    assert out["us"]["requests_per_second"] == 10.0
    assert out["rate_stats"]["tokens"] == 3.2  # "tokens" is not a secret key
    assert out["access_key"] == REDACTED and out["signature"] == REDACTED


def test_redact_config_drops_the_keychain_layout():
    cfg = {
        "us": {
            "keychain": {"account": "a", "key_id_service": "k", "secret_service": "s"},
            "ws_base": "wss://x",
        }
    }
    text = json.dumps(redact_config(cfg))
    assert "key_id_service" not in text and "secret_service" not in text
    assert "wss://x" in text


def test_scrubber_removes_registered_values_from_text():
    s = Scrubber()
    s.add(KEY_ID)
    s.add_signature("c2lnbmF0dXJlLXZhbHVlLTEyMzQ1Njc4OTA=")
    out = s.text(f"echo {KEY_ID} and c2lnbmF0dXJlLXZhbHVlLTEyMzQ1Njc4OTA= done")
    assert KEY_ID not in out and "c2lnbmF0" not in out
    assert out.count(REDACTED) == 2


# ---- raw venue I/O and error bodies --------------------------------------------------------
def _client(handler, records, scrub: Scrubber) -> UsClient:
    return UsClient(
        SETTINGS,
        signer(),
        guard_check=lambda req: None,
        transport=httpx.MockTransport(handler),
        io_log=records.append,
        scrubber=scrub,
    )


def test_error_body_is_captured_in_full_and_no_secret_reaches_the_record():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["sig"] = request.headers["X-PM-Signature"]
        seen["key"] = request.headers["X-PM-Access-Key"]
        msg = "post-only order would cross the book " + "x" * 700
        return httpx.Response(400, json={"message": msg, "echo": seen["sig"] + seen["key"]})

    records: list[dict] = []
    scrub = Scrubber()
    scrub.add(KEY_ID)
    req = {
        "marketSlug": SLUG,
        "intent": "ORDER_INTENT_BUY_LONG",
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": "0.40", "currency": "USD"},
        "quantity": 1,
        "participateDontInitiate": True,
    }

    async def go() -> ApiError:
        c = _client(handler, records, scrub)
        with pytest.raises(ApiError) as ei:
            await c.create(req)
        await c._http.aclose()
        return ei.value

    err = asyncio.run(go())
    assert len(records) == 1
    rec = records[0]
    assert rec["status"] == 400 and rec["method"] == "POST" and rec["path"] == "/v1/orders"
    assert rec["body"]["participateDontInitiate"] is True  # the sanitized request
    assert "x" * 700 in rec["resp"]  # the full reject text
    text = json.dumps(rec)
    assert seen["key"] not in text and seen["sig"] not in text
    assert "X-PM" not in text and "headers" not in rec
    assert seen["key"] not in err.body and seen["sig"] not in err.body  # the raised error too
    assert err.body.count(REDACTED) >= 1


def test_every_attempt_is_recorded_with_its_outcome_and_transport_errors_too():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("reset by peer")
        return httpx.Response(200, json={"orders": []})

    records: list[dict] = []

    async def go():
        c = UsClient(
            SETTINGS,
            signer(),
            guard_check=lambda req: None,
            transport=httpx.MockTransport(handler),
            io_log=records.append,
            scrubber=Scrubber(),
        )
        with pytest.raises(OrderStateUnknown):  # a create is never retried blindly
            await c.create({"marketSlug": SLUG, "quantity": 1})
        await c._http.aclose()

    asyncio.run(go())
    assert records and records[0]["outcome"] == "transport_error"
    assert "reset by peer" in records[0]["error"]


def test_create_500_and_non_json_2xx_create_are_unknown_and_a_4xx_is_an_api_error(monkeypatch):
    async def run_case(status: int, body: str, ctype: str) -> Exception:
        def handler(request):
            return httpx.Response(status, text=body, headers={"content-type": ctype})

        c = UsClient(
            SETTINGS, signer(), guard_check=lambda r: None, transport=httpx.MockTransport(handler)
        )
        try:
            with pytest.raises(Exception) as ei:
                await c.create({"marketSlug": SLUG})
            return ei.value
        finally:
            await c._http.aclose()

    # a 500 on a create may have placed the order (audit B4): an unknown state, reconciled
    # before anything else is sent, never a definite refusal
    assert isinstance(asyncio.run(run_case(500, "boom", "text/plain")), OrderStateUnknown)
    assert isinstance(asyncio.run(run_case(422, "bad", "text/plain")), ApiError)
    assert isinstance(asyncio.run(run_case(200, "<html>", "text/html")), OrderStateUnknown)


# ---- durable capture -----------------------------------------------------------------------
def test_durable_log_writes_per_day_jsonl_flushed_and_tagged(tmp_path: Path):
    log = DurableLog(tmp_path / "live", "RUN-A", scrubber=Scrubber())
    log("placed", id="o-1", side="bid")
    log.write("raw/venue", {"kind": "venue", "status": 200}, sync=True)
    log.flush()
    events = (tmp_path / "live").glob("events_*.jsonl")
    rows = [json.loads(x) for p in events for x in p.read_text().splitlines()]
    assert rows[0]["kind"] == "placed" and rows[0]["run"] == "RUN-A" and "t" in rows[0]
    raw = list((tmp_path / "live" / "raw").glob("venue_*.jsonl"))
    assert len(raw) == 1 and json.loads(raw[0].read_text())["status"] == 200
    log.close()


def test_durable_log_scrubs_registered_secrets_from_every_line(tmp_path: Path):
    scrub = Scrubber()
    scrub.add(KEY_ID)
    log = DurableLog(tmp_path / "live", "RUN-S", scrubber=scrub)
    log("note", detail=f"the key is {KEY_ID}")
    log.close()
    text = "".join(p.read_text() for p in (tmp_path / "live").glob("events_*.jsonl"))
    assert KEY_ID not in text and REDACTED in text


def test_a_failed_write_is_surfaced_not_swallowed(tmp_path: Path, monkeypatch):
    log = DurableLog(tmp_path / "live", "RUN-F", scrubber=Scrubber())

    def broken(self, stream, day, line, sync):
        raise OSError("No space left on device")

    monkeypatch.setattr(DurableLog, "_append", broken)
    log("placed", id="o-1")
    log.flush()
    assert log.failed is not None and "No space left" in log.failed
    with pytest.raises(CaptureError):
        log("placed", id="o-2")
    log.close()


def test_write_json_is_atomic_and_scrubbed(tmp_path: Path):
    scrub = Scrubber()
    scrub.add(KEY_ID)
    log = DurableLog(tmp_path / "live", "RUN-J", scrubber=scrub)
    path = log.write_json("manifest_RUN-J.json", {"run_id": "RUN-J", "note": KEY_ID})
    assert not (tmp_path / "live" / "manifest_RUN-J.json.tmp").exists()
    assert KEY_ID not in path.read_text() and json.loads(path.read_text())["run_id"] == "RUN-J"
    log.close()


def test_run_ids_sort_by_start_time():
    assert new_run_id(1_700_000_000).startswith("20231114T22")


# ---- manifest and shutdown summary (live app) ----------------------------------------------
@pytest.fixture
def clocked(tmp_path: Path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    return clock


def stop_after(app, n: int) -> None:
    """The fake clock is frozen, so the loop's duration never ends: stop after n ticks."""
    real = app.tick
    count = {"n": 0}

    async def counted(now):
        count["n"] += 1
        if count["n"] >= n:
            app.stop_request = True
        await real(now)

    app.tick = counted


def _app_with_capture(tmp_path: Path, clock, run_id="RUN-M"):
    venue, books, app = make_app(tmp_path, clock)
    live = tmp_path / "live"
    scrub = Scrubber()
    scrub.add(KEY_ID)
    cap = DurableLog(live, run_id, scrubber=scrub)
    app.ev = cap
    app.capture = cap
    app.run_id = run_id
    app.run_info = {
        "identity": {"git_commit": "abc123", "git_dirty": True},
        "config": redact_config(
            {"us": {"keychain": {"secret_service": "s"}, "requests_per_second": 10.0}}
        ),
        "data_root": str(live),
        "guard": {"max_loss_usd": 10.0},
    }
    return venue, books, app, cap, live


def test_manifest_has_identity_effective_params_caps_and_start_state(tmp_path, clocked):
    venue, books, app, cap, live = _app_with_capture(tmp_path, clocked)
    stop_after(app, 2)
    asyncio.run(app.run(duration_s=None))
    cap.close()
    man = json.loads((live / "manifest_RUN-M.json").read_text())
    assert man["identity"]["git_commit"] == "abc123" and man["identity"]["git_dirty"] is True
    assert man["config"]["us"]["keychain"] == REDACTED
    assert "secret_service" not in json.dumps(man)
    assert man["params"]["asset"] == "btc" and "postonly_reject_re" in man["params"]
    assert man["guard_caps"]["max_loss_usd"] == 10.0
    assert man["environment"] == "live_us"
    assert man["convention"] == "unverified"
    assert man["start"]["cash"] == venue.cash
    assert man["start"]["positions_read"] is True       # the first reconciliation rewrote it
    assert "positions_net_up" in man["start"] and "open_orders" in man["start"]


def test_manifest_records_paper_environment_when_passed(tmp_path, clocked):
    from risk.guard import Caps, Guard
    from strategy.live.app import LiveApp
    from strategy.live.params import LiveParams
    from tests.unit.test_live_app import FakeFeed, FakeStream, FakeVenue
    from venues.pm_us.books import VenueBooks

    paper_dir = tmp_path / "paper"
    cap = DurableLog(paper_dir, "RUN-P", scrubber=Scrubber())
    guard = Guard(Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL"), "unverified")
    venue = FakeVenue(guard, clocked)
    app = LiveApp(venue, guard, LiveParams(require_gtd=False), "unverified", cap,
                  FakeFeed(clocked), VenueBooks(), FakeStream(),
                  clock_probe=lambda: (0.0, 0.1), capture=cap, environment="paper")
    stop_after(app, 2)
    asyncio.run(app.run(duration_s=None))
    cap.close()
    man = json.loads((paper_dir / "manifest_RUN-P.json").read_text())
    assert man["environment"] == "paper"


def test_a_crash_writes_the_summary_and_cancels_everything(tmp_path, clocked):
    venue, books, app, cap, live = _app_with_capture(tmp_path, clocked, run_id="RUN-C")
    calls = {"n": 0}
    real_tick = app.tick

    async def flaky_tick(now):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom in the decision")
        await real_tick(now)

    app.tick = flaky_tick
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(app.run(duration_s=5.0))
    cap.close()
    summary = json.loads((live / "summary_RUN-C.json").read_text())
    assert summary["exit_reason"] == "crash: RuntimeError"
    assert "boom" in summary["error"]
    assert summary["shutdown_open_orders"] == 0
    events = [
        json.loads(x) for p in live.glob("events_*.jsonl") for x in p.read_text().splitlines()
    ]
    kinds = [e["kind"] for e in events]
    assert "crash" in kinds and "stop" in kinds
    crash = next(e for e in events if e["kind"] == "crash")
    assert "boom in the decision" in crash["traceback"] or "boom" in crash["error"]


def test_a_failed_capture_stops_the_run_with_the_reason_in_the_summary(tmp_path, clocked):
    venue, books, app, cap, live = _app_with_capture(tmp_path, clocked, run_id="RUN-D")
    real = app.tick

    async def disk_fails_on_second_tick(now):
        if app.stats["loops"] == 1:
            cap.failed = "OSError: disk full"  # the writer reports a failure mid-run
        await real(now)

    app.tick = disk_fails_on_second_tick
    asyncio.run(app.run(duration_s=None))  # the loop stops on the failure, cancels, writes
    cap.close()
    summary = json.loads((live / "summary_RUN-D.json").read_text())
    assert summary["exit_reason"].startswith("capture failed")
    assert summary["capture"]["failed"] == "OSError: disk full"


# ---- KPI math ------------------------------------------------------------------------------
def test_markout_signs_are_in_up_terms_for_both_sides():
    # a bid bought Up at 0.40; the mid later 0.42: favourable by 2 cents
    assert kpi.mark_c("bid", 0.40, 0.42) == pytest.approx(2.0)
    assert kpi.mark_c("bid", 0.40, 0.38) == pytest.approx(-2.0)
    # an ask sold Up at 0.60; the mid later 0.57: favourable by 3 cents
    assert kpi.mark_c("ask", 0.60, 0.57) == pytest.approx(3.0)
    assert kpi.mark_c("ask", 0.60, 0.63) == pytest.approx(-3.0)


def test_f_exit_is_the_share_of_contracts_exited_as_taker():
    fills = [
        {"slug": "a", "qty": 1.0, "exit": False},
        {"slug": "a", "qty": 3.0, "exit": True},
        {"slug": "b", "qty": 6.0, "exit": False},
    ]
    fx = kpi.exit_share(fills)
    assert fx["value"] == pytest.approx(0.3)


def test_cluster_interval_resamples_windows_not_fills():
    # one window with a large fill, many small ones: the interval must reflect windows
    rows_few = [("w1", 10.0, 10.0), ("w2", -4.0, 10.0), ("w3", 2.0, 10.0)]
    rows_split = [(c, n / 5, d / 5) for c, n, d in rows_few for _ in range(5)]
    a = kpi.ratio_ci(rows_few, boot=500)
    b = kpi.ratio_ci(rows_split, boot=500)
    assert a["value"] == pytest.approx(b["value"])
    # splitting a window into rows does not shrink the interval (it is clustered)
    assert a["lo"] == pytest.approx(b["lo"], abs=1e-9) and a["hi"] == pytest.approx(
        b["hi"], abs=1e-9
    )
    assert a["lo"] <= a["value"] <= a["hi"]
    # boot is unused now (cluster-t interval): boot=0 gives the same interval, not None
    assert kpi.ratio_ci(rows_few, boot=0)["lo"] == pytest.approx(a["lo"], abs=1e-12)
    assert kpi.ratio_ci(rows_few)["lo"] is not None


def test_lead_lag_finds_the_lagged_series():
    spot = [
        100.0,
        101.0,
        99.0,
        102.0,
        98.0,
        103.0,
        97.0,
        104.0,
        96.0,
        105.0,
        95.0,
        106.0,
        94.0,
        107.0,
        93.0,
        108.0,
    ]
    mid = [0.5, 0.5] + [x / 1000 for x in spot[:14]]  # mid[t] = spot[t - 2]: two seconds later
    ll = kpi.lead_lag([(spot, mid)], max_lag=3)
    best = max(ll, key=lambda k: ll[k] if ll[k] is not None else -9)
    assert best == 2


# ---- shadow quotes -------------------------------------------------------------------------
def _book(bid: float, bid_sz: float, ask: float, ask_sz: float) -> Book:
    return Book(((bid, bid_sz),), ((ask, ask_sz),), 0.0)


def test_shadow_fills_agree_with_the_batch_queue_simulator():
    """The same window through census/queue_sim.simulate_window and the online ShadowBook."""
    t0, t1 = 0, 30
    books_rows = []
    for t in range(t0, t1):
        books_rows.append(
            {
                "server_ms": t * 1000,
                "best_bid": 0.40,
                "best_ask": 0.42,
                "bid_px": [0.40, 0.39],
                "bid_sz": [50.0, 100.0],
                "ask_px": [0.42],
                "ask_sz": [30.0],
            }
        )
    prints = [(5, False, 0.40, 20.0), (6, False, 0.40, 40.0)]  # (second, taker buys Up, px, qty)
    bk = pl.DataFrame(books_rows)
    fl = pl.DataFrame(
        {
            "ts_ns": [s * 1_000_000_000 for s, _, _, _ in prints],
            "price": [px for _, _, px, _ in prints],
            "qty": [q for _, _, _, q in prints],
            "taker_buys_up": [b for _, b, _, _ in prints],
        }
    )
    batch = simulate_window(
        bk, fl, t0, t1, SimParams(size=1.0, latency_ms=0, max_abs_moneyness=0.5, min_seconds_left=0)
    )
    batch_bid = [(f.ts_ns, f.qty) for f in batch if f.maker_buys_up]

    sb = ShadowBook([1.0], offsets=(1,), latency_s=0.0)
    print_at = {s: (b, px, q) for s, b, px, q in prints}
    online = []
    for t in range(t0, t1):
        sb.step(
            float(t),
            "slug",
            float(t1),
            {"fair": 0.41},
            _book(0.40, books_rows[t]["bid_sz"][0], 0.42, 30.0),
            "none",
        )
        if t in print_at:
            b, px, q = print_at[t]
            sb.on_print("slug", px, q, b, float(t))
    for f in sb.fills:
        if f["side"] == "bid" and f["anchor"] == "fair":
            online.append((int(f["t"]) * 1_000_000_000, f["qty"]))
    assert batch_bid and online
    assert online == [(ts, q) for ts, q in batch_bid]


def test_shadow_quote_prices_sit_k_ticks_behind_the_anchor():
    assert quote_price("bid", 0.41, 1, 0.01) == pytest.approx(0.40)
    assert quote_price("ask", 0.41, 1, 0.01) == pytest.approx(0.42)
    assert quote_price("bid", 0.41, 3, 0.01) == pytest.approx(0.38)
    assert quote_price("ask", 0.99, 2, 0.01) == pytest.approx(0.99)  # clamped below 1


def test_shadow_fill_is_marked_in_up_terms_and_settles():
    sb = ShadowBook([1.0], offsets=(1,), latency_s=0.0)
    b0 = _book(0.40, 50.0, 0.42, 30.0)
    sb.step(0.0, "slug", 300.0, {"fair": 0.41}, b0, "kill:k3")
    sb.on_print("slug", 0.40, 60.0, False, 1.0)  # a sell through our queue
    assert sb.fills and sb.fills[0]["blocked"] == "kill:k3"
    sb.mark(3.0, _book(0.41, 50.0, 0.43, 30.0))  # mid 0.42, two seconds on
    rec = sb.fills[0]
    assert rec["marks"]["1"] == pytest.approx(2.0)  # bought 0.40, mid 0.42: +2c
    done = sb.settle("slug", up_won=False)
    assert done and done[0]["marks"]["settle"] == pytest.approx(-40.0)  # Up lost: -40c


def test_pennied_detects_an_improvement_on_our_side_only():
    assert pennied("bid", 0.40, 0.41) is True
    assert pennied("bid", 0.40, 0.39) is False
    assert pennied("bid", 0.40, None) is False
    assert pennied("ask", 0.42, 0.41) is True
    assert pennied("ask", 0.42, 0.43) is False


def test_competition_counts_pennies_and_being_alone():
    comp = Competition()
    own = [("o-1", "bid", 0.40, 5.0, 0.0)]
    events = comp.observe(1.0, _book(0.40, 5.0, 0.42, 9.0), own)  # alone at 0.40
    assert events == [] and comp.alone_ticks == 1 and comp.pennied_ticks == 0
    events = comp.observe(1.5, _book(0.41, 3.0, 0.42, 9.0), own)  # someone bids 0.41
    assert comp.pennied_ticks == 1 and events and events[0]["kind"] == "penny"
    assert events[0]["ms_after_place"] == pytest.approx(1500.0)


# ---- pilot_report on a synthetic run -------------------------------------------------------
def _write_run(data_root: Path, run_id: str = "RUN-R") -> Path:
    live = data_root / "live"
    (live / "raw").mkdir(parents=True)
    day = "2026-12-06"

    def jl(path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            for r in rows:
                f.write(json.dumps({"run": run_id, **r}) + "\n")

    manifest = {
        "run_id": run_id,
        "started": 1.0,
        "convention": "unverified",
        "identity": {
            "git_commit": "deadbeef",
            "git_dirty": False,
            "tracked_changes": 0,
            "untracked_files": 3,
        },
        "guard_caps": {"max_loss_usd": 10.0},
        "params": {
            "asset": "btc",
            "postonly_reject_re": "cross|participat|post.?only",
            "balance_tol_usd": 0.02,
        },
        "start": {"cash": 15.0, "open_orders": [], "ledger_expected_cash": 0.0},
    }
    (live / f"manifest_{run_id}.json").write_text(json.dumps(manifest))
    summary = {
        "run_id": run_id,
        "exit_reason": "duration reached",
        "error": None,
        "venue_delta_usd": -0.5,
        "cash_start": 15.0,
        "cash_end": 14.5,
        "capture": {"failed": None, "dropped": 0, "records": {"events": 9}},
        "shutdown_open_orders": 0,
    }
    (live / f"summary_{run_id}.json").write_text(json.dumps(summary))
    jl(
        live / f"events_{day}.jsonl",
        [
            {
                "t": 10.0,
                "kind": "placed",
                "id": "o-1",
                "side": "bid",
                "price": 0.40,
                "qty": 1.0,
                "ms": 80.0,
                "exit": False,
                "queue_ahead": 50.0,
            },
            {
                "t": 11.0,
                "kind": "postonly_reject",
                "side": "ask",
                "price": 0.41,
                "status": 400,
                "body": "would cross",
                "ack_ms": 40.0,
            },
            {
                "t": 12.0,
                "kind": "rejected",
                "side": "bid",
                "price": 0.39,
                "status": 400,
                "body": "bad tick",
                "post_only_candidate": False,
            },
            {
                "t": 13.0,
                "kind": "fill",
                "slug": SLUG,
                "side": "bid",
                "price": 0.40,
                "qty": 1.0,
                "exit": False,
                "order": "o-1",
                "fid": "o-1:1",
                "cancel_race": False,
            },
            {
                "t": 14.0,
                "kind": "kill_switch",
                "name": "k7_ack_widen",
                "state": "tripped",
                "reason": "ack median 300 ms",
                "halts": False,
            },
            {"t": 15.0, "kind": "k", "slug": SLUG, "k": K},
            {"t": 16.0, "kind": "window", "slug": SLUG, "start": 0.0, "end": 300.0},
            {
                "t": 17.0,
                "kind": "venue_check",
                "result": {"check": "good_till_date", "ok": True, "gone_after_gtt_s": 0.2},
            },
            {"t": 18.0, "kind": "clock", "offset_ms": 0.3, "err_ms": 0.1},
        ],
    )
    raw = [
        {
            "kind": "venue",
            "method": "POST",
            "path": "/v1/orders",
            "status": 400,
            "body": {"participateDontInitiate": True},
            "resp": '{"message":"would cross the book"}',
            "ms": 40.0,
            "send_t": 11.0,
        },
        {
            "kind": "venue",
            "method": "POST",
            "path": "/v1/orders",
            "status": 200,
            "body": {"participateDontInitiate": True},
            "resp": '{"id":"o-1","createTime":"x"}',
            "ms": 80.0,
            "send_t": 10.0,
        },
        {
            "kind": "venue",
            "method": "GET",
            "path": "/v1/account/balances",
            "status": 200,
            "resp": '{"balances":[{"currency":"USD","currentBalance":15.0}]}',
            "send_t": 9.0,
        },
        {
            "kind": "venue",
            "method": "GET",
            "path": "/v1/portfolio/positions",
            "status": 200,
            "resp": '{"positions":{"x":{"netPositionDecimal":"-2"}}}',
            "send_t": 9.5,
        },
    ]
    jl(live / "raw" / f"venue_{day}.jsonl", raw)
    jl(
        live / "raw" / f"private_{day}.jsonl",
        [{"kind": "frame", "raw": '{"order":"o-1","commissionNotionalCollected":"0.01"}'}],
    )
    jl(
        live / f"fills_{day}.jsonl",
        [
            {
                "kind": "fill",
                "fid": "o-1:1",
                "slug": SLUG,
                "side": "bid",
                "price": 0.40,
                "qty": 1.0,
                "exit": False,
                "t": 10.5,
                "t_to_close": 200.0,
                "p_fair": 0.44,
                "queue_at_quote": 50.0,
                "queue_at_fill": 20.0,
                "time_to_fill_s": 0.5,
                "cancel_race": False,
            },
            {"kind": "mark", "id": "o-1:1", "h": "5", "cents": 1.5, "mid": 0.415, "lag_s": 0.0},
            {"kind": "mark", "id": "o-1:1", "h": "settle", "cents": 60.0, "mid": 1.0},
        ],
    )
    jl(
        live / f"shadow_{day}.jsonl",
        [
            {
                "kind": "shadow_fill",
                "sid": "sh1:1",
                "anchor": "fair",
                "side": "bid",
                "offset": 1,
                "size": 1.0,
                "qty": 1.0,
                "price": 0.40,
                "t": 12.0,
                "slug": SLUG,
                "blocked": "kill:k3",
                "end": 300.0,
            },
            {"kind": "mark", "id": "sh1:1", "h": "settle", "cents": -40.0, "mid": 0.0},
        ],
    )
    jl(
        live / f"decisions_{day}.jsonl",
        [
            {"kind": "decision", "t": 10.0, "key": "quoting", "slug": SLUG},
            {"kind": "decision", "t": 12.0, "key": "halt:k7_ack_widen", "slug": SLUG},
            {"kind": "decision", "t": 13.0, "key": "quoting", "slug": SLUG},
        ],
    )
    jl(
        live / f"kpi_{day}.jsonl",
        [
            {
                "kind": "window",
                "slug": SLUG,
                "start": 0.0,
                "end": 300.0,
                "up_won": True,
                "k": K,
                "k_ours": K,
                "k_err_bp": 0.0,
                "close_ours": K,
                "p_close": 0.8,
                "mid_close": 0.7,
                "contracts": 1.0,
                "bought": 1.0,
                "sold": 0.0,
                "fills": 1,
                "maker_fills": 1,
                "taker_fills": 0,
                "markout_c": {"5": 1.5, "settle": 60.0},
                "net_usd": 0.6,
                "fee_usd": 0.0,
                "rebate_usd": 0.0,
                "gross_usd": 0.6,
                "quote_s": 200.0,
                "paused_s": {"halt:k7": 20.0},
                "kill_trips": 1,
                "loss_max_usd": 0.4,
                "regime": {"realized_vol_bp": 2.0, "prints": 9},
            },
            {
                "kind": "rolling",
                "why": "stop",
                "capital": {"share_mean": 0.04, "pnl_per_dollar_hour": 0.1},
                "competition": {"pennied_share": 0.1, "alone_share": 0.6},
            },
        ],
    )
    jl(
        live / f"model_{day}.jsonl",
        [
            {
                "kind": "series",
                "slug": SLUG,
                "t": float(i),
                "p_fair": 0.5 + 0.01 * i,
                "mid": 0.5 + 0.01 * (i - 1) if i else 0.5,
                "spot_cb": 100.0 + i,
            }
            for i in range(1, 8)
        ],
    )
    jl(
        live / f"competition_{day}.jsonl",
        [{"kind": "penny", "order": "o-1", "side": "bid", "price": 0.40, "better": 0.41}],
    )
    jl(
        live / f"hot_{day}.jsonl",
        [
            {
                "kind": "order",
                "id": "o-1",
                "book_to_decision_ms": 3.0,
                "decision_to_send_ms": 0.5,
                "sent_to_ack_ms": 80.0,
            },
            {"kind": "lag", "loop_lag_ms_p99": 1.0, "ws_lag_ms_p99": 40.0},
        ],
    )
    ledger = data_root / "ledger" / "live_us.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"type": "fill", "cash_usd": "-0.40"}) + "\n")
    return live


def test_pilot_report_renders_every_section_from_a_synthetic_run(tmp_path, capsys):
    data_root = tmp_path / "data"
    _write_run(data_root)
    rep = _load_report()
    out_json = tmp_path / "r.json"
    live = str(data_root / "live")
    assert rep.main(["--run", "RUN-R", "--root", live, "--json", str(out_json)]) == 0
    text = capsys.readouterr().out
    for section in (
        "RUN RUN-R",
        "== ORDERS AND FILLS",
        "== LATENCY",
        "== REJECTS",
        "== P&L THREE WAYS",
        "== MARKOUTS",
        "== KILL SWITCHES",
        "== VERIFY ANSWERS",
        "== SHADOW LADDER",
        "== COMPETITORS",
        "== CAPTURE HEALTH",
        "== GATES",
    ):
        assert section in text, section
    assert "would cross the book" in text and "post-only text matches" in text
    assert "balance reserves resting bids" in text and "netPositionDecimal" in text
    data = json.loads(out_json.read_text())
    gates = {g["id"]: g for g in data["gates"]}
    assert gates["P5.net"]["status"] == "insufficient-n"  # one window is not a sample
    assert gates["P5.unrec"]["status"] == "pass"
    assert data["verify"]["postonly_regex"]["all_match"] is True
    assert data["verify"]["fee_fields_seen"].get("commissionNotionalCollected") == "0.01"
    assert data["verify"]["net_position_sign_seen"] == {"negative": 1}


def _load_report():
    path = Path(__file__).resolve().parents[2] / "scripts" / "pilot_report.py"
    spec = importlib.util.spec_from_file_location("pilot_report", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_pilot_report_output_contains_no_credential_text(tmp_path, capsys):
    data_root = tmp_path / "data"
    live = _write_run(data_root)
    for p in live.rglob("*.json*"):
        assert KEY_ID not in p.read_text()
    rep = _load_report()
    rep.main(["--run", "RUN-R", "--root", str(data_root / "live")])
    out = capsys.readouterr().out
    assert KEY_ID not in out and "X-PM-" not in out


def _records(live: Path, stream: str) -> list[dict]:
    out = []
    for p in sorted(live.glob(f"{stream}_*.jsonl")):
        out += [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return out


def test_a_window_is_recorded_end_to_end(tmp_path, clocked):
    from tests.unit.test_live_app import frame, market

    venue, books, app, cap, live = _app_with_capture(tmp_path, clocked, run_id="RUN-E")
    clock = clocked

    def step():                       # what run() does per loop: tick, then bookkeeping
        asyncio.run(app.tick(clock[0]))
        app._after_tick(clock[0])

    frame(books, clock)
    step()
    step()
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    step()
    reconcile_t = clock[0]
    clock[0] = app.fills[0].t + 5.0           # B3: exact-horizon frame at t_fill + 5
    frame(books, clock, bid=0.76, ask=0.77)
    clock[0] = reconcile_t + 5.5
    frame(books, clock, bid=0.76, ask=0.77)
    step()
    clock[0] = T0 + 330                       # window over, settled Up
    venue.market_doc = market(resolved_up=True)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    cap.close()
    man = json.loads((live / "manifest_RUN-E.json").read_text())
    assert man["start"]["positions_read"] is True           # the first reconciliation filled it
    assert "positions_net_up" in man["start"] and "open_orders" in man["start"]
    assert any(e["kind"] == "start_state" for e in _records(live, "events"))

    fills = _records(live, "fills")
    fill_rows = [r for r in fills if r["kind"] == "fill"]
    marks = [r for r in fills if r["kind"] == "mark"]
    # the bid we bought, then our ask, which the venue crossed once the book moved up
    assert [r["side"] for r in fill_rows] == ["bid", "ask"]
    fr = fill_rows[0]
    assert fr["fid"].startswith(oid) and fr["t_src"] in ("estimated", "private")
    assert fr["queue_at_quote"] is not None and fr["time_to_fill_s"] is not None
    mine = [m for m in marks if m["id"] == fr["fid"]]
    assert {m["h"] for m in mine} >= {"1", "5", "settle"}
    five = next(m for m in mine if m["h"] == "5")
    assert five["at_h"] is True
    assert five["cents"] == pytest.approx(100 * (0.765 - fr["price"]), abs=0.01)   # bid: mid - px
    decisions = _records(live, "decisions")
    assert decisions and all("quoting" in d for d in decisions)
    assert any(d["quoting"] for d in decisions)
    model = _records(live, "model")
    assert any(m.get("kind") == "series" for m in model)
    kpi_rows = _records(live, "kpi")
    window = next(r for r in kpi_rows if r["kind"] == "window")
    assert window["fills"] == 2 and window["up_won"] is True
    assert window["bought"] == 1.0 and window["sold"] == 1.0
    # M14: estimated-time fills omit 1s/5s marks from KPIs (still written in raw fills above).
    assert window["quote_s"] > 0 and window["markout_c"]["5"] is None
    # settlement markouts: bought 0.66 with Up winning (+34c), sold 0.74 (-26c): qty-weighted 4c
    assert window["markout_c"]["settle"] == pytest.approx(4.0, abs=0.01)
    assert window["loss_max_usd"] is not None and window["loss_cap_share_max"] is not None
    rolling = [r for r in kpi_rows if r["kind"] == "rolling"]
    assert rolling and rolling[-1]["n_fills"] == 2
    hot = _records(live, "hot")
    assert any(h.get("kind") == "order" and h.get("sent_to_ack_ms") is not None for h in hot)
    events = _records(live, "events")
    fill_event = next(e for e in events if e["kind"] == "fill")
    assert fill_event["fid"] == fr["fid"] and fill_event["cancel_race"] is False


# ---- private recorder against a local socket -----------------------------------------------
async def test_private_feed_keeps_raw_frames_and_reconnects_after_a_drop():
    from websockets.asyncio.server import serve

    from venues.pm_us.ws import PrivateFeed

    conns: list[list[dict]] = []
    frames_sent = ['{"order":{"id":"o-1","cumQuantity":"1"}}', '{"position":{"x":"-1"}}']

    async def handler(ws):
        subs: list[dict] = []
        conns.append(subs)
        for _ in range(3):                      # the three subscriptions
            subs.append(json.loads(await ws.recv()))
        if len(conns) == 1:
            for f in frames_sent:
                await ws.send(f)
            await ws.close()                    # a drop: the feed must come back
            return
        await ws.send('{"balance":{"currency":"USD"}}')
        await ws.wait_closed()                  # ends when the feed closes its side

    got: list[tuple[float, str]] = []
    events: list[dict] = []
    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        feed = PrivateFeed(f"ws://127.0.0.1:{port}", signer(),
                           lambda t, raw: got.append((t, raw)),
                           lambda t, ev: events.append(ev), max_backoff_s=0.2)
        task = asyncio.create_task(feed.run())
        for _ in range(100):
            if len(got) >= 3:
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [raw for _, raw in got][:2] == frames_sent                   # exact bytes
    assert got[2][1] == '{"balance":{"currency":"USD"}}'
    assert [m["subscribe"]["subscriptionType"] for m in conns[0]] == [
        "SUBSCRIPTION_TYPE_ORDER",
        "SUBSCRIPTION_TYPE_POSITION",
        "SUBSCRIPTION_TYPE_ACCOUNT_BALANCE",
    ]
    assert feed.connects >= 2 and feed.disconnects >= 1
    assert {"connected", "disconnected"} <= {e["event"] for e in events}


async def test_a_callback_failure_stops_the_private_feed_instead_of_retrying():
    from websockets.asyncio.server import serve

    from venues.pm_us.ws import FeedCallbackError, PrivateFeed

    async def handler(ws):
        for _ in range(3):
            await ws.recv()
        await ws.send('{"order":{}}')
        await ws.wait_closed()

    def broken(t, raw):
        raise OSError("disk full")

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        feed = PrivateFeed(f"ws://127.0.0.1:{port}", signer(), broken, lambda t, ev: None,
                           max_backoff_s=0.2)
        with pytest.raises(FeedCallbackError, match="disk full"):
            await asyncio.wait_for(feed.run(), 5)
