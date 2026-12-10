# Doudou

中文 | [English](README.en.md)

**内核自研**的个人助手 Agent（`doudou.agent.react` 自研 ReAct 循环，不依赖 LangGraph / deepagents）。
支持自定义 **Tool**、**MCP**、**Agent Skill**、**子 Agent 委派**与**长期记忆**，可通过 **CLI / 内置 Web / 飞书长连接 / 常驻本地语音唤醒**（「豆豆」，唤醒前音频不出本机）交互，并内置 **FastAPI** REST / SSE 接口与统计回放页。

> 豆豆的名字来源于我家可爱的中华田园犬，我希望这个助手像我家豆豆一样陪伴大家。

<p align="center">
  <img src="docs/assets/doudou.png" alt="豆豆的卡通形象" width="220">
</p>

> 无需 API Key 即可验证完整 ReAct 链路：`uv run doudou ask "现在几点了？" --model scripted:demo`（支持 Windows / Linux / macOS）

---

## 1. 核心特性

| 维度 | 核心能力 |
| --- | --- |
| **自研引擎与子 Agent** | 自研 ReAct 循环（推理 → 工具调用 → 观察 → 收敛）、子 Agent 委派（`task`）、人在回路审批中介（`ApprovalBroker`，超时按拒绝） |
| **多端通道** | CLI 终端（`/` 命令菜单、`Shift+Enter` 换行、`Esc` 中断、流式思考展示）、内置 Web 聊天与统计页、飞书 WebSocket 长连接、**常驻本地语音唤醒**（离线 `sherpa-onnx` KWS + Silero VAD + DeepSeek ASR/流式 TTS + 随时打断） |
| **多模态图片输入** | Web 选图/粘贴截图、飞书图片/富文本图片、CLI `--image` / `/image` 与历史回放（单条最多 4 张，单张 ≤ 5 MiB） |
| **内置工具与浏览器** | 工作区代码读写与搜索（`workspace_*`，支持行号读取与 `.gitignore`）、联网搜索（Tavily / DeepSeek）、白名单 HTTP、Shell（默认关闭，Linux 支持 `bwrap` 沙箱）、Playwright CDP 操控本机 Chrome、配置自检（`my`） |
| **MCP 与 Skill 扩展** | 声明式接入 `stdio` / `http` / `sse` MCP server（工具收敛 + 失败降级）；`SKILL.md` 索引注入 + `read_skill` 按需加载与热重载 |
| **上下文与长期记忆** | token 预算、摘要压缩、大结果卸载落盘、`remember` 主动记录长期事实并淘汰同类旧记忆 |
| **持久化与定时任务** | SQLite / PostgreSQL 落库重启续聊；聊天中创建定时任务，到点由 `doudou serve` 触发并推送 |
| **安全与可观测性** | 路径边界与细粒度权限规则、工具默认拒绝、全量参数脱敏审计、按天/会话费用核算、运行轨迹逐步回放 |

---

## 2. 效果预览

### 本地语音唤醒：喊一声「豆豆」就能聊

待机仅在本地运行 3.3M Zipformer KWS + Silero VAD，**未唤醒不录音、不上传**；唤醒后静音自动断句，经 DeepSeek ASR 转写进入 ReAct 循环，回复通过 WebSocket TTS 流式播报，播报中说「停一下 / 别说了」（或 Windows 终端按 `Space` / `Enter` / `Esc`）即可打断。

```text
$ uv run doudou voice
豆豆语音助手已就绪 · 唤醒词：豆豆 · 播报打断词：豆豆停 / 停一下 / 别说了（或按 Space/Enter/Esc） · 音色：stella
待机监听中，请说“豆豆，...”
已唤醒 (豆豆)
你（语音）› 豆豆，现在几点了？
豆豆 › 现在是 2026 年 11 月 20 日 17 点 42 分。
```

### Web 对话与小狗团队（子 Agent）

`doudou serve` 启动后访问 `http://127.0.0.1:8000/` 即可使用内置聊天页（无外部 CDN），主 Agent 可通过 `task` 将复杂任务委派给独立上下文与权限的子 Agent 小狗团队（黑豆 / 白豆 / 金豆）：

<p align="center">
  <img src="image/team.jpg" alt="Web 对话：豆豆与小狗团队（子 Agent）介绍" width="820">
</p>

### 飞书流式卡片、联网搜索与人在回路

