"""Zero-dependency Stdio MCP Server for VoicePilot (JSON-line & Content-Length framing)."""

from __future__ import annotations

from concurrent.futures import Future
import json
import re
import sys
import threading
from typing import Any, BinaryIO, Dict, List, Optional, Tuple, Union

from voicepilot.config import (
    VoicePilotSettings,
    diagnose_providers,
    load_config,
    sync_config_sessions,
)
from voicepilot.models import EventType, InboxItem
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore
from voicepilot.voice import VoiceEngine


_SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)


def _ToolDef(
    name: str,
    description: str,
    properties: Dict[str, Any],
    required: Optional[List[str]] = None,
) -> Dict[str, Any]:
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    return {
        "name": name,
        "description": description,
        "inputSchema": schema,
    }


MCP_TOOLS: List[Dict[str, Any]] = [
    _ToolDef(
        name="voicepilot_doctor",
        description=(
            "Diagnose local installation and zero-key login/subscription reuse status "
            "for Antigravity (agy), ChatGPT/Codex (codex), and Claude Code (claude)."
        ),
        properties={},
    ),
    _ToolDef(
        name="voicepilot_sync_sessions",
        description=(
            "Auto-discover and take over existing active conversations from Antigravity App, "
            "ChatGPT/Codex CLI, and Claude Code without manual registration."
        ),
        properties={},
    ),
    _ToolDef(
        name="voicepilot_open_conversation",
        description=(
            "Open a brand-new conversation in any project folder (supports fuzzy folder names like "
            "'EcoXplain' or 'proxy-lab' without pre-mounting) and optionally dispatch the first prompt."
        ),
        properties={
            "folder_or_name": {
                "type": "string",
                "description": "Folder name (e.g. 'EcoXplain', 'proxy-lab') or path ('~/Desktop/EcoXplain').",
            },
            "provider": {
                "type": "string",
                "description": "Agent platform: 'antigravity' ('agy'), 'chatgpt' ('codex'), 'claude', or 'mock'.",
            },
            "model": {"type": "string", "description": "Optional model name (e.g. 'neon', 'carbon', 'o3', 'gpt-5', 'sonnet')."},
            "effort": {"type": "string", "description": "Thinking effort: none | low | medium | high | xhigh | max."},
            "alias": {"type": "string", "description": "Optional short alias for this new conversation."},
            "prompt": {"type": "string", "description": "Optional initial task prompt to run right away."},
            "wait": {"type": "boolean", "description": "Wait synchronously for initial prompt if provided.", "default": False},
        },
        required=["folder_or_name"],
    ),
    _ToolDef(
        name="voicepilot_register_session",
        description=(
            "Register or update a managed coding conversation bound to a project folder "
            "and an agent platform (antigravity, chatgpt, claude, or mock)."
        ),
        properties={
            "name": {
                "type": "string",
                "description": "Short alias for the project conversation (e.g. 'backend', 'frontend', 'paper').",
            },
            "provider": {
                "type": "string",
                "description": "Target agent platform: 'antigravity' ('agy'), 'chatgpt' ('codex'), 'claude', or 'mock'.",
            },
            "project_dir": {
                "type": "string",
                "description": "Filesystem path to the project directory.",
            },
            "model": {
                "type": "string",
                "description": "Optional model override (e.g. 'neon', 'carbon', 'gpt-5.4', 'o3', 'sonnet', 'opus').",
            },
            "effort": {
                "type": "string",
                "enum": ["none", "low", "medium", "high", "xhigh", "max"],
                "description": "Reasoning / thinking effort level (supports Chinese aliases too).",
            },
            "mode": {
                "type": "string",
                "enum": ["auto", "plan", "accept-edits"],
                "description": "Execution permission mode (default 'auto').",
            },
        },
        required=["name", "provider", "project_dir"],
    ),
    _ToolDef(
        name="voicepilot_configure_session",
        description=(
            "Dynamically update model, thinking effort (none|low|medium|high|xhigh|max), "
            "execution mode, or underlying provider of an existing managed session."
        ),
        properties={
            "name": {
                "type": "string",
                "description": "Name of the registered session to configure.",
            },
            "model": {
                "type": "string",
                "description": "New model identifier (pass empty string '' to reset to provider default).",
            },
            "effort": {
                "type": "string",
                "description": "New thinking effort: none | low | medium | high | xhigh | max (or Chinese 低/中/高/极高/拉满).",
            },
            "mode": {
                "type": "string",
                "enum": ["auto", "plan", "accept-edits"],
                "description": "Execution mode: auto | plan | accept-edits.",
            },
            "provider": {
                "type": "string",
                "description": "Optional new provider ('antigravity', 'chatgpt', 'claude', 'mock').",
            },
            "reset_session": {
                "type": "boolean",
                "description": "If true, clears the underlying external multi-turn conversation ID.",
            },
        },
        required=["name"],
    ),
    _ToolDef(
        name="voicepilot_list_sessions",
        description=(
            "List all managed project conversations, their active provider, model, "
            "thinking effort, runtime status, current reading item, and FIFO queue depth."
        ),
        properties={},
    ),
    _ToolDef(
        name="voicepilot_dispatch",
        description=(
            "Dispatch instructions to one project session (via session_name + prompt) "
            "or fan out to multiple project sessions concurrently (via targets list). "
            "Runs asynchronously in the background by default and pushes replies into "
            "the strict FIFO voice inbox in exact completion order."
        ),
        properties={
            "session_name": {
                "type": "string",
                "description": "Target session name for single-project dispatch.",
            },
            "prompt": {
                "type": "string",
                "description": "Instruction to send to session_name.",
            },
            "targets": {
                "type": "array",
                "description": "Optional batch list of {session_name, prompt} objects for concurrent multi-project dispatch.",
                "items": {
                    "type": "object",
                    "properties": {
                        "session_name": {"type": "string"},
                        "prompt": {"type": "string"},
                    },
                    "required": ["session_name", "prompt"],
                },
            },
            "wait": {
                "type": "boolean",
                "description": "Wait synchronously for completion before returning (default false).",
                "default": False,
            },
            "speak": {
                "type": "boolean",
                "description": "Speak confirmation or completed summary aloud via local TTS (default false).",
                "default": False,
            },
            "timeout_sec": {
                "type": "integer",
                "description": "Per-session execution timeout in seconds (default 0 = no hard kill limit while worker is alive).",
                "default": 0,
            },
        },
    ),
    _ToolDef(
        name="voicepilot_pop_inbox",
        description=(
            "Pop the next completed agent message in strict FIFO arrival order from the inbox queue "
            "(or 'skip' current and pop next, or 'repeat' current). Marks the popped item as READING "
            "so subsequent untargeted replies route directly to that conversation."
        ),
        properties={
            "action": {
                "type": "string",
                "enum": ["next", "skip", "repeat"],
                "description": "Queue navigation action: 'next' (default), 'skip', or 'repeat'.",
                "default": "next",
            },
            "speak": {
                "type": "boolean",
                "description": "Also read the announcement aloud via local system TTS (default false).",
                "default": False,
            },
        },
    ),
    _ToolDef(
        name="voicepilot_peek_inbox",
        description=(
            "Inspect the currently active READING item and all pending FIFO inbox items "
            "in arrival order without consuming or advancing the queue."
        ),
        properties={
            "limit": {
                "type": "integer",
                "description": "Maximum number of pending items to return (default 20).",
                "default": 20,
            },
        },
    ),
    _ToolDef(
        name="voicepilot_get_details",
        description=(
            "Retrieve the full raw output / code diff of the currently active READING inbox item, "
            "or of a specific inbox item_id."
        ),
        properties={
            "item_id": {
                "type": "integer",
                "description": "Optional specific inbox item ID; defaults to the currently reading item.",
            },
        },
    ),
    _ToolDef(
        name="voicepilot_voice_command",
        description=(
            "Parse and execute a natural-language single- or multi-intent spoken utterance "
            "in Chinese or English (e.g. '同意修改；把 backend 思考强度改成超高；然后念下一条')."
        ),
        properties={
            "utterance": {
                "type": "string",
                "description": "Spoken or typed natural-language command string.",
            },
            "wait": {
                "type": "boolean",
                "description": "If true, wait synchronously for any dispatched tasks to complete (default false).",
                "default": False,
            },
            "speak": {
                "type": "boolean",
                "description": "If true, speak announcements aloud via local TTS (default false).",
                "default": False,
            },
        },
        required=["utterance"],
    ),
    _ToolDef(
        name="voicepilot_audit",
        description=(
            "Audit the Zero-Dropped-Instructions ledger for any sessions whose last dispatch "
            "ended in error or underwent crash recovery without subsequent successful completion."
        ),
        properties={
            "session_name": {
                "type": "string",
                "description": "Optional specific session name to audit.",
            },
        },
    ),
    _ToolDef(
        name="voicepilot_resolve",
        description=(
            "Explicitly close/resolve an unresolved error or crash-recovered task in the audit "
            "ledger after retrying, confirming abandonment with the user, or handling it manually."
        ),
        properties={
            "session_name": {
                "type": "string",
                "description": "Target session name to mark resolved (omit if resolve_all=true).",
            },
            "resolve_all": {
                "type": "boolean",
                "description": "If true, resolve all currently unresolved tasks.",
                "default": False,
            },
            "reason": {
                "type": "string",
                "description": "Short audit note explaining why this task is resolved.",
            },
        },
    ),
]


