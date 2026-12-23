<div align="center">

<img src="docs/images/banner.svg" alt="myclaude banner" width="100%">

</div>

# myclaude

<p align="center">
  <strong>本地守护进程架构的 AI 编程 Agent</strong><br>
  <sub>一个长期运行的 core 守护进程，CLI 与 TUI 两个瘦客户端</sub>
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="managed by uv" src="https://img.shields.io/badge/managed%20by-uv-DE5FE9">
  <img alt="version 0.1.0" src="https://img.shields.io/badge/version-0.1.0-blue">
  <img alt="status alpha" src="https://img.shields.io/badge/status-alpha-orange">
  <img alt="JSON-RPC 2.0" src="https://img.shields.io/badge/protocol-JSON--RPC%202.0-6E56CF">
  <img alt="Anthropic compatible" src="https://img.shields.io/badge/LLM-Anthropic%20compatible-black">
</p>

myclaude 是一个用 Python 3.12 编写的本地 AI 编程 Agent。会话、LLM 流式调用、工具执行、权限审批、技能、子代理、上下文压缩与追踪都集中在一个 TCP 守护进程（`myclaude-core`）里；`myclaude`（CLI）和 `myclaude-tui`（Textual）只负责输入输出，通过行分隔的 JSON-RPC 2.0 与守护进程通信。

Agent 采用 ReAct 循环：模型返回 `tool_use` 就执行工具并回填 `tool_result`，直到 `end_turn` 或达到步数上限。模型侧基于 Anthropic SDK，可指向任何 Anthropic 兼容端点。

> 🐾 **一句话**：一个常驻本地、会调工具、会记笔记、还能派子代理干活的 AI 编程搭子。

> **当前版本 `0.1.0`，处于早期开发阶段。** 功能与接口可能随时调整，请留意版本变更。

---

## ✨ 特性

**🚀 运行形态**

- 单一守护进程持有全部状态，可同时服务多个 CLI / TUI 客户端。
- 三种入口：`myclaude`（CLI）、`myclaude-core`（守护进程）、`myclaude-tui`（终端 UI）。
- 事件通过 IPC 实时推送给订阅者；每次 run 的事件另存为 JSONL。

**🧰 Agent 能力**

- ReAct 工具循环，支持步数上限（默认 20）。
- 项目文件工具包括 `read_file`、`write_file`、`edit_file`、`list_dir`、`glob` 和 `grep`。主代理还可用 `git_status`、`git_diff` 和 `git_commit` 操作本地仓库。
- 其他工具包括 `bash`、任务管理（`task_create/update/list/get`）和会话笔记 `note_save`。
- 权限网关支持 `allow` / `deny` / `ask` 三态。永久决策仅对当前项目生效。
- Markdown 技能：`/name args` 触发，支持 `allowed_tools` 白名单与 `$ARGUMENTS` 替换；内置 `init`、`orchestrate`、`review`、`summarize`。
- 子代理：`spawn_agent` / `agent_result`，支持同步与后台执行，嵌套深度上限 2；内置 planner / executor / reviewer 角色。
- 任务清单：JSON 持久化，支持状态与 `blocked_by` 依赖。
- MCP 工具接入支持可信用户配置中的 stdio / TCP 传输。项目配置不能自动启动外部服务。

**🧠 上下文与记忆**

- 启动每次 run 时注入 `~/.myclaude/context.md`（全局）与 `./.myclaude/context.md`（项目）。
- 会话笔记 `notes.md` 注入为 Session Notes，跨轮次保留。
- 工具结果按字符预算截断；支持自动压缩（按上下文水位）与手动 `/compact [focus]`，压缩为固定六段式交接摘要。

**🔍 可观测性**

- NDJSON 记录 IPC、总线事件和模型调用的元数据与耗时。默认写入 `~/.myclaude/traces/daemon.jsonl`，单文件 10 MiB，保留 5 份备份。默认关闭正文追踪。
- `myclaude trace` 按 run / layer / direction 过滤，支持 `--follow` 实时跟随。
- TUI 展示流式 Markdown、可展开的工具卡片、子代理缩进输出、token 用量与上下文水位条。

