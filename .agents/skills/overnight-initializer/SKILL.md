---
name: overnight-initializer
description: Initialize an already planned OvertimeJira workspace by creating init.sh, PROGRESS.md, and loop-state files. Use after overnight-planner and before implementation.
---

# Overnight initializer

Initialize the ticket workspace named in the request. Do not implement product features.

1. Read `workspace/<KEY>/discovery.json` and `features.json`.
2. If discovery is blocked, write `state/loop-state-<KEY>.json` with `final_verify: "blocked"` and the reason, then stop.
3. Create executable `workspace/<KEY>/init.sh`. It must enter `repo/` and run the exact discovered test command.
4. Create `workspace/<KEY>/PROGRESS.md` with the ticket summary, repository, branch, stack, relevant patterns, session history section, current state, and next action.
5. Create `state/loop-state-<KEY>.json` with ticket, repository, branch, `phase: "implementation"`, `final_verify: null`, and `pr_url: null`.
6. Run `init.sh` once.
   - If `init.sh` itself fails to execute (build tool missing, dependency download error, missing runtime, non-zero exit before any test runs), update `state/loop-state-<KEY>.json` with `final_verify: "blocked"` and a precise failure reason, then stop. Do not proceed to runner.
   - If `init.sh` executes but some tests fail, record the failing test names as `baseline_failures` in `state/loop-state-<KEY>.json` and continue. Do not hide pre-existing failures.

Preserve an existing workspace unless the request explicitly asks to rebuild it.
