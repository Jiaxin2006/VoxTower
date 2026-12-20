"""Multi-session background dispatcher, strict FIFO announcer, and natural voice router."""

from __future__ import annotations

from collections import deque
import concurrent.futures
from dataclasses import replace
from itertools import count
import time
from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from voicepilot.adapters import BaseAgentAdapter, detect_approval_needed, get_adapter
from voicepilot.config import (
    VoicePilotSettings,
    current_policy,
    load_config,
    sync_config_sessions,
)
from voicepilot.discovery import (
    adopt_discovered_sessions,
    resolve_project_folder,
    slugify_session_name,
)
from voicepilot.models import (
    ActionType,
    AdapterResult,
    EffortLevel,
    EventType,
    InboxItem,
    Provider,
    RouteCommand,
    SessionConfig,
    SessionStatus,
)
from voicepilot.ratelimit import ProviderLimiter
from voicepilot.store import StateStore
from voicepilot.voice import VoiceEngine


_FALLBACK_PROMPT = (
    "上一轮操作被权限策略拦截。保留所有沙箱和审批限制，不得提权、绕过限制、"
    "调用 Bash 或其他外部命令，也不要重试被拒绝的操作。"
    "请继续原任务，仅使用已有授权且无需高危权限的内置只读、文件写入或联网检索工具。"
    "仅在原任务明确授权时写文件，不得外传私有数据。"
    "返回可完成的分析和未完成项，将需要人工执行的命令单独列成清单，切勿执行。"
)


def _mark_approval(result: AdapterResult) -> bool:
    parsed = result.metadata.get("parsed")
    denied = bool(
        result.metadata.get("denied_actions")
        or (isinstance(parsed, dict) and parsed.get("denied_actions"))
    )
    if denied or (result.ok and detect_approval_needed(result.raw_text)):
        result.requires_approval = True
    return denied


_PROVIDER_SPOKEN_LABELS: Dict[Provider, str] = {
    Provider.ANTIGRAVITY: "Antigravity",
    Provider.CHATGPT: "ChatGPT",
    Provider.CLAUDE: "Claude Code",
    Provider.MOCK: "模拟Agent",
}

_EFFORT_SPOKEN_LABELS: Dict[str, str] = {
    "none": "无思考",
    "low": "低思考",
    "medium": "中等思考",
    "high": "高思考",
    "xhigh": "超高思考",
    "max": "最大思考",
}

_EFFORT_WORDS_PATTERN = (
    r"(?:最低|超高|极高|最大|拉满|中等|标准|低|中|高"
    r"|xhigh|medium|normal|extra|none|high|low|med|max|off|0)"
)

_PROVIDER_WORDS_PATTERN = (
    r"(?:antigravity|agy|gemini|chatgpt|codex|openai|gpt"
    r"|claude-code|claude_code|claude|anthropic|mock)"
)

_MODE_WORDS_PATTERN = r"(?:accept-edits|auto|plan)"

_HELP_TEXT = (
    "VoicePilot 语音/文本口令指南：\n"
    "1. 队列收听: “下一条” / “跳过” / “重念” / “详细” / “状态”\n"
    "2. 跨项目派活: “告诉 backend 跑一下单元测试；让 frontend 修复登录样式” 或 “@backend 检查日志”\n"
    "3. 直接回复当前播报会话: 在播报某条消息后直接说 “同意，按方案一修改”\n"
    "4. 动态调模型与思考强度: “把 backend 的模型改成 o3，思考强度改成超高” / “把 paper 切换到 antigravity”\n"
    "5. 注册新项目: “添加项目 api 路径 ~/code/api 使用 chatgpt”"
)

# Router trigger lookahead used to distinguish true multi-intent transitions
# (e.g. "同意修改，然后念下一条") from prompt-internal "然后" ("让 backend 先备份，然后迁移").
_ROUTER_TRIGGER_RE = re.compile(
    r"^(?:"
    r"(?:念|读|播报|听)?下一(?:条|个)(?:消息)?\s*[。！!？?]?$"
    r"|next(?:\s+item)?\s*[.!_?]?$"
    r"|(?:先)?跳过(?:这条|当前)?\s*[。！!？?]?$"
    r"|skip(?:\s+current)?\s*[.!?]?$"
    r"|(?:重念|重复|重播|再(?:说|念|读)一遍)\s*[。！!？?]?$"
    r"|repeat\s*[.!?]?$"
    r"|(?:详细|详情|展开|看全文|查看全文|查看详情|details|raw)\s*[。！!？?.]?$"
    r"|(?:(?:全局|查看|会话|队列)?状态|队列情况|status)\s*[。！!？?.]?$"
    r"|(?:帮助|怎么用|help)\s*[。！!？?.]?$"
    r"|(?:退出|结束|quit|exit)\s*[。！!？?.]?$"
    r"|(?:添加|注册|新建)(?:项目|会话)\s+\S+"
    r"|register(?:\s+session)?\s+\S+"
    r"|(?:把|将|设置|修改|调整)\s*\S+.*?(?:模型|思考强度|推理强度|思考|强度|模式|平台|切换到|切换为|换成)"
    r"|(?:set|configure)\s+\S+\s+(?:model|effort|provider|mode)\b"
    r"|@[A-Za-z0-9_.-]+\s+"
    r"|(?:告诉|通知|吩咐)\s*[A-Za-z0-9_\u4e00-\u9fff.-]+"
    r"|给\s*[A-Za-z0-9_\u4e00-\u9fff.-]+\s*(?:发消息|发送消息|发指令|发送|发|说)"
    r"|对\s*[A-Za-z0-9_\u4e00-\u9fff.-]+\s*说"
    r"|tell\s+[A-Za-z0-9_.-]+\s+to\b"
    r"|send(?:\s+to)?\s+[A-Za-z0-9_.-]+\s*[:：]"
    r")",
    re.IGNORECASE,
)

_CONNECTOR_RE = re.compile(
    r"(?:[，,。]\s*|\s+)(?:并且同时|然后|顺便|另外|接着|同时|then)\s*",
    re.IGNORECASE,
)


