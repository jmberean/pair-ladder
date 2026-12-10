from __future__ import annotations

import argparse
import asyncio
import copy
import json
import signal
import time
from pathlib import Path

import numpy as np
import polars as pl
import pytest

import cli
from analytics.e5_proxy import CoverageSegment, WindowReproSummary
from analytics.rate_budget import (
    ConnectionLifecycle,
    RawWsAuditReport,
    RequoteBreakdown,
    ScenarioResult,
    SpanBench,
    TokenBucketStats,
)
from analytics.toxicity import E7Report
from census.e3_analysis import (
    AttributionSummary,
    PairedBias,
    SideBiasComparison,
    SideModeMetrics,
    SweepRow,
)
from census.stats import RatioStat
from metadata.monitor import E10ReplayResult, ReplayDetection


def test_day_ranges_newest_first_and_cover_range():
    s, e = 1795969500, 1796055900  # Nov 29 16:25 -> Nov 30 16:25 UTC
    r = cli._day_ranges(s, e)
    assert r == [(1796083200 - 86400, e), (s, 1796083200 - 86400)]
    assert r[-1][0] == s and r[0][1] == e


def test_parse_new_subcommands_defaults():
    p = cli.build_parser()

    a = p.parse_args(["e10-replay"])
    assert a.cmd == "e10-replay"
    assert a.env == "research"
    assert a.venue == "all"
    assert a.product is None
    assert a.json is None
    assert a.verbose is False

    a = p.parse_args(["fit-vol"])
    assert a.cmd == "fit-vol"
    assert a.env == "research"
    assert a.horizons == "60,300,900"
    assert a.wf_train_days == 5
    assert a.no_live is False
    assert a.json is None

    a = p.parse_args(["e5-proxy"])
    assert a.cmd == "e5-proxy"
    assert a.env == "research"
    assert a.json is None

    a = p.parse_args(["us-toxicity"])
    assert a.cmd == "us-toxicity"
    assert a.env == "live_us"
    assert a.date is None
    assert a.product == "btc-5m"
    assert a.lead_ms == 0
    assert a.json is None

    a = p.parse_args(["us-e3-audit", "--day", "2026-12-06"])
    assert a.cmd == "us-e3-audit"
    assert a.env == "live_us"
    assert a.day == "2026-12-06"
    assert a.product == "btc-5m"
    assert a.mode == "both"
    assert a.json is None

    a = p.parse_args(["rate-budget"])
    assert a.cmd == "rate-budget"
    assert a.env == "live_us"
    assert a.date == "2026-12-06"
    assert a.bench_n == 10000
    assert a.json is None


def test_parse_new_subcommands_custom_flags():
    p = cli.build_parser()

    a = p.parse_args([
        "e10-replay", "--venue", "us", "--product", "btc-5m",
        "--json", "out/e10.json", "-v", "--env", "live_us",
    ])
    assert (a.venue, a.product, a.json, a.verbose, a.env) == (
        "us", "btc-5m", "out/e10.json", True, "live_us",
    )

    a = p.parse_args([
        "fit-vol", "--horizons", "60,300", "--wf-train-days", "3",
        "--no-live", "--json", "out/vol.json",
    ])
    assert (a.horizons, a.wf_train_days, a.no_live, a.json) == (
        "60,300", 3, True, "out/vol.json",
    )

    a = p.parse_args([
        "us-toxicity", "--date", "2026-12-06", "--product", "btc-15m",
        "--lead-ms", "150", "--json", "out/tox.json",
    ])
    assert (a.date, a.product, a.lead_ms, a.json) == (
        "2026-12-06", "btc-15m", 150, "out/tox.json",
    )

    a = p.parse_args([
        "us-e3-audit", "--day", "2026-12-06", "--product", "btc-15m",
        "--mode", "sweep", "--json", "out/e3.json",
    ])
    assert (a.day, a.product, a.mode, a.json) == (
        "2026-12-06", "btc-15m", "sweep", "out/e3.json",
    )

    a = p.parse_args([
        "rate-budget", "--date", "2026-12-05", "--bench-n", "500", "--json", "out/rb.json",
    ])
    assert (a.date, a.bench_n, a.json) == ("2026-12-05", 500, "out/rb.json")


