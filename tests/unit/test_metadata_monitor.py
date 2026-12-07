"""Unit and E10 replay tests for metadata.monitor (plan_v2.md section 7.2 & E10)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from metadata.monitor import (
    INTL_DOC_PAGES,
    US_DOC_PAGES,
    DocPageMonitor,
    ProductMonitor,
    diff_markets,
    extract_rule_snapshot,
    load_recorded_markets,
    normalize_html_text,
    normalize_us_description,
    parse_exchange_notices,
    replay_e10,
)

DATA_ROOT = Path(__file__).resolve().parents[2] / "data"


# ---- Fixture builders --------------------------------------------------------------------


def _intl_market(
    window_start: int = 1795190700,
    tenor_s: int = 300,
    *,
    tick: float = 0.01,
    rate: float = 0.01,
    fee_type: str = "crypto_fees_v2",
    min_size: float = 5.0,
    description: str = "Chainlink BTC/USD 60s TWAP Up/Down rules.",
    taker_delay_ms: int | None = None,
    itode: bool | None = None,
    up_won: bool = True,
) -> dict[str, Any]:
    fee_sched = {"exponent": 1, "rate": rate, "rebateRate": 0.2, "takerOnly": True}
    crypto_cfg = {
        "asset": "btc",
        "duration": f"{tenor_s // 60}m",
        "id": f"btc-{tenor_s // 60}m-twap-60",
        "twapEnabled": True,
        "twapLookbackSeconds": 60,
    }
    m0: dict[str, Any] = {
        "slug": f"btc-updown-{tenor_s // 60}m-{window_start}",
        "feeSchedule": fee_sched,
        "feeType": fee_type,
        "feesEnabled": True,
        "orderMinSize": min_size,
        "orderPriceMinTickSize": tick,
        "cryptoMarketConfig": crypto_cfg,
        "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
        "resolutionMechanism": "oracle",
        "fallbackResolutionType": "none",
        "makerBaseFee": 1000,
        "takerBaseFee": 1000,
        "makerRebatesFeeShareBps": 10000,
        "outcomes": '["Up","Down"]',
        "description": description,
    }
    row: dict[str, Any] = {
        "product": f"btc-{tenor_s // 60}m",
        "slug": m0["slug"],
        "window_start": window_start,
        "window_end": window_start + tenor_s,
        "condition_id": f"0xcond{window_start}",
        "up_token_id": f"up-{window_start}",
        "down_token_id": f"down-{window_start}",
        "closed": True,
        "resolution_status": "resolved",
        "up_won": up_won,
        "closed_time": window_start + tenor_s + 21,
        "tick": tick,
        "min_size": min_size,
        "fee_schedule": json.dumps(fee_sched, sort_keys=True, separators=(",", ":")),
        "fee_type": fee_type,
        "crypto_market_config": json.dumps(crypto_cfg, sort_keys=True, separators=(",", ":")),
        "resolution_source": m0["resolutionSource"],
        "fetched_at": window_start + tenor_s + 60,
        "raw_json": json.dumps({"slug": m0["slug"], "markets": [m0]}),
    }
    if taker_delay_ms is not None:
        row["taker_delay_ms"] = taker_delay_ms
    if itode is not None:
        row["itode"] = itode
    return row


def _us_market(
    window_start: int = 1795298400,
    tenor_s: int = 300,
    *,
    tick: float = 0.01,
    min_qty: float = 0.01,
    fee_coefficient: float = 0.11,
    index_symbol: str = "BRTI",
    price_to_beat: float | None = 60343.77,
    up_won: bool = True,
    price_decimals: int = 2,
    horizon: str | None = None,
    description: str | None = None,
    time_label_start: str = "5:00PM ET on Nov 21, 2026",
    time_label_end: str = "5:05PM ET on Nov 21, 2026",
    contract_terms_url: str = "https://www.polymarketexchange.com/files/product-terms/CPC.pdf",
    combo_enabled: bool = True,
    fee_schedule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    hz = horizon or f"{tenor_s // 60}m"
    slug = f"cpc-btc-updown-{hz}-w{window_start}"
    desc = description or (
        f"This market will settle to Up if the Bitcoin price at {time_label_end} "
        f"is greater than or equal to the price at {time_label_start}. Otherwise, "
        "this market will settle to Down. Outcome sourced from CF Benchmarks' "
        "Bitcoin Real-Time Index (BRTI), available at "
        "https://www.cfbenchmarks.com/data/indices/BRTI. The price at the beginning "
        "and at the end of the time range is determined the same way: in the last "
        "minute before each of those two times, 60 BRTI prices are collected. The "
        "official value for that time is the simple average of these prices, rounded "
        f"to the nearest {price_decimals} decimal places."
    )
    raw: dict[str, Any] = {
        "id": str(window_start),
        "slug": slug,
        "status": "MARKET_STATUS_RESOLVED",
        "closed": True,
        "active": False,
        "orderPriceMinTickSize": tick,
        "minimumTradeQty": min_qty,
        "feeCoefficient": fee_coefficient,
        "contractTermsUrl": contract_terms_url,
        "comboEnabled": combo_enabled,
        "outcomes": '["Yes","No"]',
        "outcomePrices": '["1","0"]' if up_won else '["0","1"]',
        "description": desc,
        "marketSides": [
            {
                "id": f"{window_start}1",
                "description": "Yes",
                "long": True,
                "marketSideType": "MARKET_SIDE_TYPE_INSTRUMENT",
                "price": "1" if up_won else "0",
            },
            {
                "id": f"{window_start}2",
                "description": "No",
                "long": False,
                "marketSideType": "MARKET_SIDE_TYPE_INSTRUMENT",
                "price": "0" if up_won else "1",
            },
        ],
        "singlesRfqConfig": {
            "enabled": True,
            "maxQuoteAgeSeconds": 30,
            "midpointDeviation": 0.2,
            "minOrderValueUsd": 500,
            "quoteWindows": [{"windowMs": "400"}],
            "ruleName": "singles-rfq-half-markets",
            "version": "singles-half-markets-v3",
        },
        "assetPriceTerms": {
            "asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "btc"},
            "horizon": hz,
            "indexSymbol": index_symbol,
            "marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
            "priceDecimals": price_decimals,
            "direction": "ASSET_PRICE_DIRECTION_UNSPECIFIED",
            "rangeKind": "ASSET_PRICE_RANGE_KIND_UNSPECIFIED",
            "priceToBeat": (
                {"currency": "USD", "value": f"{price_to_beat:.2f}"}
                if price_to_beat is not None
                else None
            ),
        },
    }
    if fee_schedule is not None:
        raw["feeSchedule"] = fee_schedule
    return {
        "window_start": window_start,
        "window_end": window_start + tenor_s,
        "slug": slug,
        "product": f"btc-{hz}",
        "up_won": up_won,
        "price_to_beat": price_to_beat,
        "index_symbol": index_symbol,
        "fee_coefficient": fee_coefficient,
        "tick": tick,
        "min_qty": min_qty,
        "status": "MARKET_STATUS_RESOLVED",
        "fetched_ms": (window_start + tenor_s + 70) * 1000,
        "raw": json.dumps(raw, sort_keys=True),
    }


# ---- Unit tests: US vs Intl field handling & normalization -------------------------------


def test_tick_diffed_on_us_ignored_on_intl():
    us_a = _us_market(1795298400, tick=0.01)
    us_b = _us_market(1795298700, tick=0.005)
    d_us = diff_markets(us_a, us_b, venue="us")
    assert d_us == {"tick": (0.01, 0.005)}

    intl_a = _intl_market(1795190700, tick=0.01)
    intl_b = _intl_market(1795191000, tick=0.001)
    assert diff_markets(intl_a, intl_b, venue="intl") == {}
    assert "tick" not in extract_rule_snapshot(intl_a, venue="intl")
    assert extract_rule_snapshot(us_a, venue="us")["tick"] == 0.01


def test_dynamic_fields_do_not_trigger_false_positives():
    us_a = _us_market(
        1795298400,
        price_to_beat=60343.77,
        up_won=False,
        time_label_start="5:00PM ET on Nov 21, 2026",
        time_label_end="5:05PM ET on Nov 21, 2026",
    )
    us_b = _us_market(
        1796599800,
        price_to_beat=None,  # e.g. unscheduled halt or pre-stamp
        up_won=True,
        time_label_start="6:30PM ET on Dec 6, 2026",
        time_label_end="6:35PM ET on Dec 6, 2026",
    )
    assert diff_markets(us_a, us_b, venue="us") == {}

    intl_a = _intl_market(1795190700, up_won=True, tick=0.01)
    intl_b = _intl_market(1795191000, up_won=False, tick=0.001)
    assert diff_markets(intl_a, intl_b, venue="intl") == {}


def test_us_description_normalization_strips_time_but_keeps_rules():
    d1 = (
        "This market will settle to Up if the Bitcoin price at 5:05PM ET on Nov 21, 2026 "
        "is greater than or equal to the price at 5:00PM ET on Nov 21, 2026. "
        "60 BRTI prices are collected, rounded to the nearest 2 decimal places."
    )
    d2 = (
        "This market will settle to Up if the Bitcoin price at 12:15AM EDT on Mar 8, 2027 "
        "is greater than or equal to the price at 12:10AM EDT on Mar 8, 2027. "
        "60 BRTI prices are collected, rounded to the nearest 2 decimal places."
    )
    d3 = d2.replace("60 BRTI prices", "30 BRTI prices")
    d4 = d2.replace("greater than or equal to", "strictly greater than")

    assert normalize_us_description(d1) == normalize_us_description(d2)
    assert normalize_us_description(d2) != normalize_us_description(d3)
    assert normalize_us_description(d2) != normalize_us_description(d4)


def test_canonical_json_key_order_is_invariant():
    a = _intl_market(1795190700)
    b = copy.deepcopy(a)
    b["fee_schedule"] = '{"takerOnly": true, "rate": 0.01, "rebateRate": 0.2, "exponent": 1}'
    assert diff_markets(a, b, venue="intl") == {}


def test_invalid_venue_raises():
    with pytest.raises(ValueError, match="unknown venue"):
        extract_rule_snapshot({}, venue="kalshi")
    with pytest.raises(ValueError, match="unknown venue"):
        ProductMonitor(venue="kalshi")


def test_live_raw_us_api_dict_supported_directly():
    # Simulates passing a raw GET /v1/markets/{slug} response (without Parquet wrapper).
    row_a = _us_market(1795298400, tick=0.01)
    row_b = _us_market(1795298700, tick=0.005)
    raw_a = json.loads(row_a["raw"])
    raw_b = json.loads(row_b["raw"])
    raw_a["assetPriceTerms"]["windowStart"] = "2026-11-21T22:00:00Z"
    raw_a["assetPriceTerms"]["windowEnd"] = "2026-11-21T22:05:00Z"
    raw_b["assetPriceTerms"]["windowStart"] = "2026-11-21T22:05:00Z"
    raw_b["assetPriceTerms"]["windowEnd"] = "2026-11-21T22:10:00Z"

    snap_a = extract_rule_snapshot(raw_a, venue="us")
    assert snap_a["window_duration_s"] == 300
    assert snap_a["tick"] == 0.01
    assert diff_markets(raw_a, raw_b, venue="us") == {"tick": (0.01, 0.005)}


# ---- Unit tests: stateful ProductMonitor latch & manual approval -------------------------


def test_product_monitor_latches_pause_until_manual_approval():
    now = 1_800_000_000.0
    mon = ProductMonitor(venue="us", clock=lambda: now)

    m0 = _us_market(1795298400, fee_coefficient=0.11)
    m1 = _us_market(1795298700, fee_coefficient=0.11)
    m2 = _us_market(1795299000, fee_coefficient=0.0695)
    m3 = _us_market(1795299300, fee_coefficient=0.0695)
    m4_revert = _us_market(1795299600, fee_coefficient=0.11)

    assert mon.observe(m0) is None
    assert not mon.is_paused("btc-5m")
    assert mon.observe(m1) is None
    assert not mon.is_paused("btc-5m")

    # Rule change immediately latches paused=True.
    ev = mon.observe(m2)
    assert ev is not None
    assert ev.product == "btc-5m"
    assert ev.window_start == 1795299000
    assert ev.slug == m2["slug"]
    assert ev.diff == {"fee_coefficient": (0.11, 0.0695)}
    assert ev.detected_at == now
    assert mon.is_paused("btc-5m")
    assert mon.any_paused()
    assert mon.paused_products() == ["btc-5m"]

    # Repeating the same unapproved regime stays paused without spamming duplicate events.
    assert mon.observe(m3) is None
    assert mon.is_paused("btc-5m")
    assert len(mon.state("btc-5m").events) == 1

    # Even if a later window flickers back to the old baseline, latch does NOT auto-clear!
    assert mon.observe(m4_revert) is None
    assert mon.is_paused("btc-5m")

    # Empty operator name is rejected.
    with pytest.raises(ValueError, match="approved_by"):
        mon.approve("btc-5m", m2, approved_by="   ")

    # Manual approval updates baseline and clears pause latch.
    rec = mon.approve("btc-5m", m2, approved_by="john", note="verified fee update")
    assert rec.approved_by == "john"
    assert rec.new_regime_id == ev.new_regime_id
    assert not mon.is_paused("btc-5m")
    assert not mon.any_paused()

    # Subsequent windows on the new approved regime do not pause.
    m5 = _us_market(1795299900, fee_coefficient=0.0695)
    assert mon.observe(m5) is None
    assert not mon.is_paused("btc-5m")


def test_product_monitor_isolates_products_and_serializes():
    mon = ProductMonitor(venue="us", clock=lambda: 100.0)
    m_5m_a = _us_market(1795298400, tenor_s=300, tick=0.01)
    m_15m_a = _us_market(1795298400, tenor_s=900, tick=0.01)
    m_5m_b = _us_market(1795298700, tenor_s=300, tick=0.005)

    mon.observe(m_5m_a)
    mon.observe(m_15m_a)
    ev = mon.observe(m_5m_b)
    assert ev is not None
    assert mon.is_paused("btc-5m")
    assert not mon.is_paused("btc-15m")

    # Round-trip JSON persistence preserves baselines and pause latches across restarts.
    payload = json.loads(json.dumps(mon.to_dict()))
    restored = ProductMonitor.from_dict(payload, clock=lambda: 200.0)
    assert restored.is_paused("btc-5m")
    assert not restored.is_paused("btc-15m")
    assert restored.state("btc-5m").pending_event.diff == {"tick": (0.01, 0.005)}


# ---- Unit tests: DocPageMonitor (daily docs & notices, 100% offline) ---------------------


def test_doc_page_monitor_ignores_scripts_and_catches_fee_and_rate_changes():
    t = 1_800_000_000.0
    mon = DocPageMonitor(pages=US_DOC_PAGES, clock=lambda: t)

    fees_v1 = """
    <html><head><style>.x{color:red}</style><script>window.__BUILD__="abc123";</script></head>
    <body>
      <h1>Trading Fees</h1>
      <p>API taker Theta: 0.0695. 70% API taker rebate runs through Dec 31, 2026.</p>
    </body></html>
    """
    fees_v1_rebuilt = """
    <html><head><style>.x{color:blue}</style><script>window.__BUILD__="xyz999";</script></head>
    <body>
      <h1>Trading Fees</h1>
      <p>API taker   Theta: 0.0695.   70% API taker rebate runs through Dec 31, 2026.</p>
    </body></html>
    """
    fees_v2 = fees_v1.replace("0.0695", "0.0850")

    assert normalize_html_text(fees_v1) == normalize_html_text(fees_v1_rebuilt)
    assert mon.check_page("fees", fees_v1) is None
    assert mon.check_page("fees", fees_v1_rebuilt) is None
    assert not mon.has_alerts()

    pd = mon.check_page("fees", fees_v2)
    assert pd is not None
    assert pd.name == "fees"
    assert pd.url == US_DOC_PAGES["fees"]
    assert pd.old_sha256 != pd.new_sha256
    assert any("0.0850" in ln for ln in pd.diff_lines)
    assert mon.has_alerts()

    # Manual approval clears the alert.
    mon.approve_page("fees", fees_v2)
    assert not mon.has_alerts()
    assert mon.check_page("fees", fees_v2) is None


def test_doc_page_monitor_parses_and_diffs_exchange_notices():
    notices_v1 = """
    <html><body>
      <h1>Exchange Notices</h1>
      <ul class="notices">
        <li>
          <a href="/notices/2026-11-15-launch.pdf">
            Nov 15, 2026 - Crypto Up/Down Product Launch
          </a>
        </li>
        <li>
          <a href="/notices/2026-11-20-fees.pdf">Nov 20, 2026 - API Fee Rebate Program</a>
        </li>
      </ul>
    </body></html>
    """
    notices_v2 = """
    <html><body>
      <h1>Exchange Notices</h1>
      <ul class="notices">
        <li>
          <a href="/notices/2026-11-24-maint.pdf">
            Nov 24, 2026 - Off-Schedule Maintenance Window 6:00 AM - 8:00 AM ET
          </a>
        </li>
        <li>
          <a href="/notices/2026-11-15-launch.pdf">
            Nov 15, 2026 - Crypto Up/Down Product Launch
          </a>
        </li>
        <li>
          <a href="/notices/2026-11-20-fees.pdf">Nov 20, 2026 - API Fee Rebate Program</a>
        </li>
      </ul>
    </body></html>
    """
    parsed = parse_exchange_notices(notices_v2)
    assert len(parsed) == 3
    assert parsed[0].date_text == "Nov 24, 2026"
    assert parsed[0].is_maintenance is True
    assert parsed[0].url == "/notices/2026-11-24-maint.pdf"
    assert parsed[1].is_maintenance is False

    mon = DocPageMonitor(clock=lambda: 1234.0)
    assert mon.check_notices(notices_v1) is None
    assert mon.check_notices(notices_v1) is None

    nd = mon.check_notices(notices_v2)
    assert nd is not None
    assert len(nd.added) == 1
    assert len(nd.maintenance_added) == 1
    assert "Off-Schedule Maintenance" in nd.maintenance_added[0].title
    assert nd.removed == ()
    assert mon.has_alerts()

    # Round-trip serialization preserves notices baseline.
    mon.approve_notices(notices_v2)
    assert not mon.has_alerts()
    restored = DocPageMonitor.from_dict(json.loads(json.dumps(mon.to_dict())))
    assert restored.check_notices(notices_v2) is None


# ---- E10 Replay (a): Real recorded Intl markets (Oct 31 to Nov 30, 2026) -----------------


def test_e10_replay_real_intl_btc_5m():
    markets = load_recorded_markets(DATA_ROOT, "intl", "btc-5m")
    if not markets:
        pytest.skip("recorded intl/btc-5m markets not present")

    # Confirm tick actually fluctuated many times in the recorded data (must NOT false-positive).
    ticks = [m["tick"] for m in markets]
    tick_flips = sum(1 for a, b in zip(ticks, ticks[1:], strict=False) if a != b)
    assert tick_flips > 100

    res = replay_e10(
        markets,
        venue="intl",
        product="btc-5m",
        expected_changes=[1795191300],  # 2026-11-20 16:15:00 UTC
    )
    assert res.windows_replayed >= 8816
    assert res.passed is True
    assert res.caught_count == 1
    assert res.missed == ()
    assert res.false_positives == 0
    assert res.max_lag_windows == 0
    assert res.regimes_seen == 2

    det = res.detections[0]
    assert det.slug == "btc-updown-5m-1795191300"
    assert det.window_start == 1795191300
    assert det.paused_immediately is True
    assert det.lag_windows == 0
    assert set(det.diff) == {"fee_schedule", "fee_type"}
    assert '"rate":0.01' in det.diff["fee_schedule"][0]
    assert '"rate":0.05' in det.diff["fee_schedule"][1]
    assert det.diff["fee_type"] == ("crypto_fees_v2", "crypto_btc_5m_15m_fees")


def test_e10_replay_real_intl_btc_15m():
    markets = load_recorded_markets(DATA_ROOT, "intl", "btc-15m")
    if not markets:
        pytest.skip("recorded intl/btc-15m markets not present")

    res = replay_e10(
        markets,
        venue="intl",
        product="btc-15m",
        expected_changes=[1795191300],  # 2026-11-20 16:15:00 UTC
    )
    assert res.windows_replayed >= 2939
    assert res.passed is True
    assert res.caught_count == 1
    assert res.missed == ()
    assert res.false_positives == 0
    assert res.max_lag_windows == 0
    assert res.regimes_seen == 2

    det = res.detections[0]
    assert det.slug == "btc-updown-15m-1795191300"
    assert det.paused_immediately is True
    assert set(det.diff) == {"fee_schedule", "fee_type"}


# ---- E10 Replay (b): Real recorded US markets (Nov 21 to Dec 6, 2026) --------------------


@pytest.mark.parametrize(
    "product",
    ["btc-5m", "btc-15m", "eth-15m", "eth-5m", "sol-15m", "sol-5m", "xrp-15m", "xrp-5m"],
)
def test_e10_replay_real_us_markets_zero_false_positives(product: str):
    markets = load_recorded_markets(DATA_ROOT, "us", product)
    if not markets:
        pytest.skip(f"recorded us/{product} markets not present")

    res = replay_e10(markets, venue="us", product=product, expected_changes=[])
    assert res.windows_replayed > 0
    assert res.passed is True
    assert res.false_positives == 0
    assert res.detections == ()
    assert res.regimes_seen == 1


# ---- E10 Replay (c): Historical & synthetic injected rule-change scenarios ---------------


def test_e10_synthetic_intl_sep4_taker_delay_change():
    # Historical Sep 4, 2026 Intl taker delay change: 50 ms -> 150 ms.
    # Tested on BOTH market-level metadata (CLOB-enriched taker_delay_ms) AND changelog page.
    base_ts = 1788480000  # 2026-09-04 00:00:00 UTC
    change_ts = base_ts + 5 * 300
    markets = [
        _intl_market(
            base_ts + i * 300,
            taker_delay_ms=50 if i < 5 else 150,
            itode=True,
        )
        for i in range(10)
    ]
    res = replay_e10(markets, venue="intl", expected_changes=[change_ts])
    assert res.passed is True
    assert res.caught_count == 1
    assert res.max_lag_windows == 0
    assert res.false_positives == 0
    assert res.detections[0].diff == {"taker_delay_ms": (50, 150)}
    assert res.detections[0].paused_immediately is True

    # Also verified via daily changelog doc monitor (where Sep 4 delay change was announced).
    doc_mon = DocPageMonitor(pages=INTL_DOC_PAGES, clock=lambda: 1788520000.0)
    changelog_aug = (
        "<main><h2>Aug 17, 2026</h2>"
        "<p>Crypto Up/Down taker delay set to 50 ms.</p></main>"
    )
    changelog_sep = (
        "<main><h2>Sep 4, 2026</h2><p>Crypto Up/Down taker delay raised from 50 ms to 150 ms.</p>"
        "<h2>Aug 17, 2026</h2><p>Crypto Up/Down taker delay set to 50 ms.</p></main>"
    )
    assert doc_mon.check_page("changelog", changelog_aug) is None
    pd = doc_mon.check_page("changelog", changelog_sep)
    assert pd is not None
    assert any("150 ms" in ln for ln in pd.diff_lines)


def test_e10_synthetic_intl_nov20_fee_change():
    base_ts = 1795190100
    change_ts = base_ts + 4 * 300
    markets = [
        _intl_market(
            base_ts + i * 300,
            tick=0.001 if i % 2 else 0.01,  # tick noise must not cause false positives
            rate=0.01 if i < 4 else 0.05,
            fee_type="crypto_fees_v2" if i < 4 else "crypto_btc_5m_15m_fees",
        )
        for i in range(8)
    ]
    res = replay_e10(markets, venue="intl", expected_changes=[change_ts])
    assert res.passed is True
    assert res.caught_count == 1
    assert res.max_lag_windows == 0
    assert res.false_positives == 0
    assert set(res.detections[0].diff) == {"fee_schedule", "fee_type"}


def test_e10_synthetic_us_tick_change():
    base_ts = 1796500200
    change_ts = base_ts + 3 * 300
    markets = [
        _us_market(base_ts + i * 300, tick=0.01 if i < 3 else 0.001)
        for i in range(7)
    ]
    res = replay_e10(markets, venue="us", expected_changes=[change_ts])
    assert res.passed is True
    assert res.caught_count == 1
    assert res.max_lag_windows == 0
    assert res.detections[0].diff == {"tick": (0.01, 0.001)}


def test_e10_synthetic_us_fee_theta_and_schedule_change():
    base_ts = 1796500200
    change_1 = base_ts + 2 * 300
    change_2 = base_ts + 5 * 300
    markets = []
    for i in range(8):
        if i < 2:
            m = _us_market(base_ts + i * 300, fee_coefficient=0.11)
        elif i < 5:
            m = _us_market(base_ts + i * 300, fee_coefficient=0.0695)
        else:
            m = _us_market(
                base_ts + i * 300,
                fee_coefficient=0.0695,
                fee_schedule={"api_theta": 0.0695, "rebate": 0.0},
            )
        markets.append(m)

    res = replay_e10(markets, venue="us", expected_changes=[change_1, change_2])
    assert res.passed is True
    assert res.caught_count == 2
    assert res.missed == ()
    assert res.false_positives == 0
    assert res.max_lag_windows == 0
    assert res.detections[0].diff == {"fee_coefficient": (0.11, 0.0695)}
    assert "fee_schedule" in res.detections[1].diff


def test_e10_synthetic_us_rules_text_hash_change():
    base_ts = 1796500200
    change_ts = base_ts + 4 * 300
    markets = []
    for i in range(7):
        start_lbl = f"{1 + i}:00PM ET on Dec 6, 2026"
        end_lbl = f"{1 + i}:05PM ET on Dec 6, 2026"
        if i < 4:
            m = _us_market(
                base_ts + i * 300,
                time_label_start=start_lbl,
                time_label_end=end_lbl,
            )
        else:
            altered_desc = (
                f"This market will settle to Up if the Bitcoin price at {end_lbl} "
                f"is strictly greater than the price at {start_lbl}. Otherwise, "
                "this market will settle to Down. Outcome sourced from CF Benchmarks' "
                "Bitcoin Real-Time Index (BRTI), available at "
                "https://www.cfbenchmarks.com/data/indices/BRTI. The price at the beginning "
                "and at the end of the time range is determined the same way: in the last "
                "minute before each of those two times, 30 BRTI prices are collected. The "
                "official value for that time is the simple average of these prices, rounded "
                "to the nearest 2 decimal places."
            )
            m = _us_market(base_ts + i * 300, description=altered_desc)
        markets.append(m)

    res = replay_e10(markets, venue="us", expected_changes=[change_ts])
    assert res.passed is True
    assert res.caught_count == 1
    assert res.max_lag_windows == 0
    assert res.false_positives == 0
    assert list(res.detections[0].diff) == ["description_sha256"]


def test_e10_synthetic_us_cadence_duration_change():
    base_ts = 1796500200
    change_ts = base_ts + 3 * 300
    markets = [
        _us_market(base_ts + i * 300, tenor_s=300, horizon="5m")
        for i in range(3)
    ] + [
        _us_market(change_ts + j * 600, tenor_s=600, horizon="10m")
        for j in range(3)
    ]
    res = replay_e10(markets, venue="us", product="btc-5m", expected_changes=[change_ts])
    assert res.passed is True
    assert res.caught_count == 1
    assert res.max_lag_windows == 0
    assert res.detections[0].diff["window_duration_s"] == (300, 600)
    assert res.detections[0].diff["horizon"] == ("5m", "10m")


def test_e10_synthetic_us_notices_maintenance_announcement():
    mon = DocPageMonitor(pages=US_DOC_PAGES, clock=lambda: 1795400000.0)
    base_html = """
    <html><body><table>
      <tr><td>2026-11-18</td><td><a href="/n/1">Weekly Thursday Maintenance Schedule</a></td></tr>
    </table></body></html>
    """
    updated_html = """
    <html><body><table>
      <tr>
        <td>2026-11-24</td>
        <td><a href="/n/2">Emergency Unscheduled Maintenance Halt 6:00-8:00 AM ET</a></td>
      </tr>
      <tr>
        <td>2026-11-18</td>
        <td><a href="/n/1">Weekly Thursday Maintenance Schedule</a></td>
      </tr>
    </table></body></html>
    """
    assert mon.check_notices(base_html) is None
    diff_res = mon.check_notices(updated_html)
    assert diff_res is not None
    assert len(diff_res.maintenance_added) == 1
    assert diff_res.maintenance_added[0].date_text == "2026-11-24"
    assert diff_res.maintenance_added[0].is_maintenance is True


def test_e10_replay_reports_failure_when_expected_change_is_missed():
    base_ts = 1796500200
    markets = [_us_market(base_ts + i * 300) for i in range(5)]
    # Pretend an unmonitored off-metadata rule change happened at window 3.
    res = replay_e10(markets, venue="us", expected_changes=[base_ts + 3 * 300])
    assert res.passed is False
    assert res.caught_count == 0
    assert res.missed == (base_ts + 3 * 300,)


async def test_doc_page_monitor_fetch_and_check_offline_transport():
    state = {"version": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/fees"):
            note = (
                ""
                if state["version"] == 1
                else "<p>Effective exchange-wide from 09:45 PM ET, Nov 25, 2026.</p>"
            )
            return httpx.Response(200, text=f"<html><body><h1>Fees</h1>{note}</body></html>")
        if request.url.path.endswith("/notices.html"):
            extra = (
                ""
                if state["version"] == 1
                else "<li><a href='/n/maint'>Nov 24, 2026 - Maintenance Halt</a></li>"
            )
            body = (
                "<html><body><ul>"
                "<li><a href='/n/0'>Nov 15, 2026 - Launch</a></li>"
                f"{extra}</ul></body></html>"
            )
            return httpx.Response(200, text=body)
        return httpx.Response(404)

    pages = {
        "fees": "https://docs.polymarket.us/fees",
        "notices": "https://www.polymarketexchange.com/notices.html",
    }
    mon = DocPageMonitor(pages=pages, clock=lambda: 1795574700.0)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        p1, n1 = await mon.fetch_and_check(client=client)
        assert p1 == []
        assert n1 is None

        state["version"] = 2
        p2, n2 = await mon.fetch_and_check(client=client)
        assert {d.name for d in p2} == {"fees", "notices"}
        assert n2 is not None
        assert len(n2.maintenance_added) == 1

