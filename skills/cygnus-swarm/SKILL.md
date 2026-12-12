---
name: cygnus-swarm
description: >-
  Coordinate parallel local Claude Code and Codex worktrees through Cygnus.
  Use for parallel implementation, cross-model review, and competing solutions.
---

# Cygnus Swarm

Always dispatch workers through local CLI subscriptions with `cygnus_dispatch`. Local Claude Code and Codex runs consume zero Antigravity AGY 3P generation quota. Launch Antigravity-hosted subagents only when the user explicitly requests them.

Use the Cygnus server prefix exposed by Antigravity. With `call_mcp_tool`, pass the exposed server name (`cygnus_cygnus` or `cygnus`) and the unprefixed tool name.

## Plan the worktrees

1. Call `cygnus_accounts` to check both local subscriptions. For each connected plan, take the lower remaining percentage across the 5h and 7d windows. Prioritize the plan with more headroom when assigning additional tasks. Use `provider: "auto"` without a model hint to let Cygnus make that choice.
2. For a two-provider swarm, launch both `cygnus_dispatch` calls in parallel with distinct task IDs and `use_worktree: true` in both calls.

| Track | Arguments | Typical assignment |
| --- | --- | --- |
| Local Claude Code | `provider: "claude_code"`, `model: "fable"`, `reasoning_effort: "high"`, `use_worktree: true` | UI, frontend, or design. Use `model: "opus"` for other work that calls for Opus. |
| Local Codex | `provider: "codex"`, `use_worktree: true` | General implementation or cross-review. Choose model and effort using the local Codex model list when setting overrides. |

3. Give each worker a self-contained spec following `cygnus-orchestrator`. Define its file scope and verification commands. Instruct implementation workers to commit verified changes onto their managed `cygnus/<task_id>` branches before finishing.
4. Share the task IDs, worktree branches, and assignments. To open Cygnus Studio for these local runs, call `cygnus_monitor(view="swarm")`. The Swarm tab visualizes both local Claude Code and Codex worktree swarms, scoped to the current session, and native Antigravity swarms. Then yield for automatic wakeup. Avoid polling while the workers run.

## Review and integrate

- For a parallel split, review each branch independently and run the combined verification after integrating them.
- For cross-review, give the reviewer the implementation branch and the behaviors to verify. For competing implementations, give both workers the same acceptance criteria and compare their diffs and test results.
- Route follow-up fixes through `cygnus_resume` with the existing task ID. The task keeps its runner and worktree unless the runner is explicitly overridden.
- After accepting and integrating a branch, call `cygnus_cleanup_worktree` and use `cygnus_feedback` to record the outcome.

## When the user requests Antigravity-hosted workers

Follow the native swarm skill for board conventions. Keep local workers on `cygnus_dispatch` with `use_worktree: true`. The coordinator launches local tasks directly and can reference their task IDs on the native board. Open `cygnus_monitor(view="swarm")` for that board.
