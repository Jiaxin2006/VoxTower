"""Deterministic offline MockAdapter for testing and live multi-session demos."""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from voicepilot.adapters.base import BaseAgentAdapter, condense_for_speech
from voicepilot.models import AdapterResult, Provider, SessionConfig

_ERROR_TRIGGERS = ("报错", "error", "fail")
_APPROVAL_TRIGGERS = ("审批", "确认", "approve", "?", "？")


class MockAdapter(BaseAgentAdapter):
    """Zero-network deterministic adapter simulating coding agent turns."""

    provider = Provider.MOCK

    def send(
        self,
        session: SessionConfig,
        prompt: str,
        history: Optional[List[Dict[str, Any]]] = None,
        timeout_sec: int = 0,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        start_ts = time.monotonic()
        delay_sec = max(0.0, float(session.extra.get("delay_sec", 0.05)))
        if delay_sec > 0:
            sleep_dur = min(delay_sec, float(timeout_sec)) if timeout_sec > 0 else delay_sec
            time.sleep(sleep_dur)
        if on_heartbeat is not None:
            try:
                on_heartbeat()
            except Exception:
                pass

        external_session_id = session.external_session_id or f"mock-{session.name}-001"
        model_used = session.model or "mock-default"
        effort_used = session.effort.value
        turn_index = (len(history) // 2 + 1) if history else 1
        lowered = (prompt or "").lower()

        # 1. Simulated error trigger
        if any(trigger in lowered for trigger in _ERROR_TRIGGERS):
            raw_text = (
                f"[{session.name}] 在项目 `{session.project_dir}` 中使用模型 `{model_used}` "
                f"(思考强度 `{effort_used}`) 执行指令时发生模拟异常：Simulated error。"
            )
            return AdapterResult(
                ok=False,
                raw_text=raw_text,
                spoken_summary=f"{session.name} 执行失败，触发模拟错误。",
                external_session_id=external_session_id,
                requires_approval=False,
                error="Simulated error",
                model_used=model_used,
                effort_used=effort_used,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "mock", "turn": turn_index, "simulated": "error"},
            )

        # 2. Simulated approval / confirmation trigger
        if any(trigger in lowered for trigger in _APPROVAL_TRIGGERS):
            raw_text = (
                f"已完成 `{session.name}` 项目的初步分析（目录：`{session.project_dir}`，"
                f"模型：`{model_used}`，思考强度：`{effort_used}`）。\n\n"
                "```python\n"
                "# 待应用的变更预览\n"
                "def apply_patch() -> bool:\n"
                "    return True\n"
                "```\n\n"
                f"针对你的指令「{prompt.strip()}」，我准备修改配置文件并运行测试，请确认是否继续执行？"
            )
            return AdapterResult(
                ok=True,
                raw_text=raw_text,
                spoken_summary=condense_for_speech(raw_text),
                external_session_id=external_session_id,
                requires_approval=True,
                error=None,
                model_used=model_used,
                effort_used=effort_used,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "mock", "turn": turn_index, "simulated": "approval"},
            )

        # 3. Standard deterministic completion turn
        raw_text = (
            f"已在会话 `{session.name}`（目录：`{session.project_dir}`）中通过模型 `{model_used}` "
            f"与思考强度 `{effort_used}` 完成任务：「{prompt.strip()}」。\n\n"
            "```python\n"
            f"# {session.name} automated update (turn {turn_index})\n"
            "STATUS = 'ok'\n"
            "```\n\n"
            "核心逻辑与单元测试均已通过，无需额外人工操作。"
        )
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=condense_for_speech(raw_text),
            external_session_id=external_session_id,
            requires_approval=False,
            error=None,
            model_used=model_used,
            effort_used=effort_used,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={"backend": "mock", "turn": turn_index, "simulated": "reply"},
        )
