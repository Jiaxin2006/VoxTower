"""End-to-end acceptance tests for VoicePilot."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from voicepilot.adapters import (
    AntigravityAdapter,
    ChatGPTAdapter,
    ClaudeAdapter,
    condense_for_speech,
    detect_approval_needed,
    get_adapter,
)
from voicepilot.config import VoicePilotSettings, load_config, sync_config_sessions
from voicepilot.models import (
    ActionType,
    EffortLevel,
    EventType,
    InboxStatus,
    Provider,
    SessionConfig,
    SessionStatus,
)
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore
from voicepilot.voice import VoiceEngine


class TestVoicePilotAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        locks = patch("voicepilot.ratelimit.lock_directory", return_value=self.root / "locks")
        locks.start()
        self.addCleanup(locks.stop)
        self.db_path = self.root / "state.db"
        self.proj_a = self.root / "proj_a"
        self.proj_b = self.root / "proj_b"
        self.proj_c = self.root / "proj_c"
        for p in (self.proj_a, self.proj_b, self.proj_c):
            p.mkdir(parents=True, exist_ok=True)

        self.store = StateStore(db_path=self.db_path)
        self.settings = VoicePilotSettings(auto_speak=True, db_path=str(self.db_path))
        self.voice = VoiceEngine(dry_run=True)
        self.orch = VoicePilotOrchestrator(
            store=self.store,
            settings=self.settings,
            voice=self.voice,
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_strict_fifo_arrival_order_across_concurrent_projects(self) -> None:
        """Faster background tasks arriving first must be read out first in strict FIFO order."""
        self.orch.register_session(
            "slow_proj", "mock", str(self.proj_a), model="neon", effort="high", extra={"delay_sec": 0.22}
        )
        self.orch.register_session(
            "fast_proj", "mock", str(self.proj_b), model="o3", effort="medium", extra={"delay_sec": 0.02}
        )
        self.orch.register_session(
            "mid_proj", "mock", str(self.proj_c), model="sonnet", effort="low", extra={"delay_sec": 0.11}
        )

        self.orch.dispatch("slow_proj", "运行完整回归测试", wait=False)
        self.orch.dispatch("fast_proj", "检查配置语法", wait=False)
        self.orch.dispatch("mid_proj", "修复前端按钮样式，完成后请确认是否合并？", wait=False)
        self.orch.wait_all(timeout=5.0)

        self.assertEqual(self.store.pending_count(), 3)

        first, msg1 = self.orch.pop_and_announce(speak=True)
        self.assertEqual(first.session_name, "fast_proj")
        self.assertEqual(first.status, InboxStatus.READING)
        self.assertEqual(self.store.pending_count(), 2)
        self.assertIn("fast_proj", msg1)

        second, _ = self.orch.pop_and_announce(speak=True)
        self.assertEqual(second.session_name, "mid_proj")
        self.assertEqual(second.event_type, EventType.APPROVAL_NEEDED)
        self.assertEqual(self.store.get_inbox_item(first.id).status, InboxStatus.HANDLED)

        third, _ = self.orch.pop_and_announce(speak=True)
        self.assertEqual(third.session_name, "slow_proj")
        self.assertEqual(self.store.pending_count(), 0)
        self.assertEqual(len(self.voice.spoken_history), 3)

    def test_dynamic_model_and_effort_switching_via_voice_commands(self) -> None:
        """Users can adjust model and thinking effort per conversation via natural voice commands."""
        self.orch.register_session("backend", "mock", str(self.proj_a), model="gpt-4.1", effort="low")
        self.orch.register_session("paper", "mock", str(self.proj_b), model="hydrogen", effort="medium")

        self.orch.execute_voice_command("把 backend 的模型改成 o3，思考强度改成极高", speak=False)
        updated_backend = self.store.get_session("backend")
        self.assertEqual(updated_backend.model, "o3")
        self.assertEqual(updated_backend.effort, EffortLevel.XHIGH)

        self.orch.execute_voice_command("set paper model neon effort high", speak=False)
        updated_paper = self.store.get_session("paper")
        self.assertEqual(updated_paper.model, "neon")
        self.assertEqual(updated_paper.effort, EffortLevel.HIGH)

    def test_contextual_reply_and_multi_clause_voice_routing(self) -> None:
        """When listening to an inbox item, untargeted speech replies to that item while routing other clauses."""
        self.orch.register_session("alpha", "mock", str(self.proj_a), extra={"delay_sec": 0.01})
        self.orch.register_session("beta", "mock", str(self.proj_b), extra={"delay_sec": 0.01})

        self.orch.dispatch("alpha", "已经写好迁移脚本，请确认是否执行？", wait=True)
        popped = self.orch.pop_and_announce(speak=False)
        self.assertIsNotNone(popped)
        self.assertEqual(popped[0].session_name, "alpha")

        # User speaks a compound response: reply to currently reading `alpha`, also send task to `beta`
        self.orch.execute_voice_command(
            "同意，开始执行迁移；顺便让 beta 检查一下日志输出",
            wait_dispatches=True,
            speak=False,
        )
        alpha_turns = self.store.get_turns("alpha")
        beta_turns = self.store.get_turns("beta")
        self.assertTrue(any("同意" in t["content"] for t in alpha_turns if t["role"] == "user"))
        self.assertTrue(any("日志" in t["content"] for t in beta_turns if t["role"] == "user"))

    def test_condense_for_speech_and_approval_detection(self) -> None:
        raw = (
            "# 重构报告\n\n"
            "我已经更新了 `src/server.py` 的连接池逻辑。\n\n"
            "```python\ndef connect():\n    return Pool(max_size=32)\n```\n\n"
            "要不要我现在直接运行集成测试？"
        )
        summary = condense_for_speech(raw)
        self.assertNotIn("def connect", summary)
        self.assertIn("要不要", summary)
        self.assertTrue(detect_approval_needed(raw))

    def test_cli_adapters_pass_model_effort_and_session_resume(self) -> None:
        """Verify Antigravity, ChatGPT/Codex, and Claude Code adapters build exact CLI invocations."""
        # 1. Antigravity (`agy`)
        agy_session = SessionConfig(
            name="p1",
            provider=Provider.ANTIGRAVITY,
            project_dir=str(self.proj_a),
            model="neon",
            effort=EffortLevel.XHIGH,
            external_session_id="conv-123",
        )
        fake_agy_out = json.dumps({"response": "Antigravity 执行完毕", "conversationId": "conv-123"})
        with patch("shutil.which", return_value="/usr/local/bin/agy"), patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_agy_out, stderr=""),
        ) as mock_run:
            res = AntigravityAdapter().send(agy_session, "检查代码")
            self.assertTrue(res.ok)
            self.assertEqual(res.external_session_id, "conv-123")
            called_cmd = mock_run.call_args[0][0]
            self.assertIn("--model", called_cmd)
            self.assertIn("neon", called_cmd)
            self.assertIn("--effort", called_cmd)
            self.assertIn("xhigh", called_cmd)
            self.assertIn("--resume", called_cmd)
            self.assertIn("conv-123", called_cmd)

        # 2. ChatGPT (`codex`)
        gpt_session = SessionConfig(
            name="p2",
            provider=Provider.CHATGPT,
            project_dir=str(self.proj_b),
            model="o3",
            effort=EffortLevel.HIGH,
        )
        fake_codex_out = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr-999"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex 排查完成"}}),
            ]
        )
        with patch("shutil.which", return_value="/usr/local/bin/codex"), patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_codex_out, stderr=""),
        ) as mock_codex:
            res2 = ChatGPTAdapter().send(gpt_session, "优化查询")
            self.assertTrue(res2.ok)
            self.assertEqual(res2.external_session_id, "thr-999")
            codex_cmd = mock_codex.call_args[0][0]
            self.assertIn("-m", codex_cmd)
            self.assertIn("o3", codex_cmd)
            self.assertTrue(any("model_reasoning_effort" in str(arg) for arg in codex_cmd))

        # 3. Claude Code (`claude`) unauthenticated handling
        claude_session = SessionConfig(
            name="p3",
            provider=Provider.CLAUDE,
            project_dir=str(self.proj_c),
            model="sonnet",
            effort=EffortLevel.MEDIUM,
        )
        with patch("shutil.which", return_value="/opt/homebrew/bin/claude"), patch.dict(
            "os.environ", {}, clear=False
        ), patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="Not logged in. Please run /login"
            ),
        ):
            res3 = ClaudeAdapter().send(claude_session, "重构组件")
            self.assertFalse(res3.ok)
            self.assertIn("claude", res3.spoken_summary.lower())

    def test_toml_config_loading_and_sync(self) -> None:
        toml_file = self.root / "voicepilot.toml"
        toml_file.write_text(
            'orchestrator = "agy"\n'
            "tts_rate = 210\n\n"
            "[projects.eco]\n"
            f'path = "{self.proj_a}"\n'
            'agent = "antigravity"\n'
            'model = "carbon"\n'
            'effort = "high"\n',
            encoding="utf-8",
        )
        cfg = load_config(toml_file)
        self.assertEqual(cfg.orchestrator_provider, Provider.ANTIGRAVITY)
        self.assertEqual(cfg.tts_rate, 210)
        synced = sync_config_sessions(cfg, self.store)
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0].name, "eco")
        self.assertEqual(synced[0].effort, EffortLevel.HIGH)

    def test_mcp_server_jsonrpc_roundtrip(self) -> None:
        """Verify MCP stdio server supports initialize, tools/list, register, dispatch, and FIFO pop."""
        from voicepilot.mcp_server import MCPServer

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "voicepilot_register_session",
                    "arguments": {
                        "name": "mcp_proj",
                        "provider": "mock",
                        "project_dir": str(self.proj_a),
                        "model": "neon",
                        "effort": "xhigh",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "voicepilot_dispatch",
                    "arguments": {
                        "session_name": "mcp_proj",
                        "prompt": "跑完实验后请确认是否保存？",
                        "wait": True,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "voicepilot_pop_inbox", "arguments": {"speak": False}},
            },
        ]
        in_stream = io.BytesIO(
            ("\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n").encode("utf-8")
        )
        out_stream = io.BytesIO()

        server = MCPServer(orchestrator=self.orch, stdin=in_stream, stdout=out_stream)
        server.serve_forever()

        raw_lines = [
            line.strip()
            for line in out_stream.getvalue().decode("utf-8").splitlines()
            if line.strip().startswith("{")
        ]
        responses = [json.loads(line) for line in raw_lines]
        by_id = {r["id"]: r for r in responses if "id" in r}

        self.assertIn(1, by_id)
        tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
        self.assertIn("voicepilot_dispatch", tool_names)
        self.assertIn("voicepilot_pop_inbox", tool_names)
        self.assertIn("voicepilot_configure_session", tool_names)

        pop_text = json.dumps(by_id[5]["result"], ensure_ascii=False)
        self.assertIn("mcp_proj", pop_text)

    def test_zero_mount_natural_open_conversation_and_folder_discovery(self) -> None:
        """Users can open brand-new conversations naturally without pre-mounting paths."""
        results = self.orch.execute_voice_command(
            f"在 {self.proj_b} 开个新的 mock 对话，模型用 o3，思考强度调到高，帮我检查接口超时",
            wait_dispatches=True,
            speak=False,
        )
        self.assertTrue(results[0]["ok"])
        created_sess = self.store.get_session("proj_b")
        self.assertIsNotNone(created_sess)
        self.assertEqual(created_sess.model, "o3")
        self.assertEqual(created_sess.effort, EffortLevel.HIGH)
        self.assertEqual(self.store.pending_count(), 1)


if __name__ == "__main__":
    unittest.main()
