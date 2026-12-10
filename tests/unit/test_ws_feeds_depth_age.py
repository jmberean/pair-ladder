"""Codex audit #21: a connected socket that stops sending book updates must age out."""
import time

from index.brti import BrtiParams, BrtiProxy
from index.ws_feeds import LiveBook


def test_a_frozen_book_keeps_its_last_depth_time(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    b = LiveBook("kraken")
    b.connected = True
    b.replace([(100.0, 1.0)], [(100.5, 1.0)])
    clock[0] = 1030.0                                  # 30 s with no depth change
    snap = b.snapshot(clock[0], keep_within=0.1)
    assert snap is not None and snap.retrieval_time == 1000.0
    res = BrtiProxy(BrtiParams()).compute({"kraken": snap}, clock[0])
    assert "kraken" in res.excluded                     # older than retrieval_lag_s (10 s)
    b.set(b.bids, 100.1, 2.0)                           # a real update refreshes it
    assert b.snapshot(clock[0], keep_within=0.1).retrieval_time == 1030.0
