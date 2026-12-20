"""Thread-safe SQLite state store and strict FIFO voice inbox for VoicePilot."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

from voicepilot.models import (
    AdapterResult,
    EffortLevel,
    EventType,
    InboxItem,
    InboxStatus,
    InflightJob,
    Provider,
    SessionConfig,
    SessionStatus,
    UnresolvedTask,
)


def _utc_now() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given OS PID is currently alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    name TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    project_dir TEXT NOT NULL,
    model TEXT,
    effort TEXT NOT NULL DEFAULT 'medium',
    mode TEXT NOT NULL DEFAULT 'auto',
    external_session_id TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_name TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_session_id ON turns(session_name, id);

CREATE TABLE IF NOT EXISTS inbox_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_name TEXT NOT NULL,
    provider TEXT NOT NULL,
    project_dir TEXT NOT NULL,
    event_type TEXT NOT NULL,
    spoken_summary TEXT NOT NULL,
    raw_output TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    model_used TEXT,
    effort_used TEXT,
    created_at TEXT NOT NULL,
    handled_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_inbox_status_id ON inbox_queue(status, id);

CREATE TABLE IF NOT EXISTS inflight_jobs (
    job_id TEXT PRIMARY KEY,
    session_name TEXT NOT NULL,
    prompt TEXT NOT NULL,
    worker_pid INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    partial_output TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running'
);

CREATE INDEX IF NOT EXISTS idx_inflight_status_session ON inflight_jobs(status, session_name);

CREATE TABLE IF NOT EXISTS task_resolutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_name TEXT NOT NULL,
    resolved_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    last_error_turn_id INTEGER NOT NULL DEFAULT 0,
    last_recovered_job_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_resolutions_session_id ON task_resolutions(session_name, id);
"""


