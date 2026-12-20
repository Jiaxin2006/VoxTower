---
name: voicepilot
description: >-
  Use when the user wants to use the current Antigravity conversation (including
  Voice Mode) as a cross-agent master console to discover, open, configure
  (switching models and thinking effort levels), or dispatch tasks across
  multiple Antigravity, ChatGPT/Codex, and Claude Code project conversations,
  and read out results one-by-one from the strict FIFO inbox queue.
---

# VoicePilot Master Console Skill

When the user asks to command multiple conversations across Antigravity (`agy`), ChatGPT (`codex` / OpenAI), or Claude Code (`claude`), switch models or thinking effort in natural language, open new conversations in other project folders, or check/read out queued responses:

1. **Prefer the `voicepilot-mcp` MCP tools** when loaded in `<mcp_servers>`:
   - `voicepilot_sync_sessions`: Auto-discover and adopt existing active local sessions.
   - `voicepilot_open_conversation`: Open a new conversation in any folder (supports fuzzy folder names without manual mounting) with optional `provider`, `model`, `effort`, and initial `prompt`.
   - `voicepilot_configure_session`: Dynamically adjust `model` and `effort` (`none|low|medium|high|xhigh|max`) in response to natural language requests.
   - `voicepilot_dispatch`: Send instructions concurrently to one or multiple project conversations.
   - `voicepilot_pop_inbox`: Pop and read out the oldest unhandled reply in **strict FIFO arrival order** one item at a time, then wait for the user's decision before popping the next item.
   - `voicepilot_voice_command`: Execute multi-clause natural spoken instructions directly.

2. **Direct CLI fallback**:
   - `voicepilot sync`
   - `voicepilot --no-speak say "<natural language command>"`
   - `voicepilot --no-speak next`
   - `voicepilot doctor`
