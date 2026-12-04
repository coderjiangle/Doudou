# Doudou

中文 | [English](README.en.md)

**内核自研**的个人助手 Agent（`doudou.agent.react` 的 ReAct 循环）。

支持自定义 **Tool**、**MCP**（Model Context Protocol）、**Skill**（Agent Skills 标准），
并通过**飞书（Lark）通道**与用户对话。还内置**常驻本地语音唤醒**：喊一声「豆豆」就能对话，
唤醒前音频不出本机，播报中还能随时打断。需要网络服务时使用 **FastAPI** 对外暴露 REST / SSE 接口。

> 豆豆的名字来源于我家可爱的中华田园犬，我希望这个助手像我家豆豆一样陪伴大家。

<p align="center">
  <img src="docs/assets/doudou.png" alt="豆豆的卡通形象" width="240">
</p>

> 不需要 API Key 就能验证完整链路：`uv run doudou ask "现在几点了？" --model scripted:demo`
>
> Windows / Linux / macOS 都支持；两个平台的启动脚本与命令示例见 §4。

---

## 1. 核心能力

| 能力 | 实现方式 | 对应模块 |
| --- | --- | --- |
| ReAct 循环 | 自研：推理 → 工具调用 → 观察 → 收敛 | `doudou.agent.react` |
| 工具调用 | LangChain `@tool` + 注册表装配 | `doudou.tools` |
| 多轮会话 | 会话→thread 映射 + 内存历史 | `doudou.gateway` |
| CLI 通道 | rich 渲染流式输出、工具日志与 `/` 命令补全菜单 | `doudou.channels.cli_channel` |
| 人在回路 | `interrupt_on` + 终端确认 | `doudou.agent.react` |
| HTTP API | FastAPI + SSE + 落库 + Bearer 鉴权 | `doudou.api` |
| 会话持久化 | 消息/线程/渠道绑定落库，重启可续 | `doudou.storage` |
| 实用工具集 | 检索 / 抓取 / 工作区文件 / 命令执行，默认拒绝 | `doudou.tools.builtin` |
| 浏览器操控 | Playwright CDP 连接本机 Chrome：网页浏览、视频播控、窗口最大化 | `doudou.tools.builtin.browser` |
| 配置自检 | `my` 工具按需查询模型、限制、工具清单与密钥状态（只读） | `doudou.tools.builtin.self_config` |
| 飞书通道 | 长连接收事件 + 流式卡片 + 群里共享上下文 | `doudou.channels.feishu` |
| **语音唤醒** | 本地 `sherpa-onnx` KWS + Silero VAD 离线监听；未唤醒不上传音频 | `doudou.channels.voice` |
| 语音对话 | 唤醒后 DeepSeek ASR 转写 + WebSocket TTS 边生成边播报 | `doudou.channels.voice` |
| 语音打断 | 播报中说打断词；Windows 终端可按 Space / Enter / Esc 立即打断 | `doudou.channels.voice` |
| 图片输入 | Web 选图 / 粘贴截图、飞书图片 / 富文本图片、CLI `--image` / `/image`、历史回放 | `doudou.agent.messages` |
| 消息总线 | 按会话串行、跨会话并发、积压拒绝 | `doudou.gateway.bus` |
| MCP 工具 | stdio / http / sse，工具面收敛 + 失败降级 | `doudou.mcp` |
| Skill 渐进式加载 | 索引注入 + `read_skill` 按需读 + 热重载 | `doudou.skills` |
| 上下文工程 | token 预算、摘要压缩、大结果卸载、长期记忆 | `doudou.agent.context` |
| 权限与子 Agent | 路径权限 + 子 Agent 委派 + 跨重启确认 | `doudou.agent.permissions` |
| 确认中介 | 超时按拒绝、决策复用、落库审计 | `doudou.agent.approvals` |
| 审计日志 | 工具调用全量留痕（参数打码 + 截断） | `doudou.observability.audit` |
| 成本核算 | 按天×会话的 token/费用、日预算告警 | `doudou.observability.cost` |
| 运行轨迹 | 一次运行一行落库（步骤明细 JSON），自建统计页可回放 | `doudou.observability.traces` |
| 定时任务 | 聊天里创建，到点过一遍 LLM 再推送；不绑定会话 | `doudou.scheduler` |

## 1.1 立刻可跑（不需要任何 API Key）

