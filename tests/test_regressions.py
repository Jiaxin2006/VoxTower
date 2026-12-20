"""Deterministic concurrency, routing, CLI and protocol regressions."""

import io
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from voicepilot.adapters import AntigravityAdapter, ChatGPTAdapter, ClaudeAdapter
from voicepilot.config import VoicePilotSettings, load_config, sync_config_sessions
from voicepilot.mcp_server import MCPServer
from voicepilot.models import AdapterResult, EventType, Provider, SessionConfig
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore


class RegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        locks = patch("voicepilot.ratelimit.lock_directory", return_value=self.root / "locks")
        locks.start()
        self.addCleanup(locks.stop)
        self.store = StateStore(self.root / "state.db")
        self.orch = VoicePilotOrchestrator(
            self.store, VoicePilotSettings(auto_speak=False), max_workers=2
        )
        self.addCleanup(self.orch.shutdown)
        for name in ("api", "web"):
            self.orch.register_session(name, "mock", str(self.root), extra={"delay_sec": 0})

    def test_completion_rollback_and_next_ticket(self):
        before = self.store.get_session("api")
        with patch.object(self.store, "_insert_inbox", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.complete_turn(before, AdapterResult(True, "done", "ok", "new-id"))
            self.assertEqual(self.store.get_session("api"), before)
            self.assertEqual(self.store.get_turns("api"), [])
            with self.assertRaises(sqlite3.IntegrityError):
                self.orch.dispatch("api", "fail").result(3)
        self.assertEqual(self.store.pending_count(), 0)
        self.assertEqual([t["role"] for t in self.store.get_turns("api")], ["user"])
        self.assertEqual(self.orch.dispatch("api", "retry").result(3).id, 1)

    def test_completion_ticket_precedes_database_work(self):
        entered, release, second_finished = Event(), Event(), Event()
        original = self.store.complete_turn

        def delayed(session, result, **kwargs):
            if session.name == "api":
                entered.set()
                self.assertTrue(release.wait(5))
            return original(session, result, **kwargs)

        def send(session, prompt, **kwargs):
            if session.name == "web":
                second_finished.set()
            return AdapterResult(True, prompt, prompt)

        with patch.object(self.store, "complete_turn", delayed), patch(
            "voicepilot.orchestrator.get_adapter"
        ) as adapter:
            adapter.return_value.send.side_effect = send
            first = self.orch.dispatch("api", "first")
            try:
                self.assertTrue(entered.wait(3))
                second = self.orch.dispatch("web", "second")
                self.assertTrue(second_finished.wait(3))
                self.assertEqual(self.store.pending_count(), 0)
            finally:
                release.set()
            self.assertLess(first.result(3).id, second.result(3).id)
            self.assertEqual(self.store.pop_next_inbox().session_name, "api")

    def test_session_serialization_and_parallelism(self):
        entered, release = Event(), Event()
        calls = {}

        def send(session, prompt, history, **kwargs):
            calls[prompt] = (session.external_session_id, [t["content"] for t in history])
            if prompt == "first":
                entered.set()
                release.wait(5)
            return AdapterResult(True, "reply", "ok", "resume-" + session.name)

        with patch("voicepilot.orchestrator.get_adapter") as adapter:
            adapter.return_value.send.side_effect = send
            first = self.orch.dispatch("api", "first")
            try:
                self.assertTrue(entered.wait(3))
                second = self.orch.dispatch("api", "second")
                self.orch.dispatch("web", "parallel").result(3)
                self.assertNotIn("second", calls)
                self.assertEqual(len(self.store.get_turns("api")), 1)
            finally:
                release.set()
            first.result(3)
            second.result(3)
            self.assertEqual(calls["second"], ("resume-api", ["first", "reply"]))

    def test_address_and_semicolon_boundaries(self):
        parse = self.orch.parse_voice_command
        for name in ("api-v2", "api_v2", "api2", "api.test"):
            self.assertEqual(parse(f"告诉 {name} 运行测试")[0].target_session, name)
        for prompt in ("执行 a;b", 'echo "a;下一条"', "执行 a；b"):
            commands = parse("告诉 web " + prompt)
            self.assertEqual([c.prompt for c in commands], [prompt])
        self.assertEqual(len(parse("告诉 api 测试；让 web 检查")), 2)
        self.assertEqual(parse(" "), [])

    def test_reply_resolves_after_navigation(self):
        for name in ("api", "web"):
            self.store.enqueue_inbox(name, Provider.MOCK, ".", EventType.REPLY, name, name)
        self.store.pop_next_inbox()
        with patch.object(self.orch, "dispatch") as send:
            self.orch.execute_voice_command("下一条；继续", speak=False)
            self.assertEqual(send.call_args.args, ("web", "继续"))
            self.orch.execute_voice_command("下一条，然后继续", speak=False)
            self.assertEqual(send.call_count, 1)

    def test_nonzero_even_with_reply(self):
        for adapter, module, binary, output in [
            (ClaudeAdapter(), "claude", "claude", "fatal: failed"),
            (ChatGPTAdapter(), "chatgpt", "codex", '{"type":"result","result":"partial"}'),
            (AntigravityAdapter(), "antigravity", "agy", '{"response":"partial"}'),
        ]:
            session = SessionConfig("x", adapter.provider, str(self.root), model="neon")
            with self.subTest(module=module), patch(
                f"voicepilot.adapters.{module}.find_{binary}_binary", return_value=binary
            ), patch("subprocess.run", return_value=subprocess.CompletedProcess(
                [], 1, output, "invalid model"
            )) as run:
                result = adapter.send(session, "task")
                self.assertFalse(result.ok)
                self.assertTrue(result.error)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_codex_trust_config_and_resume(self):
        path = self.root / "voicepilot.toml"
        for option, enabled in [("", False), ("true", True), ("", False), ('"true"', False)]:
            path.write_text('[projects.x]\nagent="chatgpt"\n' +
                            ("codex_trust=" + option if option else ""))
            session, = sync_config_sessions(load_config(path), self.store)
            for resume in (None, "thread"):
                session.external_session_id = resume
                cmd = ChatGPTAdapter().build_command("codex", session, "task")
                self.assertEqual("--trust" in cmd, enabled)
                literal = ChatGPTAdapter().build_command("codex", session, "--trust")
                self.assertEqual("--trust" in literal[:literal.index("--")], enabled)

    def test_trust_does_not_follow_directory_change(self):
        self.orch.register_session("x", "chatgpt", str(self.root), extra={"codex_trust": True})
        changed = self.orch.configure_session("x", project_dir=str(self.root / "other"))
        self.assertNotIn("--trust", ChatGPTAdapter().build_command("codex", changed, "task"))

    def test_bad_frames_then_ping(self):
        server = MCPServer(self.orch)
        ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        for bad, framed in [
            (b'{\xff}\n', False), (b'{"x":"\\ud800"}\n', False),
            (b'Content-Length: xyz\r\n\r\n', True),
            (b'Content-Length: -1\n\n', True),
            (b'Content-Length: 9999999999\n\n', True),
            (b'Content-Length: 1\r\n\r\n{', True),
            (b'Content-Length: 1\n\n\xff', True),
        ]:
            with self.subTest(bad=bad):
                out = io.BytesIO()
                server.serve_stdio(io.BytesIO(bad + ping), out)
                reader = io.BytesIO(out.getvalue())
                error, mode = server._read_next_frame(reader)
                self.assertEqual(mode, "content-length" if framed else "line")
                self.assertEqual(error["error"]["code"], -32700)
                self.assertEqual(server._read_next_frame(reader)[0]["result"], {})

    def test_truncated_frame_and_multibyte_response(self):
        server = MCPServer(self.orch)
        out = io.BytesIO()
        request = '{"jsonrpc":"2.0","method":"ping","id":"你好"}'.encode()
        data = b"Content-Length: %d\r\n\r\n" % len(request) + request
        server.serve_stdio(io.BytesIO(data + b"Content-Length: 10\n\n{}"), out)
        reader = io.BytesIO(out.getvalue())
        self.assertEqual(server._read_next_frame(reader)[0]["id"], "你好")
        self.assertEqual(server._read_next_frame(reader)[0]["error"]["code"], -32700)

    def test_invalid_requests_and_batch(self):
        server = MCPServer(self.orch)
        req = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        for params in ([], [1], 0, None, "abc", {"protocolVersion": []}):
            self.assertEqual(server.handle_message(dict(req, params=params))["error"]["code"], -32602)
        self.assertEqual(server.handle_message([])["error"]["code"], -32600)
        batch = server.handle_message([1, {}, req, {"jsonrpc": "2.0", "method": "ping"}])
        self.assertEqual(len(batch), 3)
        self.assertIn("result", batch[-1])
        for args in ([], False, {"wait": "false"}, {"targets": [{"prompt": 3}]}):
            params = {"name": "voicepilot_dispatch", "arguments": args}
            reply = server.handle_message(dict(req, method="tools/call", params=params))
            self.assertEqual(reply["error"]["code"], -32602)
