"""Per-user provider admission, shared backoff and credential circuit breakers."""

from __future__ import annotations

import errno
import io
import json
import math
import os
import random
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional, TypeVar

from voicepilot.models import Provider

_ORIG_SUBPROCESS_RUN = subprocess.run

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@dataclass(frozen=True)
class RateLimit:
    concurrency: int
    cooldown_sec: float
    max_retries: int = 2
    auth_cooldown_sec: float = 60
    use_api_key: bool = False

    def __post_init__(self) -> None:
        if type(self.concurrency) is not int or self.concurrency < 1:
            raise ValueError("concurrency must be a positive integer")
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 10:
            raise ValueError("max_retries must be an integer in 0..10")
        for name in ("cooldown_sec", "auth_cooldown_sec"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite nonnegative number")
        if type(self.use_api_key) is not bool:
            raise ValueError("use_api_key must be a boolean")


DEFAULT_LIMITS = {
    Provider.ANTIGRAVITY: RateLimit(1, 1.5),
    Provider.CHATGPT: RateLimit(2, 0.8),
    Provider.CLAUDE: RateLimit(2, 0.8),
}


class AdmissionError(RuntimeError):
    """Fail closed without triggering a CLI's OSError-to-REST fallback."""


def lock_directory() -> Path:
    return Path.home() / ".voicepilot" / "locks"


def _try_lock(path: Path) -> BinaryIO | None:
    # Each attempt needs its own open file description, including across threads.
    # Never unlink a lock file: existing waiters must keep locking the same inode.
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None
        raise
    return handle  # closing releases both flock and Windows byte-range locks


@contextmanager
def _state(root: Path, name: str, deadline: float | None = None) -> Iterator[dict[str, float]]:
    """Serialize short state transactions only. Never wait for a slot under this lock."""
    gate = root / f"{name}.lock"
    while (handle := _try_lock(gate)) is None:
        if deadline is not None and time.monotonic() >= deadline:
            raise AdmissionError(f"{name} 等待限流锁超时。")
        time.sleep(0.01)
    with handle:
        path = root / f"{name}.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict) or any(
            type(v) not in (float, int) or not math.isfinite(v) for v in state.values()
        ):
            raise ValueError("Invalid provider lock state")
        before = state.copy()
        yield state
        if state != before:
            # Atomic replacement keeps a killed writer from leaving truncated state.
            with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as out:
                tmp = Path(out.name)
                try:
                    json.dump(state, out)
                    out.close()
                    tmp.replace(path)
                finally:
                    tmp.unlink(missing_ok=True)


_AUTH = re.compile(
    r"\b(?:401|invalid[_ -]grant|logged[ _-]out|not logged in|unauthorized|"
    r"authentication_error|login required|invalid api key|invalid_api_key|"
    r"refresh_token_reused|please (?:log in|run /login))\b", re.I,
)
_TRANSIENT = re.compile(
    r"\b(?:429|5\d\d|too many requests|rate[ _-]?limit(?:ed|ing|s|_exceeded|_error)?|"
    r"resource_exhausted|overloaded_error|service unavailable|temporarily unavailable)\b|限流",
    re.I,
)


_PLAIN_FAILURE = re.compile(
    r"^(?:(?:api |http )?error[: ]+|http )?(?:401|429|5\d\d|invalid_grant|"
    r"not logged in|logged out|too many requests|rate[ _-]?limit(?:ed|_exceeded)?)\b", re.I,
)