def test_dispatch_e10_replay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import metadata.monitor as mon

    calls: list[tuple[str, str]] = []

    def fake_load(root, venue, prod):
        calls.append((venue, prod))
        return [{"slug": f"{venue}-{prod}-1", "window_start": 100}]

    def fake_replay(markets, *, venue="us", product=None, **_kw):
        det = ReplayDetection(
            window_index=1,
            window_start=400,
            slug=f"{venue}-{product}-2",
            diff={"fee_type": ("a", "b")},
            old_regime_id="r1",
            new_regime_id="r2",
            lag_windows=0,
            paused_immediately=True,
        )
        return E10ReplayResult(
            venue=venue,
            product=product or "btc-5m",
            windows_replayed=2,
            first_window_start=100,
            last_window_start=400,
            regimes_seen=2,
            detections=(det,),
            expected_count=None,
            caught_count=1,
            missed=(),
            false_positives=0,
            max_lag_windows=0,
            passed=True,
        )

    monkeypatch.setattr(mon, "load_recorded_markets", fake_load)
    monkeypatch.setattr(mon, "replay_e10", fake_replay)

    out_json = tmp_path / "e10.json"
    rc = cli.main([
        "e10-replay", "--venue", "all", "--product", "btc-5m", "--json", str(out_json),
    ])
    assert rc == 0
    assert calls == [("intl", "btc-5m"), ("us", "btc-5m")]
    data = json.loads(out_json.read_text())
    assert len(data) == 2
    assert [d["venue"] for d in data] == ["intl", "us"]
    assert data[0]["passed"] is True


