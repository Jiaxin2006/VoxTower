"""Tests for VoxTower Zero-Dropped-Instructions (unresolved_tasks ledger + rules/plugin layer)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from voicepilot import cli
from voicepilot.config import VoicePilotSettings
from voicepilot.mcp_server import MCPServer
from voicepilot.models import AdapterResult, SessionStatus
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore, is_pid_alive
from voicepilot.voice import VoiceEngine


class AuditGuardrailsTests(unittest.TestCase):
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

    def _call_mcp_tool(self, server: MCPServer, tool_name: str, arguments: dict | None = None) -> dict:
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments or {}},
            }
        )
        assert isinstance(resp, dict)
        self.assertFalse(resp["result"]["isError"], resp)
        return json.loads(resp["result"]["content"][0]["text"])

    def test_error_dispatch_persists_after_inbox_pop_and_autocloses_on_success(self) -> None:
        orch = self._make_orchestrator()
        sess = orch.register_session("backend", "mock", str(self.proj_dir), model="o3", effort="high")

        # Simulate a failed dispatch
        self.store.record_turn(sess.name, "user", "run migration script", model=sess.model, effort=sess.effort.value)
        self.store.complete_turn(
            sess,
            AdapterResult(
                ok=False,
                raw_text="quota exceeded: 429",
                spoken_summary="配额受限执行失败",
                error="quota exceeded: 429",
            ),
        )

        # Even after popping the error item from FIFO inbox, it MUST remain unresolved
        popped = orch.pop_and_announce(speak=False)
        self.assertIsNotNone(popped)
        self.assertEqual(self.store.pending_count(), 0)

        audit = orch.audit_unresolved_tasks()
        self.assertTrue(audit["has_unresolved"])
        self.assertEqual(audit["unresolved_count"], 1)
        task = audit["unresolved_tasks"][0]
        self.assertEqual(task["session_name"], "backend")
        self.assertEqual(task["reason"], "last_dispatch_error")
        self.assertEqual(task["last_prompt"], "run migration script")
        self.assertIn("quota exceeded", task["last_error"])
        self.assertIsNotNone(audit["unresolved_warning"])

        # Subsequent successful reply automatically closes the unresolved task
        self.store.record_turn(sess.name, "user", "retry migration script")
        self.store.complete_turn(
            sess,
            AdapterResult(
                ok=True,
                raw_text="migration applied cleanly",
                spoken_summary="迁移已完成",
            ),
        )
        after = orch.audit_unresolved_tasks()
        self.assertFalse(after["has_unresolved"])
        self.assertEqual(after["unresolved_count"], 0)
        self.assertEqual(after["unresolved_tasks"], [])
        self.assertIsNone(after["unresolved_warning"])

    def test_crash_recovered_job_detected_and_suppressed_during_live_retry(self) -> None:
        orch = self._make_orchestrator()
        sess = orch.register_session("trainer", "mock", str(self.proj_dir))
        self.store.update_session_runtime(sess.name, status=SessionStatus.RUNNING)

        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead_proc.pid
        dead_proc.wait(timeout=5)
        self.assertFalse(is_pid_alive(dead_pid))

        dead_job = self.store.create_inflight_job(
            session_name=sess.name,
            prompt="train ablation v2",
            worker_pid=dead_pid,
            partial_output="epoch 1 acc=0.80\nepoch 2 acc=0.83",
        )

        audit = orch.audit_unresolved_tasks()
        self.assertTrue(audit["has_unresolved"])
        self.assertEqual(audit["unresolved_count"], 1)
        task = audit["unresolved_tasks"][0]
        self.assertEqual(task["session_name"], "trainer")
        self.assertEqual(task["reason"], "crash_recovered")
        self.assertEqual(task["recovered_job_id"], dead_job.job_id)
        self.assertEqual(task["last_prompt"], "train ablation v2")
        self.assertIn("epoch 2 acc=0.83", task["partial_output_preview"])

        # While a live retry is actively running, do not falsely flag it as unresolved
        self.store.update_session_runtime(sess.name, status=SessionStatus.RUNNING, clear_error=True)
        live_job = self.store.create_inflight_job(
            session_name=sess.name,
            prompt="retry ablation v2",
            worker_pid=os.getpid(),
        )
        during_retry = orch.audit_unresolved_tasks()
        self.assertFalse(during_retry["has_unresolved"])

        # Completing the live retry closes it permanently
        self.store.complete_turn(
            sess,
            AdapterResult(ok=True, raw_text="ablation done", spoken_summary="完成"),
            job_id=live_job.job_id,
        )
        after_retry = orch.audit_unresolved_tasks()
        self.assertFalse(after_retry["has_unresolved"])

    def test_cli_audit_resolve_list_and_check_surface_unresolved_alerts(self) -> None:
        orch = self._make_orchestrator()
        s1 = orch.register_session("alpha", "mock", str(self.proj_dir))
        s2 = orch.register_session("beta", "mock", str(self.proj_dir))

        self.store.record_turn(s1.name, "user", "fix auth timeout")
        self.store.complete_turn(
            s1,
            AdapterResult(ok=False, raw_text="timeout", spoken_summary="超时", error="timeout"),
        )
        self.store.record_turn(s2.name, "user", "build release")
        self.store.complete_turn(
            s2,
            AdapterResult(ok=False, raw_text="rate limited", spoken_summary="限流", error="rate limited"),
        )

        # 1. `voxtower audit --json`
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["--db", str(self.db_path), "audit", "--json"])
        self.assertEqual(rc, 0)
        audit_payload = json.loads(buf.getvalue())
        self.assertEqual(audit_payload["unresolved_count"], 2)
        names = {t["session_name"] for t in audit_payload["unresolved_tasks"]}
        self.assertEqual(names, {"alpha", "beta"})

        # 2. `voxtower list` (text + json)
        list_text = io.StringIO()
        with contextlib.redirect_stdout(list_text):
            rc = cli.main(["--db", str(self.db_path), "list"])
        self.assertEqual(rc, 0)
        self.assertIn("unresolved_tasks=2", list_text.getvalue())
        self.assertIn("fix auth timeout", list_text.getvalue())

        list_json = io.StringIO()
        with contextlib.redirect_stdout(list_json):
            rc = cli.main(["--db", str(self.db_path), "list", "--json"])
        self.assertEqual(rc, 0)
        lp = json.loads(list_json.getvalue())
        self.assertEqual(lp["unresolved_count"], 2)
        self.assertIsNotNone(lp["unresolved_warning"])

        # 3. `voxtower check` (text + json)
        check_text = io.StringIO()
        with contextlib.redirect_stdout(check_text):
            rc = cli.main(["--db", str(self.db_path), "check"])
        self.assertEqual(rc, 0)
        self.assertIn("unresolved_tasks=2", check_text.getvalue())

        check_json = io.StringIO()
        with contextlib.redirect_stdout(check_json):
            rc = cli.main(["--db", str(self.db_path), "check", "--json"])
        self.assertEqual(rc, 0)
        cp = json.loads(check_json.getvalue())
        self.assertIsInstance(cp, dict)
        self.assertEqual(cp["unresolved_count"], 2)

        # 4. `voxtower resolve alpha` clears alpha and resets status to idle
        res_buf = io.StringIO()
        with contextlib.redirect_stdout(res_buf):
            rc = cli.main(["--db", str(self.db_path), "resolve", "alpha", "--reason", "user skipped", "--json"])
        self.assertEqual(rc, 0)
        rp = json.loads(res_buf.getvalue())
        self.assertEqual(rp["remaining_unresolved_count"], 1)
        alpha_after = self.store.get_session("alpha")
        assert alpha_after is not None
        self.assertEqual(alpha_after.status, SessionStatus.IDLE)
        self.assertIsNone(alpha_after.last_error)

        # 5. Subsequent failure on alpha re-flags it in unresolved_tasks
        self.store.record_turn(s1.name, "user", "second attempt")
        self.store.complete_turn(
            s1,
            AdapterResult(ok=False, raw_text="failed again", spoken_summary="再次失败", error="failed again"),
        )
        self.assertEqual(len(self.store.list_unresolved_tasks()), 2)

        # 6. `voxtower resolve --all` closes everything
        res_all = io.StringIO()
        with contextlib.redirect_stdout(res_all):
            rc = cli.main(["--db", str(self.db_path), "resolve", "--all", "--reason", "all handled", "--json"])
        self.assertEqual(rc, 0)
        rap = json.loads(res_all.getvalue())
        self.assertEqual(rap["resolved_count"], 2)
        self.assertEqual(rap["remaining_unresolved_count"], 0)

    def test_mcp_tools_attach_unresolved_tasks_alerts_and_support_audit_resolve(self) -> None:
        orch = self._make_orchestrator()
        sess = orch.register_session("frontend", "mock", str(self.proj_dir))
        self.store.record_turn(sess.name, "user", "audit bundle size")
        self.store.complete_turn(
            sess,
            AdapterResult(ok=False, raw_text="context compacted", spoken_summary="上下文中断", error="context compacted"),
        )

        server = MCPServer(orch)

        # voicepilot_list_sessions includes unresolved_tasks
        listed = self._call_mcp_tool(server, "voicepilot_list_sessions")
        self.assertEqual(listed["unresolved_count"], 1)
        self.assertEqual(listed["unresolved_tasks"][0]["session_name"], "frontend")
        self.assertIn("ZERO-DROP ALERT", listed["unresolved_warning"])

        # voicepilot_doctor includes unresolved_tasks
        doc = self._call_mcp_tool(server, "voicepilot_doctor")
        self.assertEqual(doc["unresolved_count"], 1)
        self.assertEqual(doc["unresolved_tasks"][0]["session_name"], "frontend")

        # voicepilot_pop_inbox (non-empty) includes unresolved_tasks
        pop1 = self._call_mcp_tool(server, "voicepilot_pop_inbox", {"action": "next", "speak": False})
        self.assertFalse(pop1["empty"])
        self.assertEqual(pop1["unresolved_count"], 1)
        self.assertEqual(pop1["unresolved_tasks"][0]["last_prompt"], "audit bundle size")

        # voicepilot_pop_inbox (empty queue) STILL includes unresolved_tasks
        pop2 = self._call_mcp_tool(server, "voicepilot_pop_inbox", {"action": "next", "speak": False})
        self.assertTrue(pop2["empty"])
        self.assertEqual(pop2["unresolved_count"], 1)
        self.assertIsNotNone(pop2["unresolved_warning"])

        # voicepilot_audit & voicepilot_resolve roundtrip
        audited = self._call_mcp_tool(server, "voicepilot_audit")
        self.assertTrue(audited["has_unresolved"])
        self.assertEqual(audited["unresolved_count"], 1)

        resolved = self._call_mcp_tool(
            server,
            "voicepilot_resolve",
            {"session_name": "frontend", "reason": "confirmed with user"},
        )
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["remaining_unresolved_count"], 0)

        listed_after = self._call_mcp_tool(server, "voicepilot_list_sessions")
        self.assertEqual(listed_after["unresolved_count"], 0)
        self.assertEqual(listed_after["unresolved_tasks"], [])
        self.assertIsNone(listed_after["unresolved_warning"])

    def test_rules_agents_md_and_install_plugin_sync(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        root_agents = repo_root / "AGENTS.md"
        plugin_rules = repo_root / "antigravity-plugin" / "rules" / "AGENTS.md"
        plugin_skill = repo_root / "antigravity-plugin" / "skills" / "voicepilot" / "SKILL.md"

        for path in (root_agents, plugin_rules, plugin_skill):
            self.assertTrue(path.is_file(), f"Missing expected rule/skill file: {path}")
            text = path.read_text(encoding="utf-8")
            self.assertIn("unresolved_tasks", text)
            self.assertIn("compaction", text)
            self.assertIn("resolve", text)

        buf = io.StringIO()
        with patch("shutil.which", return_value=None), \
                patch("subprocess.run") as mock_run, \
                contextlib.redirect_stdout(buf):
            rc = cli.main(["install-plugin"])
        self.assertEqual(rc, 0)
        self.assertTrue(mock_run.called)

        installed_rule = self.root / ".gemini" / "config" / "plugins" / "voicepilot" / "rules" / "AGENTS.md"
        installed_agy_skill = self.root / ".gemini" / "config" / "plugins" / "voicepilot" / "skills" / "voicepilot" / "SKILL.md"
        installed_codex_skill = self.root / ".codex" / "skills" / "voicepilot" / "SKILL.md"
        installed_claude_skill = self.root / ".claude" / "skills" / "voicepilot" / "SKILL.md"

        for installed in (installed_rule, installed_agy_skill, installed_codex_skill, installed_claude_skill):
            self.assertTrue(installed.is_file(), f"install-plugin did not create {installed}")
            content = installed.read_text(encoding="utf-8")
            self.assertIn("unresolved_tasks", content)
            self.assertIn("compaction", content)


if __name__ == "__main__":
    unittest.main()
