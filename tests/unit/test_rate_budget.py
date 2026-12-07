"""Unit tests for analytics/rate_budget.py (E1/B6 rate budget, E4 spans, Q14 book stalls)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from analytics.rate_budget import (
    MarketTick,
    ReconcileConfig,
    RequestEvent,
    TokenBucket,
    benchmark_internal_spans,
    detect_book_stalls,
    evaluate_token_bucket,
    product_from_slug,
    scan_raw_ws,
    scan_raw_ws_records,
    simulate_requotes,
)
from strategy.live.params import LiveParams

# ---------------------------------------------------------------------------
# Token bucket & Kill Switch #8 tests
# ---------------------------------------------------------------------------


def test_token_bucket_cancel_reserve() -> None:
    tb = TokenBucket(rate_rps=25.0, capacity=25.0, cancel_reserve_frac=0.40)
    # 15 non-cancel requests succeed (leaves 10.0 = 40% cancel reserve)
    for _ in range(15):
        assert tb.try_consume(0.0, 1.0, is_cancel=False)
    assert tb.tokens == pytest.approx(10.0)
    # 16th non-cancel is blocked by the 40% cancel reserve
    assert not tb.try_consume(0.0, 1.0, is_cancel=False)
    # Cancels still succeed all the way down to 0
    for _ in range(10):
        assert tb.try_consume(0.0, 1.0, is_cancel=True)
    assert tb.tokens == pytest.approx(0.0)
    assert not tb.try_consume(0.0, 1.0, is_cancel=True)
    # After 0.4 s, 10 tokens refill -> cancels work again, non-cancels still at reserve boundary
    assert tb.headroom(0.4) == pytest.approx(0.40)


def test_evaluate_token_bucket_ks8_30s_sustained_and_5pct_burst() -> None:
    # 1) Low load: 2 req/s over 10 s -> high headroom, no KS#8
    low = [RequestEvent(t=i * 0.5, kind="create", reason="requote") for i in range(20)]
    st_low = evaluate_token_bucket(low, t_start=0.0, t_end=10.0)
    assert st_low.total_requests == 20
    assert st_low.max_1s_burst == 2
    assert st_low.pct_sec_below_20pct == 0.0
    assert st_low.pct_sec_below_5pct == 0.0
    assert not st_low.ks8_triggered

    # 2) Sharp burst of 25 req within 10 ms -> dips below 5% headroom -> KS#8 cancel-all
    burst = [RequestEvent(t=1.0 + i * 0.0002, kind="create", reason="requote") for i in range(25)]
    st_burst = evaluate_token_bucket(burst, t_start=0.0, t_end=5.0)
    assert st_burst.max_1s_burst == 25
    assert st_burst.pct_sec_below_5pct > 0.0
    assert st_burst.deferred_non_cancel >= 10  # 40% reserve crossed
    assert st_burst.ks8_triggered

    # 3) Sustained drain holding tokens ~3 (12% headroom < 20%) for 35 consecutive seconds
    # Initial drain of 22 tokens at t=0.01, then 25 req/s (1 every 0.04 s) keeps tokens <= 4.
    sustained = [
        RequestEvent(t=0.001 + i * 0.0001, kind="cancel", reason="requote") for i in range(22)
    ]
    for k in range(35 * 25):
        sustained.append(RequestEvent(t=0.04 * (k + 1), kind="cancel", reason="requote"))
    st_sus = evaluate_token_bucket(sustained, t_start=0.0, t_end=36.0)
    assert st_sus.max_consec_sec_below_20pct >= 30
    assert st_sus.ks8_triggered


# ---------------------------------------------------------------------------
# Requote trigger simulator tests (Section 7.4 + GTD + throttling + recon)
# ---------------------------------------------------------------------------


def _mk_tick(
    t: float,
    *,
    bb: float = 0.74,
    ba: float = 0.75,
    p_model: float = 0.745,
    delta: float = 2.0,
    sigma_bp: float = 0.5,
    slug: str = "cpc-btc-updown-5m-2026-12-06-2000z",
    w_start: float = 1000.0,
    w_end: float = 1300.0,
) -> MarketTick:
    return MarketTick(
        t=t,
        slug=slug,
        window_start=w_start,
        window_end=w_end,
        best_bid=bb,
        best_ask=ba,
        bid_size=50.0,
        ask_size=50.0,
        p_model=p_model,
        delta_c_per_bp=delta,
        sigma_bp=sigma_bp,
    )


def test_simulate_requotes_cancel_new_vs_modify_and_gtd_refresh() -> None:
    params = LiveParams(
        min_abs_moneyness=0.20,
        max_abs_moneyness=0.40,
        gtd_s=10.0,
        gtd_refresh_s=3.0,
        model_weight=0.0,
    )
    # Static book for 22 s (t=1010..1032) -> enter at 1010 (2 creates), GTD refreshes at
    # 1017 and 1024 and 1031 (3 refreshes x 2 sides = 6 refreshes), then pull at end (2 cancels).
    ticks = [_mk_tick(1010.0 + i * 1.0) for i in range(23)]
    st_cn, bd_cn, _ = simulate_requotes(ticks, params, modify_in_place=False, reconcile=None)
    st_mod, bd_mod, _ = simulate_requotes(ticks, params, modify_in_place=True, reconcile=None)

    assert bd_cn.enters == 2
    assert bd_cn.gtd_refreshes == 6
    assert bd_mod.gtd_refreshes == 6
    assert bd_cn.requotes_fair_or_r == 0
    assert bd_cn.requotes_touch == 0
    # Cancel+New: 2 enter + 6*2 refresh + 2 pull = 16 req
    assert st_cn.total_requests == 16
    # Modify-in-place: 2 enter + 6*1 refresh + 2 pull = 10 req
    assert st_mod.total_requests == 10


def test_simulate_requotes_mid_vs_fair_centering_and_throttling() -> None:
    params = LiveParams(
        min_abs_moneyness=0.0,
        max_abs_moneyness=0.45,
        gtd_s=0.0,  # isolate requote triggers from GTD
        theta=0.5,
    )
    # Fixed book at 0.50/0.51 while p_model jumps by +3c every 100 ms ->
    # Mid-centered (w=0) should NOT requote; Fair-centered (w=1) MUST requote on every jump!
    ticks = [
        _mk_tick(1010.0 + i * 0.1, bb=0.50, ba=0.51, p_model=0.505 + (0.03 if i % 2 else -0.03))
        for i in range(10)
    ]
    st_mid, bd_mid, _ = simulate_requotes(
        ticks, params, modify_in_place=False, model_weight=0.0, reconcile=None
    )
    st_fv, bd_fv, _ = simulate_requotes(
        ticks, params, modify_in_place=False, model_weight=1.0, reconcile=None
    )
    st_fv_mod, bd_fv_mod, _ = simulate_requotes(
        ticks, params, modify_in_place=True, model_weight=1.0, reconcile=None
    )
    assert bd_mid.requotes_fair_or_r == 0
    assert bd_fv.requotes_fair_or_r > 0
    # Modify-in-place uses strictly fewer requests than Cancel+New on fair-value requotes
    assert st_fv_mod.total_requests < st_fv.total_requests
    assert bd_fv_mod.requotes_fair_or_r == bd_fv.requotes_fair_or_r

    # Throttling with cancel-first safety: defensive cancels still fire, re-places deferred
    st_thr, bd_thr, _ = simulate_requotes(
        ticks,
        params,
        modify_in_place=False,
        min_requote_ms=500.0,
        model_weight=1.0,
        reconcile=None,
    )
    assert bd_thr.throttled_replace > 0
    assert st_thr.total_requests < st_fv.total_requests


def test_simulate_requotes_reconciliation_overhead() -> None:
    params = LiveParams(gtd_s=0.0, min_abs_moneyness=0.20, max_abs_moneyness=0.40)
    # Out-of-band ticks so zero quoting traffic; only reconciliation requests
    ticks = [_mk_tick(1010.0, bb=0.50, ba=0.51), _mk_tick(1070.0, bb=0.50, ba=0.51)]
    recon = ReconcileConfig(open_orders_every_s=5.0, positions_balance_every_s=60.0, extra_rps=0.0)
    st, _, _ = simulate_requotes(ticks, params, reconcile=recon)
    # Over 60 s: 12 open_orders + 2 (positions+balance) = 14 requests
    assert st.reconcile_requests == 14
    assert st.total_requests == 14


# ---------------------------------------------------------------------------
# Part B: Internal spans benchmarker tests (fast small N)
# ---------------------------------------------------------------------------


def test_benchmark_internal_spans_small_n() -> None:
    benches = benchmark_internal_spans(data_root=None, n=40, brti_n=3)
    names = [b.name for b in benches]
    assert names == [
        "fair_value_discrete_grid",
        "quoter_decision",
        "ed25519_signing",
        "brti_full_proxy",
        "nowcast_median_of_mids",
        "hot_path_total",
    ]
    for b in benches:
        assert b.n in (40, 3)
        assert 0.0 < b.p50_ms <= b.p95_ms <= b.p99_ms <= b.max_ms
        if b.target_p95_ms is not None:
            assert isinstance(b.passes_target, bool)
        assert isinstance(b.triggers_rust, bool)


# ---------------------------------------------------------------------------
# Part C: Raw-WS latency, lifecycle, truncation safety & Q14 book-stall tests
# ---------------------------------------------------------------------------


def test_product_from_slug() -> None:
    assert product_from_slug("cpc-btc-updown-5m-2026-12-06-2000z") == "btc-5m"
    assert product_from_slug("cpceth-eth-updown-15m-2026-12-06-2000z") == "eth-15m"
    assert product_from_slug("cpcsol-sol-updown-5m-2026-12-06-2000z") == "sol-5m"
    assert product_from_slug("cpcxrp-xrp-updown-15m-2026-12-06-2000z") == "xrp-15m"


def test_detect_book_stalls_synthetic() -> None:
    slug_btc = "cpc-btc-updown-5m-2026-12-06-2115z"
    slug_eth = "cpceth-eth-updown-5m-2026-12-06-2115z"
    base = 1796591700_000
    events_by_slug = {
        slug_btc: [
            # Healthy period: trade followed 100 ms later by book frame
            (base + 0, "B"),
            (base + 200, "T"),
            (base + 300, "B"),
            # Stall begins: trades at +2000, +3500, +5000 with NO book frame until +10000
            (base + 2000, "T"),
            (base + 3500, "T"),
            (base + 5000, "T"),
            (base + 10000, "B"),
            # Healthy again
            (base + 10200, "T"),
            (base + 10400, "B"),
        ],
        slug_eth: [
            # Overlapping ETH stall at +2500..+6000 with no book at all
            (base + 2500, "T"),
            (base + 6000, "T"),
        ],
    }
    md_subs = {
        slug_btc: [(base - 1000, base + 20000)],
        slug_eth: [(base - 1000, base + 20000)],
    }
    slug_eps, sys_eps, by_prod = detect_book_stalls(
        events_by_slug, md_subs, threshold_ms=1000, merge_gap_ms=5000
    )
    assert len(slug_eps) == 2
    btc_ep = next(e for e in slug_eps if e.slug == slug_btc)
    assert btc_ep.prints_during_stall == 3
    assert btc_ep.start_ms == base + 2000
    assert btc_ep.end_ms == base + 5000
    assert btc_ep.market_data_subscribed
    assert btc_ep.next_book_gap_s == pytest.approx(5.0)

    # Overlapping BTC + ETH stalls merge into 1 system episode covering both products
    assert len(sys_eps) == 1
    assert sys_eps[0].products == ["btc-5m", "eth-5m"]
    assert sys_eps[0].prints_during_stall == 5
    assert sys_eps[0].all_subscribed

    assert by_prod["btc-5m"]["total_prints"] == 5
    assert by_prod["btc-5m"]["stalled_prints"] == 3
    assert by_prod["eth-5m"]["stalled_print_pct"] == pytest.approx(100.0)


def test_scan_raw_ws_records_and_truncated_gzip(tmp_path: Path) -> None:
    day = "2026-12-06"
    raw_dir = tmp_path / "us" / "raw_ws" / f"date={day}"
    raw_dir.mkdir(parents=True)
    slug = "cpc-btc-updown-5m-2026-12-06-2000z"

    t0_ms = 1796587200_000  # 2026-12-06T20:00:00Z
    records = [
        {"recv_ms": t0_ms, "event": {"event": "connected", "subs": 0}},
        {
            "recv_ms": t0_ms + 10,
            "event": {
                "event": "subscribe",
                "request_id": "pl-b-1",
                "kind": "SUBSCRIPTION_TYPE_MARKET_DATA",
                "slugs": [slug],
            },
        },
        {"recv_ms": t0_ms + 50, "event": {"event": "clock", "offset_ms": 0.4}},
        {
            "recv_ms": t0_ms + 100,
            "msg": {
                "marketData": {
                    "marketSlug": slug,
                    "state": "MARKET_STATE_OPEN",
                    "transactTime": "2026-12-06T20:00:00.060Z",
                }
            },
        },
        {
            "recv_ms": t0_ms + 500,
            "msg": {
                "trade": {
                    "marketSlug": slug,
                    "tradeTime": "2026-12-06T20:00:00.450Z",
                }
            },
        },
        {
            "recv_ms": t0_ms + 2500,
            "msg": {
                "trade": {
                    "marketSlug": slug,
                    "tradeTime": "2026-12-06T20:00:02.420Z",
                }
            },
        },
        {
            "recv_ms": t0_ms + 3000_000,
            "event": {
                "event": "disconnected",
                "reason": "ConnectionClosedOK(Close(code=1001, reason='max connection age'))",
            },
        },
        {"recv_ms": t0_ms + 3000_600, "event": {"event": "connected", "subs": 1}},
    ]

    # Direct in-memory scan check
    rep_mem = scan_raw_ws_records(records, day=day, files_scanned=1)
    assert rep_mem.book_lag_ms is not None and rep_mem.book_lag_ms["p50"] == pytest.approx(40.0)
    assert rep_mem.print_lag_ms is not None and rep_mem.print_lag_ms["n"] == 2
    assert rep_mem.clock_offset_ms is not None
    assert rep_mem.clock_offset_ms["p50"] == pytest.approx(0.4)
    assert len(rep_mem.lifecycle.max_age_closes) == 1
    assert rep_mem.lifecycle.max_age_closes[0]["lifetime_min"] == pytest.approx(50.0)
    assert rep_mem.lifecycle.reconnect_ms is not None
    assert rep_mem.lifecycle.reconnect_ms["p50"] == pytest.approx(600.0)
    assert len(rep_mem.slug_stalls) == 1
    assert rep_mem.slug_stalls[0].prints_during_stall == 2

    # Truncated gzip tail + bad JSON line safety check
    gz_path = raw_dir / "20.jsonl.gz"
    raw_bytes = b"".join((json.dumps(r) + "\n").encode() for r in records)
    raw_bytes += b'{"recv_ms": 123, "truncated": \n'
    compressed = gzip.compress(raw_bytes)
    # Chop off last 12 bytes to simulate an interrupted gzip write
    gz_path.write_bytes(compressed[:-12])

    rep_disk = scan_raw_ws(tmp_path, day=day)
    assert rep_disk.files_scanned == 1
    assert rep_disk.lines_parsed >= len(records) - 1
    assert "20.jsonl.gz" in rep_disk.truncated_files
