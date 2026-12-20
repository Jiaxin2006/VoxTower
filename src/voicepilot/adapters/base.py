"""Base adapter interface and speech/approval post-processing utilities."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import replace
import re
from typing import Any, Callable, Dict, List, Optional

from voicepilot.models import AdapterResult, Provider, SessionConfig
from voicepilot.ratelimit import AdmissionError, ProviderLimiter

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_UNCLOSED_FENCE_RE = re.compile(r"```[\s\S]*$", re.MULTILINE)
_IMAGE_LINK_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s*", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+", re.MULTILINE)
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$", re.MULTILINE)
_BOLD_ITALIC_RE = re.compile(r"(\*{1,3}|_{1,2})([^*_\n]+)\1")
_RAW_URL_RE = re.compile(r"https?://[^\s)>\]]+")
# Matches noisy Unix paths with 3+ directory segments, e.g. /Users/alice/work/app/main.py
_LONG_PATH_RE = re.compile(r"(?<![:\w])(?:/[\w.@+-]+){3,}(?:/([\w.@+-]+))?")
_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")

_APPROVAL_PHRASES_ZH = (
    "是否",
    "要不要",
    "需不需要",
    "请确认",
    "确认一下",
    "需要确认",
    "请批准",
    "需要审批",
    "权限待确认",
    "等待授权",
    "需要授权",
    "允许我",
    "可以吗",
    "好吗",
    "继续吗",
)

_APPROVAL_PHRASES_EN = (
    "approve",
    "approval",
    "permission",
    "would you like",
    "should i",
    "shall i",
    "do you want me to",
    "please confirm",
    "can i proceed",
    "may i proceed",
)


def _shorten_path(match: re.Match[str]) -> str:
    full = match.group(0)
    parts = [p for p in full.split("/") if p]
    if len(parts) <= 2:
        return full
    return "/".join(parts[-2:])


def condense_for_speech(text: str, max_chars: int = 220) -> str:
    """Convert rich agent markdown output into a clean, ear-friendly spoken summary."""
    if not text or not text.strip():
        return ""

    cleaned = _FENCED_CODE_RE.sub("（已生成代码块）", text)
    cleaned = _UNCLOSED_FENCE_RE.sub("（已生成代码块）", cleaned)
    # Collapse repeated adjacent code block placeholders
    cleaned = re.sub(r"(?:（已生成代码块）\s*){2,}", "（已生成代码块）", cleaned)

    cleaned = _IMAGE_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = _RAW_URL_RE.sub("", cleaned)
    cleaned = _TABLE_SEP_RE.sub("", cleaned)
    cleaned = cleaned.replace("|", " ")
    cleaned = _HEADING_RE.sub("", cleaned)
    cleaned = _BLOCKQUOTE_RE.sub("", cleaned)
    cleaned = _BULLET_RE.sub("", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _BOLD_ITALIC_RE.sub(r"\2", cleaned)
    cleaned = _LONG_PATH_RE.sub(_shorten_path, cleaned)

    # Turn line breaks into sentence boundaries when lines lack terminal punctuation
    lines: List[str] = []
    for raw_line in cleaned.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        lines.append(line)

    if not lines:
        return ""

    joined_parts: List[str] = []
    for idx, line in enumerate(lines):
        if idx < len(lines) - 1 and line[-1] not in "。！？!?；;，,：:.":
            joined_parts.append(line + "。")
        else:
            joined_parts.append(line)

    normalized = re.sub(r"\s+", " ", " ".join(joined_parts)).strip()
    if len(normalized) <= max_chars:
        return normalized

    sentences = [
        s.strip()
        for s in _SENTENCE_SPLIT_RE.findall(normalized)
        if s and s.strip()
    ]
    if not sentences:
        return normalized[: max(1, max_chars - 1)].rstrip() + "…"

    if len(sentences) == 1:
        return sentences[0][: max(1, max_chars - 1)].rstrip() + "…"

    first = sentences[0]
    last = sentences[-1]

    # Prefer keeping the first key sentence AND the final question/conclusion sentence
    combined = f"{first} {last}".strip() if first != last else first
    if len(combined) <= max_chars:
        # Include second sentence as well if there are 3+ sentences and budget allows
        if len(sentences) >= 3:
            with_second = f"{first} {sentences[1]} {last}".strip()
            if len(with_second) <= max_chars:
                return with_second
        return combined

    # Budget is tighter than first + last: prioritize preserving the trailing question/conclusion
    if len(last) < max_chars - 12:
        avail_first = max_chars - len(last) - 2
        trimmed_first = first[:avail_first].rstrip(" ，,、") + "…"
        return f"{trimmed_first} {last}".strip()

    return last[: max(1, max_chars - 1)].rstrip() + "…"


def detect_approval_needed(text: str) -> bool:
    """Heuristic detection of whether an agent reply is waiting for user approval or confirmation."""
    if not text or not text.strip():
        return False

    # Strip fenced code blocks so ternary operators or code comments don't cause false positives
    prose = _FENCED_CODE_RE.sub(" ", text)
    prose = _UNCLOSED_FENCE_RE.sub(" ", prose).strip()
    if not prose:
        return False

    stripped_tail = prose.rstrip(" \t\r\n\"'`*_)]}>")
    if stripped_tail.endswith(("?", "？")):
        return True

    # Inspect the last few lines / tail sentences as well as full prose for confirmation cues
    for phrase in _APPROVAL_PHRASES_ZH:
        if phrase in prose:
            return True

    lowered = prose.lower()
    for phrase in _APPROVAL_PHRASES_EN:
        if re.search(r"\b" + re.escape(phrase) + r"\b", lowered):
            return True

    return False


class BaseAgentAdapter(ABC):
    """Abstract base class for all VoicePilot coding-agent adapters."""

    provider: Provider

    @abstractmethod
    def send(
        self,
        session: SessionConfig,
        prompt: str,
        history: Optional[List[Dict[str, Any]]] = None,
        timeout_sec: int = 0,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        """Execute a single prompt turn against the target project session."""
        raise NotImplementedError


class LimitedAdapter(BaseAgentAdapter):
    """Use the same transport safeguards for direct calls and orchestrated turns."""

    def __init__(self) -> None:
        self.limiter = ProviderLimiter(self.provider)

    def send(
        self,
        session: SessionConfig,
        prompt: str,
        history: Optional[List[Dict[str, Any]]] = None,
        timeout_sec: int = 0,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        if self.limiter.limit.use_api_key or session.extra.get("use_api_key") is True:
            session = replace(session, extra={**session.extra, "backend": "api"})
        try:
            return self._send(
                session,
                prompt,
                history,
                timeout_sec,
                on_progress=on_progress,
                on_heartbeat=on_heartbeat,
            )
        except AdmissionError as exc:
            return AdapterResult(False, str(exc), str(exc), session.external_session_id, error=str(exc))

    @abstractmethod
    def _send(
        self,
        session: SessionConfig,
        prompt: str,
        history: Optional[List[Dict[str, Any]]],
        timeout_sec: int,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> AdapterResult:
        raise NotImplementedError
