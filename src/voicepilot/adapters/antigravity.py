"""Google Antigravity (`agy` CLI & ConversationService) adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid

from voicepilot.adapters.base import (
    BaseAgentAdapter,
    condense_for_speech,
    detect_approval_needed,
)
from voicepilot.models import AdapterResult, Provider, SessionConfig

_VALID_AGY_MODES = {"accept-edits", "auto", "plan"}
_TEXT_KEYS = ("response", "result", "text", "content", "message", "output")
_CONV_ID_KEYS = ("conversationId", "conversation_id", "session_id", "sessionId", "id")

_SANDBOX_OR_IPC_HINTS = (
    "operation not permitted",
    "permission denied",
    "sandbox",
    "eperm",
    "eacces",
    "connection refused",
    "failed to connect",
    "econnrefused",
    "language_server",
    "socket",
    "mach port",
    "bootstrap_look_up",
)


def find_agy_binary() -> Optional[str]:
    """Locate the `agy` CLI executable via PATH or standard user install paths."""
    found = shutil.which("agy")
    if found:
        return found

    candidates = (
        Path("~/.local/bin/agy").expanduser(),
        Path("/Applications/Antigravity.app/Contents/Resources/app/bin/agy"),
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _extract_text_value(val: Any) -> str:
    """Recursively extract readable text from JSON string/dict/list structures."""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: List[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type")
                if item_type in (None, "text", "output_text", "markdown"):
                    extracted = _extract_text_value(
                        item.get("text")
                        or item.get("content")
                        or item.get("response")
                        or ""
                    )
                    if extracted:
                        parts.append(extracted)
        return "\n".join(p for p in parts if p)
    if isinstance(val, dict):
        # Skip user messages when extracting assistant replies
        if val.get("role") == "user":
            return ""
        for key in _TEXT_KEYS:
            if key in val and val[key] is not None:
                extracted = _extract_text_value(val[key])
                if extracted:
                    return extracted
    return ""


def _extract_conv_id(obj: Dict[str, Any]) -> Optional[str]:
    for key in _CONV_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            # Avoid mistaking generic event type IDs if preferred keys exist
            if key == "id" and obj.get("type") in {"chunk", "delta", "tool_use", "tool_result"}:
                continue
            return val.strip()
    return None


def parse_agy_output(stdout: str) -> Tuple[str, Optional[str], Dict[str, Any]]:
    """Parse `agy` stdout supporting single JSON object, NDJSON lines, or plain text."""
    stripped = (stdout or "").strip()
    if not stripped:
        return "", None, {}

    # 1. Single JSON object
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            conv_id = _extract_conv_id(parsed)
            text = ""
            for key in _TEXT_KEYS:
                if key in parsed and parsed[key] is not None:
                    text = _extract_text_value(parsed[key])
                    if text:
                        break
            return text.strip(), conv_id, parsed
    except json.JSONDecodeError:
        pass

    # 2. NDJSON / stream-json or mixed output lines
    json_events: List[Dict[str, Any]] = []
    plain_lines: List[str] = []
    for line in stripped.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    json_events.append(obj)
                    continue
            except json.JSONDecodeError:
                pass
        plain_lines.append(line)

    if json_events:
        conv_id: Optional[str] = None
        final_text = ""
        chunks: List[str] = []
        for event in json_events:
            # Prefer explicit conversationId / session_id over generic `id`
            for preferred_key in ("conversationId", "conversation_id", "session_id", "sessionId"):
                v = event.get(preferred_key)
                if isinstance(v, str) and v.strip():
                    conv_id = v.strip()
                    break
            if not conv_id:
                conv_id = _extract_conv_id(event)

            event_type = str(event.get("type", "")).lower()
            if event_type in {"result", "final", "done", "complete", "response.completed"}:
                candidate = _extract_text_value(event)
                if candidate:
                    final_text = candidate
            elif event_type in {"delta", "text_delta", "content_block_delta", "chunk"}:
                delta = event.get("delta")
                piece = _extract_text_value(delta) if delta is not None else _extract_text_value(event)
                if piece:
                    chunks.append(piece)
            else:
                candidate = _extract_text_value(event)
                if candidate:
                    chunks.append(candidate)

        reply = (final_text or "\n".join(chunks)).strip()
        if not reply and plain_lines:
            reply = "\n".join(plain_lines).strip()
        return reply, conv_id, {"event_count": len(json_events), "last_event": json_events[-1]}

    # 3. Plain text fallback
    return stripped, None, {}


def list_antigravity_app_conversations(page_size: int = 20) -> List[Dict[str, Any]]:
    """Query local Antigravity Language Server ConversationService when official env vars exist."""
    ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_address or not csrf_token:
        return []

    if ls_address.startswith(("http://", "https://")):
        base_url = ls_address.rstrip("/")
    else:
        base_url = f"http://{ls_address.rstrip('/')}"

    url = f"{base_url}/product.v1.ConversationService/ListConversations"
    payload = json.dumps({"pageSize": int(page_size)}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-codeium-csrf-token": csrf_token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
            if isinstance(data, dict):
                convs = (
                    data.get("conversations")
                    or data.get("trajectorySummaries")
                    or data.get("items")
                    or []
                )
                if isinstance(convs, dict):
                    return [
                        {"conversationId": k, **(v if isinstance(v, dict) else {"value": v})}
                        for k, v in convs.items()
                    ]
                if isinstance(convs, list):
                    return [item for item in convs if isinstance(item, dict)]
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return []
    return []


class AntigravityAdapter(BaseAgentAdapter):
    """Adapter for Google Antigravity (`agy` CLI) with Gemini REST API fallback."""

    provider = Provider.ANTIGRAVITY

    def build_command(
        self,
        agy_bin: str,
        session: SessionConfig,
        prompt: str,
    ) -> List[str]:
        """Construct the verified `agy` headless CLI invocation (`-p` takes prompt as its value)."""
        cmd: List[str] = [agy_bin, "--output-format", "json"]
        if session.model:
            cmd.extend(["--model", session.model])
        if session.effort:
            cmd.extend(["--effort", session.effort.value])
        if session.mode in _VALID_AGY_MODES:
            cmd.extend(["--mode", session.mode])
        if session.external_session_id:
            cmd.extend(["--resume", session.external_session_id])
        cmd.extend(["-p", prompt])
        return cmd

    def send(
        self,
        session: SessionConfig,
        prompt: str,
        history: Optional[List[Dict[str, Any]]] = None,
        timeout_sec: int = 600,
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

        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
        requested_backend = str(session.extra.get("backend", "auto")).strip().lower()
        if requested_backend in {"gemini", "api", "rest"} and gemini_key:
            return self._send_gemini_rest(session, prompt, cwd, history, timeout_sec, gemini_key, start_ts)

        agy_bin = find_agy_binary()
        if not agy_bin:
            if gemini_key:
                return self._send_gemini_rest(
                    session,
                    prompt,
                    cwd,
                    history,
                    timeout_sec,
                    gemini_key,
                    start_ts,
                    fallback_reason="agy_binary_missing",
                )
            msg = (
                "未找到 Antigravity CLI (`agy`)，且未设置 GEMINI_API_KEY。"
                "请安装 Antigravity 并将 `agy` 加入 PATH（例如 ~/.local/bin/agy），或配置 GEMINI_API_KEY。"
            )
            return AdapterResult(
                ok=False,
                raw_text=msg,
                spoken_summary="未检测到 agy 命令行工具或 GEMINI_API_KEY，请先安装 Antigravity CLI。",
                external_session_id=session.external_session_id,
                error="agy binary not found and GEMINI_API_KEY is not set",
                model_used=session.model,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
            )

        # Build clean environment so a stale GEMINI_API_KEY in shell profile does not
        # hijack `agy` CLI away from the user's paid Google Account OAuth subscription.
        child_env = dict(os.environ)
        if not session.extra.get("use_api_key"):
            child_env.pop("GEMINI_API_KEY", None)
            child_env.pop("GOOGLE_API_KEY", None)

        effective_session = session
        injected_prompt = prompt
        if (
            session.external_session_id
            and session.extra.get("discovered_from") == "antigravity_app"
            and not session.extra.get("cli_resumable")
        ):
            # Bridge context from Antigravity App brain transcript if readable
            transcript_path = (
                Path.home()
                / ".gemini"
                / "antigravity"
                / "brain"
                / session.external_session_id
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            context_snippets: List[str] = []
            if transcript_path.is_file():
                try:
                    lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()[-16:]
                    for ln in lines:
                        if len(ln) < 1200:
                            context_snippets.append(ln)
                except OSError:
                    pass
            title_hint = session.extra.get("title") or session.name
            ctx_header = f"[接续 Antigravity 会话《{title_hint}》]\n"
            if context_snippets:
                ctx_header += "最近会话上下文摘要:\n" + "\n".join(context_snippets[-6:]) + "\n\n"
            injected_prompt = ctx_header + f"当前新指令：{prompt}"
            effective_session = SessionConfig(
                **{**session.__dict__, "external_session_id": None}
            )

        def _run_agy(sess_cfg: SessionConfig, p_text: str) -> subprocess.CompletedProcess[str]:
            c = self.build_command(agy_bin, sess_cfg, p_text)
            return subprocess.run(
                c,
                cwd=str(cwd),
                env=child_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )

        try:
            proc = _run_agy(effective_session, injected_prompt)
            # Retry once if --model alias (e.g. 'neon'/'carbon') or --resume ID was rejected by CLI
            if proc.returncode != 0:
                err_low = f"{proc.stderr}\n{proc.stdout}".lower()
                if effective_session.model and ("model" in err_low or "unknown" in err_low or "invalid" in err_low or "not found" in err_low):
                    alias_map = {"neon": "pro", "carbon": "pro", "hydrogen": "flash"}
                    mapped = alias_map.get(effective_session.model.lower())
                    retry_sess = SessionConfig(**{**effective_session.__dict__, "model": mapped})
                    proc = _run_agy(retry_sess, injected_prompt)
                    if proc.returncode != 0 and mapped is not None:
                        retry_sess2 = SessionConfig(**{**effective_session.__dict__, "model": None})
                        proc = _run_agy(retry_sess2, injected_prompt)
                elif effective_session.external_session_id and ("conversation" in err_low or "resume" in err_low or "not found" in err_low):
                    retry_sess = SessionConfig(**{**effective_session.__dict__, "external_session_id": None})
                    proc = _run_agy(retry_sess, injected_prompt)
        except subprocess.TimeoutExpired:
            return AdapterResult(
                ok=False,
                raw_text="",
                spoken_summary=f"{session.name} 的 Antigravity 任务执行超时。",
                external_session_id=session.external_session_id,
                error=f"agy CLI timed out after {timeout_sec}s",
                model_used=session.model or "agy-default",
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "agy_cli"},
            )
        except (FileNotFoundError, PermissionError, OSError) as exc:
            if gemini_key:
                return self._send_gemini_rest(
                    session,
                    prompt,
                    cwd,
                    history,
                    timeout_sec,
                    gemini_key,
                    start_ts,
                    fallback_reason=f"os_error:{exc}",
                )
            return AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary=f"无法启动 agy 命令：{exc}",
                external_session_id=session.external_session_id,
                error=str(exc),
                model_used=session.model,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "agy_cli"},
            )

        reply_text, parsed_conv_id, parsed_meta = parse_agy_output(proc.stdout)
        conv_id = parsed_conv_id or session.external_session_id
        combined_err = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()

        if proc.returncode != 0 and not reply_text:
            lowered_err = combined_err.lower()
            is_sandbox_or_ipc = any(hint in lowered_err for hint in _SANDBOX_OR_IPC_HINTS)
            if gemini_key and is_sandbox_or_ipc and session.extra.get("use_api_key"):
                return self._send_gemini_rest(
                    session,
                    prompt,
                    cwd,
                    history,
                    timeout_sec,
                    gemini_key,
                    start_ts,
                    fallback_reason=f"agy_exit_{proc.returncode}",
                )
            err_detail = (proc.stderr or proc.stdout or f"agy exited with code {proc.returncode}").strip()
            return AdapterResult(
                ok=False,
                raw_text=err_detail,
                spoken_summary=condense_for_speech(f"Antigravity 执行失败：{err_detail}")
                or "Antigravity 命令执行失败。",
                external_session_id=conv_id,
                error=err_detail,
                model_used=session.model or "agy-default",
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "agy_cli", "returncode": proc.returncode},
            )

        raw_text = reply_text or (proc.stdout or "").strip() or "任务已完成。"
        spoken = condense_for_speech(raw_text) or "任务已完成。"
        needs_approval = detect_approval_needed(raw_text)
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=spoken,
            external_session_id=conv_id,
            requires_approval=needs_approval,
            model_used=session.model or "agy-default",
            effort_used=session.effort.value,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={"backend": "agy_cli", "parsed": parsed_meta},
        )

    def _send_gemini_rest(
        self,
        session: SessionConfig,
        prompt: str,
        cwd: Path,
        history: Optional[List[Dict[str, Any]]],
        timeout_sec: int,
        api_key: str,
        start_ts: float,
        fallback_reason: Optional[str] = None,
    ) -> AdapterResult:
        """Fallback to official Gemini REST `generateContent` endpoint."""
        model_name = (
            session.model
            if (session.model and "gemini" in session.model.lower())
            else "gemini-2.5-flash"
        )
        base_url = os.environ.get(
            "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        url = f"{base_url}/models/{model_name}:generateContent"

        contents: List[Dict[str, Any]] = []
        for item in history or []:
            if not isinstance(item, dict):
                continue
            role_raw = str(item.get("role", "")).lower()
            content_text = str(item.get("content", "")).strip()
            if not content_text or role_raw == "system":
                continue
            gemini_role = "model" if role_raw in {"assistant", "model"} else "user"
            contents.append({"role": gemini_role, "parts": [{"text": content_text}]})

        contents.append({"role": "user", "parts": [{"text": prompt}]})

        payload: Dict[str, Any] = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            f"You are an AI coding agent working on project '{session.name}' "
                            f"located at '{cwd}'. Session mode: {session.mode}."
                        )
                    }
                ]
            },
            "contents": contents,
        }

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=min(timeout_sec, 300)) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            return AdapterResult(
                ok=False,
                raw_text=err_body,
                spoken_summary=f"Gemini API 请求失败，状态码 {exc.code}。",
                external_session_id=session.external_session_id,
                error=f"Gemini REST HTTP {exc.code}: {err_body}",
                model_used=model_name,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "gemini_rest", "fallback_reason": fallback_reason},
            )
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            return AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary="Gemini API 网络连接失败。",
                external_session_id=session.external_session_id,
                error=f"Gemini REST error: {exc}",
                model_used=model_name,
                effort_used=session.effort.value,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "gemini_rest", "fallback_reason": fallback_reason},
            )

        parts_text: List[str] = []
        for candidate in body.get("candidates", []) or []:
            content = candidate.get("content", {}) if isinstance(candidate, dict) else {}
            for part in content.get("parts", []) or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts_text.append(part["text"])
            if parts_text:
                break

        raw_text = "\n".join(parts_text).strip() or "任务已完成。"
        ext_id = session.external_session_id or f"gemini-rest-{uuid.uuid4().hex[:12]}"
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=condense_for_speech(raw_text) or "任务已完成。",
            external_session_id=ext_id,
            requires_approval=detect_approval_needed(raw_text),
            model_used=model_name,
            effort_used=session.effort.value,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={"backend": "gemini_rest", "fallback_reason": fallback_reason},
        )