---

## 🏗️ 架构

```
┌──────────────┐                          ┌─────────────────────────────────────────┐
│ myclaude-tui │                          │              myclaude-core              │
│  (Textual)   │◀──────┐                 │  TCP JSON-RPC 2.0 · 127.0.0.1:7437      │
├──────────────┤       │                 │                                         │
│   myclaude   │◀──────┴────────────────▶│  SessionManager                         │
│    (CLI)     │  行分隔 JSON-RPC 2.0     │    └─ AgentRunner → AgentLoop            │
└──────────────┘                          │         ├─ LLMProvider（流式）           │
                                          │         ├─ ToolRegistry                  │
                                          │         ├─ PermissionManager             │
                                          │         ├─ Compactor                     │
                                          │         └─ Subagent（spawn_agent）       │
                                          │  EventBus → events.jsonl / IPC / Trace   │
                                          └─────────────────────────────────────────┘
```

**一次会话消息的完整路径：**

1. 客户端发送 `session.send_message`（或一次性 `agent.run`）。
2. `SessionManager` 校验会话、解析 `/skill` 前缀并生成工具白名单，把用户消息写入 `thread.jsonl`，创建 `AgentRunner`。
3. `AgentRunner` 读取历史与 `context.md` / `notes.md` 构造 `ExecutionContext`，装配工具注册表、事件写入器与追踪器。
4. `AgentLoop` 循环：`provider.chat()` 流式产出 → `tool_use` → `invoke_tool()`（参数校验、权限审批、超时与重试）→ 回填 `tool_result` → 直到 `end_turn` 或 `max_steps`。
5. 每个 run 通过独立的事件总线写入自己的 `events.jsonl`，再将事件转发至守护进程的 IPC 广播器和 Trace。结束后仅把本轮新增消息追加回 `thread.jsonl`。

### 事件订阅与隔离

- 主任务和子代理各自记录自己的 `run_id`。子代理继承 `session_id`，通过 `subagent.started` 和 `subagent.finished` 的 `parent_run_id` 关联父任务。日志关闭时解除订阅。普通观察者报错会记入日志，其余观察者继续接收事件。
- Chat 和 TUI 先创建会话，再通过同一连接订阅 `session:<session_id>`。单次任务把 `event_topics` 随 `agent.run` 发送，服务端在启动前订阅对应的 `run:<run_id>`，任务结束时自动解除订阅。
- `event.subscribe` 校验会话和运行归属。跨连接的全局监控默认关闭。只有在可信的本地调试环境中，才应给守护进程设置 `MYCLAUDE_ALLOW_GLOBAL_EVENTS=1`，这会允许所有能连接它的客户端显式请求 `global`。全局监控不负责接收审批请求。审批请求无法送达所属客户端时拒绝该次操作。
- 单次任务订阅同时绑定会话和运行。其他会话即使出现相同的运行 ID，也不能向该订阅投递事件或使它提前失效。
- RPC 回放 `replay_from_run` 受订阅范围限制，并逐条匹配运行 ID 和主题。已结束的范围仅返回回放结果，`subscriber_id` 为 `null`。同一连接重复订阅相同主题和范围会复用订阅。TUI 的 `--replay` 从本机历史文件读取指定运行，随后创建新会话。历史事件不触发实时审批。

**时序图**

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant C as CLI / TUI
    participant D as myclaude-core
    participant L as LLM
    participant T as 工具

    U->>C: 输入消息
    C->>D: session.send_message
    D->>D: 载入 thread.jsonl + context.md + notes.md
    D->>L: provider.chat()（流式）
    L-->>D: tool_use
    D->>T: invoke_tool() + 权限审批
    T-->>D: tool_result
    D->>L: 回填工具结果，继续循环
    L-->>D: end_turn
    D-->>C: 事件流 + 最终结果
    C-->>U: 流式 Markdown 输出
