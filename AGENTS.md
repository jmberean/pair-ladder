# Repository Guidelines

## Project Structure

`cli.py` exposes the `pl` command. Venue adapters live in `venues/`, Parquet capture in `recorder/`, the BRTI proxy in `index/`, and fair value in `model/`. Simulation, paper, and live execution share `strategy/live/`. Keep environment parameters in `config/` and generated datasets in `data/`. Consult `CLAUDE.md` for commands and cross-module rules.

## Trading and Research Rules

- Trade only on Polymarket US. Use international data for read-only research. Represent each market as one Up book. Quote post-only at one level at or behind the touch. Reserve taker orders for documented risk exits.
- Preserve the live pilot’s $10 worst-case loss cap. Route every order through the guard, counting resting orders as filled. Reconcile unknown order state before retrying a create or modify. Keep credentials in the macOS Keychain.
- Base inventory exits on risk-adjusted value independently of entry price. Read fees, ticks, delays, and rules from market metadata. Pause the product on a rule change. Verify venue assumptions marked `VERIFY` before relying on them.
- Reproduce settlement from 60 one-second BRTI prints. In replays, use only inputs available at decision time. Validate by window within each rule regime.

## Development and Verification

Use Python 3.12, four-space indentation, `snake_case` functions, and Ruff’s 100-character limit.

- `uv sync --locked` installs pinned dependencies. `uv run ruff check .` checks style and imports.
- Run `uv run pytest tests/unit -q` for routine checks. Set a 30-second timeout in the runner. Use `tests/fault/` for fault drills and `uv run pytest -q` for CI parity. Name tests `test_*.py` and put shared samples in `tests/fixtures/`.

## Project Records and Reviews

Follow the gates in `docs/plan_v2.md`. When tracked state changes, update “Status at a glance,” Contents marks, and the Updated date together. After reviewing status, run `touch .claude/plan_status.reviewed`. Record dated findings and evidence in `notes.md`. After each paper or live run, update its KPI section from the run’s `report.txt`. Use descriptive commit subjects and include rationale, checks, and evidence in PRs.

## Subagents

Do **not** spawn Codex subagents unless explicitly requested in the prompt. Handle file reads, edits, and tests directly in the main thread.

For bounded read-only scans (repository, Parquet, or log analysis), prefer the local model first: `uv run python .agents/scripts/llama_subagent.py --task "..."` (one request at a time on port 8080; see `GEMINI.md` for server setup and flags). Read the cited code, including cleanup paths, before acting on findings.

If subagents are explicitly requested, roles live in `.codex/agents/` (`explorer`, `worker`, `reviewer`).
