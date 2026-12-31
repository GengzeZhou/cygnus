<div align="center">

[English](README.md) · **简体中文**

<img alt="Cygnus" src="assets/logo.svg" width="128" height="128">

# Cygnus

*Antigravity 插件，让 Gemini 把实现工作交给本机的 Claude Code 和 Codex CLI，使用你已有的订阅。*

[GitHub 仓库](https://github.com/GengzeZhou/cygnus) · [项目主页](https://gengzezhou.github.io/cygnus/index.zh-CN.html) · [快速安装](#quickstart) · [8 个 MCP 工具](#mcp-tools) · [MIT 许可证](LICENSE)

</div>

Gemini 撰写任务说明并审查代码差异。Cygnus 根据两个订阅的剩余配额选择本地执行者，完成后由 Antigravity 唤醒 Gemini。在 **Cygnus Studio** 的四个标签页 **Swarm · Tasks · Analytics · Accounts** 中，可以跟踪本地任务和 Antigravity 原生智能体群组（Swarm）。

![深色模式下的 Cygnus Studio，展示 Swarm、智能体面板和会话消息板](docs/assets/studio-swarm-dark.png)

**Swan Pond（天鹅池）** 用 16 位风格的温馨像素画描绘群组中的智能体。点击天鹅可查看会话详情，逐条回放消息即可看到每次交流的双方。

![浅色模式下的天鹅池，像素天鹅游在草岸和睡莲之间](docs/assets/pond-cozy-light.png)

## 为什么使用 Cygnus？

- **充分利用每个订阅。** 通过 `provider: "auto"`，Cygnus 根据各本地 CLI 在 5 小时和 7 天两个窗口内的剩余配额分配新任务。同一提供方可以添加多个账号，每一轮由余量最多的账号执行。本地执行使用所选订阅的额度，Antigravity 第三方模型的生成配额消耗为零。
- **让实现和验收各自独立。** 为并行任务分配独立的 Git 工作树和分支。Gemini 收到结构化交付报告后检查实际改动，需要返工时可将反馈交回原会话。
- **等待期间无需轮询。** 派发和续接在后台运行，Gemini 可以结束当前轮次，等待 Antigravity 在任务完成后唤醒。Studio 和终端看板直接显示进度，无需调用模型。
- **对照真实任务选择配置。** Studio 按模型和推理强度展示 token 用量、耗时、返工情况和用户评分，便于为相似任务选择设置。
- **在本机运行。** MCP 服务端只使用 Python 3.9+ 标准库。任务产物、配额读数和反馈都保存在本机。

## 架构与执行流程

```mermaid
flowchart LR
    G["Antigravity 中的 Gemini"] -->|"派发任务或提交返工意见"| B["Cygnus MCP 服务端"]
    Q["已连接的账号与 5h / 7d 配额"] -->|"新任务的自动路由"| B
    B --> C["本地 Claude Code"]
    B --> X["本地 Codex CLI"]
    C --> W["项目目录或托管 Git 工作树"]
    X --> W
    C -->|"事件与报告"| B
    X -->|"事件与报告"| B
    B -->|"后台调用返回，唤醒 Gemini"| G
    G -->|"审查差异并运行测试"| W
    N["Antigravity 原生消息板与会话记录"] --> B
    B --> S["Cygnus Studio"]
```

服务端通过标准输入输出交换逐行分隔的 JSON-RPC 2.0 消息。Antigravity 为派发和续接设置 `background: "always"` 和 `timeoutSeconds: -1`。每轮事件写入磁盘，返回结果包含交付报告、Git 状态与差异摘要、本轮和累计运行指标，以及产物路径。

## 仓库组件

| 路径 | 用途 |
| --- | --- |
| [plugin.json](plugin.json) · [hooks.json](hooks.json) · [mcp_config.json](mcp_config.json) | 插件元数据、Antigravity 钩子注册，以及 8 个 MCP 工具的加载和后台运行配置。 |
| [mcp/server.py](mcp/server.py) | 启动本地 CLI 进程、管理 Git 工作树，提供进度、结果和 Studio 快照。 |
| [mcp/claude_runner.py](mcp/claude_runner.py) | 选择本地执行者，并解析 Claude Code 非交互模式的事件流。 |
| [mcp/account_onboarding.py](mcp/account_onboarding.py) · [mcp/quota_sources.py](mcp/quota_sources.py) | 检测 CLI 账号、启动登录流程，并将各来源的配额窗口转换为统一格式。 |
| [mcp/external_sessions.py](mcp/external_sessions.py) · [mcp/swarm_bridge.py](mcp/swarm_bridge.py) | 读取本地 Claude Code 和 Antigravity 会话、原生 Swarm 消息板及其关联的托管任务。 |
| [mcp/monitor.html](mcp/monitor.html) | 独立的 Studio MCP 应用，资源地址为 `ui://cygnus/monitor.html`。 |
| [mcp/composer_bridge.py](mcp/composer_bridge.py) · [mcp/composer_widget.js](mcp/composer_widget.js) | 将 Cygnus 设置和控件接入 Antigravity 输入栏。 |
| [mcp/cygnus_platform.py](mcp/cygnus_platform.py) | 跨平台的可执行文件查找、进程存活检查和文件锁。 |
| [mcp/report.schema.json](mcp/report.schema.json) · [mcp/telemetry.py](mcp/telemetry.py) | 六字段交付报告的定义，以及每轮用量、反馈和导出的记录。 |
| [skills/cygnus-orchestrator/SKILL.md](skills/cygnus-orchestrator/SKILL.md) · [skills/cygnus-swarm/SKILL.md](skills/cygnus-swarm/SKILL.md) | 本地任务派发、独立验收以及多工作树并行协作的流程。 |
| [rules/AGENTS.md](rules/AGENTS.md) · [config/GEMINI.md](config/GEMINI.md) | 插件和安装器使用的角色分工与异步委派说明。 |
| [scripts/install.py](scripts/install.py) · [scripts/install.sh](scripts/install.sh) · [scripts/doctor.py](scripts/doctor.py) | 安装插件、迁移独立注册项并检查 MCP 握手。 |
| [scripts/hook.py](scripts/hook.py) · [scripts/analytics.py](scripts/analytics.py) | 记录首条回复、唤醒时显示运行指标，以及汇总和导出任务记录。 |
| [scripts/statusline.py](scripts/statusline.py) · [scripts/watch.py](scripts/watch.py) | 可选的 Antigravity CLI 状态栏与独立的终端监控工具。 |
| [tests/](tests/) | 使用 Python 标准库的单元测试与集成测试。 |

<a name="quickstart"></a>

## 快速安装

准备好 **Python 3.9+**、**Git** 和 **Antigravity**。尚未连接任何账号时也可以打开 Studio。要派发任务，请连接 **Claude Code** 或 **Codex CLI** 订阅。两者都连接后，Cygnus 即可按配额余量在两个订阅之间分配任务。

先克隆仓库，再运行对应平台的安装命令。

```sh
git clone https://github.com/GengzeZhou/cygnus.git
cd cygnus
```

### macOS 和 Linux

```sh
./scripts/install.sh
```

### Windows 11 x64

在 PowerShell 中使用 Python 的 `py` 启动器。Codex 请使用 Windows 原生可执行文件，需要时可通过 `--codex-bin 'C:\path\to\codex.exe'` 指定其绝对路径。

```powershell
py -3 scripts/install.py
```

### 连接第一个本地账号

1. 重新加载 Antigravity，在 **Customizations > Installed** 下找到 **Cygnus**。从侧栏打开 Studio，或调用 `cygnus_monitor(view="tasks")`。
2. 首次进入且尚未连接任何账号时，点击欢迎横幅上的 **Set Up Accounts**。在 **Accounts（账号）** 页按指引安装所需的 CLI，点击 **Sign In in Browser** 完成浏览器 OAuth 登录，再点击 **Verify**。可按同样步骤连接另一款本地 CLI。通过 SSH 或在无图形界面的主机上，可点击 **Device Code** 获取登录链接和一次性验证码。要为同一提供方添加第二个账号，点击该提供方卡片上的 **+ Add Account**，详见[同一提供方的多个账号](#同一提供方的多个账号)。
3. 请 Gemini 在项目目录中用 `provider: "auto"` 派发一项小任务。在 **Tasks** 中查看进度。收到完成通知后，Gemini 即可检查代码差异并运行约定的测试。

安装器将原生插件放入 `~/.gemini/config/plugins/cygnus`，并备份发生改动的共享 JSON 配置。安装 Codex CLI 后，可运行 `python3 scripts/doctor.py`（Windows 使用 `py -3 scripts/doctor.py`），检查已安装的文件、Git、Codex 可执行文件和 MCP 握手。

### 安装选项

如需启用 Antigravity CLI 状态栏，在安装命令后加上 `--install-statusline`。开发时可用 `python3 scripts/install.py --symlink`，让安装文件链接到本地仓库。用 `--gemini-dir PATH` 指定 Gemini 目录，`--python PATH` 或 `--codex-bin PATH` 指定可执行文件，`--skip-gemini-md` 保留全局 `GEMINI.md`，`--dry-run` 预览改动。自定义了 Gemini 目录时，给 Doctor 传入相同的 `--gemini-dir`。用 `--json` 获取机器可读的诊断结果。

Windows 上用 `py -3` 执行上述命令。默认复制文件，可选的 `--symlink` 需要开启 Windows 开发人员模式或具备创建符号链接的权限。需要替换已有自定义状态栏时，加上 `--force-statusline`。

**使用 Antigravity CLI 安装。** 全新安装时，如果 `PATH` 中已有 `python3`，可在仓库目录运行 `agy plugin install .`。如需指定可执行文件、迁移旧版独立安装或启用 CLI 状态栏，请使用 Python 安装器。

**卸载由安装器管理的配置。** 执行以下命令。如需同时删除保存的 Cygnus 状态，再加上 `--purge-state`。

```sh
python3 scripts/install.py --uninstall
```

**迁移旧版安装。** 运行 `python3 scripts/install.py --cleanup-legacy`，加上 `--dry-run` 可预览。安装器会将 `codex-castor` 中无冲突的任务与运行记录复制到 `~/.gemini/cygnus`，并在目标文件不存在时复制配额缓存与设置。旧集成和配置项会移除，原状态目录与 Git 工作树会保留。

## 实时监控与分析

在 Antigravity 的侧栏或整页打开 Cygnus Studio。Studio 直接从 MCP 服务端读取数据。有实时活动时每秒刷新一次，空闲时每八秒刷新一次，无需消耗模型 token。

| 标签页 | 可以查看或执行的操作 |
| --- | --- |
| **Swarm（群组）** | 调用 `cygnus_monitor(view="swarm")` 打开 Antigravity 原生 Swarm 消息板。16 位像素风格的 Swan Pond 用天鹅代表各个智能体。可切换到 **Mentions** 查看提及关系，或逐条回放消息。点击池中的天鹅或 Agent View Wall 上的智能体可打开会话。在对话面板中，此页只显示当前会话的 Swarm；可通过 **Past swarms** 查看以前的 Swarm，再点击 **← Current session** 返回。 |
| **Tasks（任务）** | 在同一目录浏览托管的 Codex 工作树、本地 Claude Code 会话、通过 Antigravity CLI 运行的 Claude 任务（**AGY Claude**），以及 Antigravity 中的 Claude 和 Gemini 会话。打开会话可查看提示词、活动、模型、推理强度、用量和执行账号，还可给会话评分或取消运行中的托管任务。 |
| **Analytics（分析）** | 按提供方、模型和推理强度比较会话数、耗时、token 用量、返工情况和评分。历史记录保留失败任务，汇总时会将其排除。 |
| **Accounts（账号）** | 连接并验证 Claude Code、Codex CLI 和 Antigravity，每个提供方一张卡片，列出该 CLI 的全部账号。每个账号一行，显示登录状态、订阅详情和该账号自己的 5h / 7d 配额，便于并排比较。点击 **Use as Default** 切换当前使用的账号。可通过浏览器、设备验证码登录，Codex 还可使用 API Key 登录。点击 **Sign Out** 退出登录，或用 **+ Add Account** 和 **Remove** 添加、移除额外账号。 |

点击顶栏的 **Plan Usage（套餐用量）**，即可比较**Claude Code**、**Codex CLI**、**Antigravity Gemini** 和 **Antigravity 第三方模型（AGY 3P）** 四个来源的 **5h / 7d** 配额窗口。可在 **Used %（已用）** 和 **Left %（剩余）** 之间切换，也可以点击 **Refresh** 查询本地 CLI。额外账号各占一行，**Default** 标记表示该提供方优先使用的账号。顶栏中，同一提供方的其他账号只显示峰值用量。每个来源最近一次报告的窗口保存在 `quota.json`，超过一小时的读数会标为过期。

在终端运行 `python3 scripts/watch.py` 即可打开实时看板，或用 `python3 scripts/watch.py --follow TASK_ID` 跟踪指定任务（Windows 使用 `py -3`）。可选的 CLI 状态栏会在内置状态栏下方显示活动任务。MCP 客户端可传入 `_meta.progressToken` 来接收 `notifications/progress`，或通过 `logging/setLevel` 将日志级别设为 `info` 或 `debug` 以接收日志通知。

### 运行指标与分析命令行工具

用命令行工具按模型、推理等级或项目比较派发结果与用户评分，为下一次任务选择配置。在仓库目录运行下列命令，Windows 上将 `python3` 换成 `py -3`。每个子命令都接受 `--state-dir PATH`，用于指定运行状态目录。

```text
python3 scripts/analytics.py summary [--model MODEL] [--effort EFFORT] [--project PROJECT] [--since YYYY-MM-DD] [--limit N] [--json]
python3 scripts/analytics.py backfill [--json]
python3 scripts/analytics.py feedback TASK_ID [--rating 1-5] [--verdict VERDICT] [--tags TAG1,TAG2] [--notes TEXT] [--user-prompt TEXT] [--round N]
python3 scripts/analytics.py export [--md PATH] [--csv PATH]
```

- `summary` 显示总体关键指标、模型与推理强度表现矩阵，以及近期任务（默认 15 项）。`--since` 按任务创建日期筛选，包含指定当天。
- `backfill` 从已保存的任务产物重建账本并重新生成导出文件，同时保留已有反馈。
- `feedback` 与 `cygnus_feedback` 更新同一份记录，评审结论使用下表所列的值，轮次默认为当前轮。
- `export` 重新生成 Markdown 和 CSV 报告。省略路径时，在状态目录生成 `report.md` 和 `telemetry.csv`。提供路径时生成指定格式的文件。

<a name="mcp-tools"></a>

## MCP 工具参考

Antigravity 预加载全部 8 个工具。派发和续接在后台运行，其余 6 个工具直接返回结果。

| 工具 | 输入 | 结果或操作 |
| --- | --- | --- |
| `cygnus_dispatch` | `workdir` 绝对路径，以及 `spec` 或 `spec_file`。可选 `provider`、`account`、`model`、`reasoning_effort`、`permission_mode`、`fast_mode`、`task_id`、`title`、`use_worktree`、`base_ref` 和 `extra_writable_dirs`。 | 启动本地执行者。同一仓库中的并行任务使用 `use_worktree: true`，新分支从 `base_ref`（默认 `HEAD`）创建。 |
| `cygnus_resume` | `task_id`，或同时提供 `session_id` 与 `workdir`，再加上 `feedback` 或 `feedback_file`。可选 `provider`、`account`、`model`、`reasoning_effort`、`permission_mode` 和 `fast_mode`。 | 在原工作树中继续处理审查反馈。使用 `auto` 续接已保存的任务时沿用上一轮的执行者和账号。 |
| `cygnus_feedback` | `task_id`，可选 `rating`（1 至 5 分）、`verdict`（`accepted`、`rework`、`partial`、`rejected`、`abandoned`）、`tags`、`notes`、`round` 或 `user_first_prompt`。 | 保存会话评估。托管任务还可按轮次记录首条用户回复，并同步导出运行指标。 |
| `cygnus_status` | 指定 `task_id`，或用 `limit`（默认 20）列出近期任务。 | 需要时查询一次进度或诊断快照。 |
| `cygnus_cancel` | `task_id`。 | 停止运行中的本地 CLI 任务及其子进程。 |
| `cygnus_cleanup_worktree` | `task_id`。可选 `delete_branch` 和 `force`，均默认为 `false`。 | 审查并集成后移除托管工作树。强制清理可能丢弃本地更改、删除未合并的分支。 |
| `cygnus_accounts` | 可选 `action`，取值为 `status`（默认）、`refresh`、`login`、`add`、`set_default`、`logout` 或 `remove`。其余操作需要指定 `provider` 为 `claude_code`、`codex` 或 `antigravity`，或用 `account` 指明唯一的配置。`account` 可以是配置名如 `team2`、`default`，或账号 ID 如 `codex:team2`。可选新建配置时的 `label`，以及 `auth_mode`，取值为 `browser`（默认）、`device_auth` 或 `api_key`（仅 Codex，需同时传入 `api_key` 参数）。 | 查看订阅状态、刷新账号与配额读数、启动浏览器或设备验证码登录、用 API Key 登录 Codex、退出登录，以及添加、移除账号配置或选择默认账号。 |
| `cygnus_monitor` | 可选 `view`（`swarm`、`tasks` 或 `analytics`），以及 `task_id`、`limit`、`include_detail`、`refresh_quota`、`swarm_id`、`swarm_member`、`replay_seq`、`replay_before`。Studio 还会传入 `surface` 和 `conversation_id`，将 Swarm 页限定在当前会话。 | 打开 Studio，或获取结构化快照、指定任务详情或一段消息板记录。打开 Studio 后可点击 **Accounts** 进入账号页。 |

### 本地路由如何选择订阅

派发和续接都接受 `provider: "auto" | "claude_code" | "codex" | "agy_claude"` 和可选的 `account`。新任务使用自动路由时，省略 `model` 即可比较已连接的本地订阅。每个套餐以两个窗口中较低的剩余百分比 **min(5h, 7d)** 作为可用余量。例如，5 小时剩余 80%、7 天剩余 12%，则余量为 12%。如果只能读取一个窗口，就使用该窗口。两个窗口均无读数时，按 50% 估算。

两个套餐相差至少 5 个百分点时，选择余量较多的一方。若两者都有余额且相差小于 5 个百分点，界面和设计任务优先交给 Claude Code，其他任务优先交给 Codex。传入特定提供方的模型名也会选中对应的 CLI。要明确指定 Fable 完成界面工作，可传入 `provider: "claude_code"` 和 `model: "fable"`。

续接已保存的任务时，默认沿用原执行者、账号、模型和推理强度。如需切换 CLI，请显式指定提供方。Cygnus 会在同一工作树中开启新会话，并传入原始任务说明、上一轮摘要和本轮反馈。也可以传入目标 CLI 已有的会话 ID。

**通过 Antigravity CLI 运行 Claude。** `provider: "agy_claude"` 通过 `agy` CLI 用 Claude 执行任务。它消耗 Antigravity 第三方模型配额（AGY 3P），在 Studio 中显示为 **AGY Claude**。自动路由只把它作为后备：所有已连接的 Claude Code 和 Codex 账号配额耗尽，而 AGY 3P 仍有余量时才会选用。如需关闭后备，在 `~/.gemini/cygnus/settings.json` 中设置 `"allow_agy_claude_fallback": false`。

### 同一提供方的多个账号

每个提供方都有一个主账号，即其 CLI 已在使用的账号（`claude_code`、`codex`、`antigravity`）。可以在主账号之外添加相互隔离的配置，例如 `codex:team2` 或 `claude_code:work`。每个配置的登录信息单独保存在 `~/.gemini/cygnus/profiles/<provider>/<profile>`。

| 步骤 | Studio（**Accounts** 页） | 工具调用 |
| --- | --- | --- |
| 添加配置 | 点击该提供方卡片上的 **+ Add Account**，可填写名称，再点击 **Add & Sign In**，或点击 **Create Slot** 稍后再登录 | `cygnus_accounts(action="add", provider="codex", label="Team 2")` |
| 登录 | **Sign In in Browser** | `cygnus_accounts(action="login", provider="codex", account="codex:team2")` |
| 通过 SSH 登录 | 点击 **Device Code**，打开链接并输入验证码 | `cygnus_accounts(action="login", provider="codex", account="codex:team2", auth_mode="device_auth")` |
| 用 API Key 登录（仅 Codex） | 点击 **API Key**，粘贴密钥，再点击 **Save Key** | `cygnus_accounts(action="login", provider="codex", account="codex:team2", auth_mode="api_key", api_key="sk-...")` |
| 设为优先账号 | **Use as Default** | `cygnus_accounts(action="set_default", provider="codex", account="codex:team2")` |
| 退出登录 | **Sign Out** | `cygnus_accounts(action="logout", provider="codex", account="codex:team2")` |
| 删除配置 | 点击 **Remove**，再点击 **Confirm Remove** | `cygnus_accounts(action="remove", provider="codex", account="codex:team2")` |

API Key 会通过管道交给该账号的 `codex login --with-api-key`，由 Codex CLI 保存。Cygnus 不会记录、保存或返回它。

移除配置会删除其保存的登录信息。主账号不能移除。配置上有任务正在运行时，也不能移除该配置。

Cygnus 会读取每个已登录账号的配额。在同一提供方内，每一轮交给余量最多的账号。默认账号与最优账号相差不到 5 个百分点时，优先使用默认账号。要固定某一轮使用的账号，可向 `cygnus_dispatch` 或 `cygnus_resume` 传入 `account`，取值为账号 ID（`codex:team2`）、配置名（`team2`），或与提供方一起传入 `default`。显式指定的账号优先于上一轮的选择、提供方和模型。

续接任务时沿用上一轮的账号。如果该账号配额已用完，而同一执行者的其他账号仍有余量，这一轮会转到那个账号，并开启一个带有任务上下文的新会话。

## 协作流程

1. **写明任务。** 说明目标、相关文件、约束、验证命令和验收标准。
2. **派发后让出当前轮次。** 通过 `cygnus_accounts` 查看已连接的账号，选择自动路由或指定提供方。需要指定 Codex 模型时，查阅本机的 `~/.codex/models_cache.json` 或 `~/.codex/config.toml`。工具摘要以 `[auto]` 或 `[model·effort]` 开头。告知用户任务 ID 和分支后，等待 Antigravity 在任务完成时唤醒协调者。
3. **独立验收。** 阅读报告中的 `status`、`summary`、`files_changed`、`commands_run`、`tests_summary` 和 `open_issues`，检查实际差异并运行验证命令。需要返工时，用 `cygnus_resume` 指出具体文件和问题。先合并或拣选通过验收的改动，再清理工作树。
4. **记录结果。** Antigravity 钩子在唤醒时显示本轮指标，并逐字保存首条用户回复。在 Studio 或通过 `cygnus_feedback` 可记录评分、结论和备注。

单项任务验收与多任务并行流程详见[编排技能](skills/cygnus-orchestrator/SKILL.md)和 [Swarm 技能](skills/cygnus-swarm/SKILL.md)。

## 运行状态与产物

```text
~/.gemini/cygnus/
├── accounts.json
├── account_profiles.json    # 额外的账号配置和各提供方的默认账号
├── quota.json
├── settings.json
├── profiles/
│   └── <provider>/<profile>/  # 额外账号独立的 CLI 主目录
├── telemetry.jsonl
├── telemetry.csv
├── report.md
├── hook_state/
│   └── <conversation_id>.json  # 会话记录的读取位置及待记录的轮次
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
    └── <task_id>/           # 托管工作树，分支为 cygnus/<task_id>
```

每轮结束或保存反馈时，会同步 JSONL 任务账本、CSV 导出文件和 Markdown 报告。本地记录将实际任务结果与用户反馈一并保存，为调整模型和推理强度、改善日常协作提供依据。失败任务保留在记录和近期任务日志中，汇总统计会排除这些任务。

通过 `CYGNUS_STATE_DIR` 可指定运行状态根目录，也支持 `CODEX_CASTOR_STATE_DIR`。用 `CLAUDE_BIN`、`CODEX_BIN` 或 `AGY_BIN` 指定 CLI 可执行文件。设置 `CYGNUS_DISABLE_COMPOSER_UI=1` 可关闭输入栏组件，`CYGNUS_MONITOR_HTML` 可指定其他本地看板文件。验收或决定返工前，请同时查看外层运行状态和交付报告中的状态。

## 安全与权限

在 `~/.gemini/cygnus/settings.json` 或 Antigravity 输入栏中设置默认权限策略，也可以在派发和续接时通过 `permission_mode` 单独指定本轮策略。

| Cygnus 策略 | Codex CLI | Claude Code |
| --- | --- | --- |
| `full_access`（默认） | 跳过沙盒、审批和钩子信任检查。 | 跳过权限确认。 |
| `approve_for_me` | 自动审查审批请求。 | 使用 `acceptEdits` 权限模式。 |
| `workspace_write` | 使用工作区可写沙盒，审批策略为 `never`。 | 使用 `acceptEdits` 权限模式。 |
| `read_only` | 使用只读沙盒，审批策略为 `never`。 | 使用 `plan` 权限模式。 |

请在可信的本地工作区中使用 `full_access`。Git 工作树将文件改动隔离在不同的检出目录中，执行者仍以当前系统用户的身份运行。

## 测试与开发

```sh
python3 -m unittest discover -s tests -v
python3 scripts/doctor.py --repo-only
```

Windows 上运行 `py -3 -X utf8 -m unittest discover -s tests -v` 和 `py -3 scripts/doctor.py --repo-only`。[Windows 11 x64 验收指南](docs/windows-testing.md#中文)包含测试依赖、CI 矩阵，以及 Antigravity App 和 CLI 的实机流程。

---

[项目主页](https://gengzezhou.github.io/cygnus/index.zh-CN.html) · [MIT 许可证](LICENSE)