```bash
uv run doudou config check                                       # 校验配置
uv run doudou tools list                                         # 看已装载的工具
uv run doudou ask "现在几点了？" --model scripted:demo            # 跑一轮带工具调用的对话
uv run doudou chat --model scripted:demo                         # 交互式多轮
```

`scripted:demo` 是内置的确定性离线模型（`doudou.agent.testing`）：它会按关键词决定是否
调用 `now` 工具，因此**完整的 ReAct 循环（推理 → 工具调用 → 观察 → 收敛）无需联网即可验证**。
接入真实模型只需在 `.env` 里配好 `DOUDOU_MODEL_PRIMARY` 与对应 API Key。

## 1.2 效果预览

### 语音唤醒：喊一声「豆豆」就能聊

默认唤醒词是「豆豆」。待机时**只有本地模型在听**（3.3M Zipformer KWS + Silero VAD），
没有唤醒词就不录音、不上传；唤醒后自动按静音断句，把这一句交给 DeepSeek ASR，
再由同一套 ReAct 循环处理。回复通过 WebSocket TTS 边生成边从音箱播出，
播报中可以直接说「停一下」；Windows 终端里还能按 `Space` / `Enter` / `Esc` 打断。

```text
$ uv run doudou voice
豆豆语音助手已就绪 · 唤醒词：豆豆 · 播报打断词：豆豆停 / 停一下 / 别说了（或按 Space/Enter/Esc） · 音色：stella
待机监听中，请说“豆豆，...”
已唤醒 (豆豆)
你（语音）› 豆豆，现在几点了？
豆豆 › 现在是 2026 年 11 月 20 日 17 点 42 分。
```

配置、设备选择与打断规则见 §4.4。

### Web 对话与小狗团队（子 Agent）

主 Agent「豆豆」不仅能独当一面，还能通过 `task` 工具将复杂任务拆解委派给子 Agent 小狗团队（黑豆、白豆、金豆），各自拥有独立的上下文窗口与工具权限。浏览器访问 `http://127.0.0.1:8000/` 即可直接在内置聊天页中体验：

<p align="center">
  <img src="image/team.jpg" alt="Web 对话：豆豆与小狗团队（子 Agent）介绍" width="820">
</p>

### 飞书卡片与人在回路

日常对话直接回一张卡片，工具调用过程留在卡片上；碰到有副作用的操作会单独弹一张确认卡片，
点「同意执行」才真正执行 —— 确认按钮背后是 `ApprovalBroker`，超时按拒绝处理。

<p align="center">
  <img src="image/飞书对话1.png" alt="飞书对话：查看已装载的工具" width="820">
</p>

<p align="center">
  <img src="image/飞书对话2.png" alt="飞书对话：执行命令前的人工确认" width="820">
</p>

## 2. 架构总览

![Doudou 架构总览，包含本地语音唤醒、转写与流式播报](docs/assets/architecture.png)

> 可编辑的矢量源文件：[`docs/assets/architecture.svg`](docs/assets/architecture.svg)。

设计原则：

- **通道与 Agent 解耦**：通道只负责「收消息 / 发消息」，所有编排逻辑集中在 `gateway`。
- **能力可插拔**：工具、MCP server、Skill 均通过配置声明，不写死在代码里。
- **配置驱动**：`config/*.yaml` 描述 Agent、子 Agent、MCP、通道；环境变量与密钥走 `.env`。
- **Client / Serve 分离与引擎复用**：`doudou serve` 托管飞书长连接、HTTP API/Web 与定时任务；`doudou chat` / `doudou threads` / `doudou voice` 默认作为本地客户端通过 HTTP/SSE 连接（或随用随关临时拉起）`doudou serve`，共享同一套 gateway、ReAct 引擎与持久化历史（也支持 `--local` 与 `doudou ask` 单进程运行）。

## 3. 目录结构

