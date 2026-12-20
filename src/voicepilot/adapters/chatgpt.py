"""ChatGPT / OpenAI Codex CLI & OpenAI REST API adapter."""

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
from voicepilot.models import AdapterResult, EffortLevel, Provider, SessionConfig

_CODEX_EFFORT_MAP: Dict[EffortLevel, str] = {
    EffortLevel.NONE: "minimal",
    EffortLevel.LOW: "low",
    EffortLevel.MEDIUM: "medium",
    EffortLevel.HIGH: "high",
    EffortLevel.XHIGH: "xhigh",
    EffortLevel.MAX: "xhigh",
}

_OPENAI_REASONING_EFFORT_MAP: Dict[EffortLevel, str] = {
    EffortLevel.NONE: "low",
    EffortLevel.LOW: "low",
    EffortLevel.MEDIUM: "medium",
    EffortLevel.HIGH: "high",
    EffortLevel.XHIGH: "high",
    EffortLevel.MAX: "high",
}

_REASONING_MODEL_PREFIXES = ("o1", "o3", "o4", "gpt-5")

_UNCONFIGURED_SPOKEN_SUMMARY = (
    "ChatGPT 会话尚未连接 CLI 凭据。请运行 npm install -g @openai/codex "
    "并执行 codex login 直接复用你的 ChatGPT 账号，或配置 OPENAI_API_KEY。"
)


