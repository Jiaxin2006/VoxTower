"""TOML configuration loader and local provider diagnostics for VoicePilot."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import tempfile
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from voicepilot.models import EffortLevel, Provider, ProviderHealth, SessionConfig
from voicepilot.ratelimit import AdmissionError, DEFAULT_LIMITS, ProviderLimiter, RateLimit
from voicepilot.store import StateStore

try:
    import tomllib as _toml_mod  # Python 3.11+
except ImportError:  # pragma: no cover - Python 3.10 fallback
    try:
        import tomli as _toml_mod  # type: ignore[no-redef]
    except ImportError:
        _toml_mod = None  # type: ignore[assignment]


PERMISSION_POLICIES = ("manual", "auto_fallback")


@dataclass
class VoicePilotSettings:
    """Global VoicePilot runtime settings and pre-configured project sessions."""

    orchestrator_provider: Provider = Provider.ANTIGRAVITY
    orchestrator_model: Optional[str] = None
    use_llm_router: bool = False
    tts_engine: str = "auto"
    tts_rate: int = 205
    tts_voice: Optional[str] = None
    stt_engine: str = "auto"
    auto_speak: bool = True
    db_path: Optional[str] = None
    sessions: List[SessionConfig] = field(default_factory=list)
    permission_policy: str = "manual"
    pop_format: str = "summary"
    use_api_key: bool = False
    rate_limits: Dict[Provider, RateLimit] = field(default_factory=lambda: DEFAULT_LIMITS.copy())
    policy_path: Optional[Path] = field(default=None, repr=False, compare=False)


# ----------------------------------------------------------------------
# Minimal Pure-Python TOML Fallback (for Python 3.10 without tomli)
# ----------------------------------------------------------------------


def _strip_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx].strip()
    return line.strip()


def _split_dotted_path(header: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    for ch in header.strip():
        if in_quote:
            if ch == in_quote:
                in_quote = None
            else:
                buf.append(ch)
        elif ch in ('"', "'"):
            in_quote = ch
        elif ch == ".":
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return ast.literal_eval(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_toml_value(item) for item in inner.split(",") if item.strip()]
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        pass
    return val


def _minimal_toml_loads(content: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    current = root
    for raw_line in content.splitlines():
        line = _strip_inline_comment(raw_line)
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            path_parts = _split_dotted_path(line[1:-1])
            target = root
            for part in path_parts:
                nxt = target.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[part] = nxt
                target = nxt
            current = target
            continue
        if "=" in line:
            key_raw, val_raw = line.split("=", 1)
            key_parts = _split_dotted_path(key_raw)
            if not key_parts:
                continue
            target = current
            for part in key_parts[:-1]:
                nxt = target.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[part] = nxt
                target = nxt
            target[key_parts[-1]] = _parse_toml_value(val_raw)
    return root


def _parse_toml_bytes(raw_bytes: bytes) -> Dict[str, Any]:
    if _toml_mod is not None:
        return _toml_mod.loads(raw_bytes.decode("utf-8"))
    return _minimal_toml_loads(raw_bytes.decode("utf-8"))


# ----------------------------------------------------------------------
# Configuration Loading & Session Sync
# ----------------------------------------------------------------------


def _resolve_config_path(path: Optional[Union[str, Path]] = None) -> Optional[Path]:
    if path is not None:
        explicit = Path(os.path.expanduser(str(path)))
        return explicit if explicit.is_file() else None

    candidates: List[Path] = []
    env_path = os.environ.get("VOICEPILOT_CONFIG")
    if env_path:
        candidates.append(Path(os.path.expanduser(env_path)))
    candidates.append(Path.cwd() / "voicepilot.toml")
    candidates.append(Path.home() / ".voicepilot" / "config.toml")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _clean_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _parse_session_entry(
    name: str,
    raw: Dict[str, Any],
    default_provider: Provider,
) -> SessionConfig:
    raw_provider = raw.get("provider") or raw.get("agent")
    provider = (
        Provider.normalize(str(raw_provider))
        if raw_provider
        else default_provider
    )

    raw_dir = raw.get("project_dir") or raw.get("path") or "."
    project_dir = os.path.expanduser(str(raw_dir))

    model = _clean_optional_str(raw.get("model"))

    raw_effort = raw.get("effort")
    effort = (
        EffortLevel.normalize(str(raw_effort))
        if raw_effort
        else EffortLevel.MEDIUM
    )

    mode = str(raw.get("mode") or "auto").strip() or "auto"

    known_keys = {"provider", "agent", "project_dir", "path", "model", "effort", "mode"}
    extra = {k: v for k, v in raw.items() if k not in known_keys}

    if "use_api_key" in raw and type(raw["use_api_key"]) is not bool:
        raise ValueError(f"{name}.use_api_key must be a boolean")
    # Clear an earlier project opt-in on re-sync if the option was removed.
    extra["use_api_key"] = raw.get("use_api_key", False)

    if provider == Provider.CHATGPT:
        extra["codex_trust"] = raw.get("codex_trust") is True

    return SessionConfig(
        name=name,
        provider=provider,
        project_dir=project_dir,
        model=model,
        effort=effort,
        mode=mode,
        extra=extra,
    )


def _policy_path(path: Optional[Union[str, Path]]) -> Path:
    target = path or _resolve_config_path() or os.getenv("VOICEPILOT_CONFIG") or Path.home() / ".voicepilot/config.toml"
    return Path(target).expanduser().resolve()


def _policy_table(data: Dict[str, Any]) -> Dict[str, Any]:
    for name in ("voicepilot", "voice"):
        table = data.get(name)
        if isinstance(table, dict) and "permission_policy" in table:
            return table
    return data


def _read_policy(data: Dict[str, Any]) -> str:
    value = _policy_table(data).get("permission_policy", "manual")
    if value not in PERMISSION_POLICIES:
        raise ValueError("permission_policy must be manual or auto_fallback")
    return value


def current_policy(settings: VoicePilotSettings) -> str:
    """Refresh on denial so a running console or MCP server sees CLI changes."""
    if settings.policy_path is None:
        return settings.permission_policy
    try:
        return _read_policy(_parse_toml_bytes(settings.policy_path.read_bytes()))
    except (OSError, ValueError):
        return "manual"


def save_permission_policy(policy: str, path: Optional[Union[str, Path]] = None) -> None:
    """Edit only the effective scalar, verifying the entire TOML before replacement."""
    if policy not in PERMISSION_POLICIES:
        raise ValueError("permission_policy must be manual or auto_fallback")
    target = _policy_path(path)
    original = target.read_bytes() if target.exists() else b""
    data = _parse_toml_bytes(original)
    table = _policy_table(data)
    lines = original.decode().splitlines(keepends=True)
    assignment = f'permission_policy = "{policy}"'
    section = data
    for i, line in enumerate(lines):
        header = re.match(r"^\s*\[([^]]+)\]", line)
        if header:
            section = data.get(header[1].strip().strip("\"'"))
        if section is table and re.match(r"^\s*permission_policy\s*=", line):
            start = line.index("=") + 1
            end = len(line) - len(line.lstrip()) + len(_strip_inline_comment(line))
            lines[i] = line[:start] + f' "{policy}"' + line[end:]
            break
    else:
        lines.insert(0, assignment + "\n")
    table["permission_policy"] = policy
    updated = "".join(lines).encode()
    if _parse_toml_bytes(updated) != data:
        raise ValueError("Cannot safely edit permission_policy in this TOML file")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(updated)
            out.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)


def load_config(path: Optional[Union[str, Path]] = None) -> VoicePilotSettings:
    """Load VoicePilotSettings from TOML, or return defaults if no config exists."""
    resolved = _policy_path(path)
    if not resolved.is_file():
        return VoicePilotSettings(policy_path=resolved)

    data = _parse_toml_bytes(resolved.read_bytes())
    settings = VoicePilotSettings(permission_policy=_read_policy(data), policy_path=resolved)

    # Merge top-level scalar settings, optional [voice] table, and [voicepilot] table
    merged_core: Dict[str, Any] = {}
    for k, v in data.items():
        if not isinstance(v, dict):
            merged_core[k] = v
    if isinstance(data.get("voice"), dict):
        merged_core.update(data["voice"])
    if isinstance(data.get("voicepilot"), dict):
        merged_core.update(data["voicepilot"])

    settings.pop_format = merged_core.get("pop_format", "summary")
    if settings.pop_format not in ("raw", "summary"):
        raise ValueError("pop_format must be raw or summary")
    settings.use_api_key = merged_core.get("use_api_key", False)
    if type(settings.use_api_key) is not bool:
        raise ValueError("use_api_key must be a boolean")
    limits = data.get("rate_limits", {})
    if not isinstance(limits, dict):
        raise ValueError("rate_limits must be a table")
    for name, options in limits.items():
        provider = Provider.normalize(name)
        if provider not in DEFAULT_LIMITS or not isinstance(options, dict):
            raise ValueError(f"Invalid rate_limits.{name}")
        default = DEFAULT_LIMITS[provider]
        try:
            settings.rate_limits[provider] = RateLimit(**{**vars(default), **options})
        except TypeError as exc:
            raise ValueError(f"Invalid rate_limits.{name}: {exc}") from exc

    raw_orch = merged_core.get("orchestrator") or merged_core.get(
        "orchestrator_provider"
    )
    if raw_orch:
        settings.orchestrator_provider = Provider.normalize(str(raw_orch))

    if "orchestrator_model" in merged_core:
        settings.orchestrator_model = _clean_optional_str(
            merged_core["orchestrator_model"]
        )

    if "use_llm_router" in merged_core:
        settings.use_llm_router = bool(merged_core["use_llm_router"])

    if "tts_engine" in merged_core and merged_core["tts_engine"]:
        settings.tts_engine = str(merged_core["tts_engine"]).strip()

    if "tts_rate" in merged_core and merged_core["tts_rate"] is not None:
        settings.tts_rate = int(merged_core["tts_rate"])

    if "tts_voice" in merged_core:
        settings.tts_voice = _clean_optional_str(merged_core["tts_voice"])

    if "stt_engine" in merged_core and merged_core["stt_engine"]:
        settings.stt_engine = str(merged_core["stt_engine"]).strip()

    if "auto_speak" in merged_core:
        settings.auto_speak = bool(merged_core["auto_speak"])

    if "db_path" in merged_core:
        raw_db = _clean_optional_str(merged_core["db_path"])
        settings.db_path = os.path.expanduser(raw_db) if raw_db else None

    # Parse [projects.<name>] and [sessions.<name>]
    session_tables: List[Tuple[str, Dict[str, Any]]] = []
    for section_key in ("projects", "sessions"):
        table = data.get(section_key)
        if isinstance(table, dict):
            for sess_name, sess_cfg in table.items():
                if isinstance(sess_cfg, dict):
                    session_tables.append((str(sess_name), sess_cfg))

    seen_sessions: Dict[str, SessionConfig] = {}
    for sess_name, sess_cfg in session_tables:
        seen_sessions[sess_name] = _parse_session_entry(
            sess_name, sess_cfg, settings.orchestrator_provider
        )

    settings.sessions = list(seen_sessions.values())
    return settings


def sync_config_sessions(
    settings: VoicePilotSettings,
    store: StateStore,
) -> List[SessionConfig]:
    """Upsert all sessions declared in settings into the persistent StateStore."""
    synced: List[SessionConfig] = []
    for session_cfg in settings.sessions:
        synced.append(store.upsert_session(session_cfg))
    return synced


# ----------------------------------------------------------------------
# Safe Provider Diagnostics (Zero Secret / App-DB Scraping)
# ----------------------------------------------------------------------


def _diagnose_antigravity() -> ProviderHealth:
    agy_bin = shutil.which("agy")
    if not agy_bin:
        local_agy = Path.home() / ".local" / "bin" / "agy"
        if local_agy.exists():
            agy_bin = str(local_agy)

    has_cli_dir = (Path.home() / ".gemini" / "antigravity-cli").exists()
    has_api_key = bool(os.environ.get("GEMINI_API_KEY"))
    has_ls_addr = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
    has_app = Path("/Applications/Antigravity.app").exists()

    installed = bool(agy_bin or has_app or has_cli_dir or has_api_key or has_ls_addr)

    if agy_bin or has_cli_dir or has_ls_addr:
        authenticated = True
        auth_method = "agy-cli"
    elif has_api_key:
        authenticated = True
        auth_method = "api-key"
    else:
        authenticated = False
        auth_method = "none"

    details: List[str] = []
    if agy_bin:
        details.append(f"agy CLI ({agy_bin})")
    if has_app:
        details.append("Antigravity.app 已安装")
    if has_ls_addr:
        details.append("ANTIGRAVITY_LS_ADDRESS 已连接")
    if has_api_key:
        details.append("GEMINI_API_KEY 已设置")

    setup_hint = (
        ""
        if authenticated
        else "安装 Antigravity 并启用 `agy` CLI 命令，或设置环境变量 GEMINI_API_KEY。"
    )

    return ProviderHealth(
        provider=Provider.ANTIGRAVITY,
        installed=installed,
        authenticated=authenticated,
        binary_path=agy_bin,
        auth_method=auth_method,
        detail="; ".join(details) if details else "未检测到 agy CLI 或 GEMINI_API_KEY",
        setup_hint=setup_hint,
    )


def _diagnose_chatgpt(settings: VoicePilotSettings) -> ProviderHealth:
    codex_bin = shutil.which("codex") or (
        "/opt/homebrew/bin/codex" if Path("/opt/homebrew/bin/codex").exists() else None
    )
    has_codex_auth = (Path.home() / ".codex" / "auth.json").exists()
    codex_status_ok = False
    limit = settings.rate_limits[Provider.CHATGPT]
    if codex_bin and not has_codex_auth and not (settings.use_api_key or limit.use_api_key):
        try:
            proc = ProviderLimiter(Provider.CHATGPT, limit).run_cli(
                [codex_bin, "login", "status"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
            )
            combined = f"{proc.stdout}\n{proc.stderr}".lower()
            if proc.returncode == 0 and "logged in" in combined and "not logged in" not in combined:
                codex_status_ok = True
        except (AdmissionError, subprocess.SubprocessError, OSError):
            codex_status_ok = False
    has_api_key = bool(os.environ.get("OPENAI_API_KEY"))
    has_app = Path("/Applications/ChatGPT.app").exists()

    default_hint = (
        "运行 `npm install -g @openai/codex && codex login` 即可直接用已有的 "
        "ChatGPT 订阅账号登录（免 API 费用），或设置环境变量 OPENAI_API_KEY。"
    )

    if not codex_bin and not has_api_key:
        detail = (
            "已检测到 ChatGPT.app，但未安装 codex CLI 且未设置 OPENAI_API_KEY"
            if has_app
            else "未检测到 codex CLI 或 OPENAI_API_KEY"
        )
        return ProviderHealth(
            provider=Provider.CHATGPT,
            installed=has_app,
            authenticated=False,
            binary_path=None,
            auth_method="none",
            detail=detail,
            setup_hint=default_hint,
        )

    installed = True
    if codex_bin and (has_codex_auth or codex_status_ok):
        authenticated = True
        auth_method = "chatgpt-login"
    elif has_api_key:
        authenticated = True
        auth_method = "api-key"
    else:
        authenticated = False
        auth_method = "none"

    details: List[str] = []
    if codex_bin:
        details.append(f"codex CLI ({codex_bin})")
    if has_codex_auth or codex_status_ok:
        details.append("已通过 ChatGPT 订阅登录 (Logged in using ChatGPT)")
    if has_api_key:
        details.append("OPENAI_API_KEY 已设置")
    if has_app:
        details.append("ChatGPT.app 已安装")

    setup_hint = (
        ""
        if authenticated
        else "运行 `codex login` 登录 ChatGPT 订阅账号，或设置环境变量 OPENAI_API_KEY。"
    )

    return ProviderHealth(
        provider=Provider.CHATGPT,
        installed=installed,
        authenticated=authenticated,
        binary_path=codex_bin,
        auth_method=auth_method,
        detail="; ".join(details),
        setup_hint=setup_hint,
    )


def _diagnose_claude(settings: VoicePilotSettings) -> ProviderHealth:
    claude_bin = shutil.which("claude")
    has_api_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    cli_logged_in = False

    limit = settings.rate_limits[Provider.CLAUDE]
    if claude_bin and not (settings.use_api_key or limit.use_api_key):
        try:
            proc = ProviderLimiter(Provider.CLAUDE, limit).run_cli(
                [claude_bin, "auth", "status"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            output = (proc.stdout or proc.stderr or "").strip()
            if output.startswith("{"):
                parsed = json.loads(output)
                if isinstance(parsed, dict):
                    cli_logged_in = bool(parsed.get("loggedIn"))
        except (AdmissionError, subprocess.SubprocessError, OSError, ValueError):
            cli_logged_in = False

    installed = bool(claude_bin or has_api_key)
    if cli_logged_in:
        authenticated = True
        auth_method = "claude-cli"
    elif has_api_key:
        authenticated = True
        auth_method = "api-key"
    else:
        authenticated = False
        auth_method = "none"

    details: List[str] = []
    if claude_bin:
        status_label = "已登录" if cli_logged_in else "未验证登录状态"
        details.append(f"claude CLI ({claude_bin}, {status_label})")
    if has_api_key:
        details.append("ANTHROPIC_API_KEY 已设置")

    setup_hint = (
        ""
        if authenticated
        else "运行 `claude auth login` 登录 Claude 订阅，或设置 ANTHROPIC_API_KEY。"
    )

    return ProviderHealth(
        provider=Provider.CLAUDE,
        installed=installed,
        authenticated=authenticated,
        binary_path=claude_bin,
        auth_method=auth_method,
        detail="; ".join(details) if details else "未检测到 claude CLI 或 ANTHROPIC_API_KEY",
        setup_hint=setup_hint,
    )


def diagnose_providers(settings: Optional[VoicePilotSettings] = None) -> List[ProviderHealth]:
    """Check local availability and auth status for Antigravity, ChatGPT, and Claude."""
    settings = settings or load_config()
    return [
        _diagnose_antigravity(),
        _diagnose_chatgpt(settings),
        _diagnose_claude(settings),
    ]
