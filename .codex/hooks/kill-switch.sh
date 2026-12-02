#!/bin/sh
# Block the next Codex tool call when AGENT_STOP exists at the repository root.

set -eu

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
stop_file="$repo_root/AGENT_STOP"

[ -f "$stop_file" ] || exit 0

printf '%s\n' \
  '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"AGENT_STOP exists at the repository root. Remove it before resuming Codex tools."}}'
