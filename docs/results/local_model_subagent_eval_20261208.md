# Local subagent vs direct reads: first comparison (2026-12-08)

Model: `unsloth/Qwen4-35B-A3B-GGUF:UD-Q2_K_XL` on llama-server (`-np 1`, 32k context), driven by `.agents/scripts/llama_subagent.py`.
Harness: `.agents/eval/run_compare.py` over `.agents/eval/tasks.json` (8 tasks, answer key read from the code on 2026-12-08).
Raw runs: `reports/local_model_eval/run_20261208-143914.json` (t1 to t8, step cap 10) and `run_20261208-144012.json` (t7 rerun, step cap 16).

## Result

All 8 answers match the key when checked by hand. The two claims spot-checked against the file (t6 quote, t7 `risk.py` logic) were correct; t7 cites `risk.py` lines about one or two off. t7 failed at the 10-step cap and passed at 16. Quality on this set is good, but 8 small questions is not enough to show it holds on real audits.

| task | kind | steps | tool calls | local prompt tokens | local completion tokens | wall s | cited code Claude must read to verify (bytes) |
|---|---|---|---|---|---|---|---|
| t1 UNKNOWN_STATUS | locate | 3 | 3 | 2,763 | 469 | 21 | 43 |
| t2 create 500 outcome | trace | 4 | 4 | 14,440 | 1,204 | 32 | 778 |
| t3 missing function (trap) | negative | 4 | 5 | 10,468 | 1,174 | 26 | 614 |
| t4 dead-man config | config | 3 | 2 | 13,448 | 333 | 16 | 33 |
| t5 cancel ack | trace | 5 | 7 | 18,999 | 1,364 | 34 | 1,452 |
| t6 paper cancel 404 | trace | 9 | 9 | 38,825 | 1,059 | 26 | 327 |
| t7 K9 latch (16 steps) | trace | 10 | 14 | 70,321 | 1,600 | 40 | 688 |
| t8 count ApiError | count | 3 | 3 | 12,458 | 523 | 18 | 1,539 |
| **total** | | 41 | 47 | 181,722 | 7,726 | 214 | 5,474 |

## What it means for usage

The local model did all of its work on this machine. Claude's share was the answers it returned (about 1 to 2 KB each) and the cited lines Claude has to read to check them, about 5.5 KB across all eight tasks. On targeted questions like these, a direct `grep` plus one read is already small, so delegating saves little Claude context here. The saving should come from broad scans (many files, long logs), where direct reads would run to tens of KB per question. That has not been measured yet; a direct-read baseline for Claude is not in this run.

## Failure modes seen

- Over-exploration: t6 and t7 used 9 and 14 tool calls for questions that need 2 or 3 reads. The model reads and greps widely before answering, and the step cap cuts it off.
- Step cap: at 10 steps t7 returned no answer. The launcher's default of 16 is the right setting for this model.
- Line citations drift by one or two lines (t7), so cited ranges must still be read before acting, as GEMINI.md says.

## Next

- Add broad-scan tasks (for example "list every place that calls `_gone` and what each does") where direct reads would be large, and measure Claude's direct cost against the verification cost.
- Use `--max-steps 16` as the default in the runner (done, in `run_compare.py`).
