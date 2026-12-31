<div align="center">

**English** · [简体中文](README.zh-CN.md)

<img alt="Cygnus" src="assets/logo.svg" width="128" height="128">

# Cygnus

*An Antigravity plugin that delegates implementation to your local Claude Code and Codex CLI subscriptions.*

[GitHub](https://github.com/GengzeZhou/cygnus) · [Project site](https://gengzezhou.github.io/cygnus/) · [Quickstart](#quickstart) · [8 MCP Tools](#mcp-tools) · [MIT License](LICENSE)

</div>

Gemini writes the brief and reviews the diff. Cygnus chooses a local worker using the remaining quota on each plan and wakes Gemini when the work is ready. Follow local runs and native Antigravity swarms in the four tabs of **Cygnus Studio** — **Swarm · Tasks · Analytics · Accounts**.

![Cygnus Studio in dark mode with the swarm, agent wall and session message board](docs/assets/studio-swarm-dark.png)

The **Swan Pond** represents agents as swans in a cozy 16-bit pixel-art pond. Select a swan to inspect its session or step through board messages to see who spoke to whom.

![Light-mode Swan Pond with pixel-art swans, grassy banks and lily pads](docs/assets/pond-cozy-light.png)

## Why Cygnus?

- **Make the most of your subscriptions.** Use `provider: "auto"` to route new work according to each local CLI's remaining 5-hour and 7-day allowances. Add more than one account per provider and Cygnus picks the account with the most headroom for each round. Local execution consumes the selected subscription's quota and uses zero Antigravity third-party generation quota.
- **Review independent work.** Give each concurrent worker a Git worktree and branch. Gemini receives a structured report, checks the actual changes, and can send review feedback to the same session.
- **Let Antigravity handle the wait.** Dispatch and resume run in the background. Gemini can end its turn until the result arrives, while Studio and the terminal watcher show progress without model calls.
- **Compare outcomes.** Studio puts tokens, duration, rework and user ratings next to the model and reasoning effort used. Use the record to pick settings for similar tasks.
- **Run locally.** The MCP server uses the Python 3.9+ standard library. Task artifacts, quota readings and feedback are stored on your machine.

## Architecture & lifecycle

```mermaid
flowchart LR
    G["Gemini in Antigravity"] -->|"dispatch spec / resume with feedback"| B["Cygnus MCP server"]
    Q["Connected accounts and 5h / 7d quota"] -->|"new automatic dispatch"| B
    B --> C["Local Claude Code"]
    B --> X["Local Codex CLI"]
    C --> W["Project checkout or managed Git worktree"]
    X --> W
    C -->|"events and report"| B
    X -->|"events and report"| B
    B -->|"background result wakes Gemini"| G
    G -->|"review diff and run tests"| W
    N["Native Antigravity boards and session transcripts"] --> B
    B --> S["Cygnus Studio"]
```

The server exchanges newline-delimited JSON-RPC 2.0 over stdio. Antigravity starts dispatch and resume with `background: "always"` and `timeoutSeconds: -1`. Each round writes events to disk and returns the worker's report, Git status and diff summary, round and cumulative telemetry, and artifact paths.

## What's included

| Path | Purpose |
| --- | --- |
| [plugin.json](plugin.json) · [hooks.json](hooks.json) · [mcp_config.json](mcp_config.json) | Plugin metadata, Antigravity hook registration, and the configuration for all eight MCP tools. |
| [mcp/server.py](mcp/server.py) | Runs local CLI processes, manages Git worktrees and serves Studio snapshots, progress and results. |
| [mcp/claude_runner.py](mcp/claude_runner.py) | Chooses a local runner and adapts Claude Code's print-mode event stream. |
| [mcp/account_onboarding.py](mcp/account_onboarding.py) · [mcp/quota_sources.py](mcp/quota_sources.py) | Discover CLI accounts, launch sign-in and normalize plan usage windows. |
| [mcp/external_sessions.py](mcp/external_sessions.py) · [mcp/swarm_bridge.py](mcp/swarm_bridge.py) | Read local Claude Code and Antigravity sessions, native swarm boards, and links to managed tasks. |
| [mcp/monitor.html](mcp/monitor.html) | Self-contained Studio app at `ui://cygnus/monitor.html`. |
| [mcp/composer_bridge.py](mcp/composer_bridge.py) · [mcp/composer_widget.js](mcp/composer_widget.js) | Connect Cygnus settings and controls to the Antigravity composer. |
| [mcp/cygnus_platform.py](mcp/cygnus_platform.py) | Shared platform support for finding executables, checking process liveness and locking files. |
| [mcp/report.schema.json](mcp/report.schema.json) · [mcp/telemetry.py](mcp/telemetry.py) | The six-field task report and the ledger for per-round usage, feedback and exports. |
| [skills/cygnus-orchestrator/SKILL.md](skills/cygnus-orchestrator/SKILL.md) · [skills/cygnus-swarm/SKILL.md](skills/cygnus-swarm/SKILL.md) | Procedures for dispatch, independent review, and parallel work with local CLI subscriptions. |
| [rules/AGENTS.md](rules/AGENTS.md) · [config/GEMINI.md](config/GEMINI.md) | Role division and async delegation instructions for the plugin and installer. |
| [scripts/install.py](scripts/install.py) · [scripts/install.sh](scripts/install.sh) · [scripts/doctor.py](scripts/doctor.py) | Install the plugin, migrate standalone registrations and check the MCP handshake. |
| [scripts/hook.py](scripts/hook.py) · [scripts/analytics.py](scripts/analytics.py) | Capture first replies, display telemetry on wakeup, and summarize or export the ledger. |
| [scripts/statusline.py](scripts/statusline.py) · [scripts/watch.py](scripts/watch.py) | Optional Antigravity CLI status line and standalone terminal watcher. |
| [tests/](tests/) | Integration and unit tests using Python's standard library. |

<a name="quickstart"></a>

## Quickstart

Install **Python 3.9+**, **Git** and **Antigravity**. Cygnus can open Studio with zero connected accounts. To dispatch work, connect a **Claude Code** or **Codex CLI** subscription. Connect both to use quota-headroom routing across plans.

Clone the project once, then run the installer for your platform.

```sh
git clone https://github.com/GengzeZhou/cygnus.git
cd cygnus
```

### macOS and Linux

```sh
./scripts/install.sh
```

### Windows 11 x64

From PowerShell, use Python's `py` launcher. For Codex, use the native Windows executable. If needed, pass its full path with `--codex-bin 'C:\path\to\codex.exe'`.

```powershell
py -3 scripts/install.py
```

### Connect your first worker

1. Reload Antigravity and find **Cygnus** under **Customizations > Installed**. Open Studio from the side panel or call `cygnus_monitor(view="tasks")`.
2. With zero accounts connected, choose **Set Up Accounts** on the welcome banner. In **Accounts**, follow the CLI installation instructions for your provider, then choose **Sign In in Browser**. Complete the provider's OAuth flow and select **Verify**. Repeat for the other local CLI to enable routing between them. On an SSH or headless host, choose **Device Code** to get a sign-in URL and one-time code instead. To add a second account for a provider, choose **+ Add Account** on that provider's card. See [Multiple accounts per provider](#multiple-accounts-per-provider).
3. Ask Gemini to dispatch a small task in your checkout with `provider: "auto"`. Follow the worker in **Tasks**. On wakeup, Gemini can inspect the diff and run the requested checks.

The installer writes the native plugin to `~/.gemini/config/plugins/cygnus` and backs up shared JSON configuration it updates. With the Codex executable installed, run `python3 scripts/doctor.py` (or `py -3 scripts/doctor.py` on Windows) to verify the installed files, Git, Codex CLI and the MCP handshake.

### Installation options

Add `--install-statusline` to the install command for an Antigravity CLI progress line. For local development, run `python3 scripts/install.py --symlink` to link installed files to the checkout. Use `--gemini-dir PATH` for a custom Gemini directory, `--python PATH` or `--codex-bin PATH` to select executables, `--skip-gemini-md` to leave the global `GEMINI.md` unchanged, and `--dry-run` to preview changes. Pass the same `--gemini-dir` to Doctor if you used a custom directory. Add `--json` for machine-readable diagnostics.

On Windows, use `py -3` in the same commands. Copying is the default. The optional `--symlink` requires Windows Developer Mode or permission to create symlinks. Use `--force-statusline` when you want the installer to replace an existing custom status line.

**Install with the Antigravity CLI.** For a fresh installation with `python3` on `PATH`, run `agy plugin install .` from the checkout. Use the Python installer to select executables, migrate a standalone installation, or enable the CLI status line.

**Uninstall an installer-managed setup.** Run the following command. Add `--purge-state` only when you also intend to remove saved Cygnus state.

```sh
python3 scripts/install.py --uninstall
```

**Migrate a legacy installation.** Run `python3 scripts/install.py --cleanup-legacy`. Add `--dry-run` to preview. The installer imports non-conflicting task and telemetry history from `codex-castor` into `~/.gemini/cygnus`. It copies the quota cache and settings when Cygnus has no copy and removes legacy integration files and config entries. The original state directories and Git worktrees stay in place.

## Live monitoring & analytics

Open Cygnus Studio in Antigravity's side panel or full-page view. Studio updates directly from the MCP server, refreshing every second during live activity and every eight seconds when idle. These updates use zero model tokens.

| Studio tab | What you can do |
| --- | --- |
| **Swarm** | Call `cygnus_monitor(view="swarm")` to open a native Antigravity swarm board. Follow its agents in the 16-bit Swan Pond, switch to **Mentions** to trace messages, or step through posts with the replay controls. Select an agent from the pond or Agent View Wall to inspect its session. Inside a conversation, the tab shows only that session's swarm. Use **Past swarms** to inspect an earlier one and **← Current session** to return. |
| **Tasks** | Browse managed Codex worktrees, local Claude Code sessions, Claude runs on the Antigravity CLI (**AGY Claude**), and Antigravity Claude and Gemini sessions in one catalog. Open a session for its prompt history, activity, model, effort, usage and the account it ran on. Rate a session or cancel a running managed task. |
| **Analytics** | Compare providers, models and reasoning levels by session count, duration, tokens, rework and ratings. Failed tasks remain in history and are excluded from aggregate metrics. |
| **Accounts** | Connect and verify Claude Code, Codex CLI and Antigravity, with one card per provider that lists every account of that CLI. Each account row shows its sign-in state, plan details and its own 5h / 7d quota, so accounts can be compared side by side. Switch the active account with **Use as Default**. Sign in through the browser, with a device code or, for Codex, with an API key. **Sign Out**, or add and remove extra accounts with **+ Add Account** and **Remove**. |

Open **Plan Usage** in the header to compare the **5h / 7d** windows across four quota sources — **Claude Code**, **Codex CLI**, **Antigravity Gemini**, and **Antigravity third-party models (AGY 3P)**. Toggle **Used %** / **Left %** or choose **Refresh** to query the CLIs. Extra accounts get their own rows, and a **Default** tag marks the account a provider prefers. In the header strip, a provider's other accounts collapse to their peak usage. Each source retains its latest reported windows in `quota.json`. Readings older than an hour are marked stale.

For terminal monitoring, run `python3 scripts/watch.py` or `python3 scripts/watch.py --follow TASK_ID` (use `py -3` on Windows). The optional CLI status line shows active tasks below the built-in bar. MCP clients can pass `_meta.progressToken` for live `notifications/progress` or call `logging/setLevel` with `info` or `debug` for log notifications.

### Telemetry & analytics CLI

Use the CLI to compare dispatch results and user ratings across models, reasoning levels, or projects before choosing settings for the next task. Run these commands from the repository, using `py -3` in place of `python3` on Windows. Every subcommand accepts `--state-dir PATH` to override the runtime directory.

```text
python3 scripts/analytics.py summary [--model MODEL] [--effort EFFORT] [--project PROJECT] [--since YYYY-MM-DD] [--limit N] [--json]
python3 scripts/analytics.py backfill [--json]
python3 scripts/analytics.py feedback TASK_ID [--rating 1-5] [--verdict VERDICT] [--tags TAG1,TAG2] [--notes TEXT] [--user-prompt TEXT] [--round N]
python3 scripts/analytics.py export [--md PATH] [--csv PATH]
```

- `summary` shows overall KPIs, the model and effort matrix, and recent tasks (15 by default). `--since` filters by task creation date, inclusive.
- `backfill` reconstructs the ledger and regenerates exports from saved task artifacts, preserving existing feedback.
- `feedback` updates the same records as `cygnus_feedback`, using the verdicts below and the current round by default.
- `export` regenerates Markdown and CSV reports. With no paths it writes both `report.md` and `telemetry.csv` in the state directory. With a path it writes the specified format.

<a name="mcp-tools"></a>

## MCP tools reference

Antigravity loads all eight tools eagerly. Dispatch and resume run in the background. The other six return directly.

| Tool | Inputs | Result or action |
| --- | --- | --- |
| `cygnus_dispatch` | Absolute `workdir` and either `spec` or `spec_file`. Optional `provider`, `account`, `model`, `reasoning_effort`, `permission_mode`, `fast_mode`, `task_id`, `title`, `use_worktree`, `base_ref` and `extra_writable_dirs`. | Start a local worker. Set `use_worktree: true` for concurrent work in the same repository. The branch starts from `base_ref` (default `HEAD`). |
| `cygnus_resume` | `task_id`, or `session_id` with `workdir`, plus `feedback` or `feedback_file`. Optional `provider`, `account`, `model`, `reasoning_effort`, `permission_mode` and `fast_mode`. | Continue a reviewed task in its worktree. With `auto`, a saved task inherits its previous runner and account. |
| `cygnus_feedback` | `task_id`, with optional `rating` (1–5), `verdict` (`accepted`, `rework`, `partial`, `rejected`, `abandoned`), `tags`, `notes`, `round` or `user_first_prompt`. | Record a session evaluation. Managed rounds also support the user's first follow-up and synchronized telemetry exports. |
| `cygnus_status` | `task_id`, or `limit` (default 20) for recent tasks. | Get a one-off progress or diagnostic snapshot. |
| `cygnus_cancel` | `task_id`. | Stop a running local CLI task and its child processes. |
| `cygnus_cleanup_worktree` | `task_id`. Optional `delete_branch` and `force`, both default `false`. | Remove the managed worktree after review and integration. Forcing cleanup can discard local changes and delete an unmerged branch. |
| `cygnus_accounts` | Optional `action` of `status` (default), `refresh`, `login`, `add`, `set_default`, `logout` or `remove`. The other actions need a `provider` of `claude_code`, `codex` or `antigravity`, or an `account` that identifies one profile. `account` takes a profile name such as `team2`, `default`, or an ID such as `codex:team2`. Optional `label` for a new profile and `auth_mode` of `browser` (default), `device_auth`, or `api_key` together with an `api_key` (Codex only). | Check subscription status, refresh account and quota readings, launch browser or device-code sign-in, sign Codex in with an API key, sign out, and add, remove or choose the default among account profiles. |
| `cygnus_monitor` | Optional `view` of `swarm`, `tasks` or `analytics`, plus `task_id`, `limit`, `include_detail`, `refresh_quota`, `swarm_id`, `swarm_member`, `replay_seq` or `replay_before`. Studio also sends `surface` and `conversation_id` to limit the Swarm tab to the current session. | Open Studio or get a structured snapshot. Select **Accounts** inside Studio. Request task detail or a window of board posts as needed. |

### How local routing works

Both dispatch and resume accept `provider: "auto" | "claude_code" | "codex" | "agy_claude"` and an optional `account`. For a new automatic dispatch, omit `model` to compare connected subscriptions. Cygnus calculates each plan's headroom as **min(5h, 7d)** using the remaining percentages. For example, 80% left over 5h and 12% over 7d gives 12% headroom. If one window is available, it uses that value. With no reading it estimates 50%.

Cygnus chooses the plan with more headroom when the gap is at least five percentage points. When both have capacity and the gap is smaller, UI and design tasks favor Claude Code and other tasks favor Codex. A provider-specific model also selects its CLI. To request Fable for UI work explicitly, use `provider: "claude_code"` and `model: "fable"`.

A saved task resumes on the same runner and account with its previous model and effort unless you override them. To switch CLIs, pass an explicit provider. Cygnus starts a new session in the same worktree with the original brief, prior summary and feedback, or uses a session ID you supply for the target CLI.

**Claude on the Antigravity CLI.** `provider: "agy_claude"` runs the task with Claude through the `agy` CLI. It draws on Antigravity's third-party quota (AGY 3P) and appears in Studio as **AGY Claude**. Automatic routing uses it only as a fallback, when every connected Claude Code and Codex account has run out of quota and AGY 3P still has some. To turn the fallback off, set `"allow_agy_claude_fallback": false` in `~/.gemini/cygnus/settings.json`.

### Multiple accounts per provider

Each provider starts with its primary account, the one its CLI already uses (`claude_code`, `codex`, `antigravity`). You can add isolated profiles next to it, such as `codex:team2` or `claude_code:work`. Each profile keeps its own sign-in under `~/.gemini/cygnus/profiles/<provider>/<profile>`.

| Step | Studio (**Accounts**) | Tool call |
| --- | --- | --- |
| Add a profile | **+ Add Account** on the provider's card, optionally name it, then **Add & Sign In**, or **Create Slot** to sign in later | `cygnus_accounts(action="add", provider="codex", label="Team 2")` |
| Sign in | **Sign In in Browser** | `cygnus_accounts(action="login", provider="codex", account="codex:team2")` |
| Sign in over SSH | **Device Code**, then open the URL and enter the code | `cygnus_accounts(action="login", provider="codex", account="codex:team2", auth_mode="device_auth")` |
| Sign in with an API key (Codex only) | **API Key**, paste the key, **Save Key** | `cygnus_accounts(action="login", provider="codex", account="codex:team2", auth_mode="api_key", api_key="sk-...")` |
| Prefer an account | **Use as Default** | `cygnus_accounts(action="set_default", provider="codex", account="codex:team2")` |
| Sign out | **Sign Out** | `cygnus_accounts(action="logout", provider="codex", account="codex:team2")` |
| Delete a profile | **Remove**, then **Confirm Remove** | `cygnus_accounts(action="remove", provider="codex", account="codex:team2")` |

An API key is piped to `codex login --with-api-key` for that account. The Codex CLI stores it, and Cygnus never logs, saves or returns it.

Removing a profile deletes its stored sign-in. Primary accounts cannot be removed, and a profile cannot be removed while a task is running on it.

Cygnus reads quota for every signed-in account. Within a provider, a round goes to the account with the most headroom, and the default account wins when it is within five percentage points of the best one. To pin a round, pass `account` to `cygnus_dispatch` or `cygnus_resume` as an account ID (`codex:team2`), a profile name (`team2`), or `default` together with a provider. An explicit account takes precedence over the previous round, the provider and the model.

A resumed task stays on the account that ran it. If that account has no quota left and another account for the same runner does, the round moves there and starts a new session that carries the task context forward.

## Collaboration workflow

1. **Write the brief.** Include the objective, relevant files, constraints, verification commands and acceptance criteria.
2. **Dispatch and yield.** Check `cygnus_accounts` and select automatic routing or pin a provider. For a specific Codex model, consult the local `~/.codex/models_cache.json` or `~/.codex/config.toml`. Prefix the tool summary with `[auto]` or `[model·effort]`, share the task ID and branch, and let Antigravity wake the coordinator when the worker finishes.
3. **Review independently.** Read the six-field report (`status`, `summary`, `files_changed`, `commands_run`, `tests_summary`, `open_issues`), inspect the diff and run the checks. Use `cygnus_resume` for file-specific rework. Merge or cherry-pick accepted changes before cleaning up the worktree.
4. **Record the outcome.** The Antigravity hook shows round telemetry and saves the first user reply verbatim. Record ratings, verdicts and notes in Studio or with `cygnus_feedback`.

The skills cover single-task review and parallel assignments in more detail. [Orchestrator skill](skills/cygnus-orchestrator/SKILL.md) · [Swarm skill](skills/cygnus-swarm/SKILL.md)

## Runtime state & artifacts

```text
~/.gemini/cygnus/
├── accounts.json
├── account_profiles.json    # extra account profiles and each provider's default
├── quota.json
├── settings.json
├── profiles/
│   └── <provider>/<profile>/  # isolated CLI home for an extra account
├── telemetry.jsonl
├── telemetry.csv
├── report.md
├── hook_state/
│   └── <conversation_id>.json  # transcript cursor and pending rounds
├── tasks/
│   └── <task_id>/
│       ├── spec.md
│       ├── meta.json
│       ├── events-r1.jsonl
│       ├── stderr-r1.log
│       ├── report-r1.json
│       ├── feedback-r2.md
│       ├── events-r2.jsonl
│       ├── stderr-r2.log
│       └── report-r2.json
└── worktrees/
    └── <task_id>/           # managed checkout on cygnus/<task_id>
```

The JSONL task ledger, CSV export, and Markdown report are synced after rounds finish or feedback is saved. The local record pairs actual outcomes with user feedback to guide model and reasoning settings and improve day-to-day collaboration. Failed tasks remain in the records and recent-task logs. Analytics aggregates exclude them.

`CYGNUS_STATE_DIR` overrides the runtime root (with `CODEX_CASTOR_STATE_DIR` as a fallback). Use `CLAUDE_BIN`, `CODEX_BIN` or `AGY_BIN` to select a CLI executable. Set `CYGNUS_DISABLE_COMPOSER_UI=1` to disable the composer widget or `CYGNUS_MONITOR_HTML` to load a different local monitor. Review both the outer run status and the worker's report status when deciding whether to resume a task.

## Security & permissions

Set the default permission policy in `~/.gemini/cygnus/settings.json` or in the Antigravity composer. Dispatch and resume accept a per-round `permission_mode` override.

| Cygnus policy | Codex CLI | Claude Code |
| --- | --- | --- |
| `full_access` (default) | Bypasses sandbox, approvals and hook trust checks. | Skips permission prompts. |
| `approve_for_me` | Automatic approval review. | Uses `acceptEdits` permission mode. |
| `workspace_write` | Workspace-write sandbox with approval policy `never`. | Uses `acceptEdits` permission mode. |
| `read_only` | Read-only sandbox with approval policy `never`. | Uses `plan` permission mode. |

Run `full_access` in a trusted local workspace. Worktrees isolate file changes into separate checkouts. Workers still run as the local system user.

## Testing & development

```sh
python3 -m unittest discover -s tests -v
python3 scripts/doctor.py --repo-only
```

On Windows, run the same checks with `py -3 -X utf8 -m unittest discover -s tests -v` and `py -3 scripts/doctor.py --repo-only`. The [Windows 11 x64 verification guide](docs/windows-testing.md) covers the test fixtures, CI matrix, and the live Antigravity App and CLI checks.

---

[Project site](https://gengzezhou.github.io/cygnus/) · [MIT License](LICENSE)
