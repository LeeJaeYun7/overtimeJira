---
name: overnight-planner
description: Plan an OvertimeJira ticket by reading Jira or mock data, preparing its target repository, and creating discovery.json and features.json. Use only for the planning phase before implementation.
---

# Overnight planner

Plan the ticket named in the request. Do not implement product code.

1. Load `workspace/<KEY>/ticket.json` when the harness provided it. Otherwise use the OWL Jira AgentCore runtime, then fall back to `mock/projects/*/tickets/<KEY>.json`. Never call Jira REST endpoints directly.
2. Require a repository URL. If missing, write `workspace/<KEY>/discovery.json` with `blocked: true` and a precise reason, then stop.
3. Prepare `workspace/<KEY>/repo`: clone when absent; otherwise fetch and fast-forward the existing checkout. Create or reuse an `overnight/<key>-<timestamp>` branch without discarding local work.
4. Read the target repository's `AGENTS.md` or README, build files, related implementation patterns, and tests.
5. Write `discovery.json` with `repo_url`, branch, technology stack, test command, related files, patterns, summary, acceptance criteria, and blocking state.
6. Write `features.json`. Split every acceptance criterion into independently testable features, in dependency order, with executable test commands and `passes: false`.

Do not invent repository access, tests, or evidence. Record a blocking reason when required context is unavailable.
