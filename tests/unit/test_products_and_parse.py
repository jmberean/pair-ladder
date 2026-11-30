import json
from pathlib import Path

import pytest

from venues.pm_intl_ro.parse import parse_market, trade_rows

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "gamma_event_btc5m_1796060400.json"


def test_window_starts_align_to_tenor(btc5m):
    assert btc5m.window_starts(1796060401, 1796061000) == [1796060700]
    assert btc5m.window_starts(1796060400, 1796061000) == [1796060400, 1796060700]
    assert btc5m.slug(1796060400) == "btc-updown-5m-1796060400"


def test_review_day_has_288_windows(btc5m):
    # Nov 29 16:25 UTC to Nov 30 16:25 UTC (review section 0c.3)
    assert len(btc5m.window_starts(1795969500, 1796055900)) == 288


def test_parse_market_fixture():
    ev = json.loads(FIX.read_text())[0]
    m = parse_market(ev, product="btc-5m", window_start=1796060400, tenor_s=300, fetched_at=0)
    assert m.up_won is False  # outcomePrices ["0", "1"]
    assert m.condition_id.startswith("0x2ea82ab8")
    assert m.up_token_id.startswith("80585")
    assert m.tick == 0.001 and m.min_size == 5
    assert json.loads(m.fee_schedule)["rate"] == 0.05
    assert m.window_end == 1796060700


def test_parse_market_rejects_slug_time_mismatch():
    ev = json.loads(FIX.read_text())[0]
    with pytest.raises(ValueError, match="eventStartTime"):
        parse_market(ev, product="btc-5m", window_start=1796060100, tenor_s=300, fetched_at=0)


def test_unresolved_market_has_no_outcome():
    ev = json.loads(FIX.read_text())[0]
    ev["markets"][0]["umaResolutionStatus"] = "proposed"
    m = parse_market(ev, product="btc-5m", window_start=1796060400, tenor_s=300, fetched_at=0)
    assert m.up_won is None


def test_trade_rows_rejects_foreign_condition():
    t = {"condition_id": "0xother", "price": 0.5, "size": 1, "timestamp": 1, "outcome_index": 0}
    with pytest.raises(ValueError):
        trade_rows([t], window_start=0, condition_id="0xmine")
