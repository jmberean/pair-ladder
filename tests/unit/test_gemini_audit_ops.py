"""Gemini audit #9 and #19: the ops watchers follow the UTC day and surface k1_feed trips;
check_recorders flags stale recorder files. All offline: a tmp tree and a fake clock."""

import calendar
import json
import os
import sys
from pathlib import Path

import polars as pl

OPS_WATCH = Path(__file__).resolve().parents[2] / "ops" / "watch"
sys.path.insert(0, str(OPS_WATCH))

import check_recorders  # noqa: E402
import watch_live  # noqa: E402
import watch_rate  # noqa: E402


def utc(y, mo, d, h, mi, s):
    return float(calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)))


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def append(path, *events):
    with open(path, "a") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def ev(t, kind="fill", **kw):
    return {"t": t, "run": "r1", "kind": kind, **kw}


def ks(t, name, state, reason=""):
    return ev(t, "kill_switch", name=name, state=state, reason=reason)


# ---- #9: the day follower and the live watcher -------------------------------------------

def test_follower_switches_to_new_utc_day_from_offset_zero(tmp_path):
    day1, day2 = tmp_path / "events_2026-12-09.jsonl", tmp_path / "events_2026-12-10.jsonl"
    day1.write_text(json.dumps(ev(1, tag="old-before-start")) + "\n")
    clock = Clock(utc(2026, 12, 9, 23, 59, 0))
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)

    append(day1, ev(2, tag="day1-a"))
    out = w.step()
    assert [x for x in out if "day1-a" in x] and not any("old-before-start" in x for x in out)

    # A late day-1 line lands after midnight, and day 2 is already written.
    append(day1, ev(3, tag="day1-late"))
    day2.write_text(json.dumps(ev(4, tag="day2-first")) + "\n"
                    + json.dumps(ev(5, tag="day2-second")) + "\n")
    clock.t = utc(2026, 12, 10, 0, 0, 5)
    out = w.step()
    text = "\n".join(out)
    assert "day1-late" in text
    assert text.index("day1-late") < text.index("day2-first") < text.index("day2-second")
    assert "day1-a" not in text  # nothing is read twice

    append(day2, ev(6, tag="day2-third"))
    assert any("day2-third" in x for x in w.step())
    assert w.step() == []


def test_follower_keeps_old_file_until_new_day_file_exists(tmp_path):
    day1, day2 = tmp_path / "events_2026-12-09.jsonl", tmp_path / "events_2026-12-10.jsonl"
    day1.write_text("")
    clock = Clock(utc(2026, 12, 9, 23, 59, 30))
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)

    clock.t = utc(2026, 12, 10, 0, 1, 0)  # the day changed, but day 2 has no file yet
    append(day1, ev(1, tag="still-day1"))
    assert any("still-day1" in x for x in w.step())

    day2.write_text(json.dumps(ev(2, tag="day2-from-start")) + "\n")
    assert any("day2-from-start" in x for x in w.step())


def test_follower_waits_for_a_partial_line(tmp_path):
    path = tmp_path / "events_2026-12-09.jsonl"
    path.write_text("")
    clock = Clock(utc(2026, 12, 9, 12, 0, 0))
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)
    line = json.dumps(ev(1, tag="split"))
    with open(path, "a") as f:
        f.write(line[:10])
    assert w.step() == []
    with open(path, "a") as f:
        f.write(line[10:] + "\n")
    out = w.step()
    assert len(out) == 1 and "split" in out[0]


def test_k1_feed_trip_surfaces_after_ten_seconds_and_clears(tmp_path):
    path = tmp_path / "events_2026-12-09.jsonl"
    path.write_text("")
    t0 = utc(2026, 12, 9, 12, 0, 0)
    clock = Clock(t0)
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)

    append(path, ks(t0 + 1, "k1_feed", "tripped", "book stale"))
    clock.t = t0 + 5
    assert w.step() == []  # short trips are not printed
    clock.t = t0 + 12
    out = w.step()
    assert len(out) == 1 and out[0].startswith("[k1_feed] tripped for 11 s")
    assert "book stale" in out[0]
    clock.t = t0 + 20
    assert w.step() == []  # printed once per trip, not again

    append(path, ks(t0 + 21, "k1_feed", "cleared"))
    clock.t = t0 + 22
    assert w.step() == ["[k1_feed] cleared after 21 s"]


def test_k1_trip_is_surfaced_even_when_the_app_logs_nothing(tmp_path):
    path = tmp_path / "events_2026-12-09.jsonl"
    path.write_text("")
    t0 = utc(2026, 12, 9, 12, 0, 0)
    clock = Clock(t0)
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)
    append(path, ks(t0, "k1_feed", "tripped"))
    clock.t = t0 + 11
    assert any(x.startswith("[k1_feed] tripped") for x in w.step())


def test_heartbeat_counts_k1_and_k3(tmp_path):
    path = tmp_path / "events_2026-12-09.jsonl"
    path.write_text("")
    t0 = utc(2026, 12, 9, 12, 0, 0)
    clock = Clock(t0)
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)

    append(path, ks(t0 + 1, "k3_nowcast", "tripped"), ks(t0 + 2, "k3_nowcast", "cleared"),
           ks(t0 + 3, "k3_nowcast", "tripped"), ks(t0 + 4, "k3_nowcast", "cleared"),
           ks(t0 + 5, "k1_feed", "tripped"))
    clock.t = t0 + 6
    assert w.step() == []  # k3 flaps are quiet; the k1 trip is under 10 s

    clock.t = t0 + 125
    hb = [x for x in w.step() if x.startswith("[heartbeat]")]
    assert len(hb) == 1
    assert "k1_feed_trips=1" in hb[0] and "k1_feed=tripped 120s" in hb[0]
    assert "k3_nowcast_trips=2" in hb[0]


