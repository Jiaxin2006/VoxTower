"""Auto-discovery of existing local agent sessions and fuzzy workspace folder resolution."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from voicepilot.adapters.antigravity import list_antigravity_app_conversations
from voicepilot.models import EffortLevel, Provider, SessionConfig, SessionStatus
from voicepilot.store import StateStore


_SEARCH_ROOTS = (
    Path.home() / "Desktop",
    Path.home() / "projects",
    Path.home() / "Projects",
    Path.home() / "code",
    Path.home() / "Code",
    Path.home() / "workspace",
    Path.home() / "Documents",
    Path.home(),
)

_SKIP_DIRS = {
    "Library",
    "Applications",
    "Pictures",
    "Movies",
    "Music",
    "Public",
    "Downloads",
    ".Trash",
    "node_modules",
    ".git",
    ".gemini",
    ".claude",
    ".codex",
    ".venv",
}


def slugify_session_name(raw: str, fallback: str = "session") -> str:
    """Create a clean, speakable session alias from a folder name or conversation title."""
    s = raw.strip()
    s = re.sub(r"[\s/\\:]+", "-", s)
    s = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff.-]", "", s)
    s = s.strip("-._")
    return (s[:28] if s else fallback).lower() if s.isascii() else (s[:20] if s else fallback)


def resolve_project_folder(hint: str) -> Optional[Path]:
    """Resolve either an explicit path or a spoken folder name (e.g. 'EcoXplain', 'proxy-lab')."""
    raw = (hint or "").strip().strip("\"'“”‘’")
    if not raw:
        return None

    # 1. Direct path
    expanded = Path(os.path.expanduser(raw))
    if expanded.is_dir():
        return expanded.resolve()

    low_hint = raw.lower()
    normalized_hint = re.sub(r"[-_\s]+", "", low_hint)

    # 2. Exact case-insensitive child directory under common workspace roots
    for root in _SEARCH_ROOTS:
        if not root.is_dir():
            continue
        try:
            children = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in _SKIP_DIRS]
        except OSError:
            continue
        for child in children:
            if child.name.lower() == low_hint:
                return child.resolve()
        for child in children:
            if re.sub(r"[-_\s]+", "", child.name.lower()) == normalized_hint:
                return child.resolve()

    # 3. Substring match under primary roots (Desktop / projects / code)
    for root in _SEARCH_ROOTS[:6]:
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if not child.is_dir() or child.name.startswith(".") or child.name in _SKIP_DIRS:
                    continue
                if low_hint in child.name.lower():
                    return child.resolve()
        except OSError:
            continue

    return None


def _discover_antigravity_sessions() -> List[SessionConfig]:
    """Discover active Antigravity App conversations via local ConversationService (if reachable)."""
    discovered: List[SessionConfig] = []
    current_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    try:
        convs = list_antigravity_app_conversations(page_size=25)
    except Exception:
        convs = []

    default_dir = os.getcwd()
    for idx, conv in enumerate(convs, start=1):
        conv_id = str(conv.get("id") or "").strip()
        if not conv_id or conv_id == current_id:
            continue
        annotations = conv.get("annotations") or {}
        state = conv.get("state") or {}
        metadata = conv.get("metadata") or {}
        if annotations.get("archived"):
            continue
        title = str(annotations.get("title") or state.get("summary") or f"agy-{idx}").strip()
        alias = f"agy-{slugify_session_name(title, fallback=str(idx))}"
        run_state = str(state.get("runState") or "RUN_STATE_IDLE")
        status = SessionStatus.RUNNING if "RUNNING" in run_state else SessionStatus.IDLE
        discovered.append(
            SessionConfig(
                name=alias,
                provider=Provider.ANTIGRAVITY,
                project_dir=default_dir,
                effort=EffortLevel.MEDIUM,
                external_session_id=conv_id,
                status=status,
                extra={
                    "discovered_from": "antigravity_app",
                    "title": title,
                    "project_id": metadata.get("projectId"),
                },
            )
        )
    return discovered


def _discover_codex_sessions(max_items: int = 15) -> List[SessionConfig]:
    """Discover recent OpenAI Codex CLI sessions by reading non-secret session metadata headers."""
    codex_dir = Path.home() / ".codex" / "sessions"
    if not codex_dir.is_dir():
        return []

    try:
        jsonl_files = sorted(
            codex_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:40]
    except OSError:
        return []

    seen_cwds: set[str] = set()
    discovered: List[SessionConfig] = []
    for fpath in jsonl_files:
        if len(discovered) >= max_items:
            break
        try:
            with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().strip()
            if not first_line.startswith("{"):
                continue
            meta = json.loads(first_line)
            payload = meta.get("payload") if isinstance(meta.get("payload"), dict) else meta
            session_id = str(payload.get("id") or meta.get("id") or fpath.stem).strip()
            cwd = str(payload.get("cwd") or meta.get("cwd") or "").strip()
            if not session_id or not cwd or not Path(cwd).is_dir():
                continue
            norm_cwd = str(Path(cwd).resolve())
            if norm_cwd in seen_cwds:
                continue
            seen_cwds.add(norm_cwd)
            folder_name = Path(norm_cwd).name or "root"
            alias = f"gpt-{slugify_session_name(folder_name)}"
            discovered.append(
                SessionConfig(
                    name=alias,
                    provider=Provider.CHATGPT,
                    project_dir=norm_cwd,
                    effort=EffortLevel.MEDIUM,
                    external_session_id=session_id,
                    extra={"discovered_from": "codex_sessions"},
                )
            )
        except Exception:
            continue
    return discovered


def _discover_claude_sessions(max_items: int = 15) -> List[SessionConfig]:
    """Discover recent Claude Code CLI sessions by reading non-secret cwd metadata."""
    claude_dir = Path.home() / ".claude" / "projects"
    if not claude_dir.is_dir():
        return []

    try:
        jsonl_files = sorted(
            claude_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:40]
    except OSError:
        return []

    seen_cwds: set[str] = set()
    discovered: List[SessionConfig] = []
    for fpath in jsonl_files:
        if len(discovered) >= max_items:
            break
        try:
            session_id = fpath.stem
            cwd = ""
            with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(5):
                    line = fh.readline().strip()
                    if not line:
                        break
                    if line.startswith("{"):
                        obj = json.loads(line)
                        if isinstance(obj.get("cwd"), str) and obj["cwd"]:
                            cwd = obj["cwd"]
                            break
            if not cwd or not Path(cwd).is_dir():
                continue
            norm_cwd = str(Path(cwd).resolve())
            if norm_cwd in seen_cwds:
                continue
            seen_cwds.add(norm_cwd)
            folder_name = Path(norm_cwd).name or "root"
            alias = f"claude-{slugify_session_name(folder_name)}"
            discovered.append(
                SessionConfig(
                    name=alias,
                    provider=Provider.CLAUDE,
                    project_dir=norm_cwd,
                    effort=EffortLevel.MEDIUM,
                    external_session_id=session_id,
                    extra={"discovered_from": "claude_projects"},
                )
            )
        except Exception:
            continue
    return discovered


def discover_existing_sessions() -> List[SessionConfig]:
    """Scan local Antigravity, ChatGPT/Codex, and Claude Code sessions ready for takeover."""
    results: List[SessionConfig] = []
    results.extend(_discover_antigravity_sessions())
    results.extend(_discover_codex_sessions())
    results.extend(_discover_claude_sessions())
    return results


def adopt_discovered_sessions(store: StateStore) -> Dict[str, Any]:
    """Import newly discovered local conversations into StateStore without clobbering existing sessions."""
    existing = store.list_sessions()
    existing_names = {s.name.lower() for s in existing}
    existing_ext_ids = {s.external_session_id for s in existing if s.external_session_id}

    discovered = discover_existing_sessions()
    adopted: List[SessionConfig] = []

    for cand in discovered:
        if cand.external_session_id and cand.external_session_id in existing_ext_ids:
            continue
        base_name = cand.name
        final_name = base_name
        suffix = 2
        while final_name.lower() in existing_names:
            final_name = f"{base_name}-{suffix}"
            suffix += 1
        cand.name = final_name
        saved = store.upsert_session(cand)
        existing_names.add(saved.name.lower())
        if saved.external_session_id:
            existing_ext_ids.add(saved.external_session_id)
        adopted.append(saved)

    return {
        "discovered_count": len(discovered),
        "adopted_count": len(adopted),
        "adopted": [s.to_dict() for s in adopted],
        "total_sessions": len(store.list_sessions()),
    }
