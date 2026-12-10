# Doudou

[中文](README.md) | English

A personal assistant agent with a **hand-rolled core** (`doudou.agent.react` ReAct loop, without LangGraph or deepagents).
Supports custom **Tools**, **MCP**, **Agent Skills**, **Subagent delegation**, and **long-term memory**; talks over **CLI, built-in Web UI, Feishu (Lark) WebSocket, and an always-on local wake-word voice channel** ("豆豆", no audio leaves your machine before wake); and exposes **FastAPI** REST/SSE endpoints plus a built-in trace replay dashboard.

> Doudou is named after my adorable Chinese rural dog (Zhonghua Tianyuan). I hope this assistant keeps you company the way Doudou keeps me company.

<p align="center">
  <img src="docs/assets/doudou.png" alt="Doudou, the cartoon dog" width="220">
</p>

> No API key needed to verify the full ReAct loop: `uv run doudou ask "What time is it now?" --model scripted:demo` (Windows / Linux / macOS)

---

## 1. Core Features

| Area | Highlights |
| --- | --- |
| **Hand-rolled Core & Subagents** | In-house ReAct loop (reason → tool call → observe → converge), subagent delegation (`task`), and human-in-the-loop `ApprovalBroker` (timeout = deny) |
| **Multi-channel Access** | CLI (`/` command menu, `Shift+Enter` multiline, `Esc` interrupt, streaming reasoning), built-in Web chat & stats UI, Feishu WebSocket long connection, and **local wake-word voice** (`sherpa-onnx` KWS + Silero VAD + DeepSeek ASR / streaming TTS + barge-in) |
| **Multimodal Image Input** | Web file picker/screenshot paste, Feishu images, CLI `--image` / `/image`, and history replay (up to 4 PNG/JPEG/GIF/WebP images, ≤ 5 MiB each) |
| **Built-in Tools & Browser** | Workspace code read/list/search (`workspace_*`, line-range read + `.gitignore`), web search (Tavily / DeepSeek), allowlisted HTTP, shell (disabled by default; Linux `bwrap` sandbox), Playwright CDP Chrome control, and read-only config self-check (`my`) |
| **MCP & Skills** | Declarative `stdio` / `http` / `sse` MCP servers (tool narrowing + graceful fallback); progressive `SKILL.md` index injection + on-demand `read_skill` with hot reload |
| **Context & Long-term Memory** | Token budget, summarization, large-result offloading, and `remember` with automatic eviction of outdated conflicting entries |
| **Persistence & Scheduler** | SQLite / PostgreSQL session persistence across restarts; natural-language scheduled tasks managed by `doudou serve` |
| **Security & Observability** | Workspace boundary & path permission rules, deny-by-default tools, redacted audit logs, daily/thread token & cost accounting, and step-by-step run trace replay |

---

## 2. In Action

### Local Wake-Word Voice: Say "豆豆" to Talk

While idle, only local models listen (3.3M Zipformer KWS + Silero VAD) — **no recording or upload before wake**. After waking, silence auto-segments your utterance, DeepSeek ASR transcribes it into the ReAct loop, and WebSocket TTS streams the reply. Say "停一下 / 别说了" (or press `Space` / `Enter` / `Esc` in a Windows terminal) to barge in at any time.

```text
$ uv run doudou voice
豆豆语音助手已就绪 · 唤醒词：豆豆 · 播报打断词：豆豆停 / 停一下 / 别说了（或按 Space/Enter/Esc） · 音色：stella
待机监听中，请说“豆豆，...”
已唤醒 (豆豆)
你（语音）› 豆豆，现在几点了？
豆豆 › 现在是 2026 年 11 月 20 日 17 点 42 分。
```

### Web Chat & Puppy Subagent Team

Run `doudou serve` and open `http://127.0.0.1:8000/` for the built-in web UI (zero external CDNs). Primary agent Doudou can delegate complex tasks via `task` to specialized subagents (Heidou, Baidou, Jindou) with isolated context windows and scoped tools:

<p align="center">
  <img src="image/team.jpg" alt="Web chat: Doudou and the puppy team (subagents)" width="820">
</p>

