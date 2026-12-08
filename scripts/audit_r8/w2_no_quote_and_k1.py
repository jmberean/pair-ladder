"""W2 Audit Part 2: Deep dive into 'no quote', cooldown gaps, warming up, k1_feed, k3_nowcast, and s_e."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"


def load_jsonl_by_run(prefix: str) -> dict[str, list[dict]]:
    by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob(f"{prefix}_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if "run" in r:
                    by_run[r["run"]].append(r)
    return by_run


def main() -> None:
    manifests = {
        p.stem.removeprefix("manifest_"): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(LIVE_DIR.glob("manifest_*.json"))
    }
    dec_by_run = load_jsonl_by_run("decisions")
    ev_by_run = load_jsonl_by_run("events")

    print("=== 1. NO QUOTE DEEP DIVE ===")
    nq_cat: Counter = Counter()
    nq_examples: dict[str, list[dict]] = defaultdict(list)
    cd_gap_durations: list[tuple[str, str, float, str]] = []  # (run, side, dur, cancel_why)

    for rid in sorted(manifests):
        p = manifests[rid].get("params", {})
        cooldown_s = float(p.get("min_requote_ms") or 0.0) / 1000.0
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        evs = sorted(ev_by_run.get(rid, []), key=lambda r: r["t"])

        # Track contiguous 'no quote' episodes
        ep_start = None
        ep_rows = []
        episodes = []
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            if a.get("key") == "no quote":
                if ep_start is None:
                    ep_start = a["t"]
                ep_rows.append((a, dt))
            else:
                if ep_rows:
                    episodes.append((ep_start, a["t"], ep_rows))
                    ep_start = None
                    ep_rows = []
        if ep_rows:
            episodes.append((ep_start, drows[-1]["t"], ep_rows))

        for t0, t1, rows in episodes:
            dur = sum(dt for _, dt in rows)
            # Find events in [t0 - 2.0, t1 + 0.5]
            near_evs = [e for e in evs if t0 - 2.0 <= e["t"] <= t1 + 0.5]
            ev_kinds = Counter(e.get("kind") for e in near_evs)
            cancels_before = [e for e in near_evs if e.get("kind") == "canceled" and e["t"] <= t0 + 0.2]
            places_before = [e for e in near_evs if e.get("kind") == "placed" and e["t"] <= t0 + 0.2]
            postonly_near = [e for e in near_evs if e.get("kind") == "postonly_reject"]
            rejected_near = [e for e in near_evs if e.get("kind") == "rejected"]
            guard_near = [e for e in near_evs if e.get("kind") == "guard_blocked"]
            skipped_near = [e for e in near_evs if e.get("kind") == "order_skipped"]
            recon_near = [e for e in near_evs if e.get("kind") in ("cancel_failed", "cancel_unknown", "reconcile_failed", "unknown_create")]

            # Classify
            first_row = rows[0][0]
            wants = first_row.get("wants") or []
            if not wants:
                cat = "empty_wants"
            elif postonly_near or rejected_near or guard_near or skipped_near:
                cat = (
                    f"order_refused(po={len(postonly_near)},rej={len(rejected_near)},"
                    f"guard={len(guard_near)},skip={len(skipped_near)})"
                )
            elif recon_near:
                cat = f"cancel_or_recon_issue({','.join(sorted({e['kind'] for e in recon_near}))})"
            else:
                # Check if ALL wanted sides had a recent place within cooldown_s
                last_p = {}
                for e in evs:
                    if e["t"] <= t0 + 0.05 and e.get("kind") == "placed":
                        last_p[e.get("side")] = e["t"]
                ages = {w[0]: (t0 - last_p[w[0]]) if w[0] in last_p else None for w in wants}
                if all(ag is not None and ag < cooldown_s for ag in ages.values()):
                    c_whys = "+".join(sorted({str(c.get("why")) for c in cancels_before[-2:]}))
                    cat = f"cooldown_only(cancel={c_whys})"
                    cd_gap_durations.append((rid, str(list(ages.keys())), dur, c_whys))
                elif any(ag is not None and ag < cooldown_s for ag in ages.values()):
                    c_whys = "+".join(sorted({str(c.get("why")) for c in cancels_before[-2:]}))
                    cat = f"partial_cooldown_plus_other(cancel={c_whys})"
                else:
                    # Check if a fill just happened right before t0!
                    fills_before = [e for e in near_evs if e.get("kind") == "fill" and e["t"] <= t0 + 0.1]
                    if cancels_before:
                        c_whys = "+".join(sorted({str(c.get("why")) for c in cancels_before[-2:]}))
                        cat = f"post_cancel_not_cooldown(cancel={c_whys},dur={dur:.1f}s)"
                    elif fills_before:
                        cat = "post_fill_gap"
                    else:
                        cat = f"other(evs={dict(ev_kinds)})"
            nq_cat[cat] += dur
            if len(nq_examples[cat]) < 2:
                nq_examples[cat].append({
                    "run": rid, "t0": round(t0, 3), "dur": round(dur, 2),
                    "wants": wants, "own": first_row.get("own"),
                    "near_evs": [(round(e["t"] - t0, 3), e.get("kind"), e.get("side"), e.get("why")) for e in near_evs[:10]],
                })

    print(f"Total 'no quote' time: {sum(nq_cat.values()):.1f} s")
    for k, v in nq_cat.most_common():
        print(f"  {k:65s}: {v:6.1f} s")
    print("\nSample 'no quote' episodes for top categories:")
    for k, _ in nq_cat.most_common(8):
        print(f"  [{k}]: {nq_examples[k][0]}")

    print("\n=== 2. COALESCED K1 / FEED HEALTHY / STALE BOOK TIME ===")
    k1_totals: Counter = Counter()
    k1_per_run: dict[str, Counter] = defaultdict(Counter)
    for rid in sorted(manifests):
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            k = a.get("key") or ""
            if k.startswith("feed healthy"):
                k1_totals["k1_feed_healthy_reset_wait"] += dt
                k1_per_run[rid]["feed_healthy"] += dt
            elif k.startswith("venue book") or k == "no venue book" or "spot" in k and "stale" in k or "index" in k and "stale" in k:
                k1_totals[f"k1_stale:{k.split()[0]}_{k.split()[1] if len(k.split())>1 else ''}"] += dt
                k1_per_run[rid]["stale"] += dt
            elif k.startswith("halt:k1"):
                k1_totals[k] += dt
                k1_per_run[rid]["halt_k1"] += dt
    for k, v in k1_totals.most_common():
        print(f"  {k:40s}: {v:6.1f} s")
    for rid, c in sorted(k1_per_run.items()):
        print(f"  {rid}: {dict(c)}")

    print("\n=== 3. WARMING UP BREAKDOWN PER RUN ===")
    for rid in sorted(manifests):
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        if not drows:
            continue
        t_start = drows[0]["t"]
        wu_init = 0.0
        wu_later = 0.0
        wu_reasons = Counter()
        for a, b in zip(drows, drows[1:], strict=False):
            if a.get("key") == "warming up":
                dt = min(b["t"] - a["t"], 5.0)
                if a["t"] - t_start < 60.0:
                    wu_init += dt
                else:
                    wu_later += dt
                wu_reasons[str(a.get("reason")).split("(")[0].strip()] += dt
        if wu_init + wu_later > 0:
            print(f"  {rid}: init={wu_init:.1f}s later={wu_later:.1f}s | {dict(wu_reasons)}")

    print("\n=== 4. K3_NOWCAST & S_E DIAGNOSTICS ===")
    for rid in sorted(manifests):
        evs = ev_by_run.get(rid, [])
        k3_trips = [e for e in evs if e.get("kind") == "kill_switch" and e.get("switch") == "k3_nowcast" and e.get("state") == "tripped"]
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        k3_s = sum(min(b["t"] - a["t"], 5.0) for a, b in zip(drows, drows[1:], strict=False) if a.get("key") == "halt:k3_nowcast")
        nc_off_s = sum(min(b["t"] - a["t"], 5.0) for a, b in zip(drows, drows[1:], strict=False) if a.get("key") == "nowcast off near 50c, last 120 s")
        se_vals = [r["s_e_bp"] for r in drows if r.get("s_e_bp") is not None]
        if k3_trips or k3_s or nc_off_s:
            vals = [e.get("reason") for e in k3_trips]
            print(f"  {rid}: k3_trips={len(k3_trips)} ({k3_s:.1f}s), nowcast_off_near50={nc_off_s:.1f}s, s_e_med={sorted(se_vals)[len(se_vals)//2] if se_vals else None:.3f}")
            for v in vals[:5]:
                print(f"      trip: {v}")


if __name__ == "__main__":
    main()
