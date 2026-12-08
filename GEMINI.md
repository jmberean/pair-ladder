# GEMINI.md

Workspace instructions for Antigravity (`agy`) in `pair-ladder`.

## Repository Rules & Plan Status

- Treat `CLAUDE.md` and `docs/plan_v2.md` as the source of truth for commands, architecture, risk limits, and design constraints.
- Keep `docs/plan_v2.md` ("Status at a glance" + `Updated` date) current whenever tracked modules change, and run `touch .claude/plan_status.reviewed` after reviewing (enforced by `.claude/hooks/plan_status_check.sh`).
- Standard dev commands: `uv run pytest`, `uv run ruff check .`.
- Do not modify files outside the workspace without explicit permission, and keep all Polymarket US trading/guard/keychain rules in `CLAUDE.md` intact.

---

## Local `llama-server` Subagent

Antigravity's built-in `invoke_subagent` tool only selects hosted tiers (`inherit`, `flash_lite`, `flash`, `pro`) and cannot target a local endpoint mid-session. Instead, delegate bounded read-only subagent tasks to a local `llama-server` (`http://127.0.0.1:8080/v1`, e.g. `unsloth/Qwen4-35B-A3B-GGUF:UD-Q2_K_XL`) using `.agents/scripts/llama_subagent.py`.

### Prerequisites & Sandbox Behavior

- Expected server command (32k context, single slot):
  ```sh
  llama-server -hf unsloth/Qwen4-35B-A3B-GGUF:UD-Q2_K_XL \
    --no-mmproj --port 8080 -c 32768 -ngl 99 -fa on -ctk q8_0 -ctv q8_0 -np 1 \
    --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.01 --presence-penalty 1.5
  ```
- **Terminal sandbox note**: standard sandbox blocks loopback TCP to `127.0.0.1:8080` (`httpx.ConnectError: [Errno 1] Operation not permitted`). Try commands sandboxed first if unsure; once blocked, re-run the `llama_subagent.py` call with `BypassSandbox: true` (keeping `toolSummary` identical).
- OpenAI-compatible endpoints exposed by `llama-server`:
  - `GET http://127.0.0.1:8080/v1/models`
  - `POST http://127.0.0.1:8080/v1/chat/completions` (supports `tools`; responses may populate `message.reasoning_content` alongside `message.content`)

### How to Call the Local Subagent

Run a single task via `.agents/scripts/llama_subagent.py` (auto-detects the served model ID and provides read-only workspace-jailed `list_files`, `read_file`, and `grep_text` tools):

```sh
uv run python .agents/scripts/llama_subagent.py \
  --task "Inspect risk/anchor.py and strategy/live/app.py for fail-closed handling of corrupted anchor files. Cite exact files and line numbers."
```

Useful flags:
- `--task -`: read a longer multi-line prompt from stdin.
- `--max-steps 16` / `--max-tokens 4096`: bound tool iterations and reasoning/output length (reasoning models need headroom in `max_tokens` for `reasoning_content` + final answer).
- `--show-reasoning`: print `reasoning_content` before the final answer.
- `--json`: emit a machine-readable JSON result (`model`, `steps`, `elapsed_s`, `content`).
- `--url http://127.0.0.1:8080/v1`: override the server URL if running on another port.

### How to Use It in Our Workflow

1. **Serialize requests (`-np 1`)**: `llama-server` runs one active slot (`-np 1`) with `n_ctx = 32768`. Send **one** `:8080` task at a time rather than fanning out concurrent requests to it. You can run a local `:8080` read/review task in parallel with `uv run pytest`, `uv run ruff check`, or hosted `invoke_subagent` calls.
2. **Good tasks to offload to `:8080`**:
   - **Targeted code reviews & fail-closed audits**: checking error propagation, cleanup paths, or invariant enforcement across 1–3 files.
   - **Log / capture / failure triage**: summarizing long audit reports, test failures, or `data/` JSONL samples within ~20k tokens.
   - **Pre-edit reconnaissance or edge-case enumeration**: finding call sites, summarizing interfaces, or proposing fault-drill cases against `docs/results/pre_pilot_audit.md`.
3. **Keep on the primary agent (or hosted subagents)**:
   - Making and verifying code edits, running `pytest` / `ruff`, and multi-worker parallel code changes (`run_workflow` / `invoke_subagent`).
   - Tasks requiring >25k tokens of simultaneous context (keep prompts focused and read slices bounded; `llama_subagent.py` caps each `read_file` at 250 lines).
4. **Mandatory verification rule**:
   - Never rely blindly on a local model's claims—especially negative claims ("missing cleanup" or "never called") when it stopped reading partway through a function (e.g., before a `finally:` block). Always read cited line ranges directly before editing code or reporting behavior as fact.