def test_k3_flaps_and_k1_cancel_all_stay_quiet(tmp_path):
    path = tmp_path / "events_2026-12-09.jsonl"
    path.write_text("")
    t0 = utc(2026, 12, 9, 12, 0, 0)
    clock = Clock(t0)
    w = watch_live.LiveWatch(root=str(tmp_path), clock=clock)
    append(path, ev(t0 + 1, "cancel_all", why="k3_nowcast: flap"),
           ev(t0 + 2, "cancel_all", why="k1_feed: stale"),
           ev(t0 + 3, "fill", qty=1))
    out = w.step()
    assert len(out) == 1 and out[0].startswith("[fill]")


# ---- #9: the rate watcher ----------------------------------------------------------------

def test_rate_watch_follows_the_day_and_prints_429s(tmp_path):
    day1, day2 = tmp_path / "venue_2026-12-09.jsonl", tmp_path / "venue_2026-12-10.jsonl"
    day1.write_text("")
    clock = Clock(utc(2026, 12, 9, 23, 59, 0))
    w = watch_rate.RateWatch(root=str(tmp_path), clock=clock)

    append(day1, {"t": clock.t + 1, "status": 429, "method": "POST", "path": "/order"})
    assert w.step() == ["[429] POST /order"]

    append(day1, {"t": clock.t + 2, "status": 200, "method": "GET", "path": "/book"})
    day2.write_text(json.dumps({"t": utc(2026, 12, 10, 0, 0, 58), "status": 429,
                                "method": "GET", "path": "/day2"}) + "\n")
    clock.t = utc(2026, 12, 10, 0, 1, 5)
    out = w.step()
    assert out[0] == "[429] GET /day2"
    assert out[1].startswith("[rate]") and "429s so far 2" in out[1]


# ---- #19: check_recorders ----------------------------------------------------------------

NOW = 1_000_000.0


def write_table(root, rel, age_s, n_used=None):
    d = root / rel / "date=2026-12-09"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "1796870849984.parquet"
    if n_used is None:
        p.write_bytes(b"x")
    else:
        pl.DataFrame({"n_used": n_used}).write_parquet(p)
    os.utime(p, (NOW - age_s, NOW - age_s))
    return p


def fresh_tree(root):
    write_table(root, "index/btc-usd/brti_proxy_ws", 10, n_used=[7, 7, 6])
    write_table(root, "signals/coinbase/trades", 30)
    write_table(root, "signals/coinbase/ticker", 30)
    write_table(root, "us/btc-5m/books", 5)
    write_table(root, "us/btc-5m/trades", 5)


def test_check_recorders_all_fresh(tmp_path):
    fresh_tree(tmp_path)
    checks = check_recorders.run_checks(tmp_path, NOW, constituents=7)
    assert [c.stale for c in checks] == [False] * 5
    assert check_recorders.exit_code(checks) == 0
    brti = checks[0]
    assert brti.detail == "n_used 6/7  LOW: fewer constituents than configured"
    assert "all fresh" in check_recorders.report(checks)


def test_check_recorders_flags_one_stale_file(tmp_path):
    fresh_tree(tmp_path)
    write_table(tmp_path, "signals/coinbase/trades", 121)  # just over 120 s
    checks = check_recorders.run_checks(tmp_path, NOW, constituents=7)
    stale = [c.name for c in checks if c.stale]
    assert stale == ["signals coinbase trades"]
    assert check_recorders.exit_code(checks) == 1
    text = check_recorders.report(checks)
    assert "STALE signals coinbase trades" in text and "1 stale or missing" in text


def test_check_recorders_missing_table_is_stale(tmp_path):
    fresh_tree(tmp_path)
    checks = check_recorders.run_checks(tmp_path / "nowhere", NOW, constituents=7)
    assert all(c.stale for c in checks)
    assert check_recorders.exit_code(checks) == 1
    assert "no files" in checks[0].detail


def test_check_recorders_uses_the_newest_file(tmp_path):
    write_table(tmp_path, "us/btc-5m/books", 900)
    d = tmp_path / "us/btc-5m/books/date=2026-12-10"
    d.mkdir(parents=True)
    newest = d / "1796870849999.parquet"
    newest.write_bytes(b"x")
    os.utime(newest, (NOW - 3, NOW - 3))
    c = check_recorders.check_table("us btc-5m books", tmp_path / "us/btc-5m/books", NOW)
    assert c.path == newest and not c.stale and round(c.age_s) == 3


def test_check_recorders_ignores_unfinished_tmp_files(tmp_path):
    fresh_tree(tmp_path)
    tmp_file = tmp_path / "us/btc-5m/books/date=2026-12-09/1796870849999.parquet.tmp"
    tmp_file.write_bytes(b"partial")
    c = check_recorders.check_table("us btc-5m books", tmp_path / "us/btc-5m/books", NOW)
    assert c.path.name != tmp_file.name
