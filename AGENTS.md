# OvertimeJira agent guide

This repository runs long Jira implementation tasks through OpenAI Codex.

## Source of truth

- `workspace/<KEY>/discovery.json`: repository and test discovery
- `workspace/<KEY>/features.json`: immutable feature plan except for each feature's `passes` value
- `workspace/<KEY>/PROGRESS.md`: human-readable session history
- `state/loop-state-<KEY>.json`: machine-readable completion state

Do not claim completion from prose alone. A ticket passes only when its required tests pass and `final_verify` is written as `pass` with supporting evidence.

## Workflow skills

- `$overnight-planner`: inspect the Jira ticket and target repository, then create discovery and feature plans.
- `$overnight-initializer`: prepare the test entrypoint, progress file, and loop state.
- `$overnight-runner`: implement pending features, test them, and update state.
- `$overnight-evaluator`: independently review completed work without modifying it.

Use the skill explicitly named by the harness prompt. Do not combine planning, implementation, and independent evaluation into one role.

## Safety and state

- `AGENT_STOP` is an emergency stop checked by the Codex `PreToolUse` hook.
- Access live Jira only through the deployed OWL Jira AgentCore runtime. Never call Jira REST endpoints directly or request a user's Jira password.
- Treat `workspace/<KEY>/ticket.json` as the immutable snapshot for the active run; use OWL Jira only when the snapshot is missing or explicitly needs refresh.
- Never commit secrets, `.env` files, virtual environments, or generated caches.
- Keep changes scoped to the selected Jira ticket and its target repository.
- Preserve completed features when resuming. Retry only incomplete or failed work.
- Do not create or merge a PR unless the final verification and independent evaluation both pass.

## Local verification

```bash
python -m pytest -q
sh -n run.sh schedule.sh scripts/run-loop.sh
```

Some WebSocket tests require local port binding and may need to run outside a restricted sandbox.