```
Doudou/
├─ config/                    # 声明式配置（可提交，密钥放 .env）
│  ├─ config.example.yaml     # 主配置模板（含子 Agent 与 MCP server 清单）
│  └─ prompts/system.md       # 主 Agent 系统提示词模板
├─ docs/                      # 设计文档
├─ skills/                    # Agent Skills（每个子目录一个 SKILL.md）
├─ deploy/                    # 部署相关（Docker / K8s）
├─ scripts/                   # 开发脚本
├─ src/doudou/
│  ├─ cli/                    # 命令行入口
│  ├─ config/                 # 配置加载与校验
│  ├─ agent/                  # ReAct 循环、提示词、上下文工程、权限、确认、子 Agent
│  ├─ tools/                  # 工具注册表与内置工具
│  ├─ mcp/                    # MCP 客户端与生命周期
│  ├─ skills/                 # Skill 发现与索引
│  ├─ channels/               # 通道实现（feishu / cli / voice）
│  ├─ gateway/                # 会话路由、消息总线、运行器
│  ├─ scheduler/              # 定时任务：时间表达、投递目标、轮询触发
│  ├─ api/                    # FastAPI 应用与路由
│  ├─ storage/                # 持久化（typing / 消息 / 通道绑定）
│  ├─ observability/          # 日志、链路追踪、指标
│  ├─ security/               # 鉴权与密钥处理
│  └─ utils/                  # 通用工具
└─ tests/                     # 单元 + 集成测试
```

各目录职责详见 [`docs/architecture.md`](docs/architecture.md)。

运行时默认目录由 `doudou init` 创建在 `~/.doudou`（可用 `DOUDOU_HOME` 覆盖）：

```text
~/.doudou/
├─ .env          # 模型 / 通道密钥
├─ config/       # config.yaml、prompts/system.md、AGENTS.md
├─ data/         # SQLite、浏览器 profile、语音模型
├─ workspace/    # workspace_* 工具的工作边界
└─ skills/       # Agent Skills
```

## 4. 快速开始

### 4.1 零配置先跑起来（离线，不需要 API Key）

```bash
uv sync

uv run doudou tools list                                  # 已装载的工具
uv run doudou ask "现在几点了？" --model scripted:demo      # 一轮带工具调用的对话
uv run doudou chat --model scripted:demo                   # 交互式多轮
```

`scripted:demo` 是内置的确定性离线模型，会按关键词决定是否调用 `now` 工具，
因此完整的 ReAct 循环（推理 → 工具调用 → 观察 → 收敛）无需联网即可验证。

首次使用建议初始化默认目录：

```bash
uv run doudou init
```

它会在 `~/.doudou` 下创建配置、数据、工作区与 Skill 目录。

### 4.2 接入真实模型

先准备配置。两个平台各有一键脚本，做的是同一件事（同步依赖、创建 `.env`、初始化 `~/.doudou`）：

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File scripts/dev.ps1
```

```bash
# Linux / macOS
bash scripts/dev.sh
```

手工等价步骤：

```bash
uv sync --all-extras
uv run doudou init
```

配置写入 `~/.doudou/config/config.yaml`（MCP server 清单也在这个文件里，见 §4.7），
密钥写入 `~/.doudou/.env`。在仓库内运行时，当前目录的 `.env` 优先于 `~/.doudou/.env`。
如果仍想使用仓库里的 `config/`，运行时显式加 `--config-dir ./config`。

然后在 `.env` 里设置 `DOUDOU_MODEL_PRIMARY` 与对应的 API Key，例如：

```dotenv
DOUDOU_MODEL_PRIMARY=openai:gpt-5.5
DOUDOU_MODEL_API_KEY=sk-...
```

所有环境变量都是 `DOUDOU_` + `config.yaml` 路径，完整规则见
[`docs/configuration.md`](docs/configuration.md) §1。

```bash
uv run doudou config check          # 校验配置与凭据，输出可操作的问题清单
uv run doudou chat
```

非 OpenAI 厂商需要装对应集成包：`uv sync --extra anthropic` / `--extra deepseek`。

飞书、本地语音与浏览器操控是可选的，依赖也拆成了 extras；开发脚本和 `make install`
默认装全部，手工同步时按需选择：

```bash
uv sync --extra feishu --extra voice --extra browser
```

**兼容 OpenAI 协议的网关**（自建服务、聚合平台）统一用 `openai:` 前缀 + `base_url`，
不需要额外的 provider 包：

```yaml
model:
  primary: openai:<网关上的模型名>
  base_url: https://<网关域名>/v1
