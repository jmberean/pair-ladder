"""W2-9: live maker fills vs shadow fills in the same states, at the same markout horizons.

The shadow ladder is the only counterfactual, so its fill markouts must agree with the live fills
where both are at similar prices. Live fills: run fills.jsonl (marks by kpi.valid_marks, ghosts
excluded). Shadow: touch|k0 and fair|k2 (size 1), quoting state, same price band.
Window-clustered cluster-t. Run: uv run python scripts/audit_r8/w2_c_live_vs_shadow_fills.py
"""

from __future__ import annotations

import w2_c_common as C
from strategy.live import kpi


def fmt(d: dict) -> str:
    if d.get("value") is None:
        return "-"
    return f"{d['value']:+.2f} [{d['lo']:+.1f},{d['hi']:+.1f}] (n {d['n_clusters']} win)"


def main() -> None:
    live: list[dict] = []
    shadow: list[dict] = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        fills = [r for r in run["fills"] if r.get("kind") == "fill"]
        marks: dict[str, dict] = {}
        for r in run["fills"]:
            if r.get("kind") == "mark" and kpi.mark_timely(r["h"], r.get("lag_s"), at_h=r.get("at_h"),
                                                           mid_age_s=r.get("mid_age_s")):
                marks.setdefault(r["id"], {})[r["h"]] = r["cents"]
        for f in fills:
            if kpi.is_ghost(f) or f.get("t_src") == "ghost":
                continue
            m = marks.get(f["fid"], {})
            if f.get("t_src") == "estimated":   # estimated-time fills: 1 s and 5 s marks are not comparable
                m = {h: c for h, c in m.items() if h not in kpi.SHORT_HORIZONS}
            live.append({"slug": f["slug"], "qty": f["qty"], "marks": m, "price": f["price"],
                         "side": f["side"], "run": rid, "exit": bool(f.get("exit"))})
        shadow += C.shadow_fills(run)
    print(f"live fills (ghosts out): {len(live)} in {len({f['slug'] for f in live})} windows; "
          f"exit fills {sum(f['exit'] for f in live)}")
    lt = kpi.markout_table(live, by=None, marks=lambda f: f["marks"])
    for h in ["1", "5", "30", "settle"]:
        print(f"  live {h:>6} s: {fmt(lt[h])}  fills {lt[h]['n_fills']}")
    lb = [f for f in live if not f["exit"] and 0.2 <= abs(f["price"] - 0.5) < 0.4]
    if lb:
        lt2 = kpi.markout_table(lb, by=None, marks=lambda f: f["marks"])
        print(f"  live in band (price 0.2-0.4 from 50c), non-exit: 5 s {fmt(lt2['5'])}, fills {len(lb)}")
    for anchor in ["touch|k0|size 1", "fair|k2|size 1"]:
        rows = [f for f in shadow if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == anchor
                and f["blocked"] == "quoting"]
        st = kpi.markout_table(rows, by=None)
        print(f"shadow {anchor}, quoting state: 1 s {fmt(st['1'])}; 5 s {fmt(st['5'])}; 30 s {fmt(st['30'])}; "
              f"settle {fmt(st['settle'])}")
    print("\nNOTE: live fills are at the live quotes (about 2 to 3 ticks behind the touch); the shadow rows at "
          "touch|k0 are at the touch and the fair|k2 rows 2 ticks behind fair. Exit fills are taker fills "
          "and are in the live table only when they are not excluded here.")


if __name__ == "__main__":
    main()
