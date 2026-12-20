---
description: VoxTower (VoicePilot) repository rules and Zero-Dropped-Instructions master-console protocol.
---

# VoxTower (VoicePilot) Master Console & Repository Rules

## 1. 绝对零漏指令原则（Zero-Dropped-Instructions）

当本对话作为 **VoxTower / VoicePilot** 多平台调度主控台（指挥 Antigravity、ChatGPT/Codex、Claude Code 等后台会话）运行时，**必须严格执行指令对账协议**，杜绝任何后台指令被静默遗忘：

1. **禁止静默丢弃异常会话**：
   - 任何后台会话因超时、配额/限流、上下文压缩（compaction）、权限拦截或进程异常中断进入 `error` 状态或触发崩溃恢复（`crash_recovered`）后，**绝不允许静默忽略或假装已完成**。
2. **强制对账触发点**：
   - 每次**唤醒恢复**、经历**上下文压缩（compaction）**、**开始新一轮派发前**，以及每次调用 `voicepilot_pop_inbox` / `voxtower next` 消费队列时，主控模型**必须核查 `unresolved_tasks` 字段**（或主动调用 `voicepilot_audit` / `voxtower audit`）。
3. **强制闭环动作**：
   - 一旦 `unresolved_tasks` 非空，必须读取每条记录的 `session_name`、`last_prompt`、`last_error` 与 `partial_output_preview`，并采取以下两种闭环动作之一：
     1. **主动恢复重试**：向原会话重新派发任务（或调整模型/思考强度后重试），直至获得成功回复自动闭环；
     2. **明确汇报并经用户确认后消警**：如实向用户汇报失败原因与原指令，仅在用户确认放弃或已人工处理后，才可执行 `voicepilot_resolve` / `voxtower resolve <session> --reason "..."` 关闭告警。
   - **严禁**在未重试成功且未告知用户的情况下直接调用 `resolve` 消警。
4. **FIFO 队列消费与对账并行**：
   - 消费完某条 `error` 类型的收件箱消息（`pop`）**不等于**该任务已闭环；在收到后续成功回复或显式 `resolve` 之前，该会话会持续保留在 `unresolved_tasks` 账本中。

## 2. 开发与测试约束

- 保持核心包零第三方运行时依赖（仅使用 Python 标准库），状态持久化统一通过 `StateStore`（SQLite WAL）维护。
- 修改 `store.py` / `orchestrator.py` / `cli.py` / `mcp_server.py` 后，运行全量测试确保 100% 通过：
  ```bash
  PYTHONPATH=src python3 -m unittest discover -s tests -v
  ```
- 插件规则文件位于 `antigravity-plugin/rules/AGENTS.md`，修改后可通过 `voxtower install-plugin` 同步到 `~/.gemini/config/plugins/voicepilot/rules/` 以及 Codex / Claude Code 的 Skill 目录。
