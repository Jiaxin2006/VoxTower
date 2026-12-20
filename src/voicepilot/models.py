"""Shared data models and type contracts for VoicePilot."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class Provider(str, Enum):
    """Supported AI coding agent platforms."""

    ANTIGRAVITY = "antigravity"  # `agy` CLI / Antigravity ConversationService
    CHATGPT = "chatgpt"          # `codex` CLI (ChatGPT login) / OpenAI API / ChatGPT.app helper
    CLAUDE = "claude"            # `claude` CLI (Claude Code) / Anthropic API
    MOCK = "mock"                # Deterministic mock provider for offline testing & demos

    @classmethod
    def normalize(cls, value: str) -> "Provider":
        v = value.strip().lower()
        aliases = {
            "agy": cls.ANTIGRAVITY,
            "antigravity": cls.ANTIGRAVITY,
            "gemini": cls.ANTIGRAVITY,
            "chatgpt": cls.CHATGPT,
            "codex": cls.CHATGPT,
            "openai": cls.CHATGPT,
            "gpt": cls.CHATGPT,
            "claude": cls.CLAUDE,
            "claude-code": cls.CLAUDE,
            "claude_code": cls.CLAUDE,
            "anthropic": cls.CLAUDE,
            "mock": cls.MOCK,
        }
        if v not in aliases:
            raise ValueError(
                f"Unsupported provider '{value}'. Choose from: antigravity (agy), chatgpt (codex), claude, mock."
            )
        return aliases[v]


class EffortLevel(str, Enum):
    """Unified reasoning / thinking effort levels across agents."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"

    @classmethod
    def normalize(cls, value: str) -> "EffortLevel":
        v = value.strip().lower()
        aliases = {
            "none": cls.NONE,
            "off": cls.NONE,
            "0": cls.NONE,
            "最低": cls.LOW,
            "低": cls.LOW,
            "low": cls.LOW,
            "中": cls.MEDIUM,
            "中等": cls.MEDIUM,
            "标准": cls.MEDIUM,
            "medium": cls.MEDIUM,
            "med": cls.MEDIUM,
            "normal": cls.MEDIUM,
            "高": cls.HIGH,
            "high": cls.HIGH,
            "超高": cls.XHIGH,
            "极高": cls.XHIGH,
            "xhigh": cls.XHIGH,
            "extra": cls.XHIGH,
            "最大": cls.MAX,
            "拉满": cls.MAX,
            "max": cls.MAX,
        }
        if v not in aliases:
            raise ValueError(
                f"Unsupported effort level '{value}'. Choose from: none, low, medium, high, xhigh, max."
            )
        return aliases[v]


class SessionStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    ERROR = "error"


class EventType(str, Enum):
    REPLY = "reply"
    APPROVAL_NEEDED = "approval_needed"
    ERROR = "error"
    STATUS = "status"


class InboxStatus(str, Enum):
    PENDING = "pending"
    READING = "reading"
    HANDLED = "handled"
    SKIPPED = "skipped"


class ActionType(str, Enum):
    SEND = "send"                  # Send prompt to target session
    REPLY_CURRENT = "reply_current"  # Reply to the session of the currently active/reading inbox item
    NEXT = "next"                  # Pop and read next FIFO inbox item
    SKIP = "skip"                  # Mark current reading item skipped and pop next
    REPEAT = "repeat"              # Re-read current inbox item summary
    DETAILS = "details"            # Read/display full raw output of current inbox item
    CONFIGURE = "configure"        # Change model / effort / mode / provider of a session
    REGISTER = "register"          # Register a new project session
    STATUS = "status"              # Summarize all sessions & queue depth
    HELP = "help"                  # Show usage tips
    QUIT = "quit"                  # Exit console


@dataclass
class SessionConfig:
    """Persistent configuration and runtime state of a managed project conversation."""

    name: str
    provider: Provider
    project_dir: str
    model: Optional[str] = None
    effort: EffortLevel = EffortLevel.MEDIUM
    mode: str = "auto"  # auto | plan | accept-edits
    external_session_id: Optional[str] = None
    status: SessionStatus = SessionStatus.IDLE
    last_error: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["provider"] = self.provider.value
        data["effort"] = self.effort.value
        data["status"] = self.status.value
        return data


@dataclass
class AdapterResult:
    """Normalized response returned by any platform adapter after one turn."""

    ok: bool
    raw_text: str
    spoken_summary: str
    external_session_id: Optional[str] = None
    requires_approval: bool = False
    error: Optional[str] = None
    model_used: Optional[str] = None
    effort_used: Optional[str] = None
    duration_sec: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class InboxItem:
    """A single queued message in the strict FIFO voice inbox."""

    id: int
    session_name: str
    provider: Provider
    project_dir: str
    event_type: EventType
    spoken_summary: str
    raw_output: str
    status: InboxStatus = InboxStatus.PENDING
    model_used: Optional[str] = None
    effort_used: Optional[str] = None
    created_at: str = ""
    handled_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["provider"] = self.provider.value
        data["event_type"] = self.event_type.value
        data["status"] = self.status.value
        return data


@dataclass
class RouteCommand:
    """Parsed intent action produced by the VoicePilot dispatcher/router."""

    action: ActionType
    target_session: Optional[str] = None
    prompt: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[EffortLevel] = None
    provider: Optional[Provider] = None
    project_dir: Optional[str] = None
    mode: Optional[str] = None
    note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["action"] = self.action.value
        if self.effort is not None:
            data["effort"] = self.effort.value
        if self.provider is not None:
            data["provider"] = self.provider.value
        return data


@dataclass
class ProviderHealth:
    """Diagnostic status of an agent provider on the local machine."""

    provider: Provider
    installed: bool
    authenticated: bool
    binary_path: Optional[str] = None
    auth_method: str = "none"
    detail: str = ""
    setup_hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["provider"] = self.provider.value
        return data


@dataclass
class InflightJob:
    """Persistent record of an in-flight worker task for crash recovery and progress checks."""

    job_id: str
    session_name: str
    prompt: str
    worker_pid: int
    started_at: str
    heartbeat_at: str
    partial_output: str = ""
    status: str = "running"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class UnresolvedTask:
    """Audit record for a session whose last dispatch failed or crashed without subsequent closure."""

    session_name: str
    provider: str
    project_dir: str
    reason: str
    session_status: str
    last_prompt: Optional[str] = None
    last_error: Optional[str] = None
    failed_at: str = ""
    recovered_job_id: Optional[str] = None
    partial_output_preview: str = ""
    suggested_action: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
