"""Durability, crash recovery, decoupled lock/execution, Popen streaming, and CLI tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from voicepilot import cli
from voicepilot.config import VoicePilotSettings
from voicepilot.models import AdapterResult, EventType, Provider, SessionStatus
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.ratelimit import ProviderLimiter, RateLimit, _try_lock
from voicepilot.store import StateStore, is_pid_alive
from voicepilot.voice import VoiceEngine


class DurabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        env_patch = patch.dict(os.environ, HOME=self.tmpdir.name, USERPROFILE=self.tmpdir.name)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        locks_patch = patch("voicepilot.ratelimit.lock_directory", return_value=self.root / "locks")
        locks_patch.start()
        self.addCleanup(locks_patch.stop)

        self.db_path = self.root / "state.db"
        self.proj_dir = self.root / "proj"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.store = StateStore(db_path=self.db_path)

    def _make_orchestrator(self, store: StateStore | None = None) -> VoicePilotOrchestrator:
        st = store or self.store
        settings = VoicePilotSettings(auto_speak=False, db_path=str(self.db_path))
        voice = VoiceEngine(dry_run=True)
        orch = VoicePilotOrchestrator(store=st, settings=settings, voice=voice)
        self.addCleanup(orch.shutdown)
        return orch

    def test_inflight_table_atomic_lifecycle_and_complete_turn(self) -> None:
        orch = self._make_orchestrator()
        sess = orch.register_session("paper", "mock", str(self.proj_dir), model="neon", effort="high")

        job = self.store.create_inflight_job(
            session_name=sess.name,
            prompt="summarize experiment logs",
            worker_pid=os.getpid(),
        )
        self.assertEqual(job.status, "running")
        self.assertEqual(job.worker_pid, os.getpid())
        self.assertEqual(job.partial_output, "")

        time.sleep(0.01)
        updated = self.store.update_inflight_heartbeat(
            job.job_id,
            partial_output="step 1: loading metrics\nstep 2: aggregating",
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertGreaterEqual(updated.heartbeat_at, job.heartbeat_at)
        self.assertIn("step 2: aggregating", updated.partial_output)

        res = AdapterResult(
            ok=True,
            raw_text="final summary report",
            spoken_summary="实验日志已总结完成。",
            model_used="neon",
            effort_used="high",
        )
        item = self.store.complete_turn(sess, res, job_id=job.job_id)
        self.assertEqual(item.session_name, "paper")
        self.assertEqual(self.store.pending_count(), 1)

        finished = self.store.get_inflight_job(job.job_id)
        self.assertIsNotNone(finished)
        assert finished is not None
        self.assertEqual(finished.status, "completed")
        self.assertEqual(self.store.list_inflight_jobs(active_only=True), [])

    def test_dead_worker_recovery_enqueues_partial_output_once(self) -> None:
        orch = self._make_orchestrator()
        sess = orch.register_session("research", "mock", str(self.proj_dir))
        self.store.update_session_runtime(sess.name, status=SessionStatus.RUNNING)

        # Spawn a real short-lived subprocess and wait for it to exit so its PID is guaranteed dead.
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead_proc.pid
        dead_proc.wait(timeout=5)
        self.assertFalse(is_pid_alive(dead_pid))

        dead_job = self.store.create_inflight_job(
            session_name=sess.name,
            prompt="run long ablation",
            worker_pid=dead_pid,
            partial_output="epoch 1 acc=0.81\nepoch 2 acc=0.84",
        )
        alive_job = self.store.create_inflight_job(
            session_name="other_live",
            prompt="still running",
            worker_pid=os.getpid(),
            partial_output="live progress...",
        )

        # Starting a new orchestrator (like CLI/MCP startup) must auto-recover dead jobs.
        self._make_orchestrator(store=StateStore(db_path=self.db_path))

        dead_after = self.store.get_inflight_job(dead_job.job_id)
        alive_after = self.store.get_inflight_job(alive_job.job_id)
        assert dead_after is not None and alive_after is not None
        self.assertEqual(dead_after.status, "recovered")
        self.assertEqual(alive_after.status, "running")

        self.assertEqual(self.store.pending_count(), 1)
        recovered_item = self.store.pop_next_inbox()
        self.assertIsNotNone(recovered_item)
        assert recovered_item is not None
        self.assertEqual(recovered_item.session_name, "research")
        self.assertEqual(recovered_item.event_type, EventType.ERROR)
        self.assertIn("epoch 2 acc=0.84", recovered_item.raw_output)
        self.assertIn(str(dead_pid), recovered_item.raw_output)

        updated_sess = self.store.get_session("research")
        assert updated_sess is not None
        self.assertEqual(updated_sess.status, SessionStatus.ERROR)

        # Second recovery pass must be idempotent (zero duplicate inbox entries).
        self.assertEqual(self.store.recover_dead_inflight_jobs(), [])
        self.assertEqual(self.store.pending_count(), 0)

    def test_lock_wait_decoupled_from_subprocess_execution_timeout(self) -> None:
        locks_dir = self.root / "locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        lock_file = locks_dir / "antigravity.0.lock"
        holder = _try_lock(lock_file)
        self.assertIsNotNone(holder)
        assert holder is not None

        def _release_later() -> None:
            time.sleep(0.45)
            holder.close()

        releaser = threading.Thread(target=_release_later, daemon=True)
        releaser.start()

        heartbeats: list[float] = []
        limiter = ProviderLimiter(Provider.ANTIGRAVITY, RateLimit(1, 0))
        # Total wall time (~0.65s) exceeds execution timeout (0.35s),
        # but actual child runtime (~0.18s) is well within 0.35s.
        proc = limiter.run_cli(
            [sys.executable, "-c", "import time; time.sleep(0.18); print('decoupled-ok')"],
            timeout=0.35,
            on_heartbeat=lambda: heartbeats.append(time.monotonic()),
            heartbeat_interval=0.1,
            capture_output=True,
            text=True,
        )
        releaser.join(timeout=2)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("decoupled-ok", proc.stdout)
        self.assertGreaterEqual(len(heartbeats), 1)

    def test_popen_streaming_progress_and_unlimited_timeout_zero(self) -> None:
        snapshots: list[str] = []
        limiter = ProviderLimiter(Provider.CHATGPT, RateLimit(2, 0))
        script = (
            "import time\n"
            "for i in range(1, 4):\n"
            "    print(f'chunk-{i}', flush=True)\n"
            "    time.sleep(0.12)\n"
        )
        proc = limiter.run_cli(
            [sys.executable, "-c", script],
            timeout=0,
            on_progress=snapshots.append,
            heartbeat_interval=0.1,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("chunk-1", proc.stdout)
        self.assertIn("chunk-3", proc.stdout)
        self.assertTrue(any("chunk-1" in s for s in snapshots))
        self.assertTrue(any("chunk-3" in s for s in snapshots))

    def test_popen_explicit_positive_timeout_kills_and_preserves_output(self) -> None:
        limiter = ProviderLimiter(Provider.CLAUDE, RateLimit(2, 0))
        script = "import time; print('before-timeout', flush=True); time.sleep(5)"
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            limiter.run_cli(
                [sys.executable, "-c", script],
                timeout=0.25,
                heartbeat_interval=0.08,
                capture_output=True,
                text=True,
            )
        self.assertIn("before-timeout", str(ctx.exception.output or ""))

    def test_orchestrator_streams_partial_output_into_inflight_jobs(self) -> None:
        orch = self._make_orchestrator()
        orch.register_session("lab", "agy", str(self.proj_dir))
        script = (
            "import json, time\n"
            "print('streaming-step-1', flush=True)\n"
            "time.sleep(0.35)\n"
            "print(json.dumps({'response': 'lab finished'}))\n"
        )
        with patch("voicepilot.adapters.antigravity.find_agy_binary", return_value=sys.executable), \
                patch(
                    "voicepilot.adapters.antigravity.AntigravityAdapter.build_command",
                    return_value=[sys.executable, "-c", script],
                ):
            fut = orch.dispatch("lab", "run experiment", wait=False, timeout_sec=0)
            seen_inflight = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not fut.done():
                active = self.store.list_inflight_jobs(session_name="lab", active_only=True)
                if active:
                    seen_inflight = True
                    self.assertEqual(active[0].worker_pid, os.getpid())
                    if "streaming-step-1" in active[0].partial_output:
                        break
                time.sleep(0.03)
            item = fut.result(timeout=5.0)

        self.assertTrue(seen_inflight)
        self.assertEqual(item.event_type, EventType.REPLY)
        self.assertEqual(self.store.list_inflight_jobs(session_name="lab", active_only=True), [])

    def test_cli_check_command_reports_alive_and_progress(self) -> None:
        orch = self._make_orchestrator()
        orch.register_session("paper", "mock", str(self.proj_dir))
        self.store.create_inflight_job(
            session_name="paper",
            prompt="train baseline",
            worker_pid=os.getpid(),
            partial_output="epoch 1/5 loss=0.45\nepoch 2/5 loss=0.31",
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["--db", str(self.db_path), "check", "paper", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["session_name"], "paper")
        self.assertTrue(payload[0]["alive"])
        self.assertGreaterEqual(payload[0]["elapsed_sec"], 0.0)
        self.assertIn("epoch 2/5 loss=0.31", payload[0]["latest_progress"])

        text_buf = io.StringIO()
        with contextlib.redirect_stdout(text_buf):
            rc2 = cli.main(["--db", str(self.db_path), "check"])
        self.assertEqual(rc2, 0)
        self.assertIn("paper", text_buf.getvalue())
        self.assertIn("epoch 2/5 loss=0.31", text_buf.getvalue())

    def test_cli_send_detach_uses_start_new_session(self) -> None:
        orch = self._make_orchestrator()
        orch.register_session("demo", "mock", str(self.proj_dir))

        fake_proc = MagicMock()
        fake_proc.pid = 42424
        buf = io.StringIO()
        with patch("voicepilot.cli.subprocess.Popen", return_value=fake_proc) as mock_popen, \
                contextlib.redirect_stdout(buf):
            rc = cli.main(
                [
                    "--db",
                    str(self.db_path),
                    "--no-speak",
                    "send",
                    "--detach",
                    "demo",
                    "analyze",
                    "dataset",
                ]
            )
        self.assertEqual(rc, 0)
        mock_popen.assert_called_once()
        cmd_called = mock_popen.call_args[0][0]
        kwargs_called = mock_popen.call_args[1]
        self.assertIn("voicepilot.cli", cmd_called)
        self.assertIn("demo", cmd_called)
        self.assertIn("analyze dataset", cmd_called)
        if os.name != "nt":
            self.assertTrue(kwargs_called.get("start_new_session"))
        self.assertIn("42424", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