class VoicePilotOrchestrator:
    """Central coordinator managing cross-agent workers, strict FIFO inbox, and voice routing."""

    def __init__(
        self,
        store: Optional[StateStore] = None,
        settings: Optional[VoicePilotSettings] = None,
        voice: Optional[VoiceEngine] = None,
        max_workers: int = 8,
    ) -> None:
        self.settings = settings if settings is not None else load_config()
        if store is None:
            self.store = StateStore(db_path=self.settings.db_path)
            if self.settings.sessions:
                sync_config_sessions(self.settings, self.store)
        else:
            self.store = store

        if voice is None:
            self.voice = VoiceEngine(
                tts_engine=self.settings.tts_engine,
                rate=self.settings.tts_rate,
                voice=self.settings.tts_voice,
                stt_engine=self.settings.stt_engine,
                dry_run=not self.settings.auto_speak,
            )
        else:
            self.voice = voice

        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="voicepilot-worker",
        )
        self._futures: Dict[str, Future[InboxItem]] = {}
        self._all_futures: List[Future[InboxItem]] = []
        self._futures_lock = threading.Lock()
        self._queues: Dict[str, deque[Tuple[Future[InboxItem], str, int, float]]] = {}
        self._paused: set[str] = set()
        self._closing = False
        self._completion_order = threading.Condition()
        self._tickets = count()
        self._next_commit = 0
        self._callbacks: List[Callable[[InboxItem], None]] = []

        # Auto-recover any dead in-flight worker jobs so no messages are ever silently lost.
        self.store.recover_dead_inflight_jobs()

    def add_inbox_listener(self, callback: Callable[[InboxItem], None]) -> None:
        """Register a listener invoked whenever a background worker pushes an InboxItem."""
        self._callbacks.append(callback)

    def shutdown(self, wait: bool = True) -> None:
        """Cleanly shut down background worker threads and stop active TTS."""
        self.voice.stop_speaking()
        with self._futures_lock:
            self._closing = True
            pending = [f for name in self._paused for f, *_ in self._queues.pop(name)]
            self._paused.clear()
        for future in pending:
            future.cancel()
        self._executor.shutdown(wait=wait)

    # ------------------------------------------------------------------
    # Session Management
    # ------------------------------------------------------------------

    def _resolve_session(self, name: str) -> Optional[SessionConfig]:
        exact = self.store.get_session(name)
        if exact is not None:
            return exact
        target_low = name.strip().lower()
        for s in self.store.list_sessions():
            if s.name.lower() == target_low:
                return s
        return None

    def _require_session(self, name: str) -> SessionConfig:
        found = self._resolve_session(name)
        if found is not None:
            return found
        # Zero-mount auto-resolution: if `name` matches an existing local project folder, auto-register it!
        resolved_dir = resolve_project_folder(name)
        if resolved_dir is not None:
            alias = slugify_session_name(name, fallback=resolved_dir.name)
            return self.register_session(
                name=alias,
                provider=self.settings.orchestrator_provider,
                project_dir=str(resolved_dir),
            )
        known = [s.name for s in self.store.list_sessions()]
        known_txt = ", ".join(known) if known else "(none)"
        raise KeyError(
            f"Session '{name}' is not registered and no matching folder was found. Known sessions: {known_txt}"
        )

    def sync_sessions(self) -> Dict[str, Any]:
        """Auto-discover and adopt active local Antigravity, ChatGPT/Codex, and Claude Code sessions."""
        return adopt_discovered_sessions(self.store)

    def open_new_conversation(
        self,
        target_or_folder: str,
        provider: Optional[Union[Provider, str]] = None,
        model: Optional[str] = None,
        effort: Union[EffortLevel, str] = EffortLevel.MEDIUM,
        mode: str = "auto",
        alias: Optional[str] = None,
    ) -> SessionConfig:
        """Open a brand-new conversation in any folder (auto-resolving folder names without pre-mounting)."""
        resolved = resolve_project_folder(target_or_folder)
        if resolved is not None:
            proj_dir = str(resolved)
            default_alias = slugify_session_name(resolved.name)
        else:
            existing = self._resolve_session(target_or_folder)
            if existing is not None:
                proj_dir = existing.project_dir
                default_alias = f"{existing.name}-new"
            else:
                proj_dir = os.path.abspath(os.path.expanduser(target_or_folder))
                default_alias = slugify_session_name(os.path.basename(proj_dir) or target_or_folder)

        chosen_name = (alias or default_alias).strip()
        # If an active session already uses chosen_name and has history, either reset or create unique alias
        existing_same = self.store.get_session(chosen_name)
        if existing_same is not None and alias is None and existing_same.external_session_id:
            suffix = 2
            while self.store.get_session(f"{chosen_name}-{suffix}") is not None:
                suffix += 1
            chosen_name = f"{chosen_name}-{suffix}"

        chosen_provider = provider if provider is not None else self.settings.orchestrator_provider
        created = self.register_session(
            name=chosen_name,
            provider=chosen_provider,
            project_dir=proj_dir,
            model=model,
            effort=effort,
            mode=mode,
        )
        # Ensure fresh external_session_id so it truly opens a brand-new conversation
        return self.store.update_session_settings(created.name, reset_external_session=True)

    def register_session(
        self,
        name: str,
        provider: Union[Provider, str],
        project_dir: str,
        model: Optional[str] = None,
        effort: Union[EffortLevel, str] = EffortLevel.MEDIUM,
        mode: str = "auto",
        extra: Optional[Dict[str, Any]] = None,
    ) -> SessionConfig:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Session name cannot be empty.")

        norm_provider = (
            provider
            if isinstance(provider, Provider)
            else Provider.normalize(str(provider))
        )
        norm_effort = (
            effort
            if isinstance(effort, EffortLevel)
            else EffortLevel.normalize(str(effort))
        )
        norm_dir = os.path.abspath(os.path.expanduser(project_dir.strip()))
        clean_model = model.strip() if isinstance(model, str) and model.strip() else None
        clean_mode = (mode or "auto").strip() or "auto"

        existing = self.store.get_session(clean_name)
        ext_id = (
            existing.external_session_id
            if existing
            and existing.provider == norm_provider
            and os.path.abspath(os.path.expanduser(existing.project_dir)) == norm_dir
            else None
        )
        merged_extra = dict(existing.extra) if existing else {}
        if existing and (existing.provider != norm_provider or existing.project_dir != norm_dir):
            merged_extra.pop("codex_trust", None)
        if extra:
            merged_extra.update(extra)

        cfg = SessionConfig(
            name=clean_name,
            provider=norm_provider,
            project_dir=norm_dir,
            model=clean_model,
            effort=norm_effort,
            mode=clean_mode,
            external_session_id=ext_id,
            status=existing.status if existing else SessionStatus.IDLE,
            last_error=existing.last_error if existing else None,
            created_at=existing.created_at if existing else "",
            updated_at=existing.updated_at if existing else "",
            extra=merged_extra,
        )
        return self.store.upsert_session(cfg)

    def configure_session(
        self,
        name: str,
        *,
        model: Optional[str] = None,
        effort: Optional[Union[EffortLevel, str]] = None,
        mode: Optional[str] = None,
        provider: Optional[Union[Provider, str]] = None,
        project_dir: Optional[str] = None,
        reset_session: bool = False,
    ) -> SessionConfig:
        target = self._require_session(name)
        norm_effort = (
            effort
            if effort is None or isinstance(effort, EffortLevel)
            else EffortLevel.normalize(str(effort))
        )
        norm_provider = (
            provider
            if provider is None or isinstance(provider, Provider)
            else Provider.normalize(str(provider))
        )
        norm_dir = (
            os.path.abspath(os.path.expanduser(project_dir.strip()))
            if project_dir is not None
            else None
        )
        return self.store.update_session_settings(
            target.name,
            model=model,
            effort=norm_effort,
            mode=mode,
            provider=norm_provider,
            project_dir=norm_dir,
            reset_external_session=reset_session,
        )

    def list_sessions(self) -> List[SessionConfig]:
        return self.store.list_sessions()

    # ------------------------------------------------------------------
    # Unresolved Tasks Audit Ledger (Zero-Dropped-Instructions)
    # ------------------------------------------------------------------

    def audit_unresolved_tasks(
        self,
        session_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Audit all sessions for failed or crash-recovered tasks not yet closed."""
        tasks = self.store.list_unresolved_tasks(
            session_name=session_name,
            auto_recover=True,
        )
        task_dicts = [t.to_dict() for t in tasks]
        if tasks:
            names = ", ".join(t.session_name for t in tasks)
            warning: Optional[str] = (
                f"⚠️ ZERO-DROP ALERT: 检测到 {len(tasks)} 个未闭环异常/中断任务（{names}）！"
                "严禁静默遗忘：请立即核查 last_prompt 与 last_error，主动重试恢复或向用户汇报后执行 voxtower resolve。"
            )
        else:
            warning = None
        return {
            "has_unresolved": bool(tasks),
            "unresolved_count": len(tasks),
            "unresolved_tasks": task_dicts,
            "unresolved_warning": warning,
        }

    def unresolved_alert_payload(
        self,
        session_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return compact alert fields to attach to list/check/pop/doctor responses."""
        audit = self.audit_unresolved_tasks(session_name=session_name)
        return {
            "unresolved_count": audit["unresolved_count"],
            "unresolved_tasks": audit["unresolved_tasks"],
            "unresolved_warning": audit["unresolved_warning"],
        }

    def resolve_unresolved_task(
        self,
        session_name: str,
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mark a single session's unresolved failure/crash incident as closed."""
        resolved = self.store.resolve_unresolved_task(session_name, reason=reason)
        remaining = self.audit_unresolved_tasks()
        return {
            "ok": True,
            "resolved": resolved,
            "remaining_unresolved_count": remaining["unresolved_count"],
            "unresolved_tasks": remaining["unresolved_tasks"],
            "unresolved_warning": remaining["unresolved_warning"],
        }

    def resolve_all_unresolved_tasks(
        self,
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mark all currently unresolved failure/crash incidents as closed."""
        resolved_list = self.store.resolve_all_unresolved_tasks(reason=reason)
        remaining = self.audit_unresolved_tasks()
        return {
            "ok": True,
            "resolved_count": len(resolved_list),
            "resolved": resolved_list,
            "remaining_unresolved_count": remaining["unresolved_count"],
            "unresolved_tasks": remaining["unresolved_tasks"],
            "unresolved_warning": remaining["unresolved_warning"],
        }

    # ------------------------------------------------------------------
    # Background Dispatch & Strict FIFO Enqueue
    # ------------------------------------------------------------------

    def dispatch(
        self,
        session_name: str,
        prompt: str,
        wait: bool = False,
        timeout_sec: int = 0,
    ) -> Union[Future[InboxItem], InboxItem]:
        """Dispatch a prompt to a target project session and push completion into FIFO inbox."""
        session = self._require_session(session_name)
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("Dispatch prompt cannot be empty.")

        canonical_name = session.name
        queued_at = time.time()
        future: Future[InboxItem] = Future()
        with self._futures_lock:
            # One drain worker per active session. Backlogs consume no extra workers.
            if self._closing:
                raise RuntimeError("Dispatcher is shutting down")
            if canonical_name in self._paused:
                # The next explicit message answers the approval before older work resumes.
                self._executor.submit(self._drain_session, canonical_name)
                self._paused.remove(canonical_name)
                self._queues[canonical_name].appendleft((future, clean_prompt, timeout_sec, queued_at))
            else:
                if canonical_name not in self._queues:
                    self._executor.submit(self._drain_session, canonical_name)
                    self._queues[canonical_name] = deque()
                self._queues[canonical_name].append((future, clean_prompt, timeout_sec, queued_at))
            self._futures[canonical_name] = future
            self._all_futures = [f for f in self._all_futures if not f.done()]
            self._all_futures.append(future)

        if wait:
            return future.result(timeout=(timeout_sec + 30) if timeout_sec > 0 else None)
        return future

    def _drain_session(self, name: str) -> None:
        while True:
            with self._futures_lock:
                if not self._queues[name]:
                    del self._queues[name]
                    return
                future, prompt, timeout, queued_at = self._queues[name].popleft()
            if not future.set_running_or_notify_cancel():
                continue
            try:
                item = self._run_turn(name, prompt, timeout, queued_at)
            except Exception as exc:
                future.set_exception(exc)
            else:
                future.set_result(item)
                if item.event_type == EventType.APPROVAL_NEEDED:
                    return

    def _retry_restricted(
        self,
        adapter: BaseAgentAdapter,
        session: SessionConfig,
        prompt: str,
        history: List[Dict[str, Any]],
        res: AdapterResult,
        remaining: int,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        """Keep both turns in history but publish only the final outcome."""
        resume_id = res.external_session_id or session.external_session_id
        retry = replace(session, external_session_id=resume_id)
        if res.metadata.get("backend") == "agy_cli":
            # Do not switch to Gemini REST if the original CLI becomes unavailable.
            retry.extra = {**session.extra, "backend": "agy_cli_only"}
            if res.metadata.get("cli_resume_id"):
                retry.extra["cli_resumable"] = True
        previous = res.raw_text or res.error or res.spoken_summary
        followup = _FALLBACK_PROMPT
        if not resume_id:
            followup = f"原任务：{prompt}\n\n{_FALLBACK_PROMPT}"
        self.store.record_turn(session.name, "assistant", previous)
        self.store.record_turn(session.name, "user", followup)
        context = history + [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": previous},
        ]
        try:
            res = adapter.send(
                retry,
                followup,
                history=context,
                timeout_sec=remaining,
                on_progress=on_progress,
                on_heartbeat=on_heartbeat,
            )
        except Exception as exc:
            res = AdapterResult(False, str(exc), f"降级重试失败：{exc}", error=str(exc))
        res.external_session_id = res.external_session_id or resume_id
        return res

    def _run_turn(
        self,
        session_name: str,
        prompt: str,
        timeout_sec: int,
        queued_at: float,
    ) -> InboxItem:
        session = self.store.get_session(session_name)
        if session is None:
            raise KeyError(f"Session '{session_name}' disappeared during execution.")

        history = self.store.get_turns(session_name, limit=16)
        self.store.record_turn(session_name, "user", prompt, model=session.model,
                               effort=session.effort.value)
        self.store.update_session_runtime(session_name, status=SessionStatus.RUNNING, clear_error=True)

        # Persist durable in-flight job BEFORE starting the worker/subprocess.
        inflight = self.store.create_inflight_job(
            session_name=session.name,
            prompt=prompt,
            worker_pid=os.getpid(),
        )

        def _on_progress(partial: str) -> None:
            self.store.update_inflight_heartbeat(inflight.job_id, partial_output=partial)

        def _on_heartbeat() -> None:
            self.store.update_inflight_heartbeat(inflight.job_id)

        try:
            started = time.monotonic()
            adapter = get_adapter(session.provider)
            if session.provider != Provider.MOCK:
                adapter.limiter = ProviderLimiter(
                    session.provider, self.settings.rate_limits[session.provider], queued_at
                )
                if self.settings.use_api_key:
                    session = replace(session, extra={**session.extra, "use_api_key": True})
            res = adapter.send(
                session,
                prompt,
                history=history,
                timeout_sec=timeout_sec,
                on_progress=_on_progress,
                on_heartbeat=_on_heartbeat,
            )
            if _mark_approval(res) and current_policy(self.settings) == "auto_fallback":
                remaining = (timeout_sec - int(time.monotonic() - started)) if timeout_sec > 0 else 0
                if timeout_sec <= 0 or remaining > 0:
                    res = self._retry_restricted(
                        adapter,
                        session,
                        prompt,
                        history,
                        res,
                        remaining,
                        on_progress=_on_progress,
                        on_heartbeat=_on_heartbeat,
                    )
                    _mark_approval(res)
        except Exception as exc:
            res = AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary=f"执行异常：{exc}",
                error=str(exc),
                model_used=session.model,
                effort_used=session.effort.value,
            )

        # Sequence at the adapter boundary, before any further database access.
        # The inbox AUTOINCREMENT id persists this order across restarts.
        ticket = next(self._tickets)
        with self._completion_order:
            self._completion_order.wait_for(lambda: ticket == self._next_commit)
        try:
            item = self.store.complete_turn(session, res, job_id=inflight.job_id)
        finally:
            with self._completion_order:
                self._next_commit += 1
                self._completion_order.notify_all()

        if item.event_type == EventType.APPROVAL_NEEDED:
            with self._futures_lock:
                pending = []
                if self._closing:
                    pending = self._queues.pop(session_name)
                else:
                    self._paused.add(session_name)
            for queued, *_ in pending:
                queued.cancel()

        for cb in list(self._callbacks):
            try:
                cb(item)
            except Exception:
                pass

        return item

    def wait_all(self, timeout: Optional[float] = None) -> None:
        """Wait for all active background dispatches to finish."""
        with self._futures_lock:
            active = list(self._all_futures)
        if active:
            concurrent.futures.wait(active, timeout=timeout)

    # ------------------------------------------------------------------
    # FIFO Queue Playback & Formatting
    # ------------------------------------------------------------------

    def format_inbox_announcement(self, item: InboxItem, remaining: int) -> str:
        """Format an ear-friendly Chinese spoken broadcast for an InboxItem."""
        if self.settings.pop_format == "raw":
            return item.raw_output
        provider_label = _PROVIDER_SPOKEN_LABELS.get(item.provider, item.provider.value)

        meta_bits: List[str] = []
        if item.model_used:
            meta_bits.append(f"模型 {item.model_used}")
        if item.effort_used:
            effort_label = _EFFORT_SPOKEN_LABELS.get(
                item.effort_used.lower(), item.effort_used
            )
            meta_bits.append(effort_label)
        model_part = f"（{'，'.join(meta_bits)}）" if meta_bits else ""

        summary = item.spoken_summary.strip()
        if item.event_type == EventType.APPROVAL_NEEDED and not any(
            kw in summary for kw in ("确认", "审批", "批准", "同意", "是否")
        ):
            summary = f"等待你确认：{summary}"
        elif item.event_type == EventType.ERROR and not any(
            kw in summary for kw in ("错误", "出错", "失败", "异常")
        ):
            summary = f"执行出错：{summary}"

        summary = summary.rstrip()
        if summary and summary[-1] not in ("。", "！", "？", ".", "!", "?"):
            summary = f"{summary}。"
        queue_tail = (
            f"队列里还有 {remaining} 条待播报。"
            if remaining > 0
            else "这是队列最后一条。"
        )
        return f"来自 {item.session_name} 的 {provider_label} 会话{model_part}：{summary}{queue_tail}"

    def _should_speak(self, speak: Optional[bool]) -> bool:
        return self.settings.auto_speak if speak is None else bool(speak)

    def pop_and_announce(
        self,
        speak: Optional[bool] = None,
        mark_previous_handled: bool = True,
    ) -> Optional[Tuple[InboxItem, str]]:
        """Pop the oldest pending FIFO inbox item, mark it READING, and speak it."""
        item = self.store.pop_next_inbox(mark_previous_handled=mark_previous_handled)
        if item is None:
            return None
        remaining = self.store.pending_count()
        announcement = self.format_inbox_announcement(item, remaining)
        if self._should_speak(speak):
            self.voice.speak(announcement)
        return item, announcement

    def skip_and_announce(
        self,
        speak: Optional[bool] = None,
    ) -> Optional[Tuple[InboxItem, str]]:
        """Mark current reading item SKIPPED, pop the next FIFO item, and speak it."""
        item = self.store.skip_current_and_pop_next()
        if item is None:
            return None
        remaining = self.store.pending_count()
        announcement = self.format_inbox_announcement(item, remaining)
        if self._should_speak(speak):
            self.voice.speak(announcement)
        return item, announcement

    def repeat_current(
        self,
        speak: Optional[bool] = None,
    ) -> Optional[Tuple[InboxItem, str]]:
        """Re-announce the currently active READING item without advancing the queue."""
        item = self.store.get_current_reading()
        if item is None:
            return None
        remaining = self.store.pending_count()
        announcement = self.format_inbox_announcement(item, remaining)
        if self._should_speak(speak):
            self.voice.speak(announcement)
        return item, announcement

    # ------------------------------------------------------------------
    # Natural Voice / Text Command Parser & Router
    # ------------------------------------------------------------------

    def _split_clauses(
        self,
        utterance: str,
        known_session_names: List[str],
    ) -> List[str]:
        """Split a multi-intent spoken utterance into ordered action clauses."""
        clauses: List[str] = []
        known_low = {n.lower() for n in known_session_names}

        def _looks_like_new_command(tail: str) -> bool:
            t = tail.strip()
            if not t:
                return False
            if _ROUTER_TRIGGER_RE.match(t):
                return True
            # Also check "让/叫/请 <known_session> ..." so known sessions trigger a split
            # while "然后让它跑测试" (where "它" is not a session) stays in the prompt!
            m_let = re.match(
                r"^(?:让|叫|请)\s*([A-Za-z0-9_\u4e00-\u9fff.-]+)",
                t,
                flags=re.IGNORECASE,
            )
            if m_let:
                cand = m_let.group(1)
                if cand.lower() in known_low:
                    return True
                # ASCII session identifier followed by whitespace (e.g. "让 frontend 检查")
                if re.match(r"^[A-Za-z][A-Za-z0-9_.-]*$", cand) and len(t) > m_let.end() and t[m_let.end()].isspace():
                    return True
            return False

        # Preserve command text such as "echo a;b" and quoted examples.
        separators = re.compile(r"""\x5c.|["'`“”‘’]|[；;]+|""" + _CONNECTOR_RE.pattern, re.I)
        quote = None
        cursor = 0
        for match in separators.finditer(utterance):
            token = match.group()
            if quote:
                if token == quote:
                    quote = None
                continue
            if token.startswith("\\"):
                continue
            if token in ('"', "'", "`", "“", "‘"):
                if token == "'" and match.start() and utterance[match.start() - 1].isalnum():
                    continue
                quote = {"“": "”", "‘": "’"}.get(token, token)
                continue
            left = utterance[cursor:match.start()].strip(" ，,。")
            tail = re.sub(r"^\s*(?:then\b|然后|接着|顺便|另外)?[，,\s]*", "",
                          utterance[match.end():], flags=re.I)
            head = re.split(r"[；;]", tail, maxsplit=1)[0].strip()
            navigation = re.fullmatch(
                r"(?:请)?(?:下一条|下一个|念下一条|读下一条|跳过|跳过当前|next|skip)", left, re.I
            )
            if left and tail and (navigation or _looks_like_new_command(head)):
                clauses.append(left)
                cursor = len(utterance) - len(tail)
        clauses.append(utterance[cursor:].strip())

        return [c for c in clauses if c]

    def parse_voice_command(self, utterance: str) -> List[RouteCommand]:
        """Parse a single- or multi-clause Chinese/English spoken utterance into RouteCommands."""
        text = (utterance or "").strip()
        if not text:
            return []

        sessions = self.store.list_sessions()
        # Sort longest name first so `api-v2` matches before `api`
        sessions_sorted = sorted(sessions, key=lambda s: len(s.name), reverse=True)
        known_names = [s.name for s in sessions_sorted]
        name_lookup = {s.name.lower(): s.name for s in sessions_sorted}

        clauses = self._split_clauses(text, known_names)
        commands: List[RouteCommand] = []
        last_target: Optional[str] = None

        after_navigation = False
        for clause in clauses:
            cmd = self._parse_single_clause(
                clause,
                known_names=known_names,
                name_lookup=name_lookup,
                last_target=last_target,
                after_navigation=after_navigation,
            )
            if cmd.action in (ActionType.NEXT, ActionType.SKIP):
                after_navigation = True
                last_target = None
            if cmd.target_session:
                last_target = cmd.target_session
            commands.append(cmd)

        return commands

    def _parse_single_clause(
        self,
        clause: str,
        *,
        known_names: List[str],
        name_lookup: Dict[str, str],
        last_target: Optional[str],
        after_navigation: bool = False,
    ) -> RouteCommand:
        clean = re.sub(
            r"^(?:顺便|另外|然后|接着|还有|同时|并且|再帮我|顺带)[，,\s]*",
            "",
            clause.strip(),
        ).strip()
        if not clean:
            clean = clause.strip()
        norm_nav = re.sub(r"^[请帮我麻烦\s]+", "", clean)
        norm_nav = norm_nav.strip(" 。！!？?，,.")
        low_nav = norm_nav.lower()

        # 1. Navigation & Global Control
        if low_nav in {
            "下一条",
            "下一个",
            "念下一条",
            "读下一条",
            "播报下一条",
            "听下一条",
            "下一条消息",
            "下一个消息",
            "next",
            "next item",
            "pop",
        }:
            return RouteCommand(action=ActionType.NEXT)

        if low_nav in {
            "跳过",
            "先跳过",
            "跳过这条",
            "跳过当前",
            "跳过此条",
            "skip",
            "skip current",
        }:
            return RouteCommand(action=ActionType.SKIP)

        if low_nav in {
            "重念",
            "重复",
            "再说一遍",
            "再念一遍",
            "再读一遍",
            "重播",
            "repeat",
            "again",
        }:
            return RouteCommand(action=ActionType.REPEAT)

        if low_nav in {
            "详细",
            "详情",
            "展开",
            "看全文",
            "查看全文",
            "查看详情",
            "完整输出",
            "看代码",
            "details",
            "detail",
            "raw",
        }:
            return RouteCommand(action=ActionType.DETAILS)

        if low_nav in {
            "状态",
            "全局状态",
            "队列情况",
            "查看状态",
            "会话状态",
            "队列状态",
            "status",
            "sessions",
        }:
            return RouteCommand(action=ActionType.STATUS)

        if low_nav in {
            "同步",
            "同步会话",
            "同步对话",
            "扫描会话",
            "接管会话",
            "接管所有会话",
            "接管现有会话",
            "接管正在运行的会话",
            "sync",
            "sync sessions",
            "discover",
        }:
            return RouteCommand(action=ActionType.STATUS, note="sync_sessions")

        if low_nav in {"帮助", "使用帮助", "怎么用", "help", "?"}:
            return RouteCommand(action=ActionType.HELP)

        if low_nav in {"退出", "结束", "退出程序", "关闭", "quit", "exit"}:
            return RouteCommand(action=ActionType.QUIT)

        # 2. Register new session
        reg_cmd = self._try_parse_register(clean)
        if reg_cmd is not None:
            return reg_cmd

        # 3. Configure session (model / effort / provider / mode)
        cfg_cmd = self._try_parse_configure(clean, name_lookup, last_target)
        if cfg_cmd is not None:
            return cfg_cmd

        # 4. Send instruction to explicitly named session
        send_cmd = self._try_parse_targeted_send(clean, known_names, name_lookup)
        if send_cmd is not None:
            return send_cmd

        # Navigation is executed later. Never guess the future reading target.
        if after_navigation or self.store.get_current_reading() is not None:
            return RouteCommand(action=ActionType.REPLY_CURRENT, prompt=clean)

        if self.settings.use_llm_router:
            llm_cmd = self._llm_parse_voice_command(clean, known_names)
            if llm_cmd is not None:
                return llm_cmd

        if len(known_names) == 1:
            return RouteCommand(
                action=ActionType.REPLY_CURRENT,
                target_session=known_names[0],
                prompt=clean,
                note="Routed to sole registered session",
            )

        return RouteCommand(
            action=ActionType.REPLY_CURRENT,
            target_session=None,
            prompt=clean,
            note="No active reading item and multiple/zero sessions registered",
        )

    def _try_parse_register(self, clause: str) -> Optional[RouteCommand]:
        s = clause.strip().rstrip("。！!")

        # Pattern A (Chinese): 添加项目 <name> 路径 <dir> 使用 <provider> [模型 <m>] [思考强度 <e>]
        m_zh1 = re.match(
            r"^(?:添加|注册|新建)(?:项目|会话)\s+(?P<name>\S+)\s+"
            r"(?:路径|目录)(?:为|是)?\s*(?P<dir>\S+)\s+"
            r"(?:使用|用|平台|后端|provider)(?:为|是)?\s*(?P<provider>[A-Za-z0-9_-]+)"
            r"(?P<rest>.*)$",
            s,
            flags=re.IGNORECASE,
        )
        # Pattern B (Chinese): 添加项目 <name> 使用 <provider> 路径 <dir> ...
        m_zh2 = re.match(
            r"^(?:添加|注册|新建)(?:项目|会话)\s+(?P<name>\S+)\s+"
            r"(?:使用|用|平台|后端|provider)(?:为|是)?\s*(?P<provider>[A-Za-z0-9_-]+)\s+"
            r"(?:路径|目录)(?:为|是)?\s*(?P<dir>\S+)"
            r"(?P<rest>.*)$",
            s,
            flags=re.IGNORECASE,
        )
        # Pattern C (English): register [session] <name> <provider> <dir> [model <m>] [effort <e>]
        m_en = re.match(
            r"^register(?:\s+session)?\s+(?P<name>\S+)\s+(?P<provider>[A-Za-z0-9_-]+)\s+(?P<dir>\S+)"
            r"(?P<rest>.*)$",
            s,
            flags=re.IGNORECASE,
        )

        # Pattern D (Natural spoken Chinese "open new conversation"):
        # e.g. "在 EcoXplain 开个新的 ChatGPT 对话，模型用 o3，思考强度调到高，帮我检查代码"
        # or   "用 Antigravity 在 proxy-lab 新开一个对话排查超时"
        m_nat1 = re.match(
            r"^(?:请|帮我)?(?:在|给|到)\s*(?P<dir>\S+?)\s*"
            r"(?:目录|文件夹|项目|里|下)?\s*(?:用\s*(?P<prov1>[A-Za-z0-9_-]+)\s*)?"
            r"(?:新开|开一个新|开个新|新建|创建|开启新)(?:的)?\s*(?:(?P<prov2>[A-Za-z0-9_-]+)\s*)?(?:对话|会话)"
            r"(?P<rest>.*)$",
            s,
            flags=re.IGNORECASE,
        )
        m_nat2 = re.match(
            r"^(?:请|帮我)?(?:用|使用)\s*(?P<prov1>[A-Za-z0-9_-]+)\s*(?:在|给)\s*"
            r"(?P<dir>\S+?)\s*(?:目录|文件夹|项目|里|下)?\s*"
            r"(?:新开|开一个新|开个新|新建|创建|开个|开一个)(?:的)?\s*(?:对话|会话)"
            r"(?P<rest>.*)$",
            s,
            flags=re.IGNORECASE,
        )
        m_nat = m_nat1 or m_nat2
        if m_nat:
            raw_dir = m_nat.group("dir").strip()
            resolved_dir = resolve_project_folder(raw_dir)
            final_dir = str(resolved_dir) if resolved_dir else raw_dir
            raw_prov = (m_nat.groupdict().get("prov1") or m_nat.groupdict().get("prov2") or "").strip()
            prov = self.settings.orchestrator_provider
            if raw_prov:
                try:
                    prov = Provider.normalize(raw_prov)
                except ValueError:
                    pass
            rest = (m_nat.group("rest") or "").strip(" ，,。:：")
            model_nat: Optional[str] = None
            effort_nat: Optional[EffortLevel] = None
            m_mod_n = re.search(
                r"(?:模型|model)\s*(?:用|选|设为|改成|为|是|=|:)?\s*([A-Za-z0-9._:/-]+)",
                rest,
                flags=re.IGNORECASE,
            )
            if m_mod_n:
                model_nat = m_mod_n.group(1).strip("，,。")
                rest = (rest[: m_mod_n.start()] + " " + rest[m_mod_n.end() :]).strip(" ，,。")
            m_eff_n = re.search(
                rf"(?:思考强度|推理强度|思考|强度|effort)\s*(?:调到|调成|设为|改成|用|为|是|=|:)?\s*({_EFFORT_WORDS_PATTERN})",
                rest,
                flags=re.IGNORECASE,
            )
            if m_eff_n:
                try:
                    effort_nat = EffortLevel.normalize(m_eff_n.group(1))
                except ValueError:
                    pass
                rest = (rest[: m_eff_n.start()] + " " + rest[m_eff_n.end() :]).strip(" ，,。")
            alias_base = slugify_session_name(Path(final_dir).name if "/" in final_dir else raw_dir)
            return RouteCommand(
                action=ActionType.REGISTER,
                target_session=alias_base,
                provider=prov,
                project_dir=final_dir,
                model=model_nat,
                effort=effort_nat,
                prompt=rest if rest else None,
                note="open_new",
            )

        m = m_zh1 or m_zh2 or m_en
        if not m:
            return None

        try:
            prov = Provider.normalize(m.group("provider"))
        except ValueError:
            return None

        rest = m.group("rest") or ""
        model: Optional[str] = None
        effort: Optional[EffortLevel] = None

        m_mod = re.search(
            r"(?:模型|model)\s*(?:为|是|=|:)?\s*([A-Za-z0-9._:/-]+)",
            rest,
            flags=re.IGNORECASE,
        )
        if m_mod:
            model = m_mod.group(1)

        m_eff = re.search(
            rf"(?:思考强度|推理强度|强度|effort)\s*(?:为|是|=|:)?\s*({_EFFORT_WORDS_PATTERN})",
            rest,
            flags=re.IGNORECASE,
        )
        if m_eff:
            try:
                effort = EffortLevel.normalize(m_eff.group(1))
            except ValueError:
                pass

        return RouteCommand(
            action=ActionType.REGISTER,
            target_session=m.group("name"),
            provider=prov,
            project_dir=m.group("dir"),
            model=model,
            effort=effort,
        )

    def _try_parse_configure(
        self,
        clause: str,
        name_lookup: Dict[str, str],
        last_target: Optional[str],
    ) -> Optional[RouteCommand]:
        s = clause.strip().rstrip("。！!.")

        # Never misclassify explicit SEND sentences like "让 backend 把数据库模型改成 UUID"
        if re.match(r"^(?:告诉|让|叫|通知|吩咐|给|对|@|tell\b|send\b|ask\b)", s, flags=re.IGNORECASE):
            return None

        target: Optional[str] = None
        body = s

        # Chinese configure intros: "把 <session> 的...", "设置 <session> ...", "把 <session> 切换到..."
        m_zh = re.match(
            r"^(?:请|帮我)?(?:把|将|设置|修改|调整|切换)\s*(?:会话|项目)?\s*"
            r"(?P<sess>[A-Za-z0-9_\u4e00-\u9fff.-]+?)\s*"
            r"(?:的(?=(?:模型|思考|推理|强度|模式|平台|后端|provider|model|effort|mode))|\s+|(?=切换到|切换为|换成))"
            r"(?P<body>.+)$",
            s,
            flags=re.IGNORECASE,
        )
        m_en = re.match(
            r"^(?:set|configure|switch)\s+(?P<sess>[A-Za-z0-9_.-]+)\s+(?P<body>.+)$",
            s,
            flags=re.IGNORECASE,
        )

        if m_zh:
            raw_sess = m_zh.group("sess").strip()
            target = name_lookup.get(raw_sess.lower(), raw_sess)
            body = m_zh.group("body").strip()
        elif m_en:
            raw_sess = m_en.group("sess").strip()
            target = name_lookup.get(raw_sess.lower(), raw_sess)
            body = m_en.group("body").strip()
        else:
            # Direct "<known_session> 的模型改成..." or follow-up clause "思考强度调成极高"
            for low_name, canonical in name_lookup.items():
                if s.lower().startswith(low_name):
                    tail = s[len(canonical) :].lstrip(" 的")
                    if re.match(
                        r"^(?:模型|思考强度|推理强度|思考|强度|模式|平台|切换到|切换为|model\b|effort\b|provider\b|mode\b)",
                        tail,
                        flags=re.IGNORECASE,
                    ):
                        target = canonical
                        body = tail
                        break
            if target is None and last_target and re.match(
                r"^(?:并且|同时)?(?:模型|思考强度|推理强度|强度|模式|平台|切换到|model\b|effort\b|mode\b)",
                s,
                flags=re.IGNORECASE,
            ):
                target = last_target
                body = s

        if not target:
            return None

        model: Optional[str] = None
        effort: Optional[EffortLevel] = None
        provider: Optional[Provider] = None
        mode: Optional[str] = None

        m_model = re.search(
            r"(?:模型|model)\s*(?:改成|改为|设为|设置为|调成|调为|换成|切换为|切换到|变成|用|为|is|to|=|:)?\s*"
            r"([A-Za-z0-9._:/-]+)",
            body,
            flags=re.IGNORECASE,
        )
        if m_model:
            cand_model = m_model.group(1).strip("，,;；。")
            if cand_model.lower() not in {"effort", "mode", "provider"}:
                model = cand_model

        m_effort = re.search(
            rf"(?:思考强度|推理强度|思考深度|思考|强度|effort|reasoning)\s*"
            rf"(?:改成|改为|设为|设置为|调成|调为|调到|调整为|变成|为|is|to|=|:)?\s*"
            rf"({_EFFORT_WORDS_PATTERN})",
            body,
            flags=re.IGNORECASE,
        )
        if m_effort:
            try:
                effort = EffortLevel.normalize(m_effort.group(1))
            except ValueError:
                pass

        m_prov = re.search(
            rf"(?:(?:平台|后端|引擎|provider)\s*(?:改成|改为|设为|设置为|换成|切换为|切换到|为|to|=|:)\s*"
            rf"|(?:切换到|切换为|切到|换成|改用)\s*)"
            rf"({_PROVIDER_WORDS_PATTERN})\b",
            body,
            flags=re.IGNORECASE,
        )
        if m_prov:
            try:
                provider = Provider.normalize(m_prov.group(1))
            except ValueError:
                pass

        m_mode = re.search(
            rf"(?:执行模式|模式|mode)\s*(?:改成|改为|设为|设置为|调成|切换为|切换到|为|is|to|=|:)?\s*"
            rf"({_MODE_WORDS_PATTERN})\b",
            body,
            flags=re.IGNORECASE,
        )
        if m_mode:
            mode = m_mode.group(1).lower()

        if model is None and effort is None and provider is None and mode is None:
            return None

        return RouteCommand(
            action=ActionType.CONFIGURE,
            target_session=target,
            model=model,
            effort=effort,
            provider=provider,
            mode=mode,
        )

    def _try_parse_targeted_send(
        self,
        clause: str,
        known_names: List[str],
        name_lookup: Dict[str, str],
    ) -> Optional[RouteCommand]:
        s = clause.strip()

        # First: try matching against registered session names (longest first, case-insensitive)
        for canonical in known_names:
            esc = re.escape(canonical)
            patterns = [
                rf"^@{esc}(?:[:：，,\s]+)(?P<prompt>.+)$",
                rf"^(?:请|帮我)?(?:告诉|让|叫|通知|吩咐)\s*{esc}(?![A-Za-z0-9_.-])[:：，,\s]*(?P<prompt>.+)$",
                rf"^(?:请|帮我)?给\s*{esc}\s*(?:发消息|发送消息|发指令|发送|发|说)[:：，,\s]*(?P<prompt>.+)$",
                rf"^(?:请|帮我)?对\s*{esc}\s*说[:：，,\s]*(?P<prompt>.+)$",
                rf"^(?:请|帮我)?(?:向|往)\s*{esc}\s*(?:发送|发)[:：，,\s]*(?P<prompt>.+)$",
                rf"^tell\s+{esc}\s+to\s+(?P<prompt>.+)$",
                rf"^tell\s+{esc}[:：,\s]+(?P<prompt>.+)$",
                rf"^(?:send|dispatch|ask)(?:\s+to)?\s+{esc}[:：,\s]+(?P<prompt>.+)$",
                rf"^{esc}\s*[:：]\s*(?P<prompt>.+)$",
            ]
            for pat in patterns:
                m = re.match(pat, s, flags=re.IGNORECASE | re.DOTALL)
                if m:
                    prompt = m.group("prompt").strip()
                    if prompt:
                        return RouteCommand(
                            action=ActionType.SEND,
                            target_session=canonical,
                            prompt=prompt,
                        )

        # Second: explicit addressing syntax with an arbitrary session token (even if not yet registered)
        generic_patterns = [
            r"^@(?P<sess>[A-Za-z0-9_.-]+)[:：，,\s]+(?P<prompt>.+)$",
            r"^(?:请|帮我)?给\s*(?P<sess>[A-Za-z0-9_\u4e00-\u9fff.-]+?)\s*(?:发消息|发送消息|发指令|发)[:：，,\s]*(?P<prompt>.+)$",
            r"^(?:请|帮我)?对\s*(?P<sess>[A-Za-z0-9_\u4e00-\u9fff.-]+?)\s*说[:：，,\s]*(?P<prompt>.+)$",
            r"^(?:请|帮我)?(?:告诉|让|叫|通知|吩咐)\s*(?P<sess>[A-Za-z0-9_.-]+)(?:[:：，,\s]+|(?=[\u4e00-\u9fff]))(?P<prompt>.+)$",
            r"^tell\s+(?P<sess>[A-Za-z0-9_.-]+)\s+to\s+(?P<prompt>.+)$",
            r"^send(?:\s+to)?\s+(?P<sess>[A-Za-z0-9_.-]+)\s*[:：]\s*(?P<prompt>.+)$",
        ]
        for pat in generic_patterns:
            m = re.match(pat, s, flags=re.IGNORECASE | re.DOTALL)
            if m:
                raw_sess = m.group("sess").strip()
                prompt = m.group("prompt").strip()
                if raw_sess and prompt:
                    resolved = name_lookup.get(raw_sess.lower(), raw_sess)
                    return RouteCommand(
                        action=ActionType.SEND,
                        target_session=resolved,
                        prompt=prompt,
                    )

        return None

    def _llm_parse_voice_command(
        self,
        clause: str,
        known_names: List[str],
    ) -> Optional[RouteCommand]:
        """Optional lightweight stdlib HTTP LLM intent fallback when use_llm_router=True."""
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            return None

        reading = self.store.get_current_reading()
        sys_prompt = (
            "You are the VoicePilot intent router. Output ONLY a JSON object with keys: "
            "action (one of send, reply_current, next, skip, repeat, details, configure, register, status, help, quit), "
            "target_session (string or null), prompt (string or null), model (string or null), "
            "effort (none|low|medium|high|xhigh|max or null), provider (antigravity|chatgpt|claude|mock or null). "
            f"Known sessions: {known_names}. Current reading session: {reading.session_name if reading else None}."
        )
        payload = json.dumps(
            {
                "model": self.settings.orchestrator_model or "gpt-4o-mini",
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": clause},
                ],
                "temperature": 0,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            limiter = ProviderLimiter(Provider.CHATGPT, self.settings.rate_limits[Provider.CHATGPT])
            body = limiter.request_json(req, timeout=6.0)
            content = body["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            action = ActionType(parsed["action"])
            eff = EffortLevel.normalize(parsed["effort"]) if parsed.get("effort") else None
            prov = Provider.normalize(parsed["provider"]) if parsed.get("provider") else None
            return RouteCommand(
                action=action,
                target_session=parsed.get("target_session"),
                prompt=parsed.get("prompt"),
                model=parsed.get("model"),
                effort=eff,
                provider=prov,
                project_dir=parsed.get("project_dir"),
                mode=parsed.get("mode"),
                note="llm_router",
            )
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Command Execution
    # ------------------------------------------------------------------

    def execute_voice_command(
        self,
        utterance: str,
        wait_dispatches: bool = False,
        speak: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Parse and execute a single- or multi-clause spoken/text command."""
        commands = self.parse_voice_command(utterance)
        should_speak = self._should_speak(speak)
        results: List[Dict[str, Any]] = []

        for cmd in commands:
            try:
                res = self._execute_single_command(
                    cmd,
                    wait_dispatches=wait_dispatches,
                    should_speak=should_speak,
                )
            except Exception as exc:
                err_msg = f"执行指令出错：{exc}"
                if should_speak:
                    self.voice.speak(err_msg)
                res = {
                    "action": cmd.action.value,
                    "ok": False,
                    "error": str(exc),
                    "message": err_msg,
                    "command": cmd.to_dict(),
                }
            results.append(res)

        return results

    def _execute_single_command(
        self,
        cmd: RouteCommand,
        *,
        wait_dispatches: bool,
        should_speak: bool,
    ) -> Dict[str, Any]:
        if cmd.action == ActionType.NEXT:
            popped = self.pop_and_announce(speak=should_speak)
            if popped is None:
                msg = "当前收件箱队列为空，没有待播报的消息。"
                if should_speak:
                    self.voice.speak(msg)
                return {"action": "next", "ok": True, "empty": True, "message": msg}
            item, announcement = popped
            return {
                "action": "next",
                "ok": True,
                "empty": False,
                "item": item.to_dict(),
                "announcement": announcement,
                "message": announcement,
                "remaining": self.store.pending_count(),
            }

        if cmd.action == ActionType.SKIP:
            popped = self.skip_and_announce(speak=should_speak)
            if popped is None:
                msg = "已跳过当前消息，队列里没有更多待播报消息。"
                if should_speak:
                    self.voice.speak(msg)
                return {"action": "skip", "ok": True, "empty": True, "message": msg}
            item, announcement = popped
            return {
                "action": "skip",
                "ok": True,
                "empty": False,
                "item": item.to_dict(),
                "announcement": announcement,
                "message": announcement,
                "remaining": self.store.pending_count(),
            }

        if cmd.action == ActionType.REPEAT:
            repeated = self.repeat_current(speak=should_speak)
            if repeated is None:
                msg = "当前没有正在播报的消息，请先说“下一条”。"
                if should_speak:
                    self.voice.speak(msg)
                return {"action": "repeat", "ok": False, "empty": True, "message": msg}
            item, announcement = repeated
            return {
                "action": "repeat",
                "ok": True,
                "empty": False,
                "item": item.to_dict(),
                "announcement": announcement,
                "message": announcement,
                "remaining": self.store.pending_count(),
            }

        if cmd.action == ActionType.DETAILS:
            cur = self.store.get_current_reading()
            if cur is None:
                return {
                    "action": "details",
                    "ok": False,
                    "message": "当前没有正在查看的消息，请先播报下一条。",
                }
            return {
                "action": "details",
                "ok": True,
                "item": cur.to_dict(),
                "raw_output": cur.raw_output,
                "message": f"#{cur.id} [{cur.session_name}] 完整内容：\n{cur.raw_output}",
            }

        if cmd.action == ActionType.STATUS:
            sync_info = None
            if cmd.note == "sync_sessions":
                sync_info = self.sync_sessions()
            sessions = self.list_sessions()
            pending = self.store.pending_count()
            reading = self.store.get_current_reading()
            running_cnt = sum(1 for s in sessions if s.status == SessionStatus.RUNNING)
            approval_cnt = sum(
                1 for s in sessions if s.status == SessionStatus.WAITING_APPROVAL
            )
            prefix = (
                f"已自动扫描并接管 {sync_info['adopted_count']} 个新会话。"
                if sync_info is not None
                else ""
            )
            msg = (
                f"{prefix}当前共管理 {len(sessions)} 个会话，其中 {running_cnt} 个正在运行，"
                f"{approval_cnt} 个等待确认；收件箱队列还有 {pending} 条待播报消息。"
            )
            if should_speak:
                self.voice.speak(msg)
            return {
                "action": "sync" if sync_info is not None else "status",
                "ok": True,
                "sync": sync_info,
                "message": msg,
                "pending_count": pending,
                "current_reading": reading.to_dict() if reading else None,
                "sessions": [s.to_dict() for s in sessions],
            }

        if cmd.action == ActionType.CONFIGURE:
            if not cmd.target_session:
                raise ValueError("未指定要修改配置的会话名称。")
            updated = self.configure_session(
                cmd.target_session,
                model=cmd.model,
                effort=cmd.effort,
                mode=cmd.mode,
                provider=cmd.provider,
                project_dir=cmd.project_dir,
            )
            msg = (
                f"已将 {updated.name} 更新为平台 {updated.provider.value}，"
                f"模型 {updated.model or '默认'}，思考强度 {updated.effort.value}。"
            )
            if should_speak:
                self.voice.speak(msg)
            return {
                "action": "configure",
                "ok": True,
                "session": updated.to_dict(),
                "message": msg,
            }

        if cmd.action == ActionType.REGISTER:
            if not cmd.target_session or not cmd.project_dir:
                raise ValueError("注册会话需要提供项目名称与目录路径。")
            if cmd.note == "open_new":
                created = self.open_new_conversation(
                    target_or_folder=cmd.project_dir,
                    provider=cmd.provider or self.settings.orchestrator_provider,
                    model=cmd.model,
                    effort=cmd.effort or EffortLevel.MEDIUM,
                    mode=cmd.mode or "auto",
                )
            else:
                resolved = resolve_project_folder(cmd.project_dir)
                proj_path = str(resolved) if resolved else cmd.project_dir
                created = self.register_session(
                    name=cmd.target_session,
                    provider=cmd.provider or Provider.ANTIGRAVITY,
                    project_dir=proj_path,
                    model=cmd.model,
                    effort=cmd.effort or EffortLevel.MEDIUM,
                    mode=cmd.mode or "auto",
                )
            msg = (
                f"已开启新会话 {created.name}，使用 {created.provider.value}，"
                f"目录 {created.project_dir}。"
            )
            dispatched_info = None
            if cmd.prompt:
                disp = self.dispatch(created.name, cmd.prompt, wait=wait_dispatches)
                if wait_dispatches and isinstance(disp, InboxItem):
                    dispatched_info = disp.to_dict()
                    msg += f" 已执行首条指令并入队（#{disp.id}）。"
                else:
                    msg += f" 已派发首条任务后台执行。"
            if should_speak:
                self.voice.speak(msg)
            return {
                "action": "register",
                "ok": True,
                "session": created.to_dict(),
                "dispatched_item": dispatched_info,
                "message": msg,
            }

        if cmd.action in (ActionType.SEND, ActionType.REPLY_CURRENT):
            if cmd.action == ActionType.REPLY_CURRENT:
                current = self.store.get_current_reading()
                if current:
                    cmd.target_session = current.session_name
            if not cmd.target_session:
                msg = (
                    "当前没有正在播报的消息，无法确定回复对象。"
                    "请先说“下一条”听取消息，或使用“告诉 <项目名> ...”指定目标会话。"
                )
                if should_speak:
                    self.voice.speak(msg)
                return {
                    "action": cmd.action.value,
                    "ok": False,
                    "error": msg,
                    "message": msg,
                }
            if not cmd.prompt:
                raise ValueError("发送给会话的指令内容不能为空。")

            dispatched = self.dispatch(
                cmd.target_session,
                cmd.prompt,
                wait=wait_dispatches,
            )
            if wait_dispatches and isinstance(dispatched, InboxItem):
                msg = (
                    f"已向 {dispatched.session_name} 发送指令并完成入队（#{dispatched.id}）："
                    f"{dispatched.spoken_summary}"
                )
                return {
                    "action": cmd.action.value,
                    "ok": True,
                    "target_session": dispatched.session_name,
                    "prompt": cmd.prompt,
                    "waited": True,
                    "item": dispatched.to_dict(),
                    "message": msg,
                }

            msg = f"已派发给 {cmd.target_session} 后台执行，完成后将按到达顺序排入收件箱。"
            if should_speak:
                self.voice.speak(f"已发送给 {cmd.target_session} 后台执行。")
            return {
                "action": cmd.action.value,
                "ok": True,
                "target_session": cmd.target_session,
                "prompt": cmd.prompt,
                "waited": False,
                "message": msg,
            }

        if cmd.action == ActionType.HELP:
            return {"action": "help", "ok": True, "message": _HELP_TEXT}

        if cmd.action == ActionType.QUIT:
            return {"action": "quit", "ok": True, "message": "已退出 VoicePilot。"}

        return {
            "action": cmd.action.value,
            "ok": False,
            "message": f"未知动作类型: {cmd.action}",
        }
