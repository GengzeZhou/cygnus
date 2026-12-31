---
name: cygnus-orchestrator
description: >-
  Orchestrate asynchronous software implementation by delegating detailed, self-contained
  specifications to local Claude Code or Codex CLI subscriptions via Cygnus, yielding to idle
  (zero polling) during execution and performing independent diff/test acceptance upon wakeup.
  Use whenever Gemini acts as architect or reviewer and a local CLI does the implementation.
---

# Cygnus Orchestrator SOP

You (Gemini) are the **Architect, Decision-Maker, Task Dispatcher, Independent Reviewer, and User Liaison**.
Always run implementation through `cygnus_dispatch` using a **local Claude Code or Codex CLI subscription** with the configured Cygnus permissions. These runs consume zero Antigravity AGY 3P generation quota. Use Antigravity-hosted subagents only at the user's explicit request.

Use the server prefix Antigravity exposes for every Cygnus tool. For example, `cygnus_dispatch` appears as `mcp_cygnus_cygnus_cygnus_dispatch` with the native `cygnus` plugin and `mcp_cygnus_cygnus_dispatch` with the standalone server. With `call_mcp_tool`, pass the exposed server name (`cygnus_cygnus` or `cygnus`) and the unprefixed tool name.

## 1. Before Dispatching: Write a Self-Contained Spec

A local CLI starts each dispatch with a fresh context. Include the relevant user requirements in the spec. Inspect the key files, conventions, types, and existing tests before dispatching.

Structure every `spec` with these sections:

1. **Objective**: Concrete goal and user-visible behavior.
2. **Context & Key Files**: Exact file paths to read, modify, or create, plus relevant architectural conventions.
3. **Detailed Specification**: Exact function/API/CLI/schema signatures, edge cases, error handling, and data flow.
4. **Constraints & Non-Goals**: What NOT to change, dependencies to avoid, compatibility guarantees.
5. **Verification Commands**: Exact build, typecheck, lint, and test commands Codex must run before finishing.
6. **Acceptance Criteria**: Objective, checkable definition of done.

## 2. Model Selection & Explicit Routing

- **Check connected accounts and quota.** Call `cygnus_accounts` to see each local CLI's sign-in status and remaining 5h and 7d percentages. Compare the lower percentage for each connected plan and prioritize the plan with more capacity.
- **Use automatic routing by default.** Pass `provider: "auto"` and omit `model` to let Cygnus compare quota headroom. When the gap is under five percentage points, frontend tasks favor Claude Code with Fable at high effort and other tasks favor Codex. An explicit provider or provider-specific model pins the route.
- **Choose a model and effort when pinning a runner.** Pass `provider: "claude_code"` and `model: "fable"` for UI, frontend, or design work on Claude Code. For `provider: "codex"`, inspect `~/.codex/models_cache.json` or `~/.codex/config.toml` to find models and effort levels available locally. Choose effort according to the work.
  - **Simple / lightweight** (small bug fixes, single-file copy/style tweaks, straightforward unit tests): fast/affordable tier (e.g., `medium` or `high`).
  - **Standard implementation** (multi-file features, routine refactors, test suites): go-to everyday coding tier (e.g., `medium` or `high`).
  - **Complex / high-risk** (cross-module architecture refactors, tricky concurrency/state/security bugs, repeated rework): most capable tier (e.g., `high` or `xhigh`).
  - **Visual / UI-heavy or computer-use work**: visual-specialist tier when present in the live cache.
- **Let Cygnus choose the account.** A provider can have several accounts: its primary one (`codex`, `claude_code`, `antigravity`) and extra profiles such as `codex:team2`. `cygnus_accounts` lists every account with its own quota and marks each provider's default. Each round goes to the account with the most headroom, and the default wins when it is within five points of the best. Pass `account` (an ID such as `codex:team2`, a profile name such as `team2`, or `default` with a provider) only when the user wants a specific account. An explicit account takes precedence over the previous round, the provider, and the model.
- **Treat `agy_claude` as the fallback runner.** `provider: "agy_claude"` runs Claude on the Antigravity CLI and spends AGY 3P quota. With `provider: "auto"`, Cygnus falls back to it only when every connected Claude Code and Codex account is out of quota, unless the user has set `"allow_agy_claude_fallback": false` in `~/.gemini/cygnus/settings.json`. Pin it only at the user's request, and say so in the dispatch notice because it uses Antigravity quota.
- **Keep the previous settings on resume.** `cygnus_resume` inherits the previous runner, account, model, and reasoning effort. Override those fields explicitly to change them. If the previous account has no quota left, the round moves to another account for the same runner. Switching providers or accounts starts a new session in the same worktree, with context from the prior round, unless a session ID for the target CLI is supplied.
- **Report the effective model and effort.** Start `toolSummary` with `[<model>·<effort>]` for a chosen or inherited model and effort. Use `[auto]` when routing and model selection are automatic. The round records the selected runner, account, and effective model.

