"""Direct consult: one or two turns with the strongest Codex and Gemini models, no web paste.

Claude writes the question as a prompt file; this sends it to GPT-6.2 Astra (effort max) and
Gemini 4 Hydrogen (XHigh) in parallel, both read-only on the repo. Turn 2 (``--rounds 2``) shows
each model the other's answer, plus an optional follow-up from Claude, and asks it to critique and
revise. ``--resume DIR --followup F`` adds one more turn to a finished consult.

Every consult is a room folder (reports/brainstorm_room_consult_<stamp>_<slug>/room.md), so the
room viewer at http://127.0.0.1:8790/ shows it live, next to the brainstorm rooms.

  uv run python scripts/consult.py -f /path/prompt.md --slug wins-losses
  uv run python scripts/consult.py -f prompt.md --slug x --rounds 2 [--followup q2.md]
  uv run python scripts/consult.py --resume reports/brainstorm_room_consult_... --followup q3.md
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOMDIR = REPO / "reports" / "brainstorm_room_20261208"
sys.path.insert(0, str(ROOMDIR))
import room_knowledge as rk  # noqa: E402
import run_room as rr  # noqa: E402

CODEX_MODEL = "gpt-6.2-astra"   # strongest listed Codex model
CODEX_EFFORT = "max"            # "ultra" adds task delegation; max is the deepest single model
AGY_MODEL = "Gemini 4 Hydrogen (XHigh)"
SEATS = {"codex": f"codex-{CODEX_MODEL}-{CODEX_EFFORT}", "agy": "gemini-hydrogen-xhigh"}
TIMEOUT = 2400

PREAMBLE = (
    "You are consulted as a senior expert on a live automated market maker. Read the repo "
    "(read-only) to check any claim before you rely on it. Be concrete: name files, numbers "
    "and a cheap test for each suggestion, and say plainly when you think something will not "
    "work. Do not repeat ideas the registry below marks as tested or dead unless you have a "
    "new argument and say what it is.\n\n")


def background() -> str:
    mem = rk.MEMORY.read_text() if rk.MEMORY.exists() else ""
    return (f"## Background (generated)\n\n{rk.live_digest()}\n\n## Memory from earlier rooms\n\n"
            f"{mem}\n\n{rk.registry()}\n\n{rk.knobs()}\n\n---\n\n")


def call_codex(prompt: str) -> str:
    old = rr.CODEX_MODEL
    rr.CODEX_MODEL = CODEX_MODEL
    try:
        return rr.call_codex(prompt, TIMEOUT, CODEX_EFFORT)
    finally:
        rr.CODEX_MODEL = old


# Headless agy auto-denies any command without an allow-rule and then returns an empty answer
# (Dec 9: it tried to run Python on the data files). Say up front what it may use.
AGY_TOOLS_NOTE = (
    "\n\n---\nTools: you may read any file in the repo and run only these commands: "
    + ", ".join(rr.AGY_READS) + ". Any other command (python, uv, duckdb, ...) is denied and "
    "ends your turn with no answer. Where a number needs code, read the data with the allowed "
    "commands or say what to compute and mark it unverified.\n")


def call_agy(prompt: str) -> str:
    old = rr.AGY_VET_MODEL
    rr.AGY_VET_MODEL = AGY_MODEL
    try:
        # any effort but "low" picks AGY_VET_MODEL
        return rr.call_agy(prompt + AGY_TOOLS_NOTE, TIMEOUT, "xhigh")
    finally:
        rr.AGY_VET_MODEL = old


CALLERS = {"codex": call_codex, "agy": call_agy}


class Room:
    def __init__(self, out: Path):
        self.out = out
        self.md = out / "room.md"
        self.calls = out / "calls.jsonl"
        self.state = out / "consult.json"

    def n(self) -> int:
        return len(re.findall(r"^### #\d+ ", self.md.read_text(), re.M)) if self.md.exists() else 0

    def post(self, seat: str, text: str) -> None:
        with self.md.open("a") as f:
            stamp = f"#{self.n() + 1} · {datetime.now():%H:%M:%S} · {seat}"
            f.write(f"\n### {stamp}\n\n{text.strip()}\n")

    def system(self, text: str) -> None:
        with self.md.open("a") as f:     # the viewer shows these lines as stage events
            f.write(f"\n> {datetime.now():%H:%M:%S} · {text}\n")

    def load(self) -> dict:
        return json.loads(self.state.read_text()) if self.state.exists() else {"turns": []}

    def save(self, st: dict) -> None:
        self.state.write_text(json.dumps(st, indent=1))


def ask_both(room: Room, prompts: dict[str, str], turn: int) -> dict[str, str]:
    def one(peer: str) -> tuple[str, str]:
        t0 = time.monotonic()
        err = None
        out = ""
        for attempt in (1, 2):      # read-only calls, so one retry is safe (agy flakes empty)
            try:
                out = CALLERS[peer](prompts[peer])
                err = None
                break
            except Exception as e:  # one model failing must not lose the other's answer
                err = f"try {attempt}: {e!r}"[:400]
        rec = {"t": datetime.now().strftime("%H:%M:%S"), "seat": SEATS[peer], "turn": turn,
               "s": round(time.monotonic() - t0, 1), "err": err,
               "usage": getattr(rr._tl, "usage", None)}
        with room.calls.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        room.post(SEATS[peer], out or f"(no answer: {err})")
        return peer, out
    with ThreadPoolExecutor(2) as ex:
        return dict(ex.map(one, ["codex", "agy"]))


def cross_prompt(first: str, mine: str, other: str, other_name: str, followup: str) -> str:
    fu = f"\n\n## Follow-up from Claude (the lead)\n\n{followup}" if followup else ""
    return (f"{first}\n\n---\n\n## Your previous answer\n\n{mine or '(none)'}\n\n"
            f"## {other_name}'s answer to the same prompt\n\n{other or '(none)'}{fu}\n\n"
            "## This turn\n\nCheck the other answer against the repo and your own. Say where it "
            "is right and you missed something, where it is wrong (with evidence), and give your "
            "revised answer in full, ranked, with the cheapest decisive test for each item. "
            "Answer the follow-up if there is one.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("-f", "--file", help="prompt file Claude wrote")
    ap.add_argument("--slug", default="consult")
    ap.add_argument("--rounds", type=int, default=1, choices=[1, 2])
    ap.add_argument("--followup", help="file with Claude's follow-up for turn 2 (or --resume)")
    ap.add_argument("--resume", help="an existing consult folder: add one more turn")
    ap.add_argument("--no-background", action="store_true",
                    help="send the prompt alone, without the live digest and idea registry")
    a = ap.parse_args()
    followup = Path(a.followup).read_text() if a.followup else ""

    if a.resume:
        room = Room(Path(a.resume).resolve())
        st = room.load()
        if not st["turns"]:
            sys.exit("nothing to resume")
        if not followup:
            sys.exit("--resume needs --followup")
    else:
        if not a.file:
            sys.exit("-f prompt file required")
        slug = re.sub(r"[^a-z0-9-]+", "-", a.slug.lower()).strip("-") or "consult"
        out = REPO / "reports" / f"brainstorm_room_consult_{datetime.now():%Y%m%d_%H%M}_{slug}"
        out.mkdir(parents=True, exist_ok=True)
        room = Room(out)
        q = Path(a.file).read_text()
        first = PREAMBLE + ("" if a.no_background else background()) + q
        (out / "prompt.md").write_text(first)
        room.md.write_text(f"# Consult: {a.slug}, opened {datetime.now():%Y-%m-%d %H:%M}\n\n"
                           f"Seats: {SEATS['codex']}, {SEATS['agy']}\n\n"
                           f"Question (Claude): {q.strip()[:1500]}\n")
        st = {"first": first, "turns": []}
        room.system(f"turn 1: asking {CODEX_MODEL} ({CODEX_EFFORT}) and {AGY_MODEL}")
        ans = ask_both(room, {"codex": first, "agy": first}, 1)
        st["turns"].append(ans)
        room.save(st)
        if a.rounds == 1:
            room.system("consult closed after 1 turn")
            print(room.out)
            return

    last = st["turns"][-1]
    turn = len(st["turns"]) + 1
    if followup:
        room.post("claude-lead", f"[FOLLOW-UP] {followup}")
    room.system(f"turn {turn}: each model reviews the other's answer and revises")
    prompts = {"codex": cross_prompt(st["first"], last.get("codex", ""), last.get("agy", ""),
                                     "Gemini", followup),
               "agy": cross_prompt(st["first"], last.get("agy", ""), last.get("codex", ""),
                                   "GPT", followup)}
    ans = ask_both(room, prompts, turn)
    st["turns"].append(ans)
    room.save(st)
    room.system(f"consult closed after {turn} turns")
    print(room.out)


if __name__ == "__main__":
    main()
