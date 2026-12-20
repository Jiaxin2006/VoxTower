"""Anthropic Claude Code (`claude` CLI) & Anthropic Messages REST API adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid

from voicepilot.adapters.base import (
    LimitedAdapter,
    condense_for_speech,
    detect_approval_needed,
)
from voicepilot.models import AdapterResult, EffortLevel, Provider, SessionConfig

_CLAUDE_EFFORT_MAP: Dict[EffortLevel, str] = {
    EffortLevel.NONE: "low",
    EffortLevel.LOW: "low",
    EffortLevel.MEDIUM: "medium",
    EffortLevel.HIGH: "high",
    EffortLevel.XHIGH: "xhigh",
    EffortLevel.MAX: "max",
}

_CLAUDE_PERMISSION_MODE_MAP: Dict[str, str] = {
    "accept-edits": "acceptEdits",
    "acceptEdits": "acceptEdits",
    "plan": "plan",
    "auto": "auto",
}

_CLAUDE_MODEL_ALIASES: Dict[str, str] = {
    "sonnet": "claude-sonnet-4-20250514",
    "opus": "claude-opus-4-20250514",
    "haiku": "claude-3-5-haiku-latest",
}

_NOT_LOGGED_IN_HINTS = (
    "not logged in",
    "please run /login",
    "claude auth login",
    "authentication_error",
    "invalid api key",
    "login required",
    "oauth token",
    "unauthorized",
)

_NOT_LOGGED_IN_SPOKEN = "Claude Code 尚未登录，请先在终端执行 claude auth login。"


def find_claude_binary() -> Optional[str]:
    """Locate the `claude` CLI executable via PATH or standard macOS locations."""
    found = shutil.which("claude")
    if found:
        return found

    candidates = (
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
        Path("~/.local/bin/claude").expanduser(),
        Path("~/.claude/local/claude").expanduser(),
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def map_claude_effort(effort: EffortLevel) -> str:
    """Map unified EffortLevel to `claude --effort` values (`low|medium|high|xhigh|max`)."""
    return _CLAUDE_EFFORT_MAP.get(effort, "medium")


def map_claude_permission_mode(mode: str) -> str:
    """Map VoicePilot session mode to `claude --permission-mode`."""
    return _CLAUDE_PERMISSION_MODE_MAP.get((mode or "auto").strip(), "auto")


def _looks_like_auth_error(text: str) -> bool:
    lowered = (text or "").lower()
    if any(hint in lowered for hint in _NOT_LOGGED_IN_HINTS):
        return True
    # Catch generic auth failure lines emitted by CLI
    if "auth" in lowered and any(w in lowered for w in ("fail", "error", "require", "expired", "missing")):
        return True
    return False


def parse_claude_output(
    stdout: str,
    default_session_id: Optional[str] = None,
) -> Tuple[str, Optional[str], bool, Optional[str], Dict[str, Any]]:
    """Parse `claude -p --output-format json` stdout into (result, session_id, is_error, subtype, raw_obj)."""
    stripped = (stdout or "").strip()
    if not stripped:
        return "", default_session_id, False, None, {}

    parsed_obj: Optional[Dict[str, Any]] = None
    try:
        candidate = json.loads(stripped)
        if isinstance(candidate, dict):
            parsed_obj = candidate
        elif isinstance(candidate, list):
            # Some versions can output a list of message events ending with type="result"
            for item in reversed(candidate):
                if isinstance(item, dict) and (item.get("type") == "result" or "result" in item):
                    parsed_obj = item
                    break
    except json.JSONDecodeError:
        # Try scanning lines from bottom up for a JSON result object
        for raw_line in reversed(stripped.splitlines()):
            line = raw_line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        parsed_obj = obj
                        break
                except json.JSONDecodeError:
                    continue

    if parsed_obj is None:
        return stripped, default_session_id, False, None, {}

    session_id = parsed_obj.get("session_id") or parsed_obj.get("sessionId") or default_session_id
    if not isinstance(session_id, str) or not session_id.strip():
        session_id = default_session_id

    is_error = bool(parsed_obj.get("is_error", False))
    subtype_val = parsed_obj.get("subtype")
    subtype = str(subtype_val) if subtype_val is not None else None

    result_val = parsed_obj.get("result")
    if isinstance(result_val, str):
        result_text = result_val
    elif isinstance(result_val, (dict, list)):
        result_text = json.dumps(result_val, ensure_ascii=False)
    else:
        # Check fallback message fields
        msg = parsed_obj.get("message") or parsed_obj.get("content") or parsed_obj.get("text") or ""
        result_text = msg if isinstance(msg, str) else ""

    return result_text, session_id, is_error, subtype, parsed_obj


class ClaudeAdapter(LimitedAdapter):
    """Adapter for Claude Code (`claude` CLI) with Anthropic REST API fallback."""

    provider = Provider.CLAUDE

    def build_command(
        self,
        claude_bin: str,
        session: SessionConfig,
        prompt: str,
        new_session_id: Optional[str] = None,
    ) -> List[str]:
        """Construct the `claude -p --output-format json` CLI invocation."""
        mapped_effort = map_claude_effort(session.effort)
        perm_mode = map_claude_permission_mode(session.mode)

        cmd: List[str] = [claude_bin, "-p", "--output-format", "json"]
        if session.model:
            cmd.extend(["--model", session.model])
        cmd.extend(["--effort", mapped_effort])
        cmd.extend(["--permission-mode", perm_mode])

        if session.external_session_id:
            cmd.extend(["--resume", session.external_session_id])
        else:
            generated_uuid = new_session_id or str(uuid.uuid4())
            cmd.extend(["--session-id", generated_uuid])

        cmd.append(prompt)
        return cmd

    def _send(
        self,
        session: SessionConfig,
        prompt: str,
        history: Optional[List[Dict[str, Any]]] = None,
        timeout_sec: int = 0,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        start_ts = time.monotonic()
        cwd = Path(session.project_dir).expanduser()
        if not cwd.exists() or not cwd.is_dir():
            return AdapterResult(
                ok=False,
                raw_text="",
                spoken_summary=f"项目目录不存在：{cwd.name or session.project_dir}",
                external_session_id=session.external_session_id,
                error=f"Project directory does not exist: {cwd}",
                model_used=session.model,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
            )

        requested_backend = str(session.extra.get("backend", "auto")).strip().lower()
        claude_bin = None if requested_backend in {"api", "rest", "anthropic"} else find_claude_binary()
        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()

        if requested_backend in {"api", "anthropic", "rest"}:
            if not api_key:
                return AdapterResult(
                    ok=False,
                    raw_text="ANTHROPIC_API_KEY 未设置，无法使用 Anthropic REST 后端。",
                    spoken_summary="未设置 ANTHROPIC_API_KEY，请配置环境变量或改用 Claude Code CLI。",
                    external_session_id=session.external_session_id,
                    error="ANTHROPIC_API_KEY is not set",
                    model_used=session.model,
                    effort_used=session.effort.value,
                    duration_sec=round(time.monotonic() - start_ts, 3),
                )
            return self._send_anthropic_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)

        if claude_bin:
            return self._send_claude_cli(
                claude_bin,
                session,
                prompt,
                cwd,
                history,
                timeout_sec,
                api_key,
                requested_backend,
                start_ts,
                on_progress=on_progress,
                on_heartbeat=on_heartbeat,
            )

        if api_key:
            return self._send_anthropic_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)

        msg = (
            "未检测到 Claude Code CLI (`claude`)，且未设置 ANTHROPIC_API_KEY。\n"
            "请安装 Claude Code 并运行 `claude auth login`，或配置 `export ANTHROPIC_API_KEY=...`。"
        )
        return AdapterResult(
            ok=False,
            raw_text=msg,
            spoken_summary="未检测到 Claude Code 命令行工具，请先安装并执行 claude auth login。",
            external_session_id=session.external_session_id,
            error="Neither `claude` CLI nor ANTHROPIC_API_KEY is available",
            model_used=session.model,
            effort_used=session.effort.value,
            duration_sec=round(time.monotonic() - start_ts, 3),
        )

    def _send_claude_cli(
        self,
        claude_bin: str,
        session: SessionConfig,
        prompt: str,
        cwd: Path,
        history: Optional[List[Dict[str, Any]]],
        timeout_sec: int,
        api_key: str,
        requested_backend: str,
        start_ts: float,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        allocated_session_id = session.external_session_id or str(uuid.uuid4())
        cmd = self.build_command(
            claude_bin,
            session,
            prompt,
            new_session_id=None if session.external_session_id else allocated_session_id,
        )
        mapped_effort = map_claude_effort(session.effort)

        try:
            proc = self.limiter.run_cli(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                on_progress=on_progress,
                on_heartbeat=on_heartbeat,
            )
        except subprocess.TimeoutExpired:
            return AdapterResult(
                ok=False,
                raw_text="",
                spoken_summary=f"{session.name} 的 Claude Code 任务执行超时。",
                external_session_id=session.external_session_id,
                error=f"claude CLI timed out after {timeout_sec}s",
                model_used=session.model or "claude-default",
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "claude_cli"},
            )
        except OSError as exc:
            if api_key and requested_backend == "auto":
                return self._send_anthropic_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)
            return AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary=f"无法启动 claude 命令：{exc}",
                external_session_id=session.external_session_id,
                error=str(exc),
                model_used=session.model,
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "claude_cli"},
            )

        result_text, parsed_session_id, is_error, subtype, raw_obj = parse_claude_output(
            proc.stdout,
            default_session_id=allocated_session_id,
        )
        combined_diag = "\n".join(
            part for part in (result_text, proc.stderr or "", proc.stdout or "") if part
        ).strip()

        # Check authentication status when CLI failed or returned an auth warning
        if (is_error or proc.returncode != 0 or result_text.lower().startswith("not logged in")) and _looks_like_auth_error(
            combined_diag
        ):
            return AdapterResult(
                ok=False,
                raw_text=result_text or (proc.stderr or proc.stdout or "Claude Code not logged in").strip(),
                spoken_summary=_NOT_LOGGED_IN_SPOKEN,
                external_session_id=session.external_session_id,
                error=result_text or (proc.stderr or "Claude Code authentication required").strip(),
                model_used=session.model or "claude-default",
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "claude_cli", "subtype": subtype, "auth_required": True},
            )

        if is_error or proc.returncode != 0:
            err_msg = result_text or (proc.stderr or proc.stdout or f"claude exited with {proc.returncode}").strip()
            return AdapterResult(
                ok=False,
                raw_text=err_msg,
                spoken_summary=condense_for_speech(f"Claude Code 执行失败：{err_msg}")
                or "Claude Code 命令执行失败。",
                external_session_id=parsed_session_id if session.external_session_id else None,
                error=err_msg,
                model_used=session.model or "claude-default",
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={
                    "backend": "claude_cli",
                    "returncode": proc.returncode,
                    "subtype": subtype,
                },
            )

        raw_text = result_text or "任务已完成。"
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=condense_for_speech(raw_text) or "任务已完成。",
            external_session_id=parsed_session_id or allocated_session_id,
            requires_approval=detect_approval_needed(raw_text),
            model_used=session.model or "claude-default",
            effort_used=mapped_effort,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={
                "backend": "claude_cli",
                "subtype": subtype,
                "cost_usd": raw_obj.get("total_cost_usd") if isinstance(raw_obj, dict) else None,
            },
        )

    def _send_anthropic_rest(
        self,
        session: SessionConfig,
        prompt: str,
        cwd: Path,
        history: Optional[List[Dict[str, Any]]],
        timeout_sec: int,
        api_key: str,
        start_ts: float,
    ) -> AdapterResult:
        """Priority 2 fallback: official Anthropic Messages API (`/v1/messages`)."""
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        url = f"{base_url}/v1/messages"

        raw_model = (session.model or "").strip()
        model_name = _CLAUDE_MODEL_ALIASES.get(raw_model.lower(), raw_model) or "claude-sonnet-4-20250514"

        messages: List[Dict[str, str]] = []
        for item in history or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).lower()
            content = str(item.get("content", "")).strip()
            if role in {"user", "assistant"} and content:
                if messages and messages[-1]["role"] == role:
                    messages[-1]["content"] += f"\n\n{content}"
                else:
                    messages.append({"role": role, "content": content})

        if messages and messages[-1]["role"] == "user":
            messages[-1]["content"] += f"\n\n{prompt}"
        else:
            messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {
            "model": model_name,
            "max_tokens": 4096,
            "system": (
                f"You are Claude Code assisting on project '{session.name}' "
                f"located at '{cwd}'. Mode: {session.mode}."
            ),
            "messages": messages,
        }

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
        )
        try:
            http_timeout = min(timeout_sec, 300) if timeout_sec > 0 else 300
            body = self.limiter.request_json(req, timeout=http_timeout)
        except urllib.error.HTTPError as exc:
            with exc:
                err_body = exc.read().decode("utf-8", errors="replace")
            return AdapterResult(
                ok=False,
                raw_text=err_body,
                spoken_summary=f"Anthropic API 请求失败，状态码 {exc.code}。",
                external_session_id=session.external_session_id,
                error=f"Anthropic REST HTTP {exc.code}: {err_body}",
                model_used=model_name,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "anthropic_rest"},
            )
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            return AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary="Anthropic API 网络连接失败。",
                external_session_id=session.external_session_id,
                error=f"Anthropic REST error: {exc}",
                model_used=model_name,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "anthropic_rest"},
            )

        text_blocks: List[str] = []
        for block in body.get("content", []) or []:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                text_blocks.append(block["text"])

        raw_text = "\n".join(text_blocks) or "任务已完成。"
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=condense_for_speech(raw_text) or "任务已完成。",
            external_session_id=session.external_session_id,
            requires_approval=detect_approval_needed(raw_text),
            model_used=body.get("model") or model_name,
            effort_used=session.effort.value,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={"backend": "anthropic_rest", "usage": body.get("usage")},
        )