```

详见 [`docs/configuration.md`](docs/configuration.md) 的「接入兼容 OpenAI 协议的网关」。

### 4.3 开启联网能力（可选）

默认配置下**联网工具不注册**：没有凭据的工具只会占提示词、诱导模型乱试。
想启用就补上对应的钥匙：

```dotenv
# 联网检索：provider 决定用哪家服务，key 都放在同一个配置路径
#   tavily   → 到 Tavily 控制台申请
#   deepseek → DeepSeek 自研搜索（按次计费）
DOUDOU_TOOLS_WEB_SEARCH_PROVIDER=deepseek    # tavily | deepseek（大小写不敏感）
DOUDOU_TOOLS_WEB_SEARCH_API_KEY=sk-...
```

```yaml
# ~/.doudou/config/config.yaml —— 出站抓取的域名白名单
tools:
  http:
    allowed_domains:
      - docs.python.org      # 含任意子域
      - "*.github.com"       # 只含子域
```

| 工具 | 启用条件 |
| --- | --- |
| `web_search` | `DOUDOU_TOOLS_WEB_SEARCH_API_KEY` 非空（provider 只决定调哪家服务） |
| `http_request` | `tools.http.allowed_domains` 非空，且目标域名命中（解析到内网地址也会被拒） |

配置好之后，在飞书里问一句就会走搜索，卡片上能看到 `web_search` 的调用痕迹与结果来源：

<p align="center">
  <img src="image/飞书对话3.png" alt="飞书对话：联网搜索今日新闻" width="820">
</p>

```bash
uv run doudou tools list          # 看哪些工具已装载、哪些分组未启用及原因
uv run doudou config check        # 一次性检查配置、凭据、工具与 Skill
```

### 4.4 常驻本地语音唤醒（推荐）

「豆豆」是一条**常驻**的语音通道：启动后一直待机，喊一声就能像在飞书里一样使用全部工具。
先安装语音可选依赖（发布包用 `pip install "doudou-agent[voice]"`）：

```bash
uv sync --extra voice
```

它采用**本地离线唤醒 + 云端精转写与流式合成**架构：

1. **待机**：仅本地 `sherpa-onnx`（3.3M Zipformer KWS + `Silero VAD`）监听唤醒词（默认「豆豆」），**未唤醒时不上传任何音频**；
2. **唤醒与断句**：听到唤醒词后进入采集态，说完后静音超过 `silence_duration_seconds` 自动断句；
3. **识别与执行**：音频送 DeepSeek ASR 转写，剥离唤醒词后进入同一套 ReAct 循环、工具与确认机制；
4. **流式播报**：DeepSeek WebSocket TTS 边生成边从音箱播出，首字延迟更低；
5. **随时打断**：播报过程中说「豆豆停 / 停一下 / 别说了」立即停止并回到待机；Windows 终端里还可按
   `Space` / `Enter` / `Esc` 打断。戴耳机时可设 `interrupt_with_wake_word: true`，喊「豆豆」直接打断并接着说下一句。

```yaml
# ~/.doudou/config/config.yaml
channels:
  voice:
    enabled: true
    wake_words: ["豆豆"]
    wake_homophones: ["豆豆", "逗逗", "都都"]  # 常见同音/近音词，提高唤醒率
    strict_wake_prefix: false         # 设为 true 可开启转写前缀二次校验
    silence_duration_seconds: 0.9     # 说完话后静音超过该秒数自动断句
    barge_in_enabled: true            # 播报期间允许打断
    interrupt_words: ["豆豆停", "停一下", "别说了"]
    interrupt_with_wake_word: false   # 外放音箱保持 false 防自激；戴耳机可改 true
    voice_id: stella                  # stella（女声）| tide（男声）
    input_device: null                # 留空用系统默认，可用 doudou voice devices 查看编号
    output_device: null               # 若默认输出是耳机而你想走音箱，可填对应设备编号
    models_dir: ~/.doudou/data/models/voice