_MAX_FRAME = 8 * 1024 * 1024
_MAX_HEADERS = 16384
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in MCP_TOOLS}


class _FrameError(ValueError):
    def __init__(self, framing: str, message: str):
        super().__init__(message)
        self.framing = framing


def _decode_payload(body: bytes) -> Any:
    payload = json.loads(body.decode("utf-8"))
    # Reject non-finite numbers and unpaired surrogates before tool execution.
    json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return payload


def _valid_argument(value: Any, schema: Dict[str, Any]) -> bool:
    types = {"object": dict, "array": list, "integer": int, "boolean": bool, "string": str}
    if type(value) is not types[schema["type"]]:
        return False
    if isinstance(value, list):
        return all(_valid_argument(item, schema["items"]) for item in value)
    if isinstance(value, dict):
        return all(key in value for key in schema.get("required", [])) and all(
            _valid_argument(value[key], spec)
            for key, spec in schema["properties"].items() if key in value
        )
    return True


class MCPServer:
    """Stdio JSON-RPC 2.0 MCP Server with automatic newline / Content-Length framing."""

    def __init__(
        self,
        orchestrator: VoicePilotOrchestrator,
        stdin: Optional[BinaryIO] = None,
        stdout: Optional[BinaryIO] = None,
    ) -> None:
        self.orchestrator = orchestrator
        self._stdin = stdin
        self._stdout = stdout
        self._write_lock = threading.Lock()
        self._tool_handlers = {
            "voicepilot_doctor": self._tool_doctor,
            "voicepilot_sync_sessions": self._tool_sync_sessions,
            "voicepilot_open_conversation": self._tool_open_conversation,
            "voicepilot_register_session": self._tool_register_session,
            "voicepilot_configure_session": self._tool_configure_session,
            "voicepilot_list_sessions": self._tool_list_sessions,
            "voicepilot_dispatch": self._tool_dispatch,
            "voicepilot_pop_inbox": self._tool_pop_inbox,
            "voicepilot_peek_inbox": self._tool_peek_inbox,
            "voicepilot_get_details": self._tool_get_details,
            "voicepilot_voice_command": self._tool_voice_command,
            "voicepilot_audit": self._tool_audit,
            "voicepilot_resolve": self._tool_resolve,
        }

    # ------------------------------------------------------------------
    # Tool Implementations
    # ------------------------------------------------------------------

    def _tool_doctor(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        statuses = [h.to_dict() for h in diagnose_providers(self.orchestrator.settings)]
        ready = [s["provider"] for s in statuses if s["authenticated"]]
        alert = self.orchestrator.unresolved_alert_payload()
        return {
            "providers": statuses,
            "ready_providers": ready,
            "summary": (
                f"已就绪平台: {', '.join(ready)}"
                if ready
                else "未检测到已登录的外部 CLI，仍可使用 mock 模式或运行对应 CLI login。"
            ),
            **alert,
        }

    def _tool_sync_sessions(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        info = self.orchestrator.sync_sessions()
        return {
            "ok": True,
            **info,
            "sessions": [s.to_dict() for s in self.orchestrator.list_sessions()],
        }

    def _tool_open_conversation(self, args: Dict[str, Any]) -> Dict[str, Any]:
        folder = str(args.get("folder_or_name") or "").strip()
        if not folder:
            raise ValueError("'folder_or_name' is required.")
        created = self.orchestrator.open_new_conversation(
            target_or_folder=folder,
            provider=args.get("provider"),
            model=args.get("model"),
            effort=args.get("effort") or "medium",
            alias=args.get("alias"),
        )
        result: Dict[str, Any] = {
            "ok": True,
            "session": created.to_dict(),
            "message": f"已在 {created.project_dir} 开启新对话 '{created.name}' ({created.provider.value}, model={created.model or 'default'}, effort={created.effort.value})。",
        }
        prompt = str(args.get("prompt") or "").strip()
        if prompt:
            wait = bool(args.get("wait", False))
            disp = self.orchestrator.dispatch(created.name, prompt, wait=wait)
            if wait and isinstance(disp, InboxItem):
                result["dispatched_item"] = disp.to_dict()
            else:
                result["dispatched_background"] = True
        return result

    def _tool_register_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        name = str(args.get("name") or "").strip()
        provider = str(args.get("provider") or "").strip()
        project_dir = str(args.get("project_dir") or "").strip()
        if not name or not provider or not project_dir:
            raise ValueError("'name', 'provider', and 'project_dir' are required.")

        session = self.orchestrator.register_session(
            name=name,
            provider=provider,
            project_dir=project_dir,
            model=args.get("model"),
            effort=args.get("effort") or "medium",
            mode=args.get("mode") or "auto",
        )
        return {
            "ok": True,
            "session": session.to_dict(),
            "message": (
                f"已注册会话 '{session.name}' ({session.provider.value}) -> {session.project_dir} "
                f"[model={session.model or 'default'}, effort={session.effort.value}]"
            ),
        }

    def _tool_configure_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        name = str(args.get("name") or "").strip()
        if not name:
            raise ValueError("'name' is required.")

        session = self.orchestrator.configure_session(
            name=name,
            model=args.get("model"),
            effort=args.get("effort"),
            mode=args.get("mode"),
            provider=args.get("provider"),
            reset_session=bool(args.get("reset_session", False)),
        )
        return {
            "ok": True,
            "session": session.to_dict(),
            "message": (
                f"已更新会话 '{session.name}': provider={session.provider.value}, "
                f"model={session.model or 'default'}, effort={session.effort.value}, mode={session.mode}"
            ),
        }

    def _tool_list_sessions(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        alert = self.orchestrator.unresolved_alert_payload()
        sessions = [s.to_dict() for s in self.orchestrator.list_sessions()]
        reading = self.orchestrator.store.get_current_reading()
        pending_count = self.orchestrator.store.pending_count()
        return {
            "sessions": sessions,
            "session_count": len(sessions),
            "pending_inbox_count": pending_count,
            "current_reading": reading.to_dict() if reading else None,
            **alert,
        }

    def _tool_dispatch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        wait = bool(args.get("wait", False))
        speak = bool(args.get("speak", False))
        timeout_sec = int(args.get("timeout_sec", 0))

        batch_targets: List[Tuple[str, str]] = []
        raw_targets = args.get("targets")
        if isinstance(raw_targets, list) and raw_targets:
            for entry in raw_targets:
                if not isinstance(entry, dict):
                    raise ValueError("Each item in 'targets' must be an object with session_name and prompt.")
                s_name = str(entry.get("session_name") or "").strip()
                s_prompt = str(entry.get("prompt") or "").strip()
                if not s_name or not s_prompt:
                    raise ValueError("Each target entry requires non-empty 'session_name' and 'prompt'.")
                batch_targets.append((s_name, s_prompt))

        single_name = str(args.get("session_name") or "").strip()
        single_prompt = str(args.get("prompt") or "").strip()
        if single_name and single_prompt:
            batch_targets.append((single_name, single_prompt))
        elif single_name or single_prompt:
            if not batch_targets:
                raise ValueError("Both 'session_name' and 'prompt' must be provided.")

        if not batch_targets:
            raise ValueError("Provide either ('session_name' and 'prompt') or a non-empty 'targets' list.")

        # Launch all dispatches concurrently first so multi-project batch runs in parallel
        launched: List[Tuple[str, str, Union[Future[InboxItem], InboxItem]]] = []
        for s_name, s_prompt in batch_targets:
            fut = self.orchestrator.dispatch(
                s_name,
                s_prompt,
                wait=False,
                timeout_sec=timeout_sec,
            )
            launched.append((s_name, s_prompt, fut))

        dispatched_records: List[Dict[str, Any]] = []
        for s_name, s_prompt, handle in launched:
            if wait:
                item = (
                    handle.result(timeout=(timeout_sec + 30) if timeout_sec > 0 else None)
                    if isinstance(handle, Future)
                    else handle
                )
                if speak:
                    self.orchestrator.voice.speak(
                        f"{item.session_name} 已返回：{item.spoken_summary}"
                    )
                dispatched_records.append(
                    {
                        "session_name": item.session_name,
                        "prompt": s_prompt,
                        "status": "completed_and_enqueued",
                        "inbox_item": item.to_dict(),
                    }
                )
            else:
                dispatched_records.append(
                    {
                        "session_name": s_name,
                        "prompt": s_prompt,
                        "status": "running_in_background",
                    }
                )

        if not wait and speak:
            names_str = "、".join(t[0] for t in batch_targets)
            self.orchestrator.voice.speak(f"已向 {names_str} 派发后台任务。")

        return {
            "ok": True,
            "waited": wait,
            "dispatched_count": len(dispatched_records),
            "dispatched": dispatched_records,
            "pending_inbox_count": self.orchestrator.store.pending_count(),
        }

    def _tool_pop_inbox(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "next").strip().lower()
        speak = bool(args.get("speak", False))

        if action == "skip":
            res = self.orchestrator.skip_and_announce(speak=speak)
        elif action == "repeat":
            res = self.orchestrator.repeat_current(speak=speak)
        elif action == "next":
            res = self.orchestrator.pop_and_announce(speak=speak)
        else:
            raise ValueError(f"Unsupported action '{action}'. Use 'next', 'skip', or 'repeat'.")

        remaining = self.orchestrator.store.pending_count()
        alert = self.orchestrator.unresolved_alert_payload()
        if res is None:
            empty_msg = (
                "当前没有正在播报的消息。"
                if action == "repeat"
                else "FIFO 收件箱队列为空，没有待播报的消息。"
            )
            if speak:
                self.orchestrator.voice.speak(empty_msg)
            return {
                "action": action,
                "empty": True,
                "spoken_announcement": empty_msg,
                "item": None,
                "requires_approval": False,
                "remaining_count": remaining,
                **alert,
            }

        item, announcement = res
        return {
            "action": action,
            "empty": False,
            "spoken_announcement": announcement,
            "item": item.to_dict(),
            "session_name": item.session_name,
            "provider": item.provider.value,
            "event_type": item.event_type.value,
            "requires_approval": item.event_type == EventType.APPROVAL_NEEDED,
            "remaining_count": remaining,
            **alert,
        }

    def _tool_peek_inbox(self, args: Dict[str, Any]) -> Dict[str, Any]:
        limit = max(1, int(args.get("limit", 20)))
        current = self.orchestrator.store.get_current_reading()
        pending = self.orchestrator.store.peek_pending_inbox(limit=limit)
        total_pending = self.orchestrator.store.pending_count()
        return {
            "current_reading": current.to_dict() if current else None,
            "pending_count": total_pending,
            "pending_items": [item.to_dict() for item in pending],
        }

    def _tool_get_details(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_id = args.get("item_id")
        if raw_id is not None:
            item = self.orchestrator.store.get_inbox_item(int(raw_id))
            if item is None:
                raise KeyError(f"Inbox item #{raw_id} not found.")
        else:
            item = self.orchestrator.store.get_current_reading()
            if item is None:
                return {
                    "found": False,
                    "message": "当前没有正在阅读的收件箱消息。请先调用 voicepilot_pop_inbox 或传入指定 item_id。",
                    "item": None,
                }

        return {
            "found": True,
            "item": item.to_dict(),
            "raw_output": item.raw_output,
        }

    def _tool_voice_command(self, args: Dict[str, Any]) -> Dict[str, Any]:
        utterance = str(args.get("utterance") or "").strip()
        if not utterance:
            raise ValueError("'utterance' cannot be empty.")
        wait = bool(args.get("wait", False))
        speak = bool(args.get("speak", False))

        parsed = self.orchestrator.parse_voice_command(utterance)
        results = self.orchestrator.execute_voice_command(
            utterance,
            wait_dispatches=wait,
            speak=speak,
        )
        return {
            "utterance": utterance,
            "parsed_commands": [c.to_dict() for c in parsed],
            "results": results,
        }

    def _tool_audit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        session_name = str(args.get("session_name") or "").strip() or None
        return self.orchestrator.audit_unresolved_tasks(session_name=session_name)

    def _tool_resolve(self, args: Dict[str, Any]) -> Dict[str, Any]:
        resolve_all = bool(args.get("resolve_all", False))
        session_name = str(args.get("session_name") or "").strip()
        reason = str(args.get("reason") or "").strip() or None
        if resolve_all:
            return self.orchestrator.resolve_all_unresolved_tasks(reason=reason)
        if not session_name:
            raise ValueError("Provide 'session_name' or set 'resolve_all=true'.")
        return self.orchestrator.resolve_unresolved_task(session_name, reason=reason)

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 Request Router
    # ------------------------------------------------------------------

    def handle_message(
        self,
        message: Union[Dict[str, Any], List[Any]],
    ) -> Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]:
        """Process one JSON-RPC 2.0 request/notification (or batch) and return response."""
        if isinstance(message, list):
            if not message:
                return self._error(None, -32600, "Empty batch")
            responses = [self._handle_single(entry) for entry in message]
            return [response for response in responses if response is not None] or None
        return self._handle_single(message)

    def _handle_single(self, req: Any) -> Optional[Dict[str, Any]]:
        if (not isinstance(req, dict) or req.get("jsonrpc") != "2.0"
                or not isinstance(req.get("method"), str)
                or type(req.get("id")) not in (str, int, float, type(None))):
            return self._error(None, -32600, "Invalid Request")
        if "id" not in req:
            return None
        msg_id = req["id"]
        method = req["method"]
        params = req.get("params", {})
        if not isinstance(params, dict):
            return self._error(msg_id, -32602, "Expected an object for params")

        if method == "initialize":
            client_ver = params.get("protocolVersion", "")
            if (not isinstance(client_ver, str)
                    or not isinstance(params.get("capabilities", {}), dict)
                    or not isinstance(params.get("clientInfo", {}), dict)):
                return self._error(msg_id, -32602, "Invalid initialization parameters")
            negotiated = (
                client_ver
                if client_ver in _SUPPORTED_PROTOCOL_VERSIONS
                else "2024-11-05"
            )
            return self._ok(
                msg_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "voicepilot",
                        "version": "0.1.0",
                    },
                    "instructions": (
                        "VoicePilot cross-agent voice dispatcher & strict FIFO inbox queue. "
                        "Use voicepilot_dispatch or voicepilot_voice_command to command "
                        "ChatGPT/Codex, Claude Code, and multiple Antigravity sessions, "
                        "and voicepilot_pop_inbox to read back completed replies in FIFO order. "
                        "ZERO-DROPPED-INSTRUCTIONS: Always inspect 'unresolved_tasks' returned by "
                        "voicepilot_list_sessions, voicepilot_pop_inbox, voicepilot_doctor, or "
                        "voicepilot_audit; never silently drop errored or crash-recovered sessions."
                    ),
                },
            )

        if method == "ping":
            return self._ok(msg_id, {})

        if method == "tools/list":
            return self._ok(msg_id, {"tools": MCP_TOOLS})

        if method == "resources/list":
            return self._ok(msg_id, {"resources": []})

        if method == "prompts/list":
            return self._ok(msg_id, {"prompts": []})

        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments", {})
            if not isinstance(tool_name, str) or tool_name not in self._tool_handlers:
                return self._error(msg_id, -32602, f"Unknown tool: {tool_name}")
            if not _valid_argument(tool_args, _SCHEMAS[tool_name]):
                return self._error(msg_id, -32602, "Invalid tool arguments")

            try:
                result_obj = self._tool_handlers[tool_name](tool_args)
                return self._ok(
                    msg_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result_obj, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": False,
                    },
                )
            except Exception as exc:
                err_payload = {"ok": False, "error": str(exc), "tool": tool_name}
                return self._ok(
                    msg_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(err_payload, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": True,
                    },
                )

        return self._error(msg_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _ok(msg_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": code, "message": message},
        }

    # ------------------------------------------------------------------
    # Dual-Framing Stdio Transport (Newline JSON & Content-Length)
    # ------------------------------------------------------------------

    @staticmethod
    def _read_exact(stream: BinaryIO, num_bytes: int) -> bytes:
        chunks: List[bytes] = []
        remaining = num_bytes
        while remaining > 0:
            chunk = stream.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_next_frame(
        self,
        instream: BinaryIO,
    ) -> Optional[Tuple[Any, str]]:
        """Read next JSON-RPC message and return (parsed_json, framing_mode)."""
        while True:
            line = instream.readline(_MAX_FRAME + 1)
            if not line:
                return None
            if len(line) > _MAX_FRAME:
                while line and not line.endswith(b"\n"):
                    line = instream.readline(65536)
                raise _FrameError("line", "Frame too large")
            body = line.strip()
            if body:
                break

        framing = "line"
        if body.lower().startswith(b"content-length:"):
            framing = "content-length"
            length = body.split(b":", 1)[1].strip()
            if not length.isdigit() or len(length) > 10 or not 0 < int(length) <= _MAX_FRAME:
                raise _FrameError(framing, "Invalid Content-Length")
            remaining = _MAX_HEADERS - len(line)
            while remaining > 0:
                header = instream.readline(remaining + 1)
                remaining -= len(header)
                if header in (b"\r\n", b"\n") and remaining >= 0:
                    break
                if not header or header.lower().startswith(b"content-length:") or b":" not in header:
                    raise _FrameError(framing, "Invalid frame headers")
            else:
                raise _FrameError(framing, "Headers too large")
            body = self._read_exact(instream, int(length))
            if len(body) != int(length):
                raise _FrameError(framing, "Truncated frame")
        try:
            return _decode_payload(body), framing
        except (ValueError, RecursionError, OverflowError) as exc:
            raise _FrameError(framing, "Invalid JSON or UTF-8") from exc

    def _write_frame(
        self,
        outstream: BinaryIO,
        response: Any,
        framing: str,
    ) -> None:
        encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
        with self._write_lock:
            if framing == "content-length":
                header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
                outstream.write(header)
                outstream.write(encoded)
            else:
                outstream.write(encoded + b"\n")
            outstream.flush()

    def serve_stdio(
        self,
        instream: Optional[BinaryIO] = None,
        outstream: Optional[BinaryIO] = None,
    ) -> None:
        """Run blocking stdio event loop until stdin closes."""
        reader = instream if instream is not None else (self._stdin if self._stdin is not None else sys.stdin.buffer)
        writer = outstream if outstream is not None else (self._stdout if self._stdout is not None else sys.stdout.buffer)

        while True:
            try:
                frame = self._read_next_frame(reader)
            except _FrameError as exc:
                err = self._error(None, -32700, f"Parse error: {exc}")
                self._write_frame(writer, err, exc.framing)
                continue
            except KeyboardInterrupt:
                break

            if frame is None:
                break

            payload, framing = frame
            try:
                response = self.handle_message(payload)
                if response is not None:
                    self._write_frame(writer, response, framing)
            except (TypeError, ValueError, RecursionError, OverflowError):
                self._write_frame(writer, self._error(None, -32603, "Internal error"), framing)

    def serve_forever(self) -> None:
        """Alias for serve_stdio using configured streams."""
        self.serve_stdio()


def run_mcp_server(
    db_path: Optional[str] = None,
    config_path: Optional[str] = None,
) -> None:
    """Entrypoint to launch VoicePilot as a zero-dependency Stdio MCP Server."""
    settings: VoicePilotSettings = load_config(config_path)
    if db_path:
        settings.db_path = db_path
    # Default to quiet inside MCP unless a tool call explicitly sets speak=True
    settings.auto_speak = False

    store = StateStore(db_path=settings.db_path)
    if settings.sessions:
        sync_config_sessions(settings, store)

    voice = VoiceEngine(
        tts_engine=settings.tts_engine,
        rate=settings.tts_rate,
        voice=settings.tts_voice,
        stt_engine=settings.stt_engine,
        dry_run=False,
    )
    orchestrator = VoicePilotOrchestrator(
        store=store,
        settings=settings,
        voice=voice,
    )
    try:
        orchestrator.sync_sessions()
    except Exception:
        pass
    server = MCPServer(orchestrator)
    try:
        server.serve_stdio()
    finally:
        orchestrator.shutdown(wait=False)


def run_mcp_http_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: Optional[str] = None,
    config_path: Optional[str] = None,
) -> None:
    """Launch VoicePilot as a Streamable HTTP MCP Server (`/mcp`) for ChatGPT Connectors & Web clients."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    settings: VoicePilotSettings = load_config(config_path)
    if db_path:
        settings.db_path = db_path
    settings.auto_speak = False

    store = StateStore(db_path=settings.db_path)
    if settings.sessions:
        sync_config_sessions(settings, store)
    voice = VoiceEngine(
        tts_engine=settings.tts_engine,
        rate=settings.tts_rate,
        voice=settings.tts_voice,
        stt_engine=settings.stt_engine,
        dry_run=False,
    )
    orchestrator = VoicePilotOrchestrator(store=store, settings=settings, voice=voice)
    try:
        orchestrator.sync_sessions()
    except Exception:
        pass
    mcp = MCPServer(orchestrator)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.rstrip("/") in {"", "/health", "/mcp"}:
                body = json.dumps({"ok": True, "server": "voicepilot-mcp", "transport": "streamable-http"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self) -> None:
            if self.path.rstrip("/") not in {"", "/mcp"}:
                self.send_error(404)
                return
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
                self.send_error(400)
                return
            length = int(lengths[0])
            if length > _MAX_FRAME:
                self.send_error(413)
                return
            raw = self.rfile.read(length)
            if len(raw) != length:
                self.send_error(400)
                return
            try:
                payload = _decode_payload(raw)
            except (ValueError, RecursionError, OverflowError) as exc:
                resp_obj: Any = mcp._error(None, -32700, f"Parse error: {exc}")
            else:
                resp_obj = mcp.handle_message(payload)
            if resp_obj is None:
                self.send_response(202)
                self.end_headers()
                return
            encoded = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    httpd = ThreadingHTTPServer((host, port), _Handler)
    print(f"🌐 VoicePilot Streamable HTTP MCP Server listening on http://{host}:{port}/mcp")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        orchestrator.shutdown(wait=False)


if __name__ == "__main__":
    run_mcp_server()
