import gzip
import json

from analytics.latency import from_raw


def test_latency_from_raw(tmp_path):
    d = tmp_path / "us" / "raw_ws" / "date=2026-12-06"
    d.mkdir(parents=True)
    t = 1796577972000  # 17:26:12 UTC
    iso = "2026-12-06T17:26:12Z"
    lines = [
        {"recv_ms": t + 50, "msg": {"trade": {"tradeTime": iso}}},
        {"recv_ms": t + 40, "msg": {"marketData": {"marketSlug": "a", "transactTime": iso,
                                                   "state": "MARKET_STATE_OPEN"}}},
        # resent unchanged book: not counted again
        {"recv_ms": t + 5000, "msg": {"marketData": {"marketSlug": "a", "transactTime": iso,
                                                     "state": "MARKET_STATE_OPEN"}}},
        # frozen book of a window that has not opened: not counted
        {"recv_ms": t + 9000, "msg": {"marketData": {"marketSlug": "b", "transactTime": iso,
                                                     "state": "MARKET_STATE_CLOSED"}}},
        {"recv_ms": t, "event": {"event": "clock", "offset_ms": 0.8}},
        {"recv_ms": t, "event": {"event": "gap", "seconds": 12.5}},
    ]
    with gzip.open(d / "17.jsonl.gz", "wt") as f:
        f.write("\n".join(json.dumps(x) for x in lines) + "\n")
    r = from_raw(tmp_path, "2026-12-06", book_every=1)
    assert r.print_lag_ms["p50"] == 50 and r.book_lag_ms["n"] == 1
    assert r.book_lag_ms["max"] == 40 and r.clock_offset_ms["max"] == 0.8
    assert r.events == {"clock": 1, "gap": 1} and r.gap_s_total == 12.5