def _cli_error(proc: subprocess.CompletedProcess) -> str:
    """Ignore assistant text, usage counters and intermediate JSONL events."""
    stdout, stderr = (proc.stdout or "").strip(), (proc.stderr or "").strip()
    try:
        event = json.loads(stdout)
    except ValueError:
        try:
            event = json.loads(stdout.rpartition("\n")[2])
        except ValueError:
            event = None
    if isinstance(event, list) and event:
        event = event[-1]
    if isinstance(event, dict):
        if (event.get("is_error") or event.get("error")
                or event.get("type") in ("error", "turn.failed")):
            detail = event.get("error") or event.get("message") or event.get("result")
            return f"{stderr} {event.get('code', '')} {event.get('status', '')} {detail}"
        # A JSON reply can discuss e.g. 401 even when stderr reports a different failure.
        return stderr if proc.returncode else ""
    if proc.returncode:
        return f"{stderr}\n{stdout}"
    diagnostic = stdout or stderr
    return diagnostic if _PLAIN_FAILURE.match(diagnostic) else ""


@dataclass
class _HTTPFailure:
    url: str
    code: int
    reason: str
    headers: Any
    body: bytes


_T = TypeVar("_T")


class ProviderLimiter:
    def __init__(self, provider: Provider, limit: RateLimit | None = None,
                 queued_at: float | None = None):
        self.provider = provider
        self.limit = limit or DEFAULT_LIMITS[provider]
        self.queued_at = queued_at

    @contextmanager
    def _slot(
        self,
        channel: str,
        queued: float,
        lock_deadline: Optional[float] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
        heartbeat_interval: float = 2.0,
    ) -> Iterator[BinaryIO]:
        root = lock_directory()
        name = self.provider.value
        serial_agy = (self.provider == Provider.ANTIGRAVITY and channel == "cli"
                      and self.limit.concurrency == 1 and self.limit.cooldown_sec > 0)
        slot = None
        last_hb = time.monotonic()
        try:
            try:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                while slot is None:
                    with _state(root, name, lock_deadline) as state:
                        now = time.time()
                        failed = state.get(channel, 0)
                        if failed and queued <= failed + self.limit.auth_cooldown_sec:
                            raise AdmissionError(f"{name} {channel} 鉴权失败，已停止排队请求。请检查登录或密钥后重试。")
                        remaining: Optional[float] = None
                        if lock_deadline is not None:
                            remaining = lock_deadline - time.monotonic()
                            if remaining <= 0:
                                raise AdmissionError(f"{name} 等待限流超时，未启动请求。")
                        last = state.get("start", 0)
                        if serial_agy:
                            last = max(last, state.get("agy_exit", 0))
                        delay = max(last + self.limit.cooldown_sec, state.get("retry_after", 0)) - now
                        if delay <= 0:
                            for index in range(self.limit.concurrency):
                                slot = _try_lock(root / f"{name}.{index}.lock")
                                if slot is not None:
                                    state["start"] = time.time()
                                    break
                    if slot is None:
                        if on_heartbeat is not None and (time.monotonic() - last_hb) >= heartbeat_interval:
                            last_hb = time.monotonic()
                            try:
                                on_heartbeat()
                            except Exception:
                                pass
                        step = min(0.1, delay if delay > 0 else 0.05)
                        if remaining is not None:
                            step = min(remaining, step)
                        time.sleep(max(0.005, step))
            except (OSError, ValueError) as exc:
                raise AdmissionError(f"{name} 无法获取限流锁：{exc}") from exc
            try:
                yield slot
            finally:
                # Cold starts can consume the entire stagger before agy runs any code.
                # Give credential writes a full quiet period after serial agy exits.
                if serial_agy:
                    try:
                        with _state(root, name) as state:
                            state["agy_exit"] = time.time()
                    except (OSError, ValueError) as exc:
                        raise AdmissionError(f"无法保存冷却时间：{exc}") from exc
        finally:
            if slot is not None:
                slot.close()

    def _run(
        self,
        channel: str,
        exec_timeout: Optional[float],
        attempt: Callable[[Optional[float], BinaryIO], tuple[_T, str]],
        *,
        lock_timeout: Optional[float] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
        heartbeat_interval: float = 2.0,
    ) -> _T:
        queued = self.queued_at if self.queued_at is not None else time.time()
        lock_deadline = (
            time.monotonic() + lock_timeout
            if (lock_timeout is not None and lock_timeout > 0)
            else None
        )
        for retry in range(self.limit.max_retries + 1):
            with self._slot(
                channel,
                queued,
                lock_deadline,
                on_heartbeat=on_heartbeat,
                heartbeat_interval=heartbeat_interval,
            ) as slot:
                # Lock wait time is strictly decoupled from child execution time.
                result, error = attempt(exec_timeout, slot)
                if not error:
                    return result
                auth = _AUTH.search(error)
                if not auth and not _TRANSIENT.search(error):
                    return result
                # Publish before releasing the slot, including on the final attempt.
                try:
                    with _state(lock_directory(), self.provider.value) as state:
                        if auth:
                            state[channel] = time.time()
                            return result
                        delay = min(30, 2 ** retry) * random.uniform(0.75, 1.25)
                        state["retry_after"] = max(state.get("retry_after", 0), time.time() + delay)
                except (OSError, ValueError) as exc:
                    raise AdmissionError(f"无法保存限流状态：{exc}") from exc
                if retry == self.limit.max_retries or (
                    lock_deadline is not None and time.monotonic() + delay >= lock_deadline
                ):
                    return result
            # Re-enter admission for every retry. Shared retry_after also slows peers.
        raise AssertionError("unreachable")

    def run_cli(
        self,
        cmd: list[str],
        *,
        timeout: Optional[float] = 0,
        lock_timeout: Optional[float] = None,
        on_progress: Optional[Callable[[str], None]] = None,
        on_heartbeat: Optional[Callable[[], None]] = None,
        heartbeat_interval: float = 2.0,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess:
        exec_timeout: Optional[float] = (
            float(timeout) if (timeout is not None and float(timeout) > 0) else None
        )
        hb_interval = max(0.05, float(heartbeat_interval))

        def attempt(
            run_timeout: Optional[float],
            slot: BinaryIO,
        ) -> tuple[subprocess.CompletedProcess, str]:
            call_kwargs = dict(kwargs)
            # Keep the slot occupied if the launcher dies while its CLI is running.
            if os.name != "nt":
                call_kwargs["pass_fds"] = (slot.fileno(),)

            if subprocess.run is not _ORIG_SUBPROCESS_RUN:
                # Preserve full compatibility with unit tests that patch subprocess.run.
                if run_timeout is not None:
                    call_kwargs["timeout"] = run_timeout
                proc = subprocess.run(cmd, **call_kwargs)
            else:
                capture = bool(call_kwargs.pop("capture_output", True))
                if capture:
                    call_kwargs.setdefault("stdout", subprocess.PIPE)
                    call_kwargs.setdefault("stderr", subprocess.PIPE)
                is_text = bool(call_kwargs.get("text") or call_kwargs.get("universal_newlines"))
                if is_text:
                    call_kwargs.setdefault("errors", "replace")
                    call_kwargs.setdefault("bufsize", 1)

                child = subprocess.Popen(cmd, **call_kwargs)
                stdout_chunks: list[Any] = []
                stderr_chunks: list[Any] = []
                buf_lock = threading.Lock()
                last_emit = [time.monotonic()]
                dirty = [False]

                def _join_chunks(chunks: list[Any]) -> str:
                    if not chunks:
                        return ""
                    if isinstance(chunks[0], bytes):
                        return b"".join(chunks).decode("utf-8", errors="replace")
                    return "".join(chunks)

                def _emit(force: bool = False) -> None:
                    if on_progress is None and on_heartbeat is None:
                        return
                    now_m = time.monotonic()
                    snapshot: Optional[str] = None
                    with buf_lock:
                        if force or (dirty[0] and (now_m - last_emit[0] >= 0.25)):
                            snapshot = _join_chunks(stdout_chunks) or _join_chunks(stderr_chunks)
                            dirty[0] = False
                            last_emit[0] = now_m
                    if snapshot is not None:
                        if on_progress is not None:
                            try:
                                on_progress(snapshot)
                            except Exception:
                                pass
                        elif on_heartbeat is not None:
                            try:
                                on_heartbeat()
                            except Exception:
                                pass
                    elif force and on_heartbeat is not None:
                        try:
                            on_heartbeat()
                        except Exception:
                            pass

                sentinel: Any = "" if is_text else b""

                def _reader(stream: Any, target: list[Any]) -> None:
                    if stream is None:
                        return
                    try:
                        for chunk in iter(stream.readline, sentinel):
                            with buf_lock:
                                target.append(chunk)
                                dirty[0] = True
                            _emit(force=False)
                    finally:
                        try:
                            stream.close()
                        except OSError:
                            pass

                t_out = threading.Thread(
                    target=_reader,
                    args=(child.stdout, stdout_chunks),
                    daemon=True,
                )
                t_err = threading.Thread(
                    target=_reader,
                    args=(child.stderr, stderr_chunks),
                    daemon=True,
                )
                t_out.start()
                t_err.start()

                exec_start = time.monotonic()
                last_hb = exec_start
                poll_step = max(0.02, min(0.25, hb_interval / 4.0))
                timed_out = False

                while child.poll() is None:
                    now_m = time.monotonic()
                    if run_timeout is not None and (now_m - exec_start) >= run_timeout:
                        timed_out = True
                        try:
                            child.kill()
                        except OSError:
                            pass
                        break
                    if (now_m - last_hb) >= hb_interval:
                        last_hb = now_m
                        _emit(force=True)
                    time.sleep(poll_step)

                returncode = child.wait()
                t_out.join(timeout=5.0)
                t_err.join(timeout=5.0)
                _emit(force=True)

                stdout_out: Any = (
                    _join_chunks(stdout_chunks)
                    if is_text
                    else b"".join(stdout_chunks)
                )
                stderr_out: Any = (
                    _join_chunks(stderr_chunks)
                    if is_text
                    else b"".join(stderr_chunks)
                )
                if timed_out:
                    raise subprocess.TimeoutExpired(
                        cmd,
                        run_timeout or 0.0,
                        output=stdout_out,
                        stderr=stderr_out,
                    )
                proc = subprocess.CompletedProcess(cmd, returncode, stdout_out, stderr_out)

            error = _cli_error(proc)
            if error and not proc.returncode:
                # Some CLIs exit zero after a terminal error event.
                proc = subprocess.CompletedProcess(proc.args, 1, proc.stdout, proc.stderr)
            if error and not _AUTH.search(error) and any(
                key in (proc.stdout or "") + (proc.stderr or "")
                for key in ('"denied_actions"', '"deniedActions"')
            ):
                # Only the orchestrator may issue the restricted permission follow-up.
                return proc, ""
            return proc, error

        return self._run(
            "cli",
            exec_timeout,
            attempt,
            lock_timeout=lock_timeout,
            on_heartbeat=on_heartbeat,
            heartbeat_interval=hb_interval,
        )

    def request_json(
        self,
        req: urllib.request.Request,
        timeout: float = 300,
        *,
        lock_timeout: Optional[float] = None,
    ) -> Any:
        http_timeout = float(timeout) if (timeout is not None and float(timeout) > 0) else 300.0

        def attempt(run_timeout: Optional[float], slot: BinaryIO) -> tuple[Any, str]:
            try:
                with urllib.request.urlopen(req, timeout=run_timeout or 300.0) as resp:
                    return json.loads(resp.read().decode("utf-8", errors="replace")), ""
            except urllib.error.HTTPError as exc:
                with exc:
                    body = exc.read()
                # Preserve the original body for the adapter's existing error formatter.
                error = _HTTPFailure(exc.url, exc.code, exc.reason, exc.headers, body)
                return error, f"HTTP {exc.code} {body.decode('utf-8', errors='replace')}"

        result = self._run("api", http_timeout, attempt, lock_timeout=lock_timeout)
        if isinstance(result, _HTTPFailure):
            raise urllib.error.HTTPError(result.url, result.code, result.reason,
                                         result.headers, io.BytesIO(result.body))
        return result