class StateStore:
    """Persistent SQLite store for sessions, conversation turns, and FIFO inbox items."""

    def __init__(self, db_path: Optional[Union[str, Path]] = None) -> None:
        raw_path = db_path or os.environ.get("VOICEPILOT_DB")
        if raw_path:
            raw_str = str(raw_path)
            self.db_path: Path = (
                Path(":memory:") if raw_str == ":memory:" else Path(os.path.expanduser(raw_str))
            )
        else:
            self.db_path = Path.home() / ".voicepilot" / "state.db"

        self._is_memory = str(self.db_path) == ":memory:"
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._memory_conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        """Create or return a configured SQLite connection with manual transaction control."""
        if self._is_memory:
            if self._memory_conn is None:
                conn = sqlite3.connect(
                    ":memory:",
                    timeout=15.0,
                    isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                self._apply_pragmas(conn)
                self._memory_conn = conn
            return self._memory_conn

        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        self._apply_pragmas(conn)
        return conn

    @staticmethod
    def _apply_pragmas(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")

    def _close_if_ephemeral(self, conn: sqlite3.Connection) -> None:
        if not self._is_memory:
            conn.close()

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA_SQL)
                self._apply_pragmas(conn)
            finally:
                self._close_if_ephemeral(conn)

    # ------------------------------------------------------------------
    # Row Mappers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> SessionConfig:
        try:
            extra = json.loads(row["extra_json"] or "{}")
            if not isinstance(extra, dict):
                extra = {}
        except (ValueError, TypeError):
            extra = {}

        return SessionConfig(
            name=row["name"],
            provider=Provider.normalize(row["provider"]),
            project_dir=row["project_dir"],
            model=row["model"],
            effort=EffortLevel.normalize(row["effort"]),
            mode=row["mode"],
            external_session_id=row["external_session_id"],
            status=SessionStatus(row["status"]),
            last_error=row["last_error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            extra=extra,
        )

    @staticmethod
    def _row_to_inbox(row: sqlite3.Row) -> InboxItem:
        return InboxItem(
            id=int(row["id"]),
            session_name=row["session_name"],
            provider=Provider.normalize(row["provider"]),
            project_dir=row["project_dir"],
            event_type=EventType(row["event_type"]),
            spoken_summary=row["spoken_summary"],
            raw_output=row["raw_output"],
            status=InboxStatus(row["status"]),
            model_used=row["model_used"],
            effort_used=row["effort_used"],
            created_at=row["created_at"],
            handled_at=row["handled_at"],
        )

    @staticmethod
    def _row_to_inflight(row: sqlite3.Row) -> InflightJob:
        return InflightJob(
            job_id=row["job_id"],
            session_name=row["session_name"],
            prompt=row["prompt"],
            worker_pid=int(row["worker_pid"]),
            started_at=row["started_at"],
            heartbeat_at=row["heartbeat_at"],
            partial_output=row["partial_output"] or "",
            status=row["status"],
        )

    # ------------------------------------------------------------------
    # Session Management
    # ------------------------------------------------------------------

    def upsert_session(self, config: SessionConfig) -> SessionConfig:
        provider = (
            config.provider
            if isinstance(config.provider, Provider)
            else Provider.normalize(str(config.provider))
        )
        effort = (
            config.effort
            if isinstance(config.effort, EffortLevel)
            else EffortLevel.normalize(str(config.effort))
        )
        status = (
            config.status
            if isinstance(config.status, SessionStatus)
            else SessionStatus(str(config.status))
        )
        norm_project_dir = os.path.expanduser(config.project_dir)
        norm_model = None if config.model == "" else config.model
        now = _utc_now()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing_row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (config.name,),
                ).fetchone()

                if existing_row is None:
                    created_at = config.created_at or now
                    updated_at = config.updated_at or now
                    extra_json = json.dumps(config.extra or {}, ensure_ascii=False)
                    conn.execute(
                        """
                        INSERT INTO sessions (
                            name, provider, project_dir, model, effort, mode,
                            external_session_id, status, last_error,
                            created_at, updated_at, extra_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            config.name,
                            provider.value,
                            norm_project_dir,
                            norm_model,
                            effort.value,
                            config.mode or "auto",
                            config.external_session_id,
                            status.value,
                            config.last_error,
                            created_at,
                            updated_at,
                            extra_json,
                        ),
                    )
                else:
                    existing = self._row_to_session(existing_row)
                    target_changed = (
                        provider != existing.provider
                        or norm_project_dir != existing.project_dir
                    )
                    if config.external_session_id is not None:
                        ext_id: Optional[str] = config.external_session_id
                    elif target_changed:
                        ext_id = None
                    else:
                        ext_id = existing.external_session_id

                    merged_extra = {**existing.extra, **(config.extra or {})}
                    if target_changed and "codex_trust" not in config.extra:
                        merged_extra.pop("codex_trust", None)
                    conn.execute(
                        """
                        UPDATE sessions
                        SET provider = ?,
                            project_dir = ?,
                            model = ?,
                            effort = ?,
                            mode = ?,
                            external_session_id = ?,
                            status = ?,
                            last_error = ?,
                            updated_at = ?,
                            extra_json = ?
                        WHERE name = ?
                        """,
                        (
                            provider.value,
                            norm_project_dir,
                            norm_model,
                            effort.value,
                            config.mode or existing.mode or "auto",
                            ext_id,
                            status.value,
                            config.last_error,
                            now,
                            json.dumps(merged_extra, ensure_ascii=False),
                            config.name,
                        ),
                    )

                row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (config.name,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_session(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def get_session(self, name: str) -> Optional[SessionConfig]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (name,),
                ).fetchone()
                return self._row_to_session(row) if row is not None else None
            finally:
                self._close_if_ephemeral(conn)

    def list_sessions(self) -> List[SessionConfig]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY name ASC"
                ).fetchall()
                return [self._row_to_session(r) for r in rows]
            finally:
                self._close_if_ephemeral(conn)

    def update_session_settings(
        self,
        name: str,
        *,
        model: Optional[str] = None,
        effort: Optional[Union[EffortLevel, str]] = None,
        mode: Optional[str] = None,
        provider: Optional[Union[Provider, str]] = None,
        project_dir: Optional[str] = None,
        reset_external_session: bool = False,
    ) -> SessionConfig:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (name,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    raise KeyError(f"Session '{name}' not found.")

                current = self._row_to_session(row)

                new_model = current.model
                if model is not None:
                    new_model = None if model == "" else model

                new_effort = current.effort
                if effort is not None:
                    new_effort = (
                        effort
                        if isinstance(effort, EffortLevel)
                        else EffortLevel.normalize(str(effort))
                    )

                new_mode = current.mode if mode is None else mode

                new_provider = current.provider
                if provider is not None:
                    new_provider = (
                        provider
                        if isinstance(provider, Provider)
                        else Provider.normalize(str(provider))
                    )

                new_project_dir = (
                    current.project_dir
                    if project_dir is None
                    else os.path.expanduser(project_dir)
                )

                new_ext_id = current.external_session_id
                if new_provider != current.provider or new_project_dir != current.project_dir:
                    current.extra.pop("codex_trust", None)
                    new_ext_id = None
                if reset_external_session:
                    new_ext_id = None

                now = _utc_now()
                conn.execute(
                    """
                    UPDATE sessions
                    SET provider = ?,
                        project_dir = ?,
                        model = ?,
                        effort = ?,
                        mode = ?,
                        external_session_id = ?,
                        extra_json = ?,
                        updated_at = ?
                    WHERE name = ?
                    """,
                    (
                        new_provider.value,
                        new_project_dir,
                        new_model,
                        new_effort.value,
                        new_mode,
                        new_ext_id,
                        json.dumps(current.extra, ensure_ascii=False),
                        now,
                        name,
                    ),
                )
                updated_row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (name,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_session(updated_row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def update_session_runtime(
        self,
        name: str,
        *,
        status: Optional[SessionStatus] = None,
        external_session_id: Optional[str] = None,
        last_error: Optional[str] = None,
        clear_error: bool = False,
    ) -> Optional[SessionConfig]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (name,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    return None

                current = self._row_to_session(row)

                new_status = current.status
                if status is not None:
                    new_status = (
                        status
                        if isinstance(status, SessionStatus)
                        else SessionStatus(str(status))
                    )

                new_ext_id = (
                    current.external_session_id
                    if external_session_id is None
                    else external_session_id
                )

                new_error = current.last_error
                if last_error is not None:
                    new_error = last_error
                elif clear_error:
                    new_error = None

                now = _utc_now()
                conn.execute(
                    """
                    UPDATE sessions
                    SET status = ?,
                        external_session_id = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE name = ?
                    """,
                    (
                        new_status.value,
                        new_ext_id,
                        new_error,
                        now,
                        name,
                    ),
                )
                updated_row = conn.execute(
                    "SELECT * FROM sessions WHERE name = ?",
                    (name,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_session(updated_row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def delete_session(self, name: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cursor = conn.execute("DELETE FROM sessions WHERE name = ?", (name,))
                conn.execute("COMMIT;")
                return cursor.rowcount > 0
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    # ------------------------------------------------------------------
    # Turn History
    # ------------------------------------------------------------------

    def record_turn(
        self,
        session_name: str,
        role: str,
        content: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> int:
        effort_val = effort.value if isinstance(effort, EffortLevel) else effort
        now = _utc_now()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cursor = conn.execute(
                    """
                    INSERT INTO turns (session_name, role, content, model, effort, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_name, role, content, model, effort_val, now),
                )
                turn_id = int(cursor.lastrowid)
                conn.execute("COMMIT;")
                return turn_id
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def get_turns(self, session_name: str, limit: int = 20) -> List[Dict[str, Any]]:
        if limit <= 0:
            return []

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, session_name, role, content, model, effort, created_at
                    FROM turns
                    WHERE session_name = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (session_name, limit),
                ).fetchall()
                turns = [dict(r) for r in reversed(rows)]
                return turns
            finally:
                self._close_if_ephemeral(conn)

    # ------------------------------------------------------------------
    # Strict FIFO Voice Inbox Queue
    # ------------------------------------------------------------------

    @staticmethod
    def _insert_inbox(
        conn: sqlite3.Connection, session_name: str, provider: Provider,
        project_dir: str, event: EventType, summary: str, output: str,
        model: Optional[str], effort: Optional[str], now: str,
    ) -> InboxItem:
        cursor = conn.execute(
            """INSERT INTO inbox_queue (
                session_name, provider, project_dir, event_type, spoken_summary,
                raw_output, status, model_used, effort_used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_name, provider.value, project_dir, event.value, summary, output,
             InboxStatus.PENDING.value, model, effort, now),
        )
        row = conn.execute("SELECT * FROM inbox_queue WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return StateStore._row_to_inbox(row)

    def complete_turn(
        self,
        session: SessionConfig,
        result: AdapterResult,
        *,
        job_id: Optional[str] = None,
    ) -> InboxItem:
        """Commit the reply, runtime state, inflight completion and durable FIFO ID together."""
        if result.requires_approval:
            event, status = EventType.APPROVAL_NEEDED, SessionStatus.WAITING_APPROVAL
        elif not result.ok:
            event, status = EventType.ERROR, SessionStatus.ERROR
        else:
            event, status = EventType.REPLY, SessionStatus.IDLE
        model = result.model_used or session.model
        effort = result.effort_used or session.effort.value
        summary = (result.spoken_summary or "").strip() or (
            "任务已完成。" if result.ok else f"执行失败：{result.error or '未知错误'}"
        )
        output = result.raw_text or result.error or summary
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _utc_now()
                conn.execute(
                    """INSERT INTO turns (session_name, role, content, model, effort, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (session.name, "assistant" if result.ok else "error", output, model, effort, now),
                )
                # Never attach an old provider's resume ID to a retargeted session.
                conn.execute(
                    """UPDATE sessions SET status=?, external_session_id=COALESCE(?, external_session_id),
                       last_error=?, updated_at=? WHERE name=? AND provider=? AND project_dir=?""",
                    (status.value, result.external_session_id, None if result.ok else result.error,
                     now, session.name, session.provider.value, session.project_dir),
                )
                item = self._insert_inbox(
                    conn, session.name, session.provider, session.project_dir,
                    event, summary, output, model, effort, now,
                )
                if job_id:
                    conn.execute(
                        """UPDATE inflight_jobs
                           SET status = ?, heartbeat_at = ?
                           WHERE job_id = ?""",
                        ("completed", now, job_id),
                    )
                conn.execute("COMMIT")
                return item
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                self._close_if_ephemeral(conn)

    def enqueue_inbox(
        self,
        session_name: str,
        provider: Union[Provider, str],
        project_dir: str,
        event_type: Union[EventType, str],
        spoken_summary: str,
        raw_output: str,
        model_used: Optional[str] = None,
        effort_used: Optional[str] = None,
    ) -> InboxItem:
        norm_provider = (
            provider
            if isinstance(provider, Provider)
            else Provider.normalize(str(provider))
        )
        norm_event = (
            event_type
            if isinstance(event_type, EventType)
            else EventType(str(event_type))
        )
        norm_effort = (
            effort_used.value
            if isinstance(effort_used, EffortLevel)
            else effort_used
        )
        norm_dir = os.path.expanduser(project_dir)
        now = _utc_now()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                item = self._insert_inbox(
                    conn, session_name, norm_provider, norm_dir, norm_event,
                    spoken_summary, raw_output, model_used, norm_effort, now,
                )
                conn.execute("COMMIT;")
                return item
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def get_current_reading(self) -> Optional[InboxItem]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM inbox_queue
                    WHERE status = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (InboxStatus.READING.value,),
                ).fetchone()
                return self._row_to_inbox(row) if row is not None else None
            finally:
                self._close_if_ephemeral(conn)

    def pop_next_inbox(self, mark_previous_handled: bool = True) -> Optional[InboxItem]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                now = _utc_now()
                if mark_previous_handled:
                    conn.execute(
                        """
                        UPDATE inbox_queue
                        SET status = ?, handled_at = ?
                        WHERE status = ?
                        """,
                        (
                            InboxStatus.HANDLED.value,
                            now,
                            InboxStatus.READING.value,
                        ),
                    )

                next_row = conn.execute(
                    """
                    SELECT * FROM inbox_queue
                    WHERE status = ?
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (InboxStatus.PENDING.value,),
                ).fetchone()

                if next_row is None:
                    conn.execute("COMMIT;")
                    return None

                item_id = int(next_row["id"])
                conn.execute(
                    "UPDATE inbox_queue SET status = ? WHERE id = ?",
                    (InboxStatus.READING.value, item_id),
                )
                updated_row = conn.execute(
                    "SELECT * FROM inbox_queue WHERE id = ?",
                    (item_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_inbox(updated_row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def skip_current_and_pop_next(self) -> Optional[InboxItem]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                now = _utc_now()
                conn.execute(
                    """
                    UPDATE inbox_queue
                    SET status = ?, handled_at = ?
                    WHERE status = ?
                    """,
                    (
                        InboxStatus.SKIPPED.value,
                        now,
                        InboxStatus.READING.value,
                    ),
                )

                next_row = conn.execute(
                    """
                    SELECT * FROM inbox_queue
                    WHERE status = ?
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (InboxStatus.PENDING.value,),
                ).fetchone()

                if next_row is None:
                    conn.execute("COMMIT;")
                    return None

                item_id = int(next_row["id"])
                conn.execute(
                    "UPDATE inbox_queue SET status = ? WHERE id = ?",
                    (InboxStatus.READING.value, item_id),
                )
                updated_row = conn.execute(
                    "SELECT * FROM inbox_queue WHERE id = ?",
                    (item_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_inbox(updated_row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def peek_pending_inbox(self, limit: int = 50) -> List[InboxItem]:
        if limit <= 0:
            return []

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM inbox_queue
                    WHERE status = ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (InboxStatus.PENDING.value, limit),
                ).fetchall()
                return [self._row_to_inbox(r) for r in rows]
            finally:
                self._close_if_ephemeral(conn)

    def get_inbox_item(self, item_id: int) -> Optional[InboxItem]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM inbox_queue WHERE id = ?",
                    (item_id,),
                ).fetchone()
                return self._row_to_inbox(row) if row is not None else None
            finally:
                self._close_if_ephemeral(conn)

    def pending_count(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM inbox_queue WHERE status = ?",
                    (InboxStatus.PENDING.value,),
                ).fetchone()
                return int(row["cnt"]) if row is not None else 0
            finally:
                self._close_if_ephemeral(conn)

    def mark_inbox_status(
        self, item_id: int, status: InboxStatus
    ) -> Optional[InboxItem]:
        norm_status = (
            status
            if isinstance(status, InboxStatus)
            else InboxStatus(str(status))
        )
        handled_at: Optional[str] = (
            _utc_now()
            if norm_status in (InboxStatus.HANDLED, InboxStatus.SKIPPED)
            else None
        )

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cursor = conn.execute(
                    """
                    UPDATE inbox_queue
                    SET status = ?, handled_at = ?
                    WHERE id = ?
                    """,
                    (norm_status.value, handled_at, item_id),
                )
                if cursor.rowcount == 0:
                    conn.execute("ROLLBACK;")
                    return None
                row = conn.execute(
                    "SELECT * FROM inbox_queue WHERE id = ?",
                    (item_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_inbox(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def clear_handled_inbox(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cursor = conn.execute(
                    "DELETE FROM inbox_queue WHERE status IN (?, ?)",
                    (InboxStatus.HANDLED.value, InboxStatus.SKIPPED.value),
                )
                deleted = int(cursor.rowcount)
                conn.execute("COMMIT;")
                return deleted
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    # ------------------------------------------------------------------
    # Durable Inflight Jobs & Crash Recovery
    # ------------------------------------------------------------------

    def create_inflight_job(
        self,
        session_name: str,
        prompt: str,
        *,
        worker_pid: Optional[int] = None,
        job_id: Optional[str] = None,
        partial_output: str = "",
        status: str = "running",
    ) -> InflightJob:
        """Atomically persist an in-flight job record before starting execution."""
        jid = job_id or uuid.uuid4().hex
        pid = int(worker_pid) if worker_pid is not None else os.getpid()
        now = _utc_now()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT INTO inflight_jobs (
                        job_id, session_name, prompt, worker_pid,
                        started_at, heartbeat_at, partial_output, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (jid, session_name, prompt, pid, now, now, partial_output or "", status),
                )
                row = conn.execute(
                    "SELECT * FROM inflight_jobs WHERE job_id = ?",
                    (jid,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_inflight(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def update_inflight_heartbeat(
        self,
        job_id: str,
        *,
        partial_output: Optional[str] = None,
        worker_pid: Optional[int] = None,
        max_partial_chars: int = 200_000,
    ) -> Optional[InflightJob]:
        """Refresh heartbeat_at and optionally persist latest streaming partial_output."""
        now = _utc_now()
        trimmed: Optional[str] = None
        if partial_output is not None:
            trimmed = (
                partial_output[-max_partial_chars:]
                if len(partial_output) > max_partial_chars
                else partial_output
            )

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM inflight_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    return None

                new_partial = row["partial_output"] if trimmed is None else trimmed
                new_pid = int(row["worker_pid"]) if worker_pid is None else int(worker_pid)
                conn.execute(
                    """
                    UPDATE inflight_jobs
                    SET heartbeat_at = ?, partial_output = ?, worker_pid = ?
                    WHERE job_id = ?
                    """,
                    (now, new_partial, new_pid, job_id),
                )
                updated = conn.execute(
                    "SELECT * FROM inflight_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_inflight(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def finish_inflight_job(self, job_id: str, status: str = "completed") -> bool:
        """Mark an inflight job as finished (completed/failed/recovered)."""
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cursor = conn.execute(
                    """
                    UPDATE inflight_jobs
                    SET status = ?, heartbeat_at = ?
                    WHERE job_id = ?
                    """,
                    (status, now, job_id),
                )
                conn.execute("COMMIT;")
                return cursor.rowcount > 0
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def get_inflight_job(self, job_id: str) -> Optional[InflightJob]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM inflight_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                return self._row_to_inflight(row) if row is not None else None
            finally:
                self._close_if_ephemeral(conn)

    def list_inflight_jobs(
        self,
        *,
        session_name: Optional[str] = None,
        active_only: bool = True,
    ) -> List[InflightJob]:
        with self._lock:
            conn = self._connect()
            try:
                clauses: List[str] = []
                params: List[Any] = []
                if active_only:
                    clauses.append("status = ?")
                    params.append("running")
                if session_name:
                    clauses.append("LOWER(session_name) = LOWER(?)")
                    params.append(session_name.strip())
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"SELECT * FROM inflight_jobs {where} ORDER BY started_at ASC",
                    tuple(params),
                ).fetchall()
                return [self._row_to_inflight(r) for r in rows]
            finally:
                self._close_if_ephemeral(conn)

    def recover_dead_inflight_jobs(
        self,
        pid_checker: Optional[Callable[[int], bool]] = None,
    ) -> List[InboxItem]:
        """Scan running inflight jobs and enqueue recovery alerts for dead worker PIDs."""
        checker = pid_checker or is_pid_alive
        running_jobs = self.list_inflight_jobs(active_only=True)
        recovered_items: List[InboxItem] = []

        for job in running_jobs:
            if checker(job.worker_pid):
                continue

            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    row = conn.execute(
                        "SELECT * FROM inflight_jobs WHERE job_id = ? AND status = 'running'",
                        (job.job_id,),
                    ).fetchone()
                    if row is None:
                        conn.execute("COMMIT;")
                        continue

                    latest = self._row_to_inflight(row)
                    now = _utc_now()
                    cursor = conn.execute(
                        """
                        UPDATE inflight_jobs
                        SET status = 'recovered', heartbeat_at = ?
                        WHERE job_id = ? AND status = 'running'
                        """,
                        (now, latest.job_id),
                    )
                    if cursor.rowcount == 0:
                        conn.execute("COMMIT;")
                        continue

                    sess_row = conn.execute(
                        "SELECT * FROM sessions WHERE name = ?",
                        (latest.session_name,),
                    ).fetchone()
                    if sess_row is not None:
                        sess = self._row_to_session(sess_row)
                        provider = sess.provider
                        project_dir = sess.project_dir
                        model_used = sess.model
                        effort_used: Optional[str] = sess.effort.value
                    else:
                        provider = Provider.MOCK
                        project_dir = ""
                        model_used = None
                        effort_used = None

                    partial = (latest.partial_output or "").strip()
                    err_notice = (
                        f"任务工作进程 (PID {latest.worker_pid}) 意外终止，已自动恢复未入队消息。"
                    )
                    if partial:
                        snippet = partial[-160:].replace("\n", " ").strip()
                        spoken_summary = (
                            f"{latest.session_name} 的任务被异常中断（worker PID {latest.worker_pid} 已退出），"
                            f"已保留部分输出：{snippet}"
                        )
                        raw_output = (
                            f"[中断恢复 | job_id={latest.job_id} | worker_pid={latest.worker_pid}]\n"
                            f"原指令：{latest.prompt}\n"
                            f"开始时间：{latest.started_at} | 最后心跳：{latest.heartbeat_at}\n"
                            f"状态：{err_notice}\n\n"
                            f"--- 中断前保留的部分输出 ---\n{partial}"
                        )
                    else:
                        spoken_summary = (
                            f"{latest.session_name} 的任务被异常中断（worker PID {latest.worker_pid} 已退出），"
                            "中断前尚未产出流式输出。"
                        )
                        raw_output = (
                            f"[中断恢复 | job_id={latest.job_id} | worker_pid={latest.worker_pid}]\n"
                            f"原指令：{latest.prompt}\n"
                            f"开始时间：{latest.started_at} | 最后心跳：{latest.heartbeat_at}\n"
                            f"状态：{err_notice}\n\n"
                            "（中断前未捕获到流式输出。）"
                        )

                    conn.execute(
                        """
                        INSERT INTO turns (session_name, role, content, model, effort, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (latest.session_name, "error", raw_output, model_used, effort_used, now),
                    )
                    conn.execute(
                        """
                        UPDATE sessions
                        SET status = ?, last_error = ?, updated_at = ?
                        WHERE name = ? AND status = ?
                        """,
                        (
                            SessionStatus.ERROR.value,
                            err_notice,
                            now,
                            latest.session_name,
                            SessionStatus.RUNNING.value,
                        ),
                    )
                    item = self._insert_inbox(
                        conn,
                        latest.session_name,
                        provider,
                        project_dir,
                        EventType.ERROR,
                        spoken_summary,
                        raw_output,
                        model_used,
                        effort_used,
                        now,
                    )
                    conn.execute("COMMIT;")
                    recovered_items.append(item)
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
                finally:
                    self._close_if_ephemeral(conn)

        return recovered_items

    # ------------------------------------------------------------------
    # Unresolved Tasks Audit Ledger (Zero-Dropped-Instructions)
    # ------------------------------------------------------------------

    def list_unresolved_tasks(
        self,
        *,
        session_name: Optional[str] = None,
        auto_recover: bool = True,
    ) -> List[UnresolvedTask]:
        """Return all sessions whose last dispatch ended in error or crash recovery without closure."""
        if auto_recover:
            self.recover_dead_inflight_jobs()

        filter_low = session_name.strip().lower() if session_name else None
        unresolved: List[UnresolvedTask] = []

        with self._lock:
            conn = self._connect()
            try:
                sess_rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY name ASC"
                ).fetchall()
                sessions_by_low: Dict[str, SessionConfig] = {}
                candidate_names: List[str] = []
                seen_low: set[str] = set()

                for r in sess_rows:
                    sc = self._row_to_session(r)
                    low = sc.name.lower()
                    sessions_by_low[low] = sc
                    if filter_low is None or low == filter_low:
                        candidate_names.append(sc.name)
                        seen_low.add(low)

                rec_rows = conn.execute(
                    "SELECT DISTINCT session_name FROM inflight_jobs WHERE status = 'recovered'"
                ).fetchall()
                for r in rec_rows:
                    sname = r["session_name"]
                    low = sname.lower()
                    if low not in seen_low and (filter_low is None or low == filter_low):
                        candidate_names.append(sname)
                        seen_low.add(low)

                for sname in candidate_names:
                    low = sname.lower()
                    sess = sessions_by_low.get(low)

                    # Skip sessions actively executing a live retry right now.
                    active_job = conn.execute(
                        """
                        SELECT * FROM inflight_jobs
                        WHERE LOWER(session_name) = ? AND status = 'running'
                        ORDER BY started_at DESC, rowid DESC
                        LIMIT 1
                        """,
                        (low,),
                    ).fetchone()
                    if active_job is not None and (sess is None or sess.status == SessionStatus.RUNNING):
                        continue

                    res_row = conn.execute(
                        """
                        SELECT * FROM task_resolutions
                        WHERE LOWER(session_name) = ?
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (low,),
                    ).fetchone()
                    resolved_at = str(res_row["resolved_at"]) if res_row is not None else ""
                    resolved_turn_id = int(res_row["last_error_turn_id"]) if res_row is not None else 0
                    resolved_job_id = res_row["last_recovered_job_id"] if res_row is not None else None

                    latest_non_user = conn.execute(
                        """
                        SELECT id, role, content, created_at FROM turns
                        WHERE LOWER(session_name) = ? AND role IN ('assistant', 'error')
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (low,),
                    ).fetchone()

                    latest_user = conn.execute(
                        """
                        SELECT id, content, created_at FROM turns
                        WHERE LOWER(session_name) = ? AND role = 'user'
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (low,),
                    ).fetchone()

                    latest_recovered_row = conn.execute(
                        """
                        SELECT * FROM inflight_jobs
                        WHERE LOWER(session_name) = ? AND status = 'recovered'
                        ORDER BY heartbeat_at DESC, rowid DESC
                        LIMIT 1
                        """,
                        (low,),
                    ).fetchone()
                    latest_recovered = (
                        self._row_to_inflight(latest_recovered_row)
                        if latest_recovered_row is not None
                        else None
                    )

                    latest_completed_row = conn.execute(
                        """
                        SELECT * FROM inflight_jobs
                        WHERE LOWER(session_name) = ? AND status = 'completed'
                        ORDER BY heartbeat_at DESC, rowid DESC
                        LIMIT 1
                        """,
                        (low,),
                    ).fetchone()
                    latest_completed = (
                        self._row_to_inflight(latest_completed_row)
                        if latest_completed_row is not None
                        else None
                    )

                    # Condition 1: crash-recovered job not followed by a completed job,
                    # successful assistant turn, or explicit resolution.
                    is_crash_unresolved = False
                    if latest_recovered is not None:
                        completed_after = (
                            latest_completed is not None
                            and latest_completed.heartbeat_at > latest_recovered.heartbeat_at
                        )
                        assistant_after = (
                            latest_non_user is not None
                            and latest_non_user["role"] == "assistant"
                            and str(latest_non_user["created_at"]) > latest_recovered.heartbeat_at
                        )
                        resolved_after = bool(resolved_at) and (
                            resolved_job_id == latest_recovered.job_id
                            or resolved_at >= latest_recovered.heartbeat_at
                        )
                        if not completed_after and not assistant_after and not resolved_after:
                            is_crash_unresolved = True

                    # Condition 2: latest non-user turn is an unresolved error turn.
                    is_error_turn_unresolved = (
                        latest_non_user is not None
                        and latest_non_user["role"] == "error"
                        and int(latest_non_user["id"]) > resolved_turn_id
                    )

                    # Condition 3: session runtime status is explicitly ERROR.
                    is_status_error = sess is not None and sess.status == SessionStatus.ERROR

                    if not (is_crash_unresolved or is_error_turn_unresolved or is_status_error):
                        continue

                    if is_crash_unresolved:
                        reason = "crash_recovered"
                    elif is_error_turn_unresolved:
                        reason = "last_dispatch_error"
                    else:
                        reason = "session_error_status"

                    last_prompt: Optional[str] = None
                    if is_crash_unresolved and latest_recovered and latest_recovered.prompt:
                        last_prompt = latest_recovered.prompt
                    elif latest_user is not None:
                        last_prompt = str(latest_user["content"])

                    last_error: Optional[str] = None
                    if sess is not None and sess.last_error:
                        last_error = sess.last_error
                    elif latest_non_user is not None and latest_non_user["role"] == "error":
                        last_error = str(latest_non_user["content"])[:400]
                    elif is_crash_unresolved:
                        last_error = "工作进程异常中断，尚未重新执行完成。"

                    if is_crash_unresolved and latest_recovered is not None:
                        failed_at = latest_recovered.heartbeat_at
                    elif latest_non_user is not None and latest_non_user["role"] == "error":
                        failed_at = str(latest_non_user["created_at"])
                    elif sess is not None:
                        failed_at = sess.updated_at
                    else:
                        failed_at = ""

                    partial_preview = ""
                    if is_crash_unresolved and latest_recovered and latest_recovered.partial_output:
                        partial_preview = latest_recovered.partial_output.strip()[-300:]

                    unresolved.append(
                        UnresolvedTask(
                            session_name=sess.name if sess is not None else sname,
                            provider=sess.provider.value if sess is not None else Provider.MOCK.value,
                            project_dir=sess.project_dir if sess is not None else "",
                            reason=reason,
                            session_status=sess.status.value if sess is not None else SessionStatus.ERROR.value,
                            last_prompt=last_prompt,
                            last_error=last_error,
                            failed_at=failed_at,
                            recovered_job_id=latest_recovered.job_id if is_crash_unresolved and latest_recovered else None,
                            partial_output_preview=partial_preview,
                            suggested_action=(
                                f"请核查并重试（voxtower send {sname} ...），"
                                f"或向用户确认放弃后执行 voxtower resolve {sname}"
                            ),
                        )
                    )

                unresolved.sort(key=lambda item: (item.failed_at, item.session_name))
                return unresolved
            finally:
                self._close_if_ephemeral(conn)

    def resolve_unresolved_task(
        self,
        session_name: str,
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Explicitly mark a session's unresolved error/recovered incident as closed."""
        target = session_name.strip()
        if not target:
            raise ValueError("Session name cannot be empty.")
        target_low = target.lower()
        clean_reason = (reason or "manually resolved").strip() or "manually resolved"

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                sess_row = conn.execute(
                    "SELECT * FROM sessions WHERE LOWER(name) = ?",
                    (target_low,),
                ).fetchone()
                rec_row = conn.execute(
                    """
                    SELECT job_id, session_name FROM inflight_jobs
                    WHERE LOWER(session_name) = ? AND status = 'recovered'
                    ORDER BY heartbeat_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (target_low,),
                ).fetchone()
                err_turn_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(id), 0) AS max_id FROM turns
                    WHERE LOWER(session_name) = ? AND role = 'error'
                    """,
                    (target_low,),
                ).fetchone()

                if sess_row is None and rec_row is None and int(err_turn_row["max_id"]) == 0:
                    conn.execute("ROLLBACK;")
                    raise KeyError(f"Session '{session_name}' not found.")

                canonical_name = (
                    str(sess_row["name"])
                    if sess_row is not None
                    else (str(rec_row["session_name"]) if rec_row is not None else target)
                )
                now = _utc_now()
                last_error_turn_id = int(err_turn_row["max_id"]) if err_turn_row is not None else 0
                last_recovered_job_id = str(rec_row["job_id"]) if rec_row is not None else None

                conn.execute(
                    """
                    INSERT INTO task_resolutions (
                        session_name, resolved_at, reason,
                        last_error_turn_id, last_recovered_job_id
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_name,
                        now,
                        clean_reason,
                        last_error_turn_id,
                        last_recovered_job_id,
                    ),
                )

                cleared_error = False
                if sess_row is not None and sess_row["status"] == SessionStatus.ERROR.value:
                    conn.execute(
                        """
                        UPDATE sessions
                        SET status = ?, last_error = NULL, updated_at = ?
                        WHERE name = ?
                        """,
                        (SessionStatus.IDLE.value, now, canonical_name),
                    )
                    cleared_error = True

                conn.execute("COMMIT;")
                return {
                    "session_name": canonical_name,
                    "resolved_at": now,
                    "reason": clean_reason,
                    "cleared_error_status": cleared_error,
                    "last_error_turn_id": last_error_turn_id,
                    "last_recovered_job_id": last_recovered_job_id,
                }
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._close_if_ephemeral(conn)

    def resolve_all_unresolved_tasks(
        self,
        *,
        reason: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Explicitly resolve all currently unresolved tasks."""
        tasks = self.list_unresolved_tasks(auto_recover=True)
        resolved: List[Dict[str, Any]] = []
        for task in tasks:
            resolved.append(
                self.resolve_unresolved_task(task.session_name, reason=reason)
            )
        return resolved
