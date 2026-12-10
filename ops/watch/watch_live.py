"""Follow the live app's events file and print only lines worth acting on, plus a 2-min
heartbeat.

The events file is per UTC day. At 00:00 UTC (7 PM ET) the app starts
events_<next day>.jsonl, and this follows it: the old file is read to its end, then the
new one from its start (Gemini audit #9). A k1_feed trip still active after 10 s is printed,
since a dead feed can stay silent for good. k3_nowcast flaps are routine: they stay quiet
and are counted in the heartbeat.

Run as a script: `uv run python ops/watch/watch_live.py`.
"""
import glob
import json
import os
import time
from collections import Counter

ROOT = "/Users/john/Workspace/pair-ladder/data/live_us/live"
QUIET = {"order_lookup_failed", "order_gone", "placed", "canceled", "markout", "clock",
         "paper_queue", "recon_reread", "ledger_balance", "k"}
LOUD = {"crash", "stop", "start", "rejected", "postonly_reject", "cancel_error", "fill",
        "kill_switch", "breaker", "position_mismatch", "start_position_mismatch", "venue_check",
        "venue_check_summary", "watchdog", "stage_error", "balance_reserves_classified",
        "window_result", "cancel_all", "ws", "private_ws", "unknown_state",
        "order_state_unknown"}
K1 = "k1_feed"
K3 = "k3_nowcast"
K1_ALERT_S = 10.0     # Gemini audit #9: a k1_feed trip still active after this long is printed
HEARTBEAT_S = 120.0


def short(d):
    keep = {k: v for k, v in d.items() if k not in ("t", "run", "params", "config")}
    s = json.dumps(keep, default=str)
    return s if len(s) < 400 else s[:400] + "..."


def utc_day(now):
    return time.strftime("%Y-%m-%d", time.gmtime(now))


class DayFollower:
    """New lines of <root>/<prefix>_<UTC day>.jsonl, following the UTC day.

    Starts at the end of today's file if it exists, so only new events show. Otherwise it
    reads a file from its start once that file appears. When the UTC date changes and the
    new day's file exists, the old file is read to its end and the new one from offset 0.
    A partial last line waits for its newline on the next poll.
    """

    def __init__(self, root, prefix, clock=time.time):
        self.root, self.prefix, self.clock = root, prefix, clock
        self.f = None
        self.day = None
        today = utc_day(clock())
        if os.path.exists(self.path(today)):
            self._open(today, at_end=True)

    def path(self, day):
        return f"{self.root}/{self.prefix}_{day}.jsonl"

    def _open(self, day, at_end):
        if self.f is not None:
            self.f.close()
        self.f = open(self.path(day))  # noqa: SIM115 - kept open across polls, closed on rollover
        if at_end:
            self.f.seek(0, 2)
        self.day = day

    def _read(self):
        lines = []
        while True:
            pos = self.f.tell()
            line = self.f.readline()
            if not line:
                break
            if not line.endswith("\n"):
                self.f.seek(pos)  # the writer is mid-line; take it on the next poll
                break
            lines.append(line)
        return lines

    def poll(self):
        today = utc_day(self.clock())
        lines = self._read() if self.f is not None else []
        if (self.f is None or today != self.day) and os.path.exists(self.path(today)):
            if self.f is not None:
                lines += self._read()  # finish the old day before switching
            self._open(today, at_end=False)
            lines += self._read()
        return lines


class LiveWatch:
    """One `step()` reads whatever is new and returns the lines to print."""

    def __init__(self, root=ROOT, clock=time.time):
        self.root = root
        self.clock = clock
        self.start = clock()
        self.follow = DayFollower(root, "events", clock)
        self.counts = Counter()
        self.last_hb = self.start
        self.run = None
        self.last_ks = {}
        self.k1_trips = 0
        self.k1_since = None      # start of the k1_feed trip now active (event time)
        self.k1_reason = ""
        self.k1_alerted = False
        self.k3_trips = 0
        self.done = False

    def step(self):
        now = self.clock()
        out = []
        for line in self.follow.poll():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            out += self._event(d, now)
        # Checked on every step, not only on new events: a dead feed may log nothing.
        if (self.k1_since is not None and not self.k1_alerted
                and now - self.k1_since > K1_ALERT_S):
            self.k1_alerted = True
            out.append(f"[k1_feed] tripped for {now - self.k1_since:.0f} s and still active: "
                       f"{self.k1_reason}")
        if now - self.last_hb >= HEARTBEAT_S:
            out.append(self._heartbeat(now))
            self.last_hb = now
        if not self.done:
            out += self._summary()
        return out

    def _event(self, d, now):
        kind = d.get("kind")
        self.run = d.get("run", self.run)
        self.counts[kind] += 1
        if kind == "kill_switch":
            name, state = d.get("name") or d.get("switch"), d.get("state")
            if name == K1:
                return self._k1(d, state, now)
            if name == K3:
                if state == "tripped":
                    self.k3_trips += 1
                return []
            if self.last_ks.get(name) == state:
                return []
            self.last_ks[name] = state
        if kind == "cancel_all" and str(d.get("why", "")).startswith((K3, K1)):
            return []
        if kind in LOUD or kind not in QUIET:
            return [f"[{kind}] {short(d)}"]
        return []

    def _k1(self, d, state, now):
        if state in ("tripped", "latched"):
            if self.k1_since is None:
                self.k1_trips += 1
                self.k1_since = d.get("t", now)
                self.k1_alerted = False
            self.k1_reason = str(d.get("reason", ""))
            return []
        if state in ("cleared", "released") and self.k1_since is not None:
            out = []
            if self.k1_alerted:
                out.append(f"[k1_feed] cleared after {now - self.k1_since:.0f} s")
            self.k1_since = None
            return out
        return []

    def _heartbeat(self, now):
        k1 = "armed" if self.k1_since is None else f"tripped {now - self.k1_since:.0f}s"
        return (f"[heartbeat] run={self.run} k1_feed_trips={self.k1_trips} k1_feed={k1} "
                f"k3_nowcast_trips={self.k3_trips} counts={dict(self.counts)}")

    def _summary(self):
        for s in glob.glob(f"{self.root}/summary_*.json"):
            if self.run and self.run in s and os.path.getmtime(s) > self.start:
                self.done = True
                return [f"[summary written] {s}"]
        return []


def main():
    w = LiveWatch()
    while True:
        for line in w.step():
            print(line, flush=True)
        if w.done:
            return
        time.sleep(0.5)


if __name__ == "__main__":
    main()