def test_dispatch_fit_vol(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import model.volatility as vol

    seen_cfg: list[vol.EvalConfig] = []
    live_called: list[int] = []

    monkeypatch.setattr(
        vol, "load_settlement_series",
        lambda root, asset="btc": (1000, np.ones(10), np.ones(10)),
    )

    def fake_eval(t0, avg, x, cfg=None, **_kw):
        assert cfg is not None
        seen_cfg.append(cfg)
        row = {
            "model": "har5_unit",
            "qlike_open": 1.45,
            "pct_open": 8.2,
            "pct_open_day_lo": 3.0,
            "pct_open_day_hi": 13.0,
            "qlike_rv5": 0.25,
            "pct_rv5": 15.0,
            "days_won_open": 10,
            "n_days": 14,
        }
        return {
            "n_seconds": 10,
            "start_utc": "2026-11-22T00:00:00+00:00",
            "end_utc": "2026-12-06T00:00:00+00:00",
            "weekday_sigma_bp": 0.9,
            "weekend_sigma_bp": 0.7,
            "runs": {
                "lodo": {
                    h: {"n_windows": 100, "n_days": 14, "results": [row]}
                    for h in cfg.horizons
                }
            },
        }

    def fake_live(root, t0, avg, x, *, horizon_s=300, cfg=None):
        live_called.append(horizon_s)
        return {
            "brti_proxy_ws_2026-12-06": {
                "n_windows": 15,
                "realized_rv5_bp": 0.5,
                "models": {
                    "har5_unit_30m": {"qlike_open": 1.2, "pct_open": 5.0, "qlike_rv5": 0.2},
                },
            }
        }

    monkeypatch.setattr(vol, "evaluate_models", fake_eval)
    monkeypatch.setattr(vol, "evaluate_live_consistency", fake_live)

    out_json = tmp_path / "vol.json"
    rc = cli.main([
        "fit-vol", "--horizons", "60,300", "--wf-train-days", "4", "--json", str(out_json),
    ])
    assert rc == 0
    assert seen_cfg[-1].horizons == (60, 300)
    assert seen_cfg[-1].wf_min_train_days == 4
    assert live_called == [300]
    payload = json.loads(out_json.read_text())
    assert "live_consistency" in payload

    # Verify --no-live skips live consistency check
    out_json2 = tmp_path / "vol_nolive.json"
    rc2 = cli.main(["fit-vol", "--horizons", "60", "--no-live", "--json", str(out_json2)])
    assert rc2 == 0
    assert live_called == [300]
    assert "live_consistency" not in json.loads(out_json2.read_text())


def test_dispatch_e5_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import analytics.e5_proxy as e5

    fake_res = {
        "coverage": {"proxy_ws": [CoverageSegment(100, 200, 101, 101)]},
        "window_results": [
            WindowReproSummary(
                label="All WS",
                product="btc-5m",
                n_windows=5,
                n_with_stamped_k=5,
                n_with_official_close=5,
                k_error=None,
                close_error=None,
                diff_error=None,
                outcome_match_proxy_both=5,
                outcome_match_stamped_k=5,
                min_abs_margin_usd=10.0,
                window_rows=pl.DataFrame({"a": [1, 2]}),
            )
        ],
    }

    monkeypatch.setattr(e5, "run_e5_analysis", lambda root: fake_res)
    monkeypatch.setattr(e5, "format_report", lambda res: "E5 OK")

    out_json = tmp_path / "e5.json"
    rc = cli.main(["e5-proxy", "--json", str(out_json)])
    assert rc == 0
    payload = json.loads(out_json.read_text())
    assert payload["coverage"]["proxy_ws"][0]["span_s"] == 101
    assert payload["window_results"][0]["n_windows"] == 5
    assert "window_rows" not in payload["window_results"][0]


def test_dispatch_us_toxicity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import analytics.toxicity as tox

    seen: list[tuple[str, list[str], int]] = []

    def fake_run(root, product, days, *, lead_ms=0, **_kw):
        seen.append((product, list(days), lead_ms))
        rep = E7Report(
            product=product,
            days=list(days),
            stream_only=False,
            lead_ms=lead_ms,
            overlap_start_utc="2026-12-06 19:00:00 UTC",
            overlap_end_utc="2026-12-06 21:00:00 UTC",
            n_windows=20,
            n_fills=150,
            contracts=1200.0,
            side_source_contracts={"stream": 800.0, "quote": 400.0},
            baseline_markouts_c={},
            univariate=[],
            filters=[],
        )
        return rep, pl.DataFrame()

    monkeypatch.setattr(tox, "run_e7_study", fake_run)
    monkeypatch.setattr(tox, "format_report", lambda rep: "E7 OK")

    out_json = tmp_path / "tox.json"
    rc = cli.main([
        "us-toxicity", "--date", "2026-12-06", "--product", "btc-5m",
        "--lead-ms", "200", "--json", str(out_json),
    ])
    assert rc == 0
    assert seen == [("btc-5m", ["2026-12-06"], 200)]
    payload = json.loads(out_json.read_text())
    assert payload["product"] == "btc-5m"
    assert payload["lead_ms"] == 200
    assert payload["n_fills"] == 150


def test_dispatch_us_e3_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import census.e3_analysis as e3a
    import census.us_data as us_data
    import census.us_sides as us_sides
    import recorder.tns as tns_mod
    import recorder.us_settle as us_settle

    ws = 1_796_580_000
    we = ws + 300
    books = pl.DataFrame({"slug": ["s1", "s1"], "server_ms": [ws * 1000, we * 1000]})
    mk = pl.DataFrame({"slug": ["s1"], "window_start": [ws], "window_end": [we], "up_won": [True]})
    tns_df = pl.DataFrame(
        {"slug": ["s1"], "ts_ns": [ws * 10**9 + 10], "price": [0.5], "qty": [1.0]}
    )

    monkeypatch.setattr(us_data, "load_books", lambda *a, **kw: books)
    monkeypatch.setattr(us_data, "load_prints", lambda *a, **kw: pl.DataFrame())
    monkeypatch.setattr(us_settle, "load_markets", lambda *a, **kw: mk)
    monkeypatch.setattr(tns_mod, "load", lambda *a, **kw: tns_df)
    monkeypatch.setattr(us_sides, "infer_sides", lambda t, pr, bk: t)

    stat = RatioStat(
        n_windows=1, shares=1.0, pnl=0.0045, edge_c=0.45,
        se_c=0.18, t=2.5, lo_c=0.10, hi_c=0.80,
    )
    bias_calls: list[str] = []
    sweep_calls: list[str] = []

    def fake_compare(sided, win, prod, params, **_kw):
        bias_calls.append(prod.name)
        mm = SideModeMetrics("quote_rule", 1, 1, 1.0, stat, {5: stat})
        pb = PairedBias("tick_only", "quote_rule", stat, {5: stat})
        return {
            "all_fills": SideBiasComparison(
                "all_fills", 1, 1, 1.0, 1.0, {"quote_rule": mm}, (pb,), (),
            )
        }

    def fake_sweep(bk, sided, win, **_kw):
        sweep_calls.append("sweep")
        attr = AttributionSummary(
            windows=1, fills=2, total_contracts=2.0, per_window_contracts=2.0,
            round_trip_pairs=1.0, round_trip_contracts=2.0, leftover_contracts=0.0,
            round_trip_share=1.0, leftover_share=0.0,
            round_trip_capture_per_pair=stat, round_trip_capture_per_contract=stat,
            round_trip_contrib=stat, leftover_markout=stat, leftover_contrib=stat,
            leftover_win_rate=stat, total_edge=stat, max_identity_error=0.0,
            per_window=(),
        )
        return [SweepRow(latency_ms=250, size=1.0, q_max=None, max_abs_q=1.0, attribution=attr)]

    monkeypatch.setattr(e3a, "compare_side_modes", fake_compare)
    monkeypatch.setattr(e3a, "run_e3_sweep", fake_sweep)

    out_both = tmp_path / "e3_both.json"
    rc = cli.main(["us-e3-audit", "--day", "2026-12-06", "--mode", "both", "--json", str(out_both)])
    assert rc == 0
    assert bias_calls == ["btc-5m"]
    assert sweep_calls == ["sweep"]
    payload = json.loads(out_both.read_text())
    assert "bias" in payload and "sweep" in payload

    out_bias = tmp_path / "e3_bias.json"
    assert cli.main([
        "us-e3-audit", "--day", "2026-12-06", "--mode", "bias", "--json", str(out_bias),
    ]) == 0
    pb_data = json.loads(out_bias.read_text())
    assert "bias" in pb_data and "sweep" not in pb_data
    assert len(sweep_calls) == 1

    out_sweep = tmp_path / "e3_sweep.json"
    assert cli.main([
        "us-e3-audit", "--day", "2026-12-06", "--mode", "sweep", "--json", str(out_sweep),
    ]) == 0
    sw_data = json.loads(out_sweep.read_text())
    assert "sweep" in sw_data and "bias" not in sw_data
    assert len(sweep_calls) == 2


def test_dispatch_rate_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import analytics.rate_budget as rb

    seen_bench: list[tuple[int, str]] = []
    seen_scan: list[str] = []

    tb = TokenBucketStats(
        rate_rps=25.0, capacity=25.0, cancel_reserve_frac=0.40, duration_s=60.0,
        total_requests=100, cancel_requests=40, non_cancel_requests=60, reconcile_requests=10,
        deferred_non_cancel=0, exhausted_cancel=0, mean_rps=1.67, p50_rps=1.0, p95_rps=4.0,
        p99_rps=6.0, max_1s_burst=8, max_1s_cancel_burst=4, max_1s_non_cancel_burst=4,
        min_headroom_pct=72.0, p05_headroom_pct=85.0, pct_sec_below_40pct=0.0,
        pct_sec_below_20pct=0.0, max_consec_sec_below_20pct=0, pct_sec_below_5pct=0.0,
        ks8_triggered=False,
    )
    scen = ScenarioResult(
        name="1a_5m_mid", dataset="us_books", markets="1x btc-5m", centering="mid",
        band="0.20..0.40", mode="cancel+new", min_requote_ms=0.0, stats=tb,
        breakdown=RequoteBreakdown(),
    )
    span = SpanBench(
        name="hot_path_total", n=250, mean_ms=0.12, p50_ms=0.11, p95_ms=0.18,
        p99_ms=0.25, max_ms=0.40, target_p95_ms=3.0,
    )

    def fake_bench(root, *, n=10_000, brti_n=250, day="2026-12-06"):
        seen_bench.append((n, day))
        return [span]

    def fake_scan(root, day="2026-12-06", **_kw):
        seen_scan.append(day)
        return RawWsAuditReport(
            day=day, files_scanned=2, lines_parsed=500, corrupt_lines_skipped=0,
            truncated_files=[], first_recv_utc="2026-12-06T00:00:00.000Z",
            last_recv_utc="2026-12-06T23:59:59.000Z", book_frames_total=400,
            book_frames_open_unique_tt=300, trade_frames_total=100,
            book_lag_ms={"n": 300, "p50": 80.0, "p95": 150.0, "p99": 220.0},
            book_lag_by_product_ms={},
            print_lag_ms={"n": 100, "p50": 90.0, "p95": 170.0, "p99": 250.0},
            print_lag_by_product_ms={}, print_lag_by_hour_ms={}, clock_offset_ms=None,
            lifecycle=ConnectionLifecycle(), stall_threshold_ms=1000,
            slug_stalls=[], system_stalls=[], stall_summary_by_product={},
        )

    monkeypatch.setattr(rb, "run_b6_suite", lambda root: [scen])
    monkeypatch.setattr(rb, "benchmark_internal_spans", fake_bench)
    monkeypatch.setattr(rb, "scan_raw_ws", fake_scan)

    out_json = tmp_path / "rb.json"
    rc = cli.main([
        "rate-budget", "--date", "2026-12-06", "--bench-n", "250", "--json", str(out_json),
    ])
    assert rc == 0
    assert seen_bench == [(250, "2026-12-06")]
    assert seen_scan == ["2026-12-06"]
    payload = json.loads(out_json.read_text())
    assert set(payload) == {"b6_scenarios", "e4_internal_spans", "e4_raw_ws"}
    assert payload["e4_internal_spans"][0]["passes_target"] is True
    assert payload["e4_internal_spans"][0]["triggers_rust"] is False
    assert payload["e4_raw_ws"]["slug_stalls_count"] == 0


def test_parse_check_docs_and_us_live_doc_check_flags():
    p = cli.build_parser()

    a = p.parse_args(["check-docs"])
    assert a.cmd == "check-docs"
    assert a.env == "live_us"
    assert a.approve is False and a.state is None

    a = p.parse_args(["check-docs", "--approve", "--state", "out/docs.json"])
    assert (a.approve, a.state) == (True, "out/docs.json")

    a = p.parse_args(["us-live", "--live"])
    assert a.skip_doc_check is False
    a = p.parse_args(["us-live", "--live", "--skip-doc-check"])
    assert a.skip_doc_check is True


def _live_cfg(tmp_path: Path) -> dict:
    from config import loader

    cfg = copy.deepcopy(loader.load("live_us"))
    cfg["data_root"] = str(tmp_path)
    cfg["guard"]["kill_file"] = str(tmp_path / "KILL")
    return cfg


def _live_args(**kw) -> argparse.Namespace:
    base = {
        "env": "live_us",
        "live": True,
        "duration": 0.0,
        "ui_port": 8765,
        "no_browser": True,
        "skip_doc_check": True,
        "verbose": False,
    }
    return argparse.Namespace(**{**base, **kw})


def _paper_args(**kw) -> argparse.Namespace:
    base = {
        "env": "live_us",
        "duration": 0.0,
        "ui_port": 8766,
        "latency_ms": 0.0,
        "start_cash": 10.0,
        "venue_convention": "yes",
        "no_browser": True,
    }
    return argparse.Namespace(**{**base, **kw})


def test_us_live_and_us_paper_default_ui_ports():
    p = cli.build_parser()
    assert p.parse_args(["us-live", "--live"]).ui_port == 8765
    assert p.parse_args(["us-paper"]).ui_port == 8766


def test_cmd_us_live_and_paper_refuse_expired_taker_rebate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    cfg = _live_cfg(tmp_path)
    cfg["live"]["taker_rebate"] = 0.70
    cfg["live"]["taker_rebate_end"] = "2020-01-01T00:00:00Z"

    monkeypatch.setattr(cli, "_us_client", lambda *a, **kw: pytest.fail("client opened"))
    monkeypatch.setattr("venues.pm_us.auth.load_signer", lambda *a: pytest.fail("key loaded"))

    assert cli.cmd_us_live(_live_args(), cfg) == 2
    out_live = capsys.readouterr().out
    assert "taker_rebate" in out_live and "taker_rebate_end" in out_live

    assert cli.cmd_us_paper(_paper_args(), cfg) == 2
    out_paper = capsys.readouterr().out
    assert "taker_rebate" in out_paper and "taker_rebate_end" in out_paper


def test_cmd_us_live_and_paper_refuse_corrupt_day_anchor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    cfg = _live_cfg(tmp_path)
    monkeypatch.setattr(cli, "_us_client", lambda *a, **kw: pytest.fail("client opened"))
    monkeypatch.setattr("venues.pm_us.auth.load_signer", lambda *a: pytest.fail("key loaded"))

    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True)
    (live_dir / "day_anchor.json").write_text("{not valid json")
    assert cli.cmd_us_live(_live_args(), cfg) == 2
    assert "anchor" in capsys.readouterr().out.lower()

    paper_dir = tmp_path / "paper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "day_anchor.json").write_text("{not valid json")
    assert cli.cmd_us_paper(_paper_args(), cfg) == 2
    assert "anchor" in capsys.readouterr().out.lower()


def test_run_capture_catches_runtime_anchor_error_and_closes_capture(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    from risk.anchor import AnchorError, DayAnchor
    from strategy.live.capture import DurableLog

    paper_dir = tmp_path / "paper"
    cap = DurableLog(paper_dir, "RUN-AE")
    anchor = DayAnchor(paper_dir / "day_anchor.json")

    async def boom():
        raise AnchorError("corrupt anchor mid-run")

    rc = cli._run_capture(
        boom, cap, paper_dir, "RUN-AE", anchor, f"--root {paper_dir} --run RUN-AE"
    )
    assert rc == 2
    assert cap._closed is True
    out = capsys.readouterr().out
    assert "anchor" in out.lower()


def test_sigterm_stop_sets_exit_reason_and_cleans_up():
    class FakeApp:
        exit_reason: str | None = None
        stop_request = False

    app = FakeApp()
    seen: list[tuple[signal.Signals, object]] = []
    removed: list[signal.Signals] = []

    class FakeLoop:
        def add_signal_handler(self, sig, cb):
            seen.append((sig, cb))

        def remove_signal_handler(self, sig):
            removed.append(sig)

    async def run() -> None:
        loop = FakeLoop()
        orig = asyncio.get_running_loop
        asyncio.get_running_loop = lambda: loop  # type: ignore[assignment]
        try:
            with cli._sigterm_stop(app):
                assert len(seen) == 1 and seen[0][0] == signal.SIGTERM
                seen[0][1]()  # type: ignore[operator]
                assert app.exit_reason == "terminated (SIGTERM)"
                assert app.stop_request is True
        finally:
            asyncio.get_running_loop = orig
        assert removed == [signal.SIGTERM]

    asyncio.run(run())


def test_cmd_us_paper_capture_ledger_manifest_and_isolated_kill_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    class FakeSigner:
        key_id = "TESTKEYID-SECRET-123"

    class FakeUsClient:
        signer = None

        def __init__(self, settings, *a, **kw):
            self.s = settings

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def markets(self, **params):
            return []

    class FakeMarketStream:
        def __init__(self, *a, **kw):
            self.stats = None

        async def add(self, kind, slugs):
            return None

        async def run(self):
            await asyncio.sleep(3600)

    class FakeIndexFeed:
        def __init__(self, *a, **kw):
            self.books = {}
            self.var_ewma = None
            self.n_ret = 0

        def configure(self, **kw):
            pass

        def i_hat(self):
            return None

        def s_e_bp(self):
            return None

        def sigma(self, lo, hi):
            return 0.0

        def last_resid_bp(self, n):
            return []

        async def run(self):
            await asyncio.sleep(3600)

    class FakeDashboard:
        def __init__(self, app, port=8766):
            self.app = app
            self.port = port

        async def start(self):
            assert self.port == 8766
            assert len(self.app.c._listeners) == 1
            self.app.c._emit(time.time(), {"order": {"id": "p-1"}, "key": FakeSigner.key_id})

        async def close(self):
            pass

    monkeypatch.setattr("venues.pm_us.auth.load_signer", lambda cfg: FakeSigner())
    monkeypatch.setattr("venues.pm_us.client.UsClient", FakeUsClient)
    monkeypatch.setattr("venues.pm_us.ws.MarketStream", FakeMarketStream)
    monkeypatch.setattr("strategy.live.index_feed.IndexFeed", FakeIndexFeed)
    monkeypatch.setattr("strategy.live.ui.Dashboard", FakeDashboard)
    monkeypatch.setattr("strategy.live.app.ntp_offset", lambda *a, **kw: (0.0, 0.1))

    cfg = _live_cfg(tmp_path)
    # Live's kill file must NOT block us-paper.
    (tmp_path / "KILL").write_text("")

    rc = cli.cmd_us_paper(_paper_args(duration=0.0), cfg)
    assert rc == 0

    paper_dir = tmp_path / "paper"
    manifests = list(paper_dir.glob("manifest_*.json"))
    summaries = list(paper_dir.glob("summary_*.json"))
    events = list(paper_dir.glob("events_*.jsonl"))
    priv_frames = list((paper_dir / "raw").glob("private_*.jsonl"))
    assert len(manifests) == 1
    assert len(summaries) == 1
    assert len(events) >= 1
    assert len(priv_frames) == 1
    assert FakeSigner.key_id not in priv_frames[0].read_text()

    man = json.loads(manifests[0].read_text())
    assert man["environment"] == "paper"
    assert man["data_root"] == str(paper_dir)
    assert FakeSigner.key_id not in manifests[0].read_text()

    ledger_file = tmp_path / "ledger" / "paper.jsonl"
    assert ledger_file.exists()
    assert not (tmp_path / "ledger" / "live_us.jsonl").exists()

    out = capsys.readouterr().out
    assert f"--root {paper_dir} --run " in out

    # Paper's own kill file DOES block us-paper.
    (paper_dir / "KILL").write_text("")
    assert cli.cmd_us_paper(_paper_args(), cfg) == 2
    assert "kill file" in capsys.readouterr().out


def test_every_subcommand_parses_with_the_attributes_main_reads():
    """main() reads `verbose` and `env` on every command; a subparser missing either crashed
    `pl us-paper` at start (found in the pre-pilot paper run, Dec 7, 2026)."""
    import argparse

    ap = cli.build_parser()
    sub = next(a for a in ap._actions if isinstance(a, argparse._SubParsersAction))
    for name, parser in sub.choices.items():
        dests = {a.dest for a in parser._actions}
        assert "verbose" in dests, name
        assert "env" in dests, name


def test_account_lock_admits_one_order_sending_process(tmp_path):
    """Codex audit #11: two processes would each have their own $10 guard on one account."""
    import subprocess
    import sys

    import cli
    assert cli._account_lock({"data_root": str(tmp_path)}) is None
    code = (f"import sys; sys.path.insert(0, {str(Path.cwd())!r}); import cli; "
            f"print(cli._account_lock({{'data_root': {str(tmp_path)!r}}}))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         timeout=60).stdout
    assert "another order-sending process" in out
