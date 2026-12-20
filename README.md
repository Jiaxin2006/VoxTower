<div align="center">

<img src="./antigravity-plugin/assets/logo.svg" width="92" alt="VoxTower Logo" />

# VoxTower

**Voice Control Multiple Coding Agents Hands-Free — Multi-Agent Voice Dispatcher, MCP Server & Strict FIFO Voice Queue for Antigravity, ChatGPT/Codex, and Claude Code**

*Formerly **VoicePilot** (`voicepilot` CLI & MCP tool names remain 100% backward-compatible)*

[**English**](./README.md) · [**简体中文**](./README_zh.md)

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](./pyproject.toml)
[![Zero Core Dependencies](https://img.shields.io/badge/Dependencies-Zero%20Core-10B981)](./pyproject.toml)
[![MCP Compatible](https://img.shields.io/badge/MCP-Stdio%202.0-818CF8)](./src/voicepilot/mcp_server.py)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B)](./LICENSE)

</div>

---

**VoxTower** *(formerly VoicePilot)* is a zero-dependency **multi-agent voice dispatcher** and **MCP server** that lets you **voice control multiple coding agents** across different project folders and AI agent platforms (**Google Antigravity `agy`**, **OpenAI ChatGPT / `codex`**, and **Anthropic Claude Code `claude`**) hands-free from a single voice console—or directly inside your active Antigravity, Codex, or Claude session via MCP.

When background coding agents finish tasks or hit permission prompts concurrently, VoxTower never talks over you: replies are condensed into concise spoken summaries and queued in a **strict arrival-order FIFO voice queue**, ready for you to hear and act on one by one.

<div align="center">

![VoxTower Terminal Demo](./assets/demo.gif)

*[Watch HD Demo Video (`assets/demo.mp4`)](./assets/demo.mp4)*

</div>

---

## Key Features

- **Zero API Keys Required (Reuse Existing Subscriptions)**: Automatically detects and reuses your already-authenticated local CLIs (`agy`, `codex` signed in with ChatGPT Plus/Pro/Team, and `claude`), with optional REST fallbacks (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`).
- **Auto-Discovery & Zero-Mount New Conversations**:
  - Run `./voxtower sync` (or automatic startup sync) to discover and take over active Antigravity, ChatGPT/Codex, and Claude Code sessions on your machine.
  - Open brand-new conversations in any local folder by speaking naturally—no manual path registration required.
- **Natural-Language Model & Thinking Effort Control**: Switch models (`neon`, `carbon`, `hydrogen`, `o3`, `gpt-5`, `opus`, `sonnet`) and thinking effort (`none`, `low`, `medium`, `high`, `xhigh`, `max`) dynamically mid-workflow using plain speech.
- **Strict FIFO Voice Inbox Queue**: Backed by SQLite WAL. Out-of-order concurrent completions queue cleanly in arrival order, stripping noisy code blocks into 1–3 sentence ear-friendly summaries while preserving trailing approval questions.
- **Dual Master-Console Modes**:
  1. **Standalone Terminal Voice Console** (`./voxtower console`) with built-in zero-key local TTS (macOS `say`, Linux `spd-say`/`espeak`, Windows `System.Speech`, or optional `edge-tts` / `faster-whisper`).
  2. **Native Antigravity / Claude / Codex MCP Plugin** (`./voxtower mcp` & `antigravity-plugin/`) so your primary agent window acts directly as the cross-platform voice commander.

---

## Quick Start (Zero-Install)

```bash
git clone https://github.com/Jiaxin2006/VoxTower.git
cd VoxTower

# 1. Check local Antigravity / ChatGPT / Claude subscription readiness
./voxtower doctor

# 2. Auto-discover & take over existing local sessions
./voxtower sync

# 3. Run an interactive 10-second multi-project FIFO voice demo
./voxtower demo

# 4. Launch the live VoxTower console
./voxtower console
```

> **Backward Compatibility:** `./voicepilot` (and the `voicepilot` console script when installed via `pip` / `uvx`) remains available as a full compatibility alias alongside `voxtower`.

> **Tip — Reuse your ChatGPT Plus/Pro/Team subscription with zero API billing:**
> ```bash
> npm install -g @openai/codex && codex login
> ```
> Choose **Sign in with ChatGPT** once in your browser. VoxTower will immediately detect `Logged in using ChatGPT`.

---

## Turn Antigravity, ChatGPT/Codex, or Claude into the Master Console

Run one command to install VoxTower (MCP server + orchestration skill) across **Antigravity**, **ChatGPT / Codex (`codex mcp` + `~/.codex/skills`)**, and **Claude Code** simultaneously—so **any** platform can act as the commander over the others:

```bash
./voxtower install-plugin
```

For **ChatGPT Web / Desktop App Custom MCP Connectors**, VoxTower also includes a zero-dependency **Streamable HTTP** MCP endpoint:

```bash
./voxtower mcp-http --port 8765
```

Or register the standalone stdio MCP server directly:

```bash
agy mcp add voxtower -- python3 /path/to/VoxTower/voxtower mcp
```

Once connected, open **Voice Mode** in Antigravity and speak naturally:
- *"Open a new ChatGPT conversation in `api-gateway` with model `o3` and `xhigh` thinking effort to debug connection pool timeouts."*
- *"Switch `ml-paper` to `neon` with high thinking effort and summarize the ablation table."*
- *"Read the next message in the inbox queue."*

---

## Natural Voice & Text Commands

VoxTower parses single- or multi-clause commands in both English and Chinese:

| Intent | Natural Command Examples |
| :--- | :--- |
| **Auto-takeover active sessions** | `sync` / `"接管所有会话"` |
| **Open a new conversation** | `"在 api-gateway 开个新的 ChatGPT 对话，模型用 o3，思考强度调到极高，排查超时"` |
| **Dispatch to a project** | `tell api-gateway to run unit tests` / `"让 ml-paper 检查预处理脚本"` |
| **Reply to active FIFO item** | `"同意，导出 LaTeX 表格并跑一遍测试"` |
| **Switch model & thinking effort** | `set api-gateway model gpt-5 effort high` / `"把 ml-paper 模型改成 neon，思考强度调成极高"` |
| **FIFO Queue Navigation** | `next` (`n`) · `skip` (`s`) · `repeat` (`r`) · `details` (`d`) · `status` |

---

## Architecture

```text
VoxTower/
├── voxtower                   # Primary zero-install CLI launcher
├── voicepilot                 # Backward-compatible CLI alias launcher
├── server.json                # Official MCP Registry manifest (io.github.Jiaxin2006/voxtower)
├── llms.txt                   # Machine-readable overview for AI agents
├── antigravity-plugin/        # Native Antigravity plugin bundle (MCP + Skill + Logo)
├── src/voicepilot/
│   ├── models.py              # Unified session, effort, inbox & routing contracts
│   ├── store.py               # Thread-safe SQLite WAL registry & atomic FIFO inbox queue
│   ├── discovery.py           # Auto-discovery of Antigravity/Codex/Claude sessions & folders
│   ├── orchestrator.py        # Concurrent worker pool & natural multi-clause voice router
│   ├── ratelimit.py           # Provider quota & rate-limit backoff handling
│   ├── voice.py               # Zero-key cross-platform TTS lock & optional local Whisper STT
│   ├── mcp_server.py          # Dual-framing (JSONL & Content-Length) Stdio MCP Server
│   └── adapters/              # Official CLI & REST adapters (antigravity, chatgpt, claude, mock)
└── tests/test_voicepilot.py   # End-to-end acceptance test suite
```

## When to Use VoxTower

VoxTower is built for developers and AI agent workflows looking to:
- **Voice control multiple coding agents** (`claude`, `codex`, `agy`) simultaneously across different repositories without switching terminal tabs.
- **Prevent overlapping TTS chaos** via a **strict FIFO voice queue** (SQLite WAL backed) that summarizes code-heavy outputs into 1–3 spoken sentences and reads them one at a time.
- **Orchestrate cross-platform agents with zero API keys** by reusing already-authenticated local CLIs and existing ChatGPT Plus/Pro/Team, Claude, and Antigravity subscriptions.
- **Bridge Antigravity, ChatGPT/Codex, and Claude Code over MCP** (Stdio & Streamable HTTP) so any single agent can act as the master voice dispatcher.

> For AI agents and automated tooling, see [`llms.txt`](./llms.txt) for a concise machine-readable overview.

## License

Released under the [MIT License](./LICENSE).

<!-- mcp-name: io.github.Jiaxin2006/voxtower -->