飞书通道使用流式卡片展示工具调用痕迹；遇到有副作用的操作会弹出独立确认卡片，点「同意执行」才真正执行：

<p align="center">
  <img src="image/飞书对话1.png" alt="飞书对话：查看已装载的工具" width="820">
</p>

<p align="center">
  <img src="image/飞书对话2.png" alt="飞书对话：执行命令前的人工确认" width="820">
</p>

<p align="center">
  <img src="image/飞书对话3.png" alt="飞书对话：联网搜索今日新闻" width="820">
</p>

---

## 3. 快速开始

### 3.1 零配置离线试跑（无需 API Key）

```bash
uv sync
uv run doudou tools list                                  # 查看已装载工具
uv run doudou ask "现在几点了？" --model scripted:demo      # 单轮带工具调用的 ReAct 对话
uv run doudou chat --model scripted:demo                   # 交互式多轮对话
```

`scripted:demo` 是内置确定性离线模型（`doudou.agent.testing`），无需联网即可验证完整 ReAct 循环。

### 3.2 初始化并接入真实模型

一键脚本（同步全部依赖、创建 `.env` 并初始化 `~/.doudou`）：

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File scripts/dev.ps1
```

```bash
# Linux / macOS
bash scripts/dev.sh
```

或手工执行（按需加 `--extra feishu / voice / browser / anthropic / deepseek`）：

```bash
uv sync --all-extras
uv run doudou init
```

在 `~/.doudou/.env`（仓库内运行时当前目录 `.env` 优先）填入模型与密钥：

```dotenv
DOUDOU_MODEL_PRIMARY=openai:gpt-5.5
DOUDOU_MODEL_API_KEY=sk-...
```

> 兼容 OpenAI 协议的网关统一使用 `openai:<模型名>` + `model.base_url`，详见 [`docs/configuration.md`](docs/configuration.md)。环境变量统一遵循 `DOUDOU_<配置路径>` 规则；如需使用仓库内 `config/`，运行时加 `--config-dir ./config`。

校验并开始对话：

```bash
uv run doudou config check
uv run doudou chat          # 终端交互（默认复用/托管本地 serve）
uv run doudou serve         # 常驻服务（HTTP / Web UI / 飞书 / 定时任务）
```

---

## 4. 按需启用能力

- **HTTP 服务与内置 Web UI**：运行 `uv run doudou serve`（默认 `127.0.0.1:8000`）。
  - 页面：`/` 聊天页（流式 Markdown、思考过程折叠、审批卡片）、`/stats` 统计与轨迹回放页、`/docs` OpenAPI。
  - 核心接口：`POST /api/v1/chat`、`POST /api/v1/chat/stream`（SSE）、`/api/v1/threads`、`/api/v1/tools`、`/api/v1/audit`、`/api/v1/usage`、`/api/v1/traces`、`/api/v1/stats`、`/api/v1/scheduled`、`/api/v1/health`。
  - 配置 `DOUDOU_API_TOKEN` 后，除健康检查外均要求 `Authorization: Bearer <token>`。
- **常驻本地语音唤醒**：`uv sync --extra voice`，凭据填 `DOUDOU_CHANNELS_VOICE_API_KEY`（留空复用 DeepSeek Key）。
  - 常用命令：`doudou voice devices`（看设备编号）、`doudou voice download-models`（预下载模型）、`doudou voice [--no-confirm]`（启动监听）。
  - 外放音箱建议保持 `interrupt_with_wake_word: false` 防自激；戴耳机可开启，喊唤醒词直接打断。配置项见 `config/config.example.yaml` 的 `channels.voice` 段。
- **飞书通道**：`uv sync --extra feishu`，在 `.env` 配 `DOUDOU_CHANNELS_FEISHU_ENABLED=true`、`DOUDOU_CHANNELS_FEISHU_APP_ID`、`DOUDOU_CHANNELS_FEISHU_APP_SECRET`，飞书开放平台开启**长连接接收事件**并订阅 `im.message.receive_v1`（需同时开通 `im:message.p2p_msg:readonly` / `im:message.group_at_msg:readonly` 权限），随 `doudou serve` 托管。详见 [`docs/channels.md`](docs/channels.md)。
- **联网与浏览器操控**：
  - `web_search`：在 `.env` 配置 `DOUDOU_TOOLS_WEB_SEARCH_PROVIDER=tavily|deepseek` 与 `DOUDOU_TOOLS_WEB_SEARCH_API_KEY`。
  - `http_request`：在 `config.yaml` 配置 `tools.http.allowed_domains`（自动拦截内网/回环 IP 防 SSRF）。
  - 本机 Chrome 操控：`uv sync --extra browser`，设置 `tools.browser.enabled: true`（通过 Playwright CDP 连接，默认保留独立登录态并附带 [`skills/browser-browsing/SKILL.md`](skills/browser-browsing/SKILL.md) 指引）。
- **MCP / Skill / 长期记忆 / 定时任务**：
  - **MCP**：在 `config.yaml` 的 `mcp.servers` 声明（支持 `${ENV}`、`include_tools`/`exclude_tools`、`read_only`），详见 [`docs/mcp.md`](docs/mcp.md)。
  - **Skill**：在 `~/.doudou/skills/<name>/SKILL.md` 添加技能，仅索引进提示词、按需 `read_skill` 加载，详见 [`docs/skills.md`](docs/skills.md)。
  - **长期记忆**：`agent.memory_files` 第一个文件（默认 `~/.doudou/config/AGENTS.md`）供 `remember` 回写并自动淘汰同类旧记忆；上下文预算旋钮在 `context` 段。
  - **定时任务**：聊天中直接用自然语言创建（如「每天 9 点提醒我看邮件」），由 `doudou serve` 托管触发并推送，详见 [`docs/scheduler.md`](docs/scheduler.md)。

---

## 5. 常用命令

```bash
uv run doudou init                         # 初始化 ~/.doudou（配置/数据/工作区/Skill）
uv run doudou serve [--port 8000]          # 启动常驻服务（HTTP / Web / 飞书 / 定时任务）
uv run doudou chat                         # 终端交互式对话（支持 / 命令菜单与 /image）
uv run doudou ask "问题" [--quiet] [-i a.png]  # 单轮对话（支持附带最多 4 张图片）
uv run doudou voice [--no-confirm]         # 启动本地常驻语音助手（唤醒词：豆豆）
uv run doudou tools list [--args]          # 查看已装载工具与未启用分组原因
uv run doudou mcp list / check <name>      # 查看与探测 MCP server
uv run doudou skills list / check / reload # 管理与热重载 Skill
uv run doudou config show / check / path   # 查看脱敏配置、健康自检与路径解析
make lint / test / fmt                     # 代码规范、mypy --strict 与离线测试
```

---

## 6. 架构与文档

![Doudou 架构总览，包含本地语音唤醒、转写与流式播报](docs/assets/architecture.png)

> 矢量源文件：[`docs/assets/architecture.svg`](docs/assets/architecture.svg)。

设计原则：**通道与 Agent 解耦**（编排集中在 `gateway`）、**能力可插拔**（工具 / MCP / Skill 配置驱动）、**Client / Serve 分离**（`chat` / `threads` / `voice` 统一经 `doudou serve` 共享历史与能力，仅一次性 `doudou ask` 单进程运行）。

默认运行时目录位于 `~/.doudou`（可用 `DOUDOU_HOME` 覆盖）：

```text
~/.doudou/
├─ .env          # 模型与通道密钥
├─ config/       # config.yaml、prompts/system.md、AGENTS.md（长期记忆）
├─ data/         # SQLite 数据库、浏览器 profile、语音模型
├─ workspace/    # workspace_* 工具的安全工作区边界
└─ skills/       # Agent Skills
```

| 文档 | 内容 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 分层架构、源码目录与数据流 |
| [docs/configuration.md](docs/configuration.md) | 配置项、优先级、环境变量与图片输入 |
| [docs/channels.md](docs/channels.md) | 飞书通道接入、权限排查与时序 |
| [docs/tools.md](docs/tools.md) | 内置工具清单与自定义工具开发规范 |
| [docs/mcp.md](docs/mcp.md) | MCP server 配置与工具装配 |
| [docs/skills.md](docs/skills.md) | Skill 目录规范与编写指引 |
| [docs/scheduler.md](docs/scheduler.md) | 定时任务用法、投递规则与触发语义 |
| [docs/security.md](docs/security.md) | 鉴权、密钥、路径权限、审批与审计 |
| [docs/observability.md](docs/observability.md) / [docs/performance.md](docs/performance.md) | 观测设计与容量压测 |
| [CHANGELOG.md](CHANGELOG.md) | 变更记录 |

---

## 许可证

[MIT](LICENSE) © 2026 Jiang Le
