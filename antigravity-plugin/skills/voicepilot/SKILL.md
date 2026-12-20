---
name: voicepilot
description: >-
  Use when the user wants to use the current Antigravity conversation (including
  Voice Mode) as a cross-agent master console to discover, open, configure
  (switching models and thinking effort levels), or dispatch tasks across
  multiple Antigravity, ChatGPT/Codex, and Claude Code project conversations,
  audit unresolved/failed tasks, and read out results one-by-one from the strict
  FIFO inbox queue.
---

# VoxTower (VoicePilot) Master Console Skill

When the user asks to command multiple conversations across Antigravity (`agy`), ChatGPT (`codex` / OpenAI), or Claude Code (`claude`), switch models or thinking effort in natural language, open new conversations in other project folders, audit failed/interrupted jobs, or check/read out queued responses:

## 1. Zero-Dropped-Instructions Protocol (严格指令对账铁律)

**NEVER silently drop or forget any background instruction.**

- Any background session that enters `error` state or crash recovery (`crash_recovered`) due to timeout, quota/rate limits, context compaction, or process crash is tracked persistently in the `unresolved_tasks` audit ledger.
- **Mandatory check points**: On every wakeup, after context compaction, before dispatching new work, and whenever popping the inbox queue, you **MUST** inspect the `unresolved_tasks` / `unresolved_warning` fields returned by `voicepilot_list_sessions`, `voicepilot_pop_inbox`, `voicepilot_doctor`, or explicitly call `voicepilot_audit` (`voxtower audit`).
- **Mandatory closure**: For every item in `unresolved_tasks`, read `session_name`, `last_prompt`, `last_error`, and `partial_output_preview`, then either:
  1. **Actively recover/retry** the task via `voicepilot_dispatch` (`voxtower send`) until it succeeds (which automatically closes the ledger entry), OR
  2. **Explicitly report** the failure and original prompt to the user, and call `voicepilot_resolve` (`voxtower resolve <session> --reason "..."`) **only** after the user confirms abandonment or manual completion.
- Popping an `error` message from the FIFO inbox does **NOT** resolve the task; never call `resolve` silently without retrying or informing the user.

## 2. Prefer the `voicepilot-mcp` MCP Tools

When loaded in `<mcp_servers>`:
- `voicepilot_sync_sessions`: Auto-discover and adopt existing active local sessions.
- `voicepilot_open_conversation`: Open a new conversation in any folder (supports fuzzy folder names without manual mounting) with optional `provider`, `model`, `effort`, and initial `prompt`.
- `voicepilot_configure_session`: Dynamically adjust `model` and `effort` (`none|low|medium|high|xhigh|max`) in response to natural language requests.
- `voicepilot_dispatch`: Send instructions concurrently to one or multiple project conversations.
- `voicepilot_pop_inbox`: Pop and read out the oldest unhandled reply in **strict FIFO arrival order** one item at a time (also surfaces `unresolved_tasks` alerts), then wait for the user's decision before popping the next item.
- `voicepilot_list_sessions` / `voicepilot_doctor`: Inspect sessions, queue depth, provider health, and `unresolved_tasks` alerts.
- `voicepilot_audit`: Audit all unresolved failed or crash-recovered tasks with their `last_prompt` and `last_error`.
- `voicepilot_resolve`: Close an unresolved task in the audit ledger after user confirmation or manual resolution.
- `voicepilot_voice_command`: Execute multi-clause natural spoken instructions directly.

## 3. Direct CLI Fallback

- `voxtower audit` / `voxtower audit --json`
- `voxtower resolve <session> --reason "<why>"` (or `voxtower resolve --all`)
- `voxtower list` / `voxtower check`
- `voxtower sync`
- `voxtower --no-speak say "<natural language command>"`
- `voxtower --no-speak next`
- `voxtower doctor`
