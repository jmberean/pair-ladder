# Brainstorm room v3 (Dec 9)

Why: in two days, about 20 rooms (~1,500 model calls) gave real help (the model-weight A/B, a
pre-registered kill rule, controls that overturned the "feeds lag 250 ms" result, vets that caught
false premises), but rooms re-proposed tested ideas, couldn't run tests (each converge waited on
the lead), and cost ~90 calls per creative chat. The day's biggest gain (the window lock) came
from the lead, not a room.

What changed (`reports/brainstorm_room_20261208/`, `scripts/room_bench.py`):

1. Knowledge that can't go stale (`room_knowledge.py`): memory additions are merged automatically
   when a room closes (11 rooms' additions had never been merged); a registry of every idea any
   room proposed, with its verdict (54 at the start), is in every prompt; today's lessons from
   notes.md and the live KPI totals come first and override older memory.
2. The room tests its own ideas (`scripts/room_bench.py`): an idea is a set of knob overrides on
   the live posture, from a generated catalogue of the knobs the sim honours. Risk limits, kill
   switches, fees and staleness rules are refused. Explore Dec 7, confirm Dec 8 and every later day
   with Time & Sales, paired by window. The pre-registered rule lives in the bench, not the room:
   mean diff >= 0, win share >= base, a material change (+0.3c or +2 points), and on confirm a
   bootstrap lower bound > -1c. Checked against the earlier sweeps (old live on Dec 7: 52% vs 59%,
   -0.6c, as before).
3. A follow-up round: what passes explore gets neighbours and combinations, benched again.
4. Ideas that need new sim code go to `LEAD_QUEUE.md` (a Builder seat writes the exact change);
   the room doesn't wait for them.
5. `HANDOFF.md` is written from the bench's numbers, not by a model: only variants that passed
   explore and confirm, as `[live]` diffs, flagged on whether their mean is above 0. Nothing is
   applied to live by the room.
6. Cost: a hard call budget (default 14), no 90-call chat, and the room stops if nothing new
   survives the registry check. Decision mode (`--question`, `--evidence`) skips the idea stage.
7. Viewer (same URL, http://127.0.0.1:8790/): Bench and Hand-off tabs.

First run, `brainstorm_room_meanpos_20261209` (mean > 0 without losing win share): 10 calls,
8 minutes. 5 candidates, 4 variants benched by the room, 2 code requests queued. The run exposed
three flaws, fixed the same hour: a no-op (`h_min` 0.02, +0.02c) passed and reached the hand-off
(now a materiality bar); the refinement round wrote its spec in another JSON shape and was skipped
(the bench now accepts the shapes models write); the hand-off didn't say whether the mean was above
0 (now flagged). The lead built queued idea C4 (`lock_mark`) in the sim and benched it: dead
(-0.4c on Dec 7). Net: no adoption yet, but the loop from idea to tested verdict took ~1 hour with
no waiting.