### Feishu Streaming Cards, Web Search & Human-in-the-Loop

Replies stream into Feishu cards with tool call traces; side-effect operations pop a dedicated approval card and wait for your confirmation before executing:

<p align="center">
  <img src="image/飞书对话1.png" alt="Feishu conversation: listing loaded tools" width="820">
</p>

<p align="center">
  <img src="image/飞书对话2.png" alt="Feishu conversation: human approval before running a command" width="820">
</p>

<p align="center">
  <img src="image/飞书对话3.png" alt="Feishu conversation: web search for today's news" width="820">
</p>

---

## 3. Quick Start

### 3.1 Run Offline with Zero Configuration (No API Key)

```bash
uv sync
uv run doudou tools list                                       # inspect loaded tools
uv run doudou ask "What time is it now?" --model scripted:demo # one turn with tool calling
uv run doudou chat --model scripted:demo                       # interactive multi-turn chat
```

`scripted:demo` is a built-in deterministic offline model (`doudou.agent.testing`) that exercises the full ReAct loop without network access.

### 3.2 Initialize & Connect a Real Model

One-step bootstrap (syncs extras, creates `.env`, initializes `~/.doudou`):

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File scripts/dev.ps1
```

```bash
# Linux / macOS
bash scripts/dev.sh
```

Or manually (pick optional extras as needed: `feishu`, `voice`, `browser`, `anthropic`, `deepseek`):

```bash
uv sync --all-extras
uv run doudou init
```

Configure your model and API key in `~/.doudou/.env` (a `.env` in the current repo takes precedence):

```dotenv
DOUDOU_MODEL_PRIMARY=openai:gpt-5.5
DOUDOU_MODEL_API_KEY=sk-...
```

> OpenAI-compatible gateways use `openai:<model>` with `model.base_url`; see [`docs/configuration.md`](docs/configuration.md). Every environment variable maps to `DOUDOU_<config_path>`. Pass `--config-dir ./config` to use the repo's local `config/` directory.

Verify and start:

```bash
uv run doudou config check
uv run doudou chat          # interactive CLI (connects to or spawns local serve)
uv run doudou serve         # daemon server (HTTP / Web UI / Feishu / scheduler)
```

---

## 4. Optional Capabilities

- **HTTP Service & Built-in Web UI**: Run `uv run doudou serve` (default `127.0.0.1:8000`).
  - Built-in pages: `/` chat UI (streaming Markdown, collapsible reasoning, approval cards), `/stats` metrics & trace replay, `/docs` OpenAPI.
  - Endpoints: `POST /api/v1/chat`, `POST /api/v1/chat/stream` (SSE), `/api/v1/threads`, `/api/v1/tools`, `/api/v1/audit`, `/api/v1/usage`, `/api/v1/traces`, `/api/v1/stats`, `/api/v1/scheduled`, `/api/v1/health`.
  - Setting `DOUDOU_API_TOKEN` enforces `Authorization: Bearer <token>` on all endpoints except health checks.
- **Local Wake-Word Voice**: `uv sync --extra voice`; set `DOUDOU_CHANNELS_VOICE_API_KEY` (falls back to DeepSeek model/search key).
  - Commands: `doudou voice devices`, `doudou voice download-models`, `doudou voice [--no-confirm]`.
  - Keep `interrupt_with_wake_word: false` on speakers to avoid self-triggering; enable it when using headphones. See `channels.voice` in `config/config.example.yaml`.
- **Feishu (Lark) Channel**: `uv sync --extra feishu`; set `DOUDOU_CHANNELS_FEISHU_ENABLED=true`, `DOUDOU_CHANNELS_FEISHU_APP_ID`, and `DOUDOU_CHANNELS_FEISHU_APP_SECRET`. Enable **WebSocket long connection** and subscribe to `im.message.receive_v1` (with `im:message.p2p_msg:readonly` / `im:message.group_at_msg:readonly` permissions), then run `doudou serve`. See [`docs/channels.md`](docs/channels.md).
- **Web Search, HTTP & Chrome Control**:
  - `web_search`: set `DOUDOU_TOOLS_WEB_SEARCH_PROVIDER=tavily|deepseek` and `DOUDOU_TOOLS_WEB_SEARCH_API_KEY`.
  - `http_request`: configure `tools.http.allowed_domains` in `config.yaml` (private/loopback IPs are blocked against SSRF).
  - Local Chrome control: `uv sync --extra browser` and enable `tools.browser.enabled: true` (Playwright CDP with persistent profile and [`skills/browser-browsing/SKILL.md`](skills/browser-browsing/SKILL.md)).
- **MCP, Skills, Long-term Memory & Scheduler**:
  - **MCP**: declare `stdio` / `http` / `sse` servers under `mcp.servers` in `config.yaml` (`${ENV}`, `include_tools`/`exclude_tools`, `read_only`); see [`docs/mcp.md`](docs/mcp.md).
  - **Skills**: drop `~/.doudou/skills/<name>/SKILL.md`; only the index enters the system prompt and bodies load on demand via `read_skill`; see [`docs/skills.md`](docs/skills.md).
  - **Long-term Memory**: the first path in `agent.memory_files` (default `~/.doudou/config/AGENTS.md`) is updated by `remember` with automatic eviction of outdated entries; tune context budgets under `context`.
  - **Scheduled Tasks**: create reminders in chat (e.g., "Remind me to check email at 9 AM daily"); `doudou serve` runs them on schedule and pushes results. See [`docs/scheduler.md`](docs/scheduler.md).

---

## 5. Common Commands

```bash
uv run doudou init                         # initialize ~/.doudou (config/data/workspace/skills)
uv run doudou serve [--port 8000]          # start server (HTTP / Web / Feishu / scheduler)
uv run doudou chat                         # interactive CLI (/ command menu & /image)
uv run doudou ask "question" [--quiet] [-i a.png]  # one-shot ask (up to 4 images)
uv run doudou voice [--no-confirm]         # start always-on local voice assistant
uv run doudou tools list [--args]          # list loaded tools & disabled groups
uv run doudou mcp list / check <name>      # inspect & probe MCP servers
uv run doudou skills list / check / reload # manage & hot-reload skills
uv run doudou config show / check / path   # inspect redacted config, validate & resolve paths
make lint / test / fmt                     # ruff, mypy --strict & offline test suite
```

---

## 6. Architecture & Documentation

![Doudou architecture overview including local wake-word voice, ASR and streaming TTS](docs/assets/architecture.png)

> Editable vector source: [`docs/assets/architecture.svg`](docs/assets/architecture.svg).

Design principles: **channel/agent decoupling** (orchestration lives in `gateway`), **pluggable capabilities** (tools, MCP, and skills are config-driven), and **Client/Serve separation** (`chat` / `threads` / `voice` connect to `doudou serve` for shared history and capabilities, while one-shot `doudou ask` runs in-process).

Default runtime home is `~/.doudou` (override with `DOUDOU_HOME`):

```text
~/.doudou/
├─ .env          # model & channel secrets
├─ config/       # config.yaml, prompts/system.md, AGENTS.md (long-term memory)
├─ data/         # SQLite DB, browser profile, voice models
├─ workspace/    # sandbox boundary for workspace_* tools
└─ skills/       # Agent Skills
```

| Document | Topic |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | Layered architecture, module layout & data flow |
| [docs/configuration.md](docs/configuration.md) | Config schema, precedence, env vars & image input |
| [docs/channels.md](docs/channels.md) | Feishu setup, permission troubleshooting & sequences |
| [docs/tools.md](docs/tools.md) | Built-in tools & custom tool development guide |
| [docs/mcp.md](docs/mcp.md) | MCP server configuration & tool assembly |
| [docs/skills.md](docs/skills.md) | Skill directory spec & authoring guide |
| [docs/scheduler.md](docs/scheduler.md) | Scheduled tasks, delivery targets & semantics |
| [docs/security.md](docs/security.md) | Auth, secrets, path permissions, approvals & audit |
| [docs/observability.md](docs/observability.md) / [docs/performance.md](docs/performance.md) | Observability design & capacity benchmarks |
| [CHANGELOG.md](CHANGELOG.md) | Release & feature changelog |

---

## License

[MIT](LICENSE) © 2026 Jiang Le