def find_codex_binary() -> Optional[str]:
    """Locate the official OpenAI `codex` CLI binary."""
    found = shutil.which("codex")
    if found:
        return found

    candidates = (
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path("~/.local/bin/codex").expanduser(),
        Path("~/.npm-global/bin/codex").expanduser(),
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def map_codex_effort(effort: EffortLevel) -> str:
    """Map unified EffortLevel to OpenAI Codex `model_reasoning_effort`."""
    return _CODEX_EFFORT_MAP.get(effort, "medium")


def _extract_codex_item_text(obj: Dict[str, Any]) -> str:
    """Extract assistant reply text from a Codex JSONL event or item."""
    if obj.get("role") == "user" or obj.get("type") in {"user_message", "command_execution", "reasoning"}:
        return ""

    direct_text = obj.get("text")
    if isinstance(direct_text, str) and direct_text.strip():
        return direct_text.strip()

    content = obj.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        pieces: List[str] = []
        for part in content:
            if isinstance(part, str) and part.strip():
                pieces.append(part.strip())
            elif isinstance(part, dict):
                part_type = part.get("type")
                if part_type in (None, "output_text", "text", "markdown"):
                    t = part.get("text") or part.get("content")
                    if isinstance(t, str) and t.strip():
                        pieces.append(t.strip())
        if pieces:
            return "\n".join(pieces)

    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip() and obj.get("type") not in {"error", "turn.failed"}:
        return msg.strip()
    if isinstance(msg, dict):
        return _extract_codex_item_text(msg)

    return ""


def parse_codex_output(
    stdout: str,
    existing_session_id: Optional[str] = None,
) -> Tuple[str, Optional[str], Optional[str], Dict[str, Any]]:
    """Parse JSONL lines emitted by `codex exec --json` into (reply, session_id, error, meta)."""
    stripped = (stdout or "").strip()
    if not stripped:
        return "", existing_session_id, None, {}

    thread_id: Optional[str] = existing_session_id
    messages: List[str] = []
    errors: List[str] = []
    json_count = 0
    plain_lines: List[str] = []

    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("{") and line.endswith("}"):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                plain_lines.append(raw_line)
                continue
            if not isinstance(event, dict):
                continue

            json_count += 1
            ev_type = str(event.get("type", ""))

            # Extract thread_id / session_id
            for id_key in ("thread_id", "session_id", "conversation_id"):
                val = event.get(id_key)
                if isinstance(val, str) and val.strip():
                    thread_id = val.strip()
                    break

            if ev_type == "item.completed" and isinstance(event.get("item"), dict):
                item = event["item"]
                item_type = str(item.get("type", ""))
                if item_type in {"agent_message", "message", "assistant_message"} or item.get("role") == "assistant":
                    txt = _extract_codex_item_text(item)
                    if txt:
                        messages.append(txt)
            elif ev_type in {"agent_message", "message", "assistant_message", "response.output_text"}:
                txt = _extract_codex_item_text(event)
                if txt:
                    messages.append(txt)
            elif ev_type in {"result", "turn.completed", "response.completed"}:
                for key in ("result", "output_text", "response", "text"):
                    val = event.get(key)
                    if isinstance(val, str) and val.strip():
                        messages.append(val.strip())
                        break
            elif ev_type in {"error", "turn.failed"}:
                err_obj = event.get("error")
                if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
                    errors.append(err_obj["message"])
                elif isinstance(err_obj, str):
                    errors.append(err_obj)
                elif isinstance(event.get("message"), str):
                    errors.append(event["message"])
        else:
            plain_lines.append(raw_line)

    if json_count == 0:
        return stripped, thread_id, None, {"format": "plain_text"}

    reply = "\n\n".join(messages).strip()
    if not reply and plain_lines and not errors:
        reply = "\n".join(plain_lines).strip()
    err_str = "; ".join(errors).strip() if errors and not reply else None
    return reply, thread_id, err_str, {"format": "jsonl", "event_count": json_count}


def _resolve_codex_model_slug(requested: Optional[str]) -> Tuple[Optional[str], str]:
    """Resolve user-spoken model names (e.g. '6.3-astra', 'gpt-6.3-astra') against Codex's local model catalog."""
    codex_home = Path.home() / ".codex"
    configured_default = "codex-default"
    cfg_path = codex_home / "config.toml"
    if cfg_path.is_file():
        try:
            for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s.startswith("model") and "=" in s and not s.startswith("model_"):
                    val = s.split("=", 1)[1].strip().strip("\"'")
                    if val:
                        configured_default = val
                        break
        except OSError:
            pass

    if not requested:
        return None, configured_default

    req_clean = requested.strip()
    req_low = req_clean.lower()
    req_tokens = [t for t in req_low.replace("_", "-").split("-") if t and t != "gpt"]

    cache_path = codex_home / "models_cache.json"
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
            models_list = data.get("models") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            slugs: List[str] = []
            for entry in models_list or []:
                if isinstance(entry, dict) and isinstance(entry.get("slug"), str):
                    slugs.append(entry["slug"])
                elif isinstance(entry, str):
                    slugs.append(entry)
            for slug in slugs:
                if slug.lower() == req_low:
                    return slug, slug
            for slug in slugs:
                s_low = slug.lower()
                if req_tokens and all(tok in s_low for tok in req_tokens):
                    return slug, slug
            for slug in slugs:
                s_low = slug.lower()
                if any(tok in s_low for tok in req_tokens if len(tok) >= 3):
                    return slug, slug
        except (OSError, ValueError):
            pass

    return req_clean, req_clean


class ChatGPTAdapter(BaseAgentAdapter):
    """Adapter for ChatGPT via official OpenAI `codex` CLI or OpenAI REST API."""

    provider = Provider.CHATGPT

    def build_command(
        self,
        codex_bin: str,
        session: SessionConfig,
        prompt: str,
        cwd: Optional[Path] = None,
    ) -> List[str]:
        """Build the `codex exec` (first turn) or `codex exec resume` (follow-up) command."""
        resolved_cwd = cwd or Path(session.project_dir).expanduser()
        mapped_effort = map_codex_effort(session.effort)

        if session.external_session_id:
            cmd: List[str] = [codex_bin, "exec"]
            if session.mode in {"auto", "accept-edits"}:
                cmd.append("--approve-for-me")
            cmd.extend([
                "resume",
                "--json",
                "--skip-git-repo-check",
                "--trust",
            ])
            if session.model:
                cmd.extend(["-m", session.model])
            cmd.extend(["-c", f'model_reasoning_effort="{mapped_effort}"'])
            cmd.extend([session.external_session_id, prompt])
            return cmd

        cmd = [
            codex_bin,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--trust",
            "-C",
            str(resolved_cwd),
        ]
        if session.mode in {"auto", "accept-edits"}:
            cmd.append("--approve-for-me")
        if session.model:
            cmd.extend(["-m", session.model])
        cmd.extend(["-c", f'model_reasoning_effort="{mapped_effort}"'])
        cmd.append(prompt)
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

        requested_backend = str(session.extra.get("backend", "auto")).strip().lower()
        codex_bin = find_codex_binary()
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()

        if requested_backend == "codex":
            if not codex_bin:
                return self._build_unconfigured_guidance(
                    session,
                    start_ts,
                    reason="Requested backend 'codex', but `codex` CLI is not installed.",
                )
            return self._send_codex_cli(codex_bin, session, prompt, cwd, history, timeout_sec, api_key, start_ts)

        if requested_backend in {"api", "openai", "rest"}:
            if not api_key:
                return self._build_unconfigured_guidance(
                    session,
                    start_ts,
                    reason="Requested backend 'api', but OPENAI_API_KEY is not set.",
                )
            return self._send_openai_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)

        # Auto selection: Priority 1 -> `codex` CLI, Priority 2 -> `OPENAI_API_KEY` REST API
        if codex_bin:
            return self._send_codex_cli(codex_bin, session, prompt, cwd, history, timeout_sec, api_key, start_ts)
        if api_key:
            return self._send_openai_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)

        return self._build_unconfigured_guidance(
            session,
            start_ts,
            reason="Neither `codex` CLI nor OPENAI_API_KEY is configured.",
        )

    def _send_codex_cli(
        self,
        codex_bin: str,
        session: SessionConfig,
        prompt: str,
        cwd: Path,
        history: Optional[List[Dict[str, Any]]],
        timeout_sec: int,
        api_key: str,
        start_ts: float,
    ) -> AdapterResult:
        resolved_model, display_model = _resolve_codex_model_slug(session.model)
        eff_session = SessionConfig(**{**session.__dict__, "model": resolved_model})
        cmd = self.build_command(codex_bin, eff_session, prompt, cwd=cwd)
        mapped_effort = map_codex_effort(session.effort)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            # If user-spoken model alias was not recognized by Codex server, retry with Codex's configured flagship default
            if proc.returncode != 0 and resolved_model:
                err_probe = f"{proc.stdout}\n{proc.stderr}".lower()
                if "model" in err_probe and ("not found" in err_probe or "invalid" in err_probe or "unsupported" in err_probe or "does not exist" in err_probe):
                    _, fallback_label = _resolve_codex_model_slug(None)
                    fallback_sess = SessionConfig(**{**session.__dict__, "model": None})
                    proc = subprocess.run(
                        self.build_command(codex_bin, fallback_sess, prompt, cwd=cwd),
                        cwd=str(cwd),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=timeout_sec,
                    )
                    display_model = f"{fallback_label} (fallback from {session.model})"
        except subprocess.TimeoutExpired:
            return AdapterResult(
                ok=False,
                raw_text="",
                spoken_summary=f"{session.name} 的 Codex 任务执行超时。",
                external_session_id=session.external_session_id,
                error=f"codex CLI timed out after {timeout_sec}s",
                model_used=session.model or "codex-default",
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "codex_cli"},
            )
        except OSError as exc:
            if api_key:
                return self._send_openai_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)
            return AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary=f"无法启动 codex 命令：{exc}",
                external_session_id=session.external_session_id,
                error=str(exc),
                model_used=session.model,
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "codex_cli"},
            )

        reply_text, thread_id, parsed_err, meta = parse_codex_output(
            proc.stdout,
            existing_session_id=session.external_session_id,
        )
        combined_err = f"{parsed_err or ''}\n{proc.stderr or ''}\n{proc.stdout or ''}".strip()

        if (proc.returncode != 0 or parsed_err) and not reply_text:
            lowered = combined_err.lower()
            is_auth_issue = any(
                kw in lowered
                for kw in ("login", "not logged in", "unauthorized", "401", "api key", "authentication")
            )
            if is_auth_issue and api_key:
                return self._send_openai_rest(session, prompt, cwd, history, timeout_sec, api_key, start_ts)
            if is_auth_issue:
                return self._build_unconfigured_guidance(
                    session,
                    start_ts,
                    reason=f"Codex CLI authentication required: {combined_err[:400]}",
                )

            err_msg = parsed_err or (proc.stderr or proc.stdout or f"codex exited with {proc.returncode}").strip()
            return AdapterResult(
                ok=False,
                raw_text=err_msg,
                spoken_summary=condense_for_speech(f"Codex 执行失败：{err_msg}") or "Codex 命令执行失败。",
                external_session_id=thread_id,
                error=err_msg,
                model_used=session.model or "codex-default",
                effort_used=mapped_effort,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "codex_cli", "returncode": proc.returncode, **meta},
            )

        raw_text = reply_text or "任务已完成。"
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=condense_for_speech(raw_text) or "任务已完成。",
            external_session_id=thread_id,
            requires_approval=detect_approval_needed(raw_text),
            model_used=display_model,
            effort_used=mapped_effort,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={"backend": "codex_cli", **meta},
        )

    def _send_openai_rest(
        self,
        session: SessionConfig,
        prompt: str,
        cwd: Path,
        history: Optional[List[Dict[str, Any]]],
        timeout_sec: int,
        api_key: str,
        start_ts: float,
    ) -> AdapterResult:
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        url = f"{base_url}/chat/completions"

        if session.model:
            model_name = session.model
        elif session.effort in {EffortLevel.HIGH, EffortLevel.XHIGH, EffortLevel.MAX} and session.extra.get(
            "prefer_reasoning_model"
        ):
            model_name = "o4-mini"
        else:
            model_name = "gpt-4.1"

        messages: List[Dict[str, str]] = [
            {
                "role": "system",
                "content": (
                    f"You are an AI coding assistant managing project '{session.name}' "
                    f"in working directory '{cwd}'. Mode: {session.mode}."
                ),
            }
        ]
        for item in history or []:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).lower()
            content = str(item.get("content", "")).strip()
            if role in {"user", "assistant", "system"} and content:
                messages.append({"role": role, "content": content})

        messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {
            "model": model_name,
            "messages": messages,
        }

        effort_used = session.effort.value
        if model_name.lower().startswith(_REASONING_MODEL_PREFIXES):
            reasoning_effort = _OPENAI_REASONING_EFFORT_MAP.get(session.effort, "medium")
            payload["reasoning_effort"] = reasoning_effort
            effort_used = reasoning_effort

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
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
                spoken_summary=f"OpenAI API 请求失败，状态码 {exc.code}。",
                external_session_id=session.external_session_id,
                error=f"OpenAI REST HTTP {exc.code}: {err_body}",
                model_used=model_name,
                effort_used=effort_used,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "openai_rest"},
            )
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            return AdapterResult(
                ok=False,
                raw_text=str(exc),
                spoken_summary="OpenAI API 网络连接失败。",
                external_session_id=session.external_session_id,
                error=f"OpenAI REST error: {exc}",
                model_used=model_name,
                effort_used=effort_used,
                duration_sec=round(time.monotonic() - start_ts, 3),
                metadata={"backend": "openai_rest"},
            )

        choices = body.get("choices") or []
        raw_text = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                raw_text = msg["content"].strip()

        raw_text = raw_text or "任务已完成。"
        ext_id = session.external_session_id or f"openai-api-{uuid.uuid4().hex[:12]}"
        return AdapterResult(
            ok=True,
            raw_text=raw_text,
            spoken_summary=condense_for_speech(raw_text) or "任务已完成。",
            external_session_id=ext_id,
            requires_approval=detect_approval_needed(raw_text),
            model_used=body.get("model") or model_name,
            effort_used=effort_used,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={"backend": "openai_rest", "usage": body.get("usage")},
        )

    def _build_unconfigured_guidance(
        self,
        session: SessionConfig,
        start_ts: float,
        reason: str,
    ) -> AdapterResult:
        chatgpt_app_exists = Path("/Applications/ChatGPT.app").exists()
        app_note = (
            "检测到你的 Mac 已安装 `/Applications/ChatGPT.app`（为保障安全与隐私，VoicePilot 不会抓取桌面应用私有 Cookie 或钥匙串）。\n"
            if chatgpt_app_exists
            else ""
        )
        guidance = (
            f"{app_note}"
            "请任选以下一种官方方式连接 ChatGPT / OpenAI 会话：\n"
            "1. 【零额外 API 费用 · 推荐】复用 ChatGPT Plus/Pro/Team 账号登录官方 Codex CLI：\n"
            "   npm install -g @openai/codex\n"
            "   codex login\n"
            "2. 【API 模式】在环境变量中配置官方密钥：\n"
            "   export OPENAI_API_KEY=\"sk-...\""
        )
        return AdapterResult(
            ok=False,
            raw_text=guidance,
            spoken_summary=_UNCONFIGURED_SPOKEN_SUMMARY,
            external_session_id=session.external_session_id,
            error=reason,
            model_used=session.model,
            effort_used=session.effort.value,
            duration_sec=round(time.monotonic() - start_ts, 3),
            metadata={
                "backend": "unconfigured",
                "chatgpt_app_detected": chatgpt_app_exists,
            },
        )