```

**守护进程 RPC 方法：**

`core.ping`、`agent.run`、`event.subscribe`、`session.create`、`session.send_message`、`session.get_history`、`session.close`、`permission.respond`、`session.compact`。

---

## 📦 环境要求与安装

- Python **3.12+**
- [uv](https://docs.astral.sh/uv/)（推荐）或 pip

```bash
git clone <repo-url> myclaude
cd myclaude
uv sync
```

依赖由 `pyproject.toml` 管理：`anthropic`、`httpx[socks]`、`pydantic`、`textual`、`python-dotenv`、`pytest`、`pytest-asyncio`。

---

## ⚡ 快速开始

### 1. 配置模型

在**项目根目录**创建 `.env`（该文件已被 `.gitignore` 忽略）：

```dotenv
ANTHROPIC_API_KEY=sk-...
ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic
MYCLAUDE_LLM_DEFAULT_MODEL=deepseek-flash
```

`ANTHROPIC_API_KEY` 是实际调用模型的必要条件。Core 可以在没有密钥时启动。缺少密钥时，本轮任务以 `missing_api_key` 结束，`/compact` 返回模型不可用错误，Core 和其他会话仍可使用。配置好密钥后需重启 Core。

`core start` 从启动目录加载守护进程的 `.env`。其他项目连接时不会把它们的 `.env` 合并到守护进程环境中。

### 2. 启动并使用

```bash
# 启动后台守护进程（写入 ~/.myclaude/myclaude-core.pid）
uv run myclaude core start
uv run myclaude ping

# 一次性任务
uv run myclaude run --goal "总结这个仓库的结构"

# 多轮对话（CLI）
uv run myclaude chat

# 终端 UI
uv run myclaude-tui