```

语音接口凭据可在 `.env` 中配置 `DOUDOU_CHANNELS_VOICE_API_KEY`（未单独设置时自动复用 DeepSeek 模型或搜索 Key）。
首次启动会自动下载本地 VAD/KWS 模型，也可以提前下载：

```bash
uv run doudou voice devices           # 查看可用麦克风与音箱设备编号
uv run doudou voice download-models   # 预下载本地 VAD/KWS 模型并生成唤醒词表
uv run doudou voice                   # 启动常驻语音监听（高危工具仍需终端确认）
uv run doudou voice --no-confirm      # 免确认模式：有副作用的工具不再询问
```

> 外放音箱建议保持 `interrupt_with_wake_word: false` 并适当调大 `cooldown_seconds`，
> 避免音箱自己的声音触发唤醒；戴耳机时打开 `interrupt_with_wake_word`，打断后不用再喊一遍唤醒词。

### 4.5 HTTP 服务

```bash
uv run doudou serve                 # 默认 127.0.0.1:8000，接口前缀 /api/v1
uv run doudou serve --port 9000 --reload
```

启动后：

| 接口 | 说明 |
| --- | --- |
| `POST /api/v1/chat` | 单轮对话，一次返回完整答复 |
| `POST /api/v1/chat/stream` | SSE 流式：`start → (reasoning_delta\|delta\|tool_call\|tool_result)* → done`；`show_reasoning: true` 开启思考增量 |
| `GET /api/v1/threads` / `GET /api/v1/threads/{id}` | 会话列表 / 会话详情（含完整历史） |
| `GET /api/v1/threads/{id}/context` | 上下文占用、预算与压缩明细（排查用） |
| `DELETE /api/v1/threads/{id}` | 删除会话（连同其审计 / 用量 / 轨迹 / 确认与渠道绑定） |
| `GET /api/v1/tools` | 工具清单 |
| `GET /api/v1/audit` / `GET /api/v1/usage` | 审计记录 / token 与费用用量 |
| `GET /api/v1/traces` / `GET /api/v1/traces/{run_id}` | 运行轨迹列表（分页 `limit`+`offset`，返回 `total`） / 单次运行的逐步回放（可 `?thread_id=`） |
| `GET /api/v1/stats` | 运行量·成功率·工具分布·确认比例·token/费用趋势（可 `?thread_id=` 只看单会话） |
| `GET /api/v1/scheduled` | 定时任务列表（只读；创建/取消在聊天里用 `schedule_*` 工具） |
| `GET /api/v1/health` / `/health/ready` | 健康 / 就绪检查（**不需要鉴权**） |
| `GET /` | 内置聊天页（会话列表 + 流式对话） |
| `GET /stats` | 内置统计页（轨迹回放 + 图表，不依赖外部 CDN） |
| `GET /docs` | OpenAPI 交互文档 |

> 浏览器直接打开 `http://127.0.0.1:8000/` 就是内置聊天页（效果预览见 §1.2）：左侧是历史会话，顶部显示
> 当前模型与工具数，回复走 `/chat/stream` 流式输出并按 Markdown 渲染（标题、列表、表格、
> 代码块）；工具调用显示成 chips，结果默认折叠。需要确认的工具（写文件、`shell_exec`）
> 会在输入框上方弹出「同意 / 拒绝」卡片。`?thread=<id>` 可以直接打开某个会话。
> 模型返回的思考内容会在回复上方实时显示，答复完成后折叠；可在「设置 → 显示思考过程」关闭。
> 右上角「统计」进入内置统计页 `http://127.0.0.1:8000/stats`：运行量与成功率、token/费用趋势、
> 工具调用分布、人工确认比例，点开单次运行可逐步回放（推理文本 + 工具调用）。
> 开启 `DOUDOU_API_TOKEN` 后，点右上角「设置」填入令牌即可；页面不依赖任何外部 CDN。

会话历史默认落库（`storage.history: database`），**进程重启后同一 thread 仍可续聊**。
设置 `DOUDOU_API_TOKEN` 后，除健康检查外的接口都要求
`Authorization: Bearer <token>`。

```powershell
# Windows PowerShell 里要写 curl.exe：curl 是 Invoke-WebRequest 的别名，没有 -X/-d。
curl.exe -X POST http://127.0.0.1:8000/api/v1/chat -H "Content-Type: application/json" `
  -d '{"message":"现在几点了？"}'
