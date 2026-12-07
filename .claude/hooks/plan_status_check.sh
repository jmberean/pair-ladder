#!/bin/bash
# Stop hook: keep the "Status at a glance" table in docs/plan_v2.md live (CLAUDE.md).
# If project files changed since the table was last reviewed, block the stop once and ask
# Claude to review it. Reviewed = docs/plan_v2.md edited, or .claude/plan_status.reviewed
# touched, after the change. data/ is never checked: the recorders write there constantly.
cd "${CLAUDE_PROJECT_DIR:-$(dirname "$0")/../..}" || exit 0
input=$(cat)
[ "$(printf '%s' "$input" | /usr/bin/jq -r '.stop_hook_active // false' 2>/dev/null)" = "true" ] && exit 0

stamp=.claude/plan_status.reviewed
ref=docs/plan_v2.md
[ -f "$stamp" ] && [ "$stamp" -nt "$ref" ] && ref=$stamp

changed=$(find docs/results docs/mvp_live_us.md config cli.py \
  census model recorder venues risk strategy index analytics ledger metadata backtest \
  -type f \( -name '*.py' -o -name '*.md' -o -name '*.toml' \) -newer "$ref" \
  -not -path '*/__pycache__/*' 2>/dev/null | head -15 | tr '\n' ' ')
[ -z "$changed" ] && exit 0

reason="Files changed since the plan's status table was last reviewed: ${changed}. Check \"Status at a glance\" and the Contents marks in docs/plan_v2.md and update any row whose state changed, with the Updated date. Then run: touch .claude/plan_status.reviewed"
/usr/bin/jq -n --arg r "$reason" '{decision: "block", reason: $r}'
