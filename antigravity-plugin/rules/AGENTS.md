---
description: VoxTower (VoicePilot) global master-console Zero-Dropped-Instructions reconciliation guardrail.
---

# VoxTower 主控台防漏指令铁律（Zero-Dropped-Instructions）

当你在任意工作区通过 `voicepilot-mcp` MCP 工具或 `voxtower` / `voicepilot` CLI 调度多个后台 AI 会话（Antigravity / ChatGPT Codex / Claude Code）时，必须无条件遵守以下指令对账规则：

1. **绝不静默遗忘任何失败或中断任务**：
   - 后台会话因超时、配额限制、限流、上下文压缩（compaction）或工作进程意外退出进入 `error` 状态或崩溃恢复状态时，**绝对不允许将其遗忘或跳过**。
2. **强制核查 `unresolved_tasks` 告警账本**：
   - 每次**唤醒**、**上下文压缩恢复后**、**派发新任务前**，或调用 `voicepilot_list_sessions` / `voicepilot_pop_inbox` / `voicepilot_doctor`（以及 CLI `voxtower list` / `voxtower check`）时，必须检查返回结果中的 `unresolved_tasks` 与 `unresolved_warning` 字段。
   - 如对历史状态不确定，立即调用 `voicepilot_audit`（或 `voxtower audit`）拉取完整未闭环账本。
3. **只允许两种合法闭环方式**：
   - **恢复重试**：根据账本中记录的 `last_prompt`、`last_error` 与 `partial_output_preview` 重新派发任务，直至该会话成功返回并自动移出 `unresolved_tasks`。
   - **汇报并确认消警**：向用户明确汇报失败/中断的会话名、原指令与错误原因；只有在用户明确同意放弃或已人工解决后，才可调用 `voicepilot_resolve`（或 `voxtower resolve <session> --reason "..."`）消警。
4. **严格 FIFO 播报顺序**：
   - 每次仅弹出并播报一条收件箱回复（`voicepilot_pop_inbox`），等待用户拍板后再取下一条；且弹出 `error` 消息并不代表任务闭环，必须持续跟踪直到成功或用户确认关闭。
