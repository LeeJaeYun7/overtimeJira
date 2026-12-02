# Codex hooks

This project uses one deterministic safety hook:

- `PreToolUse` runs `kill-switch.sh` before each tool call.
- If `AGENT_STOP` exists at the repository root, the hook denies the call.
- Remove `AGENT_STOP` to allow tool calls again.

Example:

```bash
touch AGENT_STOP     # stop subsequent Codex tool calls
rm AGENT_STOP        # resume
```

Codex project hooks execute outside the normal tool sandbox and require trust in the Codex Hooks settings. Review changes to `hooks.json` and hook scripts before approving them.

Automatic commit and file-based steering hooks are intentionally not configured. Commits should remain explicit and steering should be sent through the active Codex conversation.