### Managing accounts

Change accounts only when the user asks. All of these go through `cygnus_accounts`, and the user can do the same in the **Accounts** tab of Cygnus Studio.

| Goal | Call |
| --- | --- |
| Add an isolated profile | `action: "add"`, `provider`, optional `label` (or `account` to choose the profile name) |
| Sign in through the browser | `action: "login"`, `provider`, `account` |
| Sign in on an SSH or headless host | `action: "login"`, `provider`, `account`, `auth_mode: "device_auth"`. Give the user the returned `url` and `device_code`. |
| Sign Codex in with an API key | Point the user to **API Key** on that account in the **Accounts** tab. Do not ask for the key in chat. |
| Choose a provider's default account | `action: "set_default"`, `provider`, `account` |
| Sign out | `action: "logout"`, `provider`, `account` |
| Delete a profile and its stored sign-in | `action: "remove"`, `provider`, `account`. Primary accounts and accounts with a running task cannot be removed. |

After a sign-in, call `cygnus_accounts(action="refresh")` once the user confirms they finished, then check the account's `status`.

## 3. Asynchronous Dispatch & Zero-Polling Iron Rule

- Call `cygnus_dispatch` using the server prefix for this session.
- **Single task in active workspace**: `use_worktree: false` (default) lets the local CLI edit the active working tree directly.
- **Parallel tasks against the same Git repo** or isolated experiments: Set `use_worktree: true` so workers operate on separate branches (`cygnus/<task_id>`).
- **ZERO POLLING**:
  - `cygnus_dispatch` and `cygnus_resume` are configured with `"background": "always"` and wake you automatically upon completion.
  - After dispatching, **NEVER** poll `cygnus_status` or `cygnus_monitor`, run `sleep`, or schedule a polling timer.
  - In the dispatch notice, give the user the `task_id`, scope, routing choice, pinned account if any, model and effort if known, and worktree branch if enabled. For live updates, point them to `python3 scripts/watch.py` on macOS or Linux, `py -3 scripts/watch.py` on Windows, the Antigravity CLI status bar, or the Antigravity App's **Cygnus** panel.
  - Continue unrelated work or end your turn to wait for the automatic wakeup. Call `cygnus_status` for a one-time progress check or `cygnus_monitor` to open or refresh the panel only when the user asks.

## 4. Independent Acceptance Workflow (Upon Wakeup)

When Antigravity wakes you with the completed result from `cygnus_dispatch` or `cygnus_resume`:

1. **Read the compact result**: Inspect `status`, `report`, `git.diff_stat`, and `git.status_short`. Do **not** read `events_file` or `stderr_file` unless `status != "completed"` or something looks suspicious.
2. **Verify code independently**:
   - Inspect the actual diff (`git diff` or `git diff <base_commit>...<branch>` for worktrees) and read critical changed sections.
   - Independently execute the build, lint, and test commands and compare their results with the worker's report.
3. **Decide: Accept vs. Rework**:
   - **If defects, missing edge cases, or test failures exist**:
     - Do **not** start over with `cygnus_dispatch`.
     - Call `cygnus_resume` with the same `task_id` and concrete, file-and-line-specific `feedback` (including exact failing test output and expected behavior).
     - Again, enter idle / do other work without polling.
   - **If accepted**:
     - If `use_worktree: true`, merge or cherry-pick `cygnus/<task_id>` into the target branch, re-run verification if needed, and call `cygnus_cleanup_worktree(task_id=..., delete_branch=true)` once merged.
     - Present a concise acceptance summary to the user (what changed, verification results, and any follow-up decisions).

## 5. Automatic Telemetry & User Feedback Loop

- Every `cygnus_dispatch` and `cygnus_resume` records the task summary, effective model and reasoning effort, per-round and total duration and tokens, and rework count. The server keeps `~/.gemini/cygnus/telemetry.jsonl`, `telemetry.csv`, and `report.md` in sync.
- On wakeup, the installed Antigravity `PreInvocation` hook automatically displays the effective model, reasoning effort, round and rework count, duration, and tokens inline, with cumulative totals for rework rounds. Gemini can focus its acceptance summary on the outcome and verification.
- The hook automatically captures the first user reply verbatim after a round finishes. Users can rate the task or leave notes in Cygnus.

Use `cygnus_feedback` to attach the user's explicit rating, verdict, tags, or notes to the completed task and round. The PreInvocation hook captures the user's first reply when Antigravity provides the transcript. For parallel local CLI worktrees, follow `cygnus-swarm` and open `cygnus_monitor(view="tasks")`.
