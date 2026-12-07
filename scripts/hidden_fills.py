"""Idea #11: do fills the trade stream never prints show up live in book-frame stats?

Run from the repo root on recorded hours of one day, for example:
    uv run python scripts/hidden_fills.py 2026-12-06 19 20 21

For each market, `stats.sharesTraded` steps between consecutive book frames are matched to
stream prints by exchange time (`stats.lastTradeSetTime` against `tradeTime`). A step with
no print in its interval is a hidden fill. Reports, for BTC 5m and 15m:
  - the share of volume that is hidden
  - lag from exchange time to our receipt: book steps against prints
  - how much earlier a book frame showed a printed fill than the print arrived
  - the 5 s mid move in the direction the touch changed, after hidden steps, printed steps
    and frames with no fill (the control: plain requotes), with 5-minute-block errors
"""
import bisect
import gzip
import json
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime


def ns(s: str | None) -> int | None:
    """'2026-12-06T19:56:01.584589998Z' -> ns since epoch."""
    if not s:
        return None
    head, _, frac = s.rstrip("Z").partition(".")
    sec = int(datetime.fromisoformat(head + "+00:00").timestamp())
    return sec * 10**9 + int((frac + "000000000")[:9])


def px(level: dict) -> float:
    return float(level["px"]["value"])


def load(day: str, hours: list[str]) -> tuple[dict, dict]:
    """frames[slug] = [(recv_ms, shares, set_ns, bid, bid_qty, ask, ask_qty)];
    prints[slug] = [(trade_ns, recv_ms, qty)]."""
    frames, prints = defaultdict(list), defaultdict(list)
    for h in hours:
        try:
            with gzip.open(f"data/us/raw_ws/date={day}/{h}.jsonl.gz", "rt") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        break  # the last line of a file still being written
                    m = r.get("msg")
                    if not isinstance(m, dict):
                        continue
                    if "marketData" in m:
                        md = m["marketData"]
                        s = md.get("stats") or {}
                        if "sharesTraded" not in s:
                            continue
                        bids, offs = md.get("bids") or [], md.get("offers") or []
                        bb = max(bids, key=px) if bids else None
                        ba = min(offs, key=px) if offs else None
                        frames[md["marketSlug"]].append((
                            r["recv_ms"], float(s["sharesTraded"]),
                            ns(s.get("lastTradeSetTime")),
                            px(bb) if bb else None, float(bb["qty"]) if bb else 0.0,
                            px(ba) if ba else None, float(ba["qty"]) if ba else 0.0))
                    elif "trade" in m:
                        t = m["trade"]
                        prints[t["marketSlug"]].append(
                            (ns(t["tradeTime"]), r["recv_ms"], float(t["quantity"]["value"])))
        except (EOFError, FileNotFoundError):
            pass
    return frames, prints


def touch_dir(a: tuple, b: tuple) -> bool | None:
    """True if the ask side shrank or moved up (buying), False if the bid side did."""
    if a[5] is not None and (b[5] is None or b[5] > a[5] or (b[5] == a[5] and b[6] < a[6])):
        return True
    if a[3] is not None and (b[3] is None or b[3] < a[3] or (b[3] == a[3] and b[4] < a[4])):
        return False
    return None


def mid_at(fr: list, recv: list, t_ms: int) -> float | None:
    i = bisect.bisect_right(recv, t_ms) - 1
    if i < 0 or fr[i][3] is None or fr[i][5] is None:
        return None
    return (fr[i][3] + fr[i][5]) / 2


def q(xs: list, p: float) -> float:
    return sorted(xs)[int(p * (len(xs) - 1))] if xs else float("nan")


def main() -> None:
    day, hours = sys.argv[1], sys.argv[2:] or ["19", "20", "21"]
    frames, prints = load(day, hours)
    out = defaultdict(lambda: defaultdict(list))
    for slug, fr in frames.items():
        prod = ("btc-5m" if "btc-updown-5m" in slug else
                "btc-15m" if "btc-updown-15m" in slug else None)
        if not prod:
            continue
        fr.sort()
        recv = [f[0] for f in fr]
        pr = sorted(prints.get(slug, []))
        pt = [p[0] for p in pr]
        o = out[prod]
        for i in range(1, len(fr)):
            a, b = fr[i - 1], fr[i]
            d = b[1] - a[1]
            if d > 1e-9 and a[2] is not None and b[2] is not None:
                inside = pr[bisect.bisect_right(pt, a[2]):bisect.bisect_right(pt, b[2])]
                o["vol"].append(d)
                o["printed_vol"].append(min(sum(p[2] for p in inside), d))
                o["book_lag"].append(b[0] - b[2] / 1e6)
                if inside:
                    o["book_lead"].append(max(p[1] for p in inside) - b[0])
                    o["print_lag"].extend(p[1] - p[0] / 1e6 for p in inside)
                cat = "printed step" if inside else "hidden step"
            elif d <= 1e-9:
                cat = "no fill (requote)"
            else:
                continue
            up = touch_dir(a, b)
            m0, m5 = mid_at(fr, recv, b[0]), mid_at(fr, recv, b[0] + 5000)
            if up is None or m0 is None or m5 is None:
                continue
            o[cat].append((b[0] // 300_000, (m5 - m0) * 100 * (1 if up else -1)))

    for prod in ("btc-5m", "btc-15m"):
        o = out[prod]
        if not o["vol"]:
            continue
        vol, pv = sum(o["vol"]), sum(o["printed_vol"])
        print(f"\n== {prod}: {len(o['vol'])} sharesTraded steps, {vol:,.0f} contracts")
        print(f"  hidden share of volume: {1 - pv / vol:.3f}")
        for lab, key in (("book step lag after the trade", "book_lag"),
                         ("print lag after the trade", "print_lag"),
                         ("book frame ahead of the print", "book_lead")):
            xs = o[key]
            print(f"  {lab:30s} p50 {q(xs, .5):5.0f} ms  p90 {q(xs, .9):5.0f}  "
                  f"p99 {q(xs, .99):5.0f}")
        print("  5 s mid move in the direction of the touch change:")
        for cat in ("hidden step", "printed step", "no fill (requote)"):
            xs = o[cat]
            if len(xs) < 30:
                continue
            blocks = defaultdict(list)
            for k, x in xs:
                blocks[k].append(x)
            bm = [st.mean(v) for v in blocks.values()]
            se = st.pstdev(bm) / len(bm) ** 0.5
            print(f"    {cat:18s} n={len(xs):6d}  mean {st.mean([x for _, x in xs]):+.3f}c  "
                  f"(5-min block se {se:.3f}, {len(bm)} blocks)")


if __name__ == "__main__":
    main()
