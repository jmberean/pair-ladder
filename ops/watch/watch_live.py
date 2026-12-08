"""Follow the live app's events file and print only lines worth acting on, plus a 2-min
heartbeat."""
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


def short(d):
    keep = {k: v for k, v in d.items() if k not in ("t", "run", "params", "config")}
    s = json.dumps(keep, default=str)
    return s if len(s) < 400 else s[:400] + "..."


def main():
    start = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime())
    path = f"{ROOT}/events_{day}.jsonl"
    while not os.path.exists(path):
        time.sleep(1)
    with open(path) as f:
        f.seek(0, 2)  # only new events
        counts = Counter()
        last_hb = time.time()
        run = None
        last_ks = {}
        counts_k3 = 0
        while True:
            line = f.readline()
            if not line:
                if time.time() - last_hb > 120:
                    print(f"[heartbeat] run={run} k3_trips={counts_k3} "
                          f"counts={dict(counts)}", flush=True)
                    last_hb = time.time()
                for s in glob.glob(f"{ROOT}/summary_*.json"):
                    if run and run in s and os.path.getmtime(s) > start:
                        print(f"[summary written] {s}", flush=True)
                        return
                time.sleep(0.5)
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            kind = d.get("kind")
            run = d.get("run", run)
            counts[kind] += 1
            if (kind == "kill_switch" and d.get("name") == "k3_nowcast"
                    and d.get("state") == "tripped"):
                counts_k3 += 1
            if kind == "kill_switch":
                key = (d.get("name") or d.get("switch"), d.get("state"))
                if last_ks.get(key[0]) == key[1] or key[0] in ("k1_feed", "k3_nowcast"):
                    last_ks[key[0]] = key[1]
                    continue
                last_ks[key[0]] = key[1]
            if kind == "cancel_all" and str(d.get("why", "")).startswith(
                    ("k3_nowcast", "k1_feed")):
                continue
            if kind in LOUD or kind not in QUIET:
                print(f"[{kind}] {short(d)}", flush=True)


main()
