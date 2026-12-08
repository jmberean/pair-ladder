"""Every 60 s: venue requests/s over the last 60 s and any 429s (live raw venue log)."""
import json
import os
import time

ROOT = "/Users/john/Workspace/pair-ladder/data/live_us/live/raw"
path = f"{ROOT}/venue_{time.strftime('%Y-%m-%d', time.gmtime())}.jsonl"
while not os.path.exists(path):
    time.sleep(1)
with open(path) as f:
    f.seek(0, 2)
    ts, n429, last = [], 0, time.time()
    while True:
        line = f.readline()
        if line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            ts.append(d["t"])
            if d.get("status") == 429:
                n429 += 1
                print(f"[429] {d.get('method')} {d.get('path')}", flush=True)
            continue
        now = time.time()
        if now - last >= 60:
            ts = [t for t in ts if t > now - 60]
            if ts:
                print(f"[rate] {len(ts)/60:.2f} req/s last 60 s, 429s so far {n429}",
                      flush=True)
            last = now
        time.sleep(0.5)