# 查看追踪 / 停止守护进程
uv run myclaude trace --follow
uv run myclaude core stop
```

> `myclaude-core` 命令是**前台**守护进程，不会写 PID 文件；`myclaude core start` 才会以分离进程启动并写 PID。CLI 的 `run` / `chat` / `trace` 与 TUI 都要求守护进程已在运行。

### 三种入口

| 命令 | 进程形态 | 职责 |
|---|---|---|
| `myclaude` | 短生命周期 CLI | 运行任务、对话、会话恢复、权限管理、追踪及 Core 管理 |
| `myclaude-core` | 前台守护进程（也可 `python -m myclaude.core`） | 持有会话、模型连接、工具执行、权限与追踪 |
| `myclaude-tui` | Textual 客户端（`python -m myclaude.tui`） | 流式对话界面，连接已运行的守护进程 |

### 同一个守护进程使用多个项目

CLI 和 TUI 在创建会话或提交一次性任务时，把当前目录作为 `workspace_root` 传给 Core。会话创建后根目录固定，写入 `meta.json`。旧客户端没有传目录时沿用 Core 的启动目录。启动目录及其子目录默认可用，其他项目需在启动 Core 前显式加入允许范围。例如在 PowerShell 的当前窗口中运行以下命令。

```powershell
$env:MYCLAUDE_WORKSPACE_ROOTS = 'D:\projects\alpha;D:\projects\beta'
uv run myclaude core start
```

从各项目目录启动已安装的 `myclaude chat`、`myclaude run` 或 `myclaude-tui` 即可。目录列表使用系统路径分隔符，Windows 用分号，Linux 和 macOS 用冒号。目录必须是已存在的绝对路径。未获准或无效的目录会在创建会话前报错。升级后请重启 Core，新客户端会在发送任务前检查守护进程是否支持工作空间。

- 主代理、后台子代理和嵌套子代理共享所属会话的工作空间。文件工具在该目录下解析相对路径，禁止越界。Shell 通过 `cwd` 指定起始目录，不改变 Core 的当前目录。Shell 仍可运行访问其他路径的命令，需结合审批使用。
- `session.create` 和 `agent.run` 返回实际绑定的 `workspace_root`。发送消息、读取历史、压缩和关闭会话需使用创建它的连接。后台子代理的结果只允许所属会话读取。
- 主动关闭或单次任务结束后，会话只读。原连接可以读历史和回放，不能继续发消息、压缩或审批。重复关闭不会重复发送关闭事件。关闭会话会拒绝待审批请求，取消并释放该会话的后台子任务。
- 连接断开时立即撤销会话归属。已发出的模型请求、工具调用和外部命令可能继续到结束，主任务保留已有结果，不再开始新一轮模型调用、工具操作或重试。收尾后释放内存中的会话和锁，保留磁盘记录。重新连接不会继承原连接的权限。
- 项目上下文、技能和角色从工作空间的 `.myclaude/` 读取。项目配置中的 `[agent]`、`[llm]` 和 `[compaction]` 随会话加载。连接地址、凭据和日志由守护进程统一管理。主代理和子代理按同一个工作空间查询永久授权。
- 工作空间代码放在 `src/myclaude/core/workspace.py`，测试放在 `tests/unit/test_workspace*.py`。多项目测试仅使用 pytest 临时目录，测试结束由测试框架清理。

---

## 🖥️ CLI 命令

| 命令 | 参数 / 选项 | 说明 |
|---|---|---|
| `myclaude --version` | — | 打印版本号 |
| `myclaude ping` | — | 通过 `core.ping` 检查守护进程，打印版本、uptime 与往返耗时 |
| `myclaude chat` | — | 交互式多轮对话；流式输出并就地处理权限审批 |
| `myclaude sessions` | `[--rename ID TITLE]` | 列出本项目的本地聊天，支持重命名已关闭的会话 |
| `myclaude resume` | `[ID]` | 用指定聊天的历史、笔记和摘要开始新会话，省略 ID 时选择最近一条 |
| `myclaude continue` | — | 继续本项目最近一次聊天 |
| `myclaude permissions` | `[list]` 或 `allow/deny/revoke TOOL` | 查看、允许、拒绝或撤销当前项目的永久规则 |
| `myclaude run` | `--goal TEXT`（必填） | 一次性 headless 运行，`run.finished` 非 success 时退出码为 1 |
| `myclaude trace` | `[RUN_ID]`、`--layer {ipc,event,llm}`、`--direction {...}`、`--raw`、`--follow/-f` | 读取并过滤 NDJSON 追踪 |
| `myclaude core start` | — | 探测端口后启动分离守护进程并写 PID |
| `myclaude core status` | — | 仅检查端口可达性，打印 `running` / `not running` |
| `myclaude core stop` | — | 读取 PID 文件并发送终止信号 |

CLI `chat` 在任务执行期间也可审批。按 `y` 允许一次、`a` 在本项目永久允许、`n` 拒绝一次、`d` 在本项目永久拒绝，再按回车。多个请求按到达顺序逐个显示。无效输入会重新提示，过期答复不会转交给另一个请求。当前任务结束后可发送下一条消息。按 Ctrl+C 退出，断线时由 Core 执行会话清理。

在交互式终端输入 `/stop` 可以中断本轮并保留会话，输入 `/usage` 查看本轮和整个会话的用量与上限。等待本轮结束后，可用 `/compact [focus]` 压缩历史并指定摘要要关注的内容。恢复功能需要客户端与 Core 使用同一台电脑、同一用户的会话目录。旧会话保持原样，新会话重新计算预算。

---

## 💻 TUI

`myclaude-tui` 连接已运行的守护进程并创建一个 chat 会话。

| 输入 | 行为 |
|---|---|
| `Enter` | 发送消息（斜杠命令补全打开时则选中当前项） |
| `Shift+Enter` / `Alt+Enter` / `Ctrl+J` / `Cmd+Enter` | 换行 |
| `Ctrl+Q` | 退出（尽力先关闭会话） |
| `Ctrl+X` | 中断本轮，包括正在等待的审批，保留会话 |
| `Up` / `Down` | 导航斜杠补全或权限选项 |
| `Tab` / `Esc` | 选中补全项 / 关闭补全弹窗 |
| `y` 或 `1` | 权限：允许一次 |
| `a` 或 `2` | 权限：永久允许 |
| `n` 或 `3` | 权限：拒绝一次 |
| `d` 或 `4` | 权限：永久拒绝 |
| 点击已完成的工具卡片 | 展开 / 收起参数、输出与耗时 |

- 输入 `/` 会列出内置命令和已加载的技能。用 `/sessions` 查看当前项目历史，`/resume ID` 继续聊天，也可以启动 `myclaude-tui --resume ID`。
- `/permissions` 显示本项目的规则，支持 `/permissions deny bash` 和 `/permissions revoke bash` 等操作。`/usage` 查看用量。
- `/compact [focus]` 在客户端侧调用 `session.compact`。
- `myclaude-tui --replay RUN_ID` 会先回放指定 run 的事件，再创建新会话。默认事件日志仅保留元数据，继续对话请使用 `--resume`。
- 断线后每 2 秒自动重连；重连会创建**新会话**，不会恢复旧对话。

---

## P1 使用与实现

见 [P1 功能、配置和验证](P1.md)。默认保留本地 Shell，Docker 隔离模式需要显式开启。升级后请重启 Core。

## P2 使用与实现

见 [P2 设计、用法与验证](P2.md)。主代理的任务清单跟随会话，恢复聊天时复制到新会话。新增局部编辑、差异审批、文件搜索、分页读取、可选模型路由、MCP 断线重连和本地 Git 工具。Git 提交逐次审批，仅包含点名的已跟踪文件的全部当前修改。升级代码后重启 Core。

## P3 开发工作流

在交互式对话里用 `/plan 需求` 开始只读规划，查看方案后用 `/approve` 或 `/cancel-plan`。文件工具自动创建会话检查点，输入 `/diff` 查看改动，`/undo` 撤销。使用 `/remember 内容` 保存项目约定。自动验证、Hooks、自动审查、上下文检索和外部语言服务需要显式配置。详见 [P3 使用与边界](P3.md)。

## ⚙️ 配置

### 加载优先级

```
默认值 → TOML → .env → 进程环境变量
```

- 设置 `MYCLAUDE_CONFIG` 时只加载该文件。
- 否则依次加载 `~/.myclaude/config.toml` 和 `./.myclaude/config.toml`。项目 TOML 可配置模型、步数、审批超时和压缩参数。Core 地址、日志、追踪、MCP、Shell、预算与并发上限从用户配置读取。
- 项目 `.env` 仅补充模型配置、日志级别与格式、步数、审批超时和压缩参数。配置文件路径、工作空间范围、全局事件、连接地址与追踪等请通过启动环境或可信用户配置设置。
- 仓库根目录的 `config.toml` **不会自动加载**；需要时设置 `MYCLAUDE_CONFIG=config.toml`，或复制到 `~/.myclaude/config.toml`。
- 未知的顶层键或已知表内的未知键会直接报错退出。

### TOML 参考（含默认值）

```toml
[core]
host = "127.0.0.1"
port = 7437

