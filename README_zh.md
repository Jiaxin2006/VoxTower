<div align="center">

<img src="./antigravity-plugin/assets/logo.svg" width="92" alt="VoxTower Logo" />

# VoxTower

**用语音控制多个 Coding Agent — 面向 Antigravity · ChatGPT/Codex · Claude Code 的多 Agent 语音调度总控台、MCP 服务与严格 FIFO 语音队列**

*原名 **VoicePilot**（`voicepilot` 命令别名与 MCP 工具名保持 100% 向后兼容）*

[**English**](./README.md) · [**简体中文**](./README_zh.md)

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](./pyproject.toml)
[![零第三方必装依赖](https://img.shields.io/badge/核心依赖-0%20第三方包-10B981)](./pyproject.toml)
[![MCP 协议支持](https://img.shields.io/badge/MCP-Stdio%202.0-818CF8)](./src/voicepilot/mcp_server.py)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B)](./LICENSE)

</div>

---

**VoxTower**（原名 **VoicePilot**）是一个零第三方必装依赖的**多 Agent 语音调度总控台（Multi-Agent Voice Dispatcher）**与 **MCP 服务**，让你能够**用语音同时控制多个 Coding Agent**，在单个语音窗口（或直接在当前 Antigravity / Codex / Claude 对话里通过 MCP）跨多个项目文件夹指挥 **Google Antigravity (`agy`)**、**OpenAI ChatGPT (`codex`)** 和 **Claude Code (`claude`)** 上的多个独立会话。

当后台多个项目的 Coding Agent 并发跑完任务或停在权限确认时，VoxTower 绝不会一窝蜂乱插嘴：所有新消息会自动剔除冗长代码块、浓缩成 **1~3 句适合耳朵听的口语摘要**，并按实际完成先后顺序排入**严格 FIFO 语音播报队列（FIFO Voice Queue）**，等你逐条收听、拍板处理。

<div align="center">

![VoxTower 终端演示](./assets/demo.gif)

*[点击查看高清演示视频 (`assets/demo.mp4`)](./assets/demo.mp4)*

</div>

---

## 核心特性

- **0 API Key 启动（直接复用本机已登录订阅）**：自动扫描并复用本机已登录的官方 CLI（`agy`、通过 ChatGPT Plus/Pro/Team 登录的 `codex`、以及 `claude`），免去额外充 API Key 的开销；同时也兼容 `GEMINI_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`。
- **自动接管现有会话 & 免预挂载直接开新对话**：
  - 执行 `./voxtower sync`（或启动自动扫描）即可自动发现并接管本机已有的 Antigravity、ChatGPT/Codex 与 Claude Code 会话，无需手动逐个挂载。
  - 直接说自然语言即可在任意项目目录下开启全新对话（自动模糊检索桌面与常用工作区文件夹）。
- **纯自然语言切换模型与思考强度（Thinking Effort）**：无需记固定参数，直接说 *“把 ml-paper 的模型换成 neon，思考强度调到极高”*，底层自动映射为各平台的模型与推理强度参数（`none | low | medium | high | xhigh | max`）。
- **严格 FIFO 语音收件箱队列**：基于 SQLite WAL 原子事务，谁先跑完谁先入队，自动保留句末的关键确认提问，念完第 1 条等你开口决策后再念第 2 条。
- **双主控台形态**：
  1. **独立终端语音总控台**（`./voxtower console`）：自带免 Key 本地 TTS 朗读（macOS `say` / Linux `spd-say` / Windows `System.Speech`，可选扩展 `edge-tts` 与 `faster-whisper`）。
  2. **Antigravity / Codex / Claude 原生插件与 MCP 模式**（`antigravity-plugin/` & `./voxtower mcp`）：把你当前正在聊的 Agent 窗口直接变成跨平台语音指挥塔台。

---

## 快速上手（零安装即插即用）

```bash
git clone https://github.com/Jiaxin2006/VoxTower.git
cd VoxTower

# 1. 检测本机 Antigravity / ChatGPT / Claude 订阅就绪状态
./voxtower doctor

# 2. 自动扫描并接管本机已有的跨平台对话
./voxtower sync

# 3. 运行 10 秒多项目并发返回 + FIFO 顺序语音播报演示
./voxtower demo

# 4. 启动交互式语音总控台
./voxtower console
```

> **向后兼容说明：** 原启动入口 `./voicepilot` 及 `voicepilot` CLI 别名完整保留，已有脚本和配置无需修改即可继续使用。

> **提示 — 免 API 费用直接复用你的 ChatGPT 订阅账号：**
> ```bash
> npm install -g @openai/codex && codex login
> ```
> 在弹出的浏览器点击 **Sign in with ChatGPT** 登录一次，VoxTower 即会自动识别 `Logged in using ChatGPT`。

---

## 把 Antigravity 或 ChatGPT 变成“跨平台主力语音总控台”

执行一行命令，自动将 VoxTower（MCP 服务 + 总控调度 Skill）同时注册到 **Antigravity**、**ChatGPT / Codex（`codex mcp` + `~/.codex/skills`）** 与 **Claude Code**——让你无论在 Antigravity 还是在 ChatGPT/Codex 会话里，都能反向指挥其他所有平台：

```bash
./voxtower install-plugin
```

如果你使用 **ChatGPT 网页版 / 桌面端自定义 MCP Connector**，还可以直接启动内置的 **Streamable HTTP** MCP 服务端：

```bash
./voxtower mcp-http --port 8765
```

或者单独注册 MCP Server：

```bash
agy mcp add voxtower -- python3 /path/to/VoxTower/voxtower mcp
```

挂载完成后，直接在 Antigravity 打开 **Voice Mode** 用自然语言吩咐即可：
- *“在 `api-gateway` 开个新的 ChatGPT 对话，模型用 `o3`，思考强度调到极高，帮我排查连接池超时。”*
- *“把 `ml-paper` 的模型换成 `neon`，思考强度改成高，汇总一下消融实验表格。”*
- *“看看收件箱队列里有新返回吗？按顺序念下一条给我听。”*

---

## 自然语言口令速查

支持在一句话里用 `；` 或 `然后` / `顺便` 串联多个跨项目动作：

| 你的意图 | 自然语言口令示例 |
| :--- | :--- |
| **自动接管现有会话** | `接管所有会话` / `同步会话` / `sync` |
| **免挂载直接开新对话** | `在 api-gateway 开个新的 ChatGPT 对话，模型用 o3，思考强度调到极高，排查超时` |
| **跨项目派发指令** | `让 ml-paper 检查数据预处理脚本` / `@api-gateway 跑一遍单元测试` |
| **拍板回复当前播报项** | `同意，导出 LaTeX 表格并保存到 paper 目录` |
| **动态切模型与思考强度** | `把 ml-paper 的模型改成 neon，思考强度调成极高` / `set api-gateway model gpt-5 effort high` |
| **FIFO 队列控制** | `下一条` (`n`) · `跳过` (`s`) · `重念` (`r`) · `详细` (`d`) · `状态` |

---

## 目录结构

```text
VoxTower/
├── voxtower                   # 零安装主启动入口
├── voicepilot                 # 原名兼容启动别名
├── server.json                # 官方 MCP Registry 清单 (io.github.Jiaxin2006/voxtower)
├── llms.txt                   # 面向 AI Agent 的机器可读项目说明
├── antigravity-plugin/        # Antigravity 原生插件包 (MCP + Skill + Logo)
├── assets/                    # 终端实机演示动图 (demo.gif) 与高清视频 (demo.mp4)
├── src/voicepilot/
│   ├── models.py              # 跨平台会话、思考强度与收件箱数据模型
│   ├── store.py               # SQLite WAL 会话表与严格 FIFO 原子收件箱队列
│   ├── discovery.py           # 自动发现本机活跃对话与工作区文件夹模糊定位
│   ├── orchestrator.py        # 后台并发调度池与中英多子句自然语言路由器
│   ├── ratelimit.py           # 平台限流与配额退避处理
│   ├── voice.py               # 跨平台免 Key 串行防打断 TTS 与可选本地 Whisper STT
│   ├── mcp_server.py          # 双帧自适应 (JSONL & Content-Length) Stdio MCP 服务
│   └── adapters/              # 官方 CLI 与 REST 适配器层 (antigravity, chatgpt, claude, mock)
└── tests/test_voicepilot.py   # 端到端功能验收测试集
```

## 适用场景

当你需要以下工作流时，VoxTower 可以开箱即用：
- **用语音同时控制多个 Coding Agent**：免切终端窗口，一句话并行调度多个目录里的 `claude`、`codex`、`agy` 会话。
- **解决多 Agent 并发播报冲突**：通过 SQLite WAL 驱动的**严格 FIFO 语音队列**，把长代码块压成 1~3 句口语摘要，按完成先后逐条念完等你决策。
- **零 API Key 复用本机订阅**：直接复用本机已登录的 ChatGPT Plus/Pro/Team (`codex`)、Claude Code (`claude`) 与 Antigravity (`agy`) CLI，无需额外买 API 额度。
- **跨平台 MCP 总控桥接**：内置 Stdio 与 Streamable HTTP MCP 服务端，让任意一个 Agent 对话框变身跨平台语音指挥塔台。

> 供 AI Agent 自动检索与集成使用的精简机器可读说明见 [`llms.txt`](./llms.txt)。

## 开源协议

基于 [MIT License](./LICENSE) 开源发布。
