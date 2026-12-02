---
name: overnight-runner
description: Implement or resume an OvertimeJira ticket from its discovery, feature, progress, and state files; run tests and record evidence. Use for the coding and final-verification phase.
---

# Overnight runner

Implement or resume the ticket named in the request.

## Resume

Read `PROGRESS.md`, `discovery.json`, `features.json`, the ticket state file, target repository instructions, and recent Git history. When `state/evaluator-result-<KEY>.json` exists, treat every listed issue as required repair feedback before final verification. Run `init.sh` before new work. Repair a broken baseline before selecting another feature.

## Implement

- Select the first dependency-ready feature whose `passes` value is `false` and that has no `blocked` value.
- Implement only that feature and its tests.
- Run its focused test command and the workspace baseline command.
- Retry a failing implementation at most five times. After the fifth failure, set that feature's `blocked` to a concrete reason string, record the blocker in `PROGRESS.md`, and move on. Set `blocked` on every feature whose dependency is blocked, naming that dependency.
- When no selectable feature remains and at least one is blocked, stop: set `phase: "done"` and `final_verify: "fail"` in the loop-state file, listing the blocked features as the failed criteria. Do not run final verification.
- Change only the selected feature's `passes` or `blocked` value; set `passes: true` only after its tests pass.
- Commit verified product changes with a ticket- and feature-specific message. Do not add automated co-author metadata.
- Append test evidence and the next action to `PROGRESS.md`.

Continue with another feature only when context and time safely allow it. A later Codex session must be able to resume from files and Git history alone.

## Final verification

When every feature passes, run the full discovered test command and verify every acceptance criterion against actual source and test evidence. Then update `state/loop-state-<KEY>.json`:

- success: `phase: "done"`, `final_verify: "pass"`, plus available test count and timing evidence;
- failure: `phase: "verification"`, `final_verify: "fail"`, plus specific failed criteria.

Do not create the GitHub PR; the harness performs independent evaluation first.