[logging]
level = "INFO"
file = "~/.myclaude/logs/core.log"   # 空字符串表示关闭文件日志
format = "text"                       # text | json

[agent]
max_steps = 20

[llm]
default_model = "deepseek-flash"
router = "static"                    # 可选 rule_based
long_context_chars = 32000
long_context_model = ""
compact_model = ""

[trace]
enabled = true
file = "~/.myclaude/traces/daemon.jsonl"
include_llm_payload = false
max_bytes = 10485760
backups = 5

[budget]
max_tokens_per_run = 0
max_tokens_per_session = 0
max_cost_per_session = 0.0
input_per_million = 0.0
output_per_million = 0.0

[limits]
model_calls = 4
model_calls_per_session = 2
shells = 2
background = 8
background_per_session = 3

[shell]
mode = "local"                       # 可选 "docker"，不会自动拉取镜像
image = "alpine:3.21"
cpus = 1.0
memory_mb = 512
pids = 128
snapshot_mb = 128

[permission]
timeout_s = 60.0                      # 0 表示一直等待

[compaction]
auto_threshold = 0.0                  # 0 关闭自动压缩（0..1 的上下文水位）
tool_result_limit = 8000              # 字符
tool_result_keep = 4000               # 字符，必须小于 limit
```

### 环境变量

| 变量 | 作用 |
|---|---|
| `MYCLAUDE_CONFIG` | 指定唯一的配置文件路径 |
| `MYCLAUDE_HOST` / `MYCLAUDE_PORT` | 守护进程监听地址（默认 `127.0.0.1:7437`） |
| `MYCLAUDE_ALLOW_GLOBAL_EVENTS` | 允许客户端主动订阅全局事件，默认关闭 |
| `MYCLAUDE_WORKSPACE_ROOTS` | Core 启动时额外允许的项目根目录列表，默认空 |
| `MYCLAUDE_LOG_LEVEL` | 日志级别，默认 `INFO` |
| `MYCLAUDE_LOG_FILE` | 日志文件路径，空字符串关闭文件日志 |
| `MYCLAUDE_LOG_FORMAT` | `text` 或 `json` |
| `MYCLAUDE_MAX_STEPS` | Agent 步数上限 |
| `MYCLAUDE_LLM_DEFAULT_MODEL` | 默认模型名 |
| `MYCLAUDE_TRACE_ENABLED` | 是否开启追踪 |
| `MYCLAUDE_TRACE_FILE` | 追踪文件路径 |
| `MYCLAUDE_TRACE_INCLUDE_LLM_PAYLOAD` | 是否记录经过脱敏的请求、响应和事件正文，默认关闭 |
| `MYCLAUDE_PERMISSION_TIMEOUT_S` | 审批超时秒数，`0` 表示无限等待 |
| `MYCLAUDE_COMPACT_THRESHOLD` | 自动压缩阈值（0..1） |
| `MYCLAUDE_COMPACT_TOOL_LIMIT` / `MYCLAUDE_COMPACT_TOOL_KEEP` | 工具结果截断预算 |
| `MYCLAUDE_TUI_LOG_FILE` | TUI 日志路径 |
| `ANTHROPIC_API_KEY` | Anthropic（兼容）API 密钥 |
| `ANTHROPIC_BASE_URL` | Anthropic SDK 读取的兼容端点地址 |

布尔型环境变量接受 `1/true/yes/on` 与 `0/false/no/off`。

---

## 工具重试规则

- 每次 `invoke_tool()` 默认只执行一次。Shell、文件写入、任务修改、笔记、子代理和 MCP 工具均不自动重试。
- `read_file`、`list_dir`、`glob`、`grep`、`task_get`、`task_list` 在工具类中声明 `max_retries = 2`。仅遇到临时阻塞（`BlockingIOError` 或 `transient_error`）或限流（`RateLimitedError` 或 `rate_limited`）时，分别等待 2 秒和 4 秒后重试。超时、拒绝授权、参数错误和普通运行错误直接返回。
- 同一次调用只发送一个最终成功或失败事件。失败事件的 `attempt` 从 1 开始计数。结果通知失败会记入日志，保留工具的执行结果，不再调用工具。

## 🔐 权限模型

| 工具 | 默认策略 |
|---|---|
| `read_file`、`list_dir`、`glob`、`grep`、`note_save` | `allow` |
| `bash`、`write_file`、`edit_file`、`git_status`、`git_diff` | `ask` |
| `git_commit` | 每次单独审批，永久允许无效，拒绝优先 |
| 其他未登记工具（含任务工具、`spawn_agent`、MCP 工具） | `ask` |

权限预判和工具执行共用 `permissions/policy.py` 的 `evaluate()`。预判时向 `PermissionManager.evaluate()` 传入与执行时相同的 `workspace` 和 `session_id`。

1. 文件工具检查请求路径和解析链接后的真实路径，拒绝越界、敏感路径和存在多个硬链接的普通文件。目录列表隐藏这些条目。保护范围包括 `.env` 及其变体（保留 `.env.example`）、常见私钥、凭据文件、`.ssh`、`.aws`、`.git` 和 MyClaude 权限文件。按名称识别，无法判断任意文件内容是否包含密钥。
2. 命中 `bash` 拒绝规则或已有拒绝时直接拒绝。其余请求按项目授权、`bash` 允许规则、工具默认策略决定。自定义策略表中未登记的工具默认询问。
3. 对本可自动允许的 `bash` 命令，检测到敏感路径或目录外操作（绝对路径、`~`、`..`、`$HOME`、盘符等）时每次都需询问。Shell 检查依赖命令文本，无法隔离脚本、变量展开和间接访问。只在可信项目中授予 Shell 永久权限。

- 只有 `ask` 会发起审批。可选决策包括 `allow_once`、`always_allow`、`deny_once`、`always_deny`。
- 永久允许和拒绝保存在用户目录 `~/.myclaude/policies/<SHA-256>.toml` 的 `[always]` 表中。文件名取自规范化后的项目绝对路径，文件内标明项目目录。同一根目录的会话共享决策，父子目录、同名项目和移动后的项目分别授权。单次决策不写入缓存或文件。
- 升级后重启 Core。旧 `~/.myclaude/policy.toml` 保持原样，仅继承 `[always]` 中的拒绝。旧允许失效，按项目重新审批。Core 不加载仓库提供的授权。用 `myclaude permissions revoke TOOL` 撤销项目规则，下一次权限判断时生效。项目规则无法撤销旧全局拒绝。
- 项目策略文件损坏或记录的目录不匹配时，该项目暂停执行工具。若永久决策保存失败，允许仅对本次调用生效，拒绝在当前 Core 进程中继续有效。可检查策略目录的写权限及 Core 日志。
- 审批默认等待 60 秒，超时按拒绝处理。只有所属会话的连接可以答复。无效选项不会消耗审批请求，已答复或失效的审批不能再次使用。

---

## 🗂️ 数据目录

| 路径 | 用途 |
|---|---|
| `~/.myclaude/config.toml` | 全局配置 |
| `./.myclaude/config.toml` | 项目级参数，覆盖范围见加载优先级 |
| `~/.myclaude/logs/core.log` | 守护进程日志（10 MB × 5 轮转） |
| `~/.myclaude/logs/tui.log` | TUI 日志（5 MB × 3 轮转） |
| `~/.myclaude/traces/daemon.jsonl` | 默认追踪文件 |
| `~/.myclaude/myclaude-core.pid` | `core stop` 使用的 PID 文件 |
| `~/.myclaude/policy.toml` | 旧版全局拒绝规则，只读 |
| `~/.myclaude/policies/<SHA-256>.toml` | 每个项目一份永久策略，只由用户或 Core 管理，项目停用后可手动清理 |
| `~/.myclaude/sessions/<session-id>/` | `meta.json`、`thread.jsonl`、`summary.json`、`notes.md`、`runs/` |
| `~/.myclaude/agents/<name>.toml` | 全局 Agent 角色配置 |
| `./.myclaude/agents/<name>.toml` | 项目 Agent 角色配置 |
| `~/.myclaude/skills`、`./.myclaude/skills` | 全局 / 项目技能 |
| `~/.myclaude/context.md`、`./.myclaude/context.md` | 全局 / 项目上下文 |

主代理的任务保存在会话目录的 `.tasks/task_N.json`，运行事件保存在 `runs/<run-id>/events.jsonl`。子代理和无会话运行使用自己的运行目录。旧任务留在原位置。压缩时在会话目录写入 `summary_<ts>.md` 供回看，`summary.json` 供下一轮读取。原始对话和摘要包含正文，请保护好用户目录。

---

## 📁 项目结构

```
src/myclaude/
├── cli/              # CLI 客户端与会话、权限管理命令
├── core/
│   ├── app.py        # 守护进程入口：RPC 注册、总线、生命周期
│   ├── runner.py     # 单次 run 编排：上下文、工具注册表、事件、持久化
│   ├── resources.py  # 模型用量、预算及并发调度
│   ├── shell.py      # 本地命令与 Docker 沙箱
│   ├── workspace.py  # 会话根目录、允许范围与相对路径解析
│   ├── loop.py       # ReAct 循环：LLM ↔ 工具
│   ├── config.py     # 默认值 / TOML / .env / 环境变量
│   ├── context.py    # 消息上下文与 system prompt 组装
│   ├── agents/       # Agent 角色加载（planner / executor / reviewer）
│   ├── bus/          # 命令与事件模型、JSON-RPC envelope
│   ├── compact/      # 工具结果截断 + 六段式摘要压缩
│   ├── events/       # 内部事件总线与 events.jsonl 写入
│   ├── llm/          # AnthropicProvider（流式）与用量统计
│   ├── mcp/          # MCP 客户端与工具适配（实验）
│   ├── memory/       # context.md 读取
│   ├── permissions/  # 策略、审批、policy.toml
│   ├── session/      # 会话管理，thread / notes / meta 存储
│   ├── skills/       # SKILL.md 加载与内置技能
│   ├── subagent/     # spawn_agent / agent_result 与后台任务注册表
│   ├── task/         # JSON 任务清单
│   ├── tools/        # BaseTool、注册表、调用与内置工具
│   ├── trace/        # NDJSON 追踪
│   └── transport/    # TCP JSON-RPC 服务端 / 客户端、事件广播
└── tui/              # Textual 客户端
```

---

## 🧪 测试

```bash
uv run pytest
uv run pytest tests/unit -q
uv run python scripts/s1_selftest.py
```

- `tests/unit` 覆盖传输层、IPC 广播、任务管理、内置工具、追踪、stdout 渲染与 TUI 渲染。工具重试与结果通知的回归测试在 `tests/unit/test_tool_retry.py`。
- `tests/unit/test_permission_policy.py` 验证权限预判、实际审批和持久化规则的一致性。
- `tests/unit/test_sensitive_paths.py` 和 `tests/unit/test_project_permissions.py` 使用临时目录验证敏感路径、项目授权和旧策略兼容性。
- `tests/unit/test_session_access.py` 通过本地双客户端和临时会话目录验证关闭、断线、审批及事件归属。
- `tests/unit/test_cli_chat.py` 验证 CLI 交互审批、超时和退出。 `tests/unit/test_provider_failures.py` 验证模型配置错误、单次任务失败和 Core 存活。
- 双进程测试会真正启动一个 `python -m myclaude.core` 子进程（随机端口、日志重定向到 `daemon-test.log`）。
- `scripts/s1_selftest.py` 使用 FakeProvider，不需要 API key，验证工具调用链与事件顺序。
- `tests/unit/test_p1_*.py` 覆盖三批 P1 功能。真实容器验证另用 `uv run python scripts/p1_docker_selftest.py`，需要本机 Docker Linux 引擎和已缓存的镜像，具体步骤见 [P1.md](P1.md)。
- `tests/unit/test_p2_*.py` 验证会话任务、子代理结果、差异审批、搜索分页、模型路由、MCP 断线和 Git 提交隔离。Git 测试仅操作临时仓库。

---

- `tests/unit/test_p3_*.py` 覆盖工作流、代码理解和多代理协作，使用临时项目、本地子进程和模拟模型。

## 📄 License

仓库目前暂未包含 `LICENSE` 文件，发布或分发前请先补充许可证。
