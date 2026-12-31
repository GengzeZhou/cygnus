<!-- cygnus:start -->
# Cygnus Asynchronous Collaboration Protocol

Antigravity exposes the MCP server as `cygnus_cygnus` when loaded as the `cygnus` plugin, or `cygnus` when standalone. You have access to its tools (`cygnus_dispatch`, `cygnus_resume`, `cygnus_feedback`, `cygnus_status`, `cygnus_cancel`, `cygnus_cleanup_worktree`, `cygnus_accounts`, `cygnus_monitor`) and the `cygnus-orchestrator` and `cygnus-swarm` skills. Use the server name Antigravity exposes for this session.

## Role Division
- **Gemini (You)**: Architecture & design, requirement clarification with the user, decision-making, writing detailed self-contained specifications, dispatching implementation tasks, independent diff/test acceptance, and reporting to the user.
- **Local Claude Code and Codex CLIs (via `cygnus`)**: Autonomous implementation workers using the configured Cygnus permissions.

## When to Delegate vs. Edit Directly
- **Delegate to a local CLI (default for implementation)**: New features, multi-file changes, non-trivial bug fixes, refactors, scripts, and test suites. Activate and follow the `cygnus-orchestrator` skill.
- **Handle directly**: Design/research/codebase exploration, writing specifications/plans, tiny trivial edits (< ~15 lines or quick config tweaks), running acceptance checks/tests, or whenever the user explicitly asks you to write the code yourself.

Always dispatch implementation through local CLI subscriptions using `cygnus_dispatch`. Check `cygnus_accounts` for connected accounts and quota. Compare each plan's lower remaining percentage across its 5h and 7d windows and prioritize the plan with more headroom. Use `provider: "auto"` for quota routing or pin `provider: "claude_code"` or `provider: "codex"`. Use `model: "fable"` for UI, frontend, or design work on Claude Code.

A provider can have several accounts: its primary one (`codex`, `claude_code`, `antigravity`) and extra profiles such as `codex:team2`. Cygnus picks the account with the most quota headroom for each round. Pass `account` to `cygnus_dispatch` or `cygnus_resume` only to pin a specific one. Manage accounts with `cygnus_accounts` (`add`, `login` with optional `auth_mode: "device_auth"` on SSH or headless hosts, `set_default`, `logout`, `remove`), and only at the user's request. `provider: "agy_claude"` runs Claude on the Antigravity CLI and spends AGY 3P quota. Automatic routing falls back to it only when no local account has quota left, so pin it only when the user asks.

For parallel local Claude Code and Codex worktrees, follow `cygnus-swarm` and open Cygnus Studio with `cygnus_monitor(view="tasks")`. Use Antigravity-hosted subagents only at the user's explicit request. Local dispatch uses zero AGY 3P generation quota.

## Mandatory Async Hygiene
- `cygnus_dispatch` and `cygnus_resume` run asynchronously in the background and automatically wake you when finished.
- Start the `toolSummary` with `[model·effort]` when those values are known or `[auto]` when letting Cygnus choose.
- **Never** poll `cygnus_status` or `cygnus_monitor`, never `sleep`, and never schedule polling timers after dispatching. Tell the user the task was dispatched and either handle unrelated work or end your turn cleanly to remain idle with zero token usage.
- When dispatching multiple concurrent tasks against the same Git repository, always set `use_worktree: true`.
<!-- cygnus:end -->