```

```bash
curl -X POST http://127.0.0.1:8000/api/v1/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"现在几点了？"}'
```

### 4.6 接入飞书（可选）

飞书通道用 **WebSocket 长连接**，不需要公网地址、不需要内网穿透；接入后的效果见 §1.2。
先安装飞书可选依赖（发布包用 `pip install "doudou-agent[feishu]"`）：

```bash
uv sync --extra feishu
```

```dotenv
# .env
DOUDOU_CHANNELS_FEISHU_ENABLED=true
DOUDOU_CHANNELS_FEISHU_APP_ID=cli_xxxxxxxx
DOUDOU_CHANNELS_FEISHU_APP_SECRET=xxxxxxxx
```

飞书开放平台里把事件订阅设为「**使用长连接接收事件**」并订阅
`im.message.receive_v1`，然后 `uv run doudou serve` —— 长连接随服务一起托管。

⚠️ **消息类权限必须开对**：私聊要 `im:message.p2p_msg:readonly`，群里 @ 要
`im:message.group_at_msg:readonly`。只开 `im:message` 的话，长连接会正常建立、
控制台「验证长连接」也会显示成功，但**一条消息都收不到**（飞书按权限过滤推送）。
权限/事件改完记得重新发布版本。排查顺序见
[`docs/channels.md`](docs/channels.md) 的 §2.12。

会话隔离默认是「**同一个群共享一个上下文**」（`isolate_by_thread: false`），
群里的助手像一个同事。完整步骤、@ 判定、卡片流式与已知限制见
[`docs/channels.md`](docs/channels.md)。

### 4.7 接入 MCP（可选）

MCP 让工具来源从「写死在代码里」变成「配置声明」：在 `~/.doudou/config/config.yaml` 的
`mcp.servers` 里加一项（那里有可抄的模板），然后：

```bash
uv run doudou mcp list          # 看每个 server 拉到了什么
uv run doudou mcp check github  # 单独探测一个
uv run doudou tools list        # Agent 实际装载的工具（含 MCP）
```

清单支持 `${ENV}` 占位（密钥留在 `.env`）、`include_tools` / `exclude_tools`
收敛工具面、`read_only` 声明免确认。三种 transport：`stdio` / `http` / `sse`。

> ⚠️ 适配器的 MCP 工具是**无状态**的 —— **每次调用都会新建 session**。
> 对 `stdio` 就是每次调用重新拉起子进程，`npx`/`uvx` 那类会到秒级；
> 需要频繁调用优先用 `http`。详见 [`docs/mcp.md`](docs/mcp.md) §4。

### 4.8 编写 Skill（可选）

在 `skills/<name>/SKILL.md` 写一个带 frontmatter 的技能即可扩展能力，
无需改代码：

```markdown
---
name: my-skill
description: 做什么 + 什么时候用（这句决定它会不会被加载）
---

# 正文：步骤、注意事项、该调用哪些工具
```

**只有索引（name + description）会进系统提示词**；正文由模型判断需要时调
`read_skill` 读取 —— 所以技能可以写得很长，不会一直占着上下文预算。

```bash
uv run doudou skills list                 # 索引 + 正文大小 + 附件数
uv run doudou skills show research --body # 看详情与正文
uv run doudou skills check                # 校验（有错则非零退出）
uv run doudou skills reload               # 重新扫描（HTTP 侧会热更新提示词）
```

详见 [`docs/skills.md`](docs/skills.md)。

### 4.9 让它记住你（长期记忆）

`agent.memory_files` 指向的文件会**每轮**注入系统提示词；**只有第一个**是助手的回写目标：

```yaml
agent:
  memory_files:
    - ~/.doudou/config/AGENTS.md   # 助手记忆：remember 只写这里
```

助手也能自己记 —— 说「记住我不喜欢大段贴原文」时它会调用 `remember` 工具追加到**第一个**文件，
**并立刻刷新提示词**（写操作有副作用，默认需要确认）。

项目规范那类**给人看**的文档（例如仓库根的 `AGENTS.md`）不要放进来：它每轮都会占上下文，
还会被助手的手写笔记污染。想让助手也知道某些约定，就单独写一份用户偏好文件列进来。

### 4.10 长会话与上下文预算

三个旋钮在 `context` 段，决定「窗口有多大」：

```yaml
context:
  max_input_tokens: 80000        # 送进模型的历史 token 预算（最关键的一个数）
  summarize_threshold_ratio: 0.7 # 用量超过预算这个比例时压缩
  offload_threshold_bytes: 20000 # 单条工具结果超过它落盘，只留预览 + 路径
