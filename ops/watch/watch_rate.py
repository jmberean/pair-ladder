"""Every 60 s: venue requests/s over the last 60 s and any 429s (live raw venue log).

Follows the UTC day like watch_live.py (Gemini audit #9): at 00:00 UTC it moves on to
venue_<next day>.jsonl. Run as a script: `uv run python ops/watch/watch_rate.py`.
"""
import json
import time

from watch_live import DayFollower  # same directory; works when run as a script

ROOT = "/Users/john/Workspace/pair-ladder/data/live_us/live/raw"
WINDOW_S = 60.0


class RateWatch:
    def __init__(self, root=ROOT, clock=time.time):
        self.clock = clock
        self.follow = DayFollower(root, "venue", clock)
        self.ts = []
        self.n429 = 0
        self.last = clock()

    def step(self):
        out = []
        for line in self.follow.poll():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("t") is None:
                continue
            self.ts.append(d["t"])
            if d.get("status") == 429:
                self.n429 += 1
                out.append(f"[429] {d.get('method')} {d.get('path')}")
        now = self.clock()
        if now - self.last >= WINDOW_S:
            self.ts = [t for t in self.ts if t > now - WINDOW_S]
            if self.ts:
                out.append(f"[rate] {len(self.ts) / WINDOW_S:.2f} req/s last 60 s, "
                           f"429s so far {self.n429}")
            self.last = now
        return out


def main():
    w = RateWatch()
    while True:
        for line in w.step():
            print(line, flush=True)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