```

默认 80000 刻意保守；**100 万上下文的大模型应该调高**（例如 300000）。
压缩**不会删除原文** —— 库里的完整历史始终可用：

```bash
curl http://127.0.0.1:8000/api/v1/threads/{thread_id}/context
```

### 4.11 其他入口
```bash
uv run doudou ask "问题" --quiet     # 只输出最终答复，便于脚本调用
```

### 4.12 定时任务

在任意通道里直接说「每天 9 点提醒我看邮件」「半小时后提醒我一下」，Agent 会建好任务；
到点由 **`doudou serve` 进程**过一遍 LLM，把结果推到目标会话：

- 飞书群 → 推给那个群；飞书私聊 → 推给那条私聊；CLI / Web → 推给飞书私聊；
- **任务不绑定会话**；触发的运行落在**目标会话**的同一个 thread 上，历史自然衔接；
- 触发时**没有可推送目标**（如飞书私聊从没聊过）→ **跳过本次**（不跑模型、不推送）。

```bash
uv run doudou serve                        # 定时任务由常驻服务托管
uv run doudou ask "帮我建一个每天9点提醒站会的任务"   # 也可以在 CLI 里建
curl http://127.0.0.1:8000/api/v1/scheduled # 只读查看现有任务
```

完整规则、时间写法与限制见 [`docs/scheduler.md`](docs/scheduler.md)。

### 4.13 操控本机 Chrome 浏览器（可选）

通过 Playwright CDP 连接本机 Google Chrome（默认关闭），支持打开网页、提取编号化可交互元素、点击填表、控制 HTML5 音视频播放以及调整浏览器窗口大小。
先安装浏览器可选依赖（发布包用 `pip install "doudou-agent[browser]"`）：

```bash
uv sync --extra browser
```

```yaml
# ~/.doudou/config/config.yaml
tools:
  browser:
    enabled: true
    cdp_url: http://127.0.0.1:9222
    auto_launch: true                 # 未检测到调试端口时自动拉起独立 Chrome 窗口
    user_data_dir: ~/.doudou/data/browser-profile   # 独立配置目录，保留登录态且退出豆豆不关窗
    allowed_domains: []               # 空列表表示允许访问任意 http/https 网址
```

- **主要工具**：`browser_open`、`browser_tabs`、`browser_close_tab`、`browser_read_page`、`browser_click`、`browser_type`、`browser_scroll`、`browser_press_key`、`browser_media_control`（播放/暂停/音量/进度/倍速/视频全屏）、`browser_window`（窗口最大化/还原/最小化/F11 全屏）。
- **免逐次确认**：`browser_click` / `browser_type` / `browser_press_key` / `browser_close_tab` 默认标记有副作用；如果希望语音或对话看视频时连续自动执行，可在 `agent.interrupt_on` 中将这几项设为 `false`。
- 仓库内置 [`skills/browser-browsing/SKILL.md`](skills/browser-browsing/SKILL.md) 提供常见浏览与视频站操作指引，按需渐进加载。

## 5. 常用命令

```bash
uv run doudou init                         # 初始化 ~/.doudou（配置/数据/工作区/Skill）
uv run doudou voice [--no-confirm]         # 启动本地常驻语音助手（唤醒词：豆豆）
uv run doudou voice devices                # 列出本机麦克风与音箱设备
uv run doudou voice download-models        # 预下载本地语音唤醒与 VAD 模型
uv run doudou serve                        # 启动 HTTP 服务
uv run doudou chat                         # 终端交互式对话（输入 / 弹出命令菜单）
uv run doudou ask "问题"                    # 单轮对话
uv run doudou ask "问题" --quiet            # 单轮，只输出答复
uv run doudou ask "这是什么？" --image a.png # 单轮带图片（可重复 -i，最多 4 张）
uv run doudou tools list [--args]          # 列出工具
uv run doudou tools show now               # 查看单个工具
uv run doudou skills list                  # 列出已发现 Skill
uv run doudou config show [--yaml]         # 打印生效配置（脱敏）
uv run doudou config check                 # 校验配置/凭据/工具/Skill
uv run doudou config path                  # 打印各路径的实际取值
uv run doudou version
make lint / test / fmt                     # 见 Makefile
```

## 6. 文档索引

| 文档 | 内容 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 分层架构、模块职责、数据流 |
| [docs/configuration.md](docs/configuration.md) | 配置项、优先级、环境变量清单 |
| [docs/channels.md](docs/channels.md) | 飞书通道接入与时序 |
| [docs/mcp.md](docs/mcp.md) | MCP server 配置与工具装配 |
| [docs/skills.md](docs/skills.md) | Skill 目录规范与编写指引 |
| [docs/tools.md](docs/tools.md) | 自定义工具开发规范 |
| [docs/scheduler.md](docs/scheduler.md) | 定时任务：用法、投递规则、触发语义 |
| [docs/security.md](docs/security.md) | 鉴权、密钥、权限与审计 |
| [CHANGELOG.md](CHANGELOG.md) | 按日期记录的变更 |

## 7. 许可证

[MIT](LICENSE) © 2026 Jiang Le
