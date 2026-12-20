import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from voicepilot.adapters.antigravity import parse_agy_output
from voicepilot.cli import main
from voicepilot.config import VoicePilotSettings, load_config
from voicepilot.models import AdapterResult, EventType, SessionStatus
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore


def denied():
    return AdapterResult(False, "  blocked\n", "blocked", "conv",
                         metadata={"denied_actions": [{"tool": "Bash"}]})


class PermissionPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"
        locks = patch("voicepilot.ratelimit.lock_directory", return_value=self.path.parent / "locks")
        locks.start()
        self.addCleanup(locks.stop)
        self.store = StateStore(self.path.with_suffix(".db"))
        self.orch = VoicePilotOrchestrator(self.store, VoicePilotSettings(auto_speak=False))
        self.addCleanup(self.orch.shutdown)
        self.orch.register_session("api", "agy", tmp.name)
        self.orch.register_session("web", "mock", tmp.name)

    def policy(self, action):
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(main(["--config", str(self.path), "policy", action]), 0)
            return out.getvalue()

    def test_cli_default_switch_and_preserve_config(self):
        self.assertIn("manual", self.policy("status"))
        self.assertFalse(self.path.exists())
        self.policy("auto_fallback")
        self.assertEqual(load_config(self.path).permission_policy, "auto_fallback")
        self.path.write_text('[voicepilot]\n  permission_policy="auto_fallback" # keep\n'
                             '[projects.api]\nprovider="mock"\npath="."\n')
        self.policy("manual")
        self.assertIn("manual", self.policy("status"))
        self.assertIn("# keep", self.path.read_text())
        self.assertEqual(load_config(self.path).sessions[0].name, "api")
        self.path.write_text('permission_policy="anything"')
        with self.assertRaises(ValueError):
            load_config(self.path)

    def test_manual_preserves_failed_reply_and_pauses_backlog(self):
        entered, release = Event(), Event()
        sent = []

        def send(session, prompt, **kwargs):
            sent.append(prompt)
            if prompt == "first":
                entered.set()
                release.wait(3)
                return denied()
            return AdapterResult(True, "done", "done")

        with patch("voicepilot.orchestrator.get_adapter") as adapter:
            adapter.return_value.send.side_effect = send
            first = self.orch.dispatch("api", "first")
            self.assertTrue(entered.wait(2))
            queued = self.orch.dispatch("api", "queued")
            release.set()
            item = first.result(3)
            self.assertEqual(item.event_type, EventType.APPROVAL_NEEDED)
            self.assertEqual(item.raw_output, "  blocked\n")
            self.assertEqual(self.store.get_session("api").status, SessionStatus.WAITING_APPROVAL)
            self.orch.dispatch("web", "other", wait=True)
            self.assertFalse(queued.done())
            self.orch.dispatch("api", "skip blocked action", wait=True)
            queued.result(3)
            self.assertEqual(sent, ["first", "other", "skip blocked action", "queued"])

    def test_stream_denial_survives_final_and_retries_same_conversation(self):
        stream = ('{"conversationId":"abc","metadata":{"denied_actions":["Bash"]}}\n'
                  '{"type":"final","result":"blocked"}')
        self.assertEqual(parse_agy_output(stream)[2]["denied_actions"], ["Bash"])
        self.orch.settings = load_config(self.path)
        self.policy("auto_fallback")
        with patch("voicepilot.adapters.antigravity.find_agy_binary", return_value="agy"), \
                patch("voicepilot.adapters.antigravity.subprocess.run") as run:
            run.side_effect = [
                subprocess.CompletedProcess([], 1, stream, "exit 1"),
                subprocess.CompletedProcess([], 0, '{"result":"analysis","denied_actions":[]}', ""),
            ]
            item = self.orch.dispatch("api", "review", wait=True)
            self.assertEqual(run.call_count, 2)
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("--resume") + 1], "abc")
            self.assertEqual(command[:-4], run.call_args_list[0].args[0][:-2])
            self.assertIn("人工执行", command[-1])
            self.assertIn("不得提权", command[-1])
            self.assertEqual(item.event_type, EventType.REPLY)
            self.assertEqual(item.raw_output, "analysis")
            self.assertEqual(self.store.pending_count(), 1)
            self.assertEqual(self.store.get_session("api").external_session_id, "abc")
            self.assertEqual([t["content"] for t in self.store.get_turns("api")],
                             ["review", "blocked", command[-1], "analysis"])

    def test_retry_limit_and_failure(self):
        self.orch.settings.permission_policy = "auto_fallback"
        for response, event in [(denied(), EventType.APPROVAL_NEEDED),
                                (RuntimeError("offline"), EventType.ERROR)]:
            with patch("voicepilot.orchestrator.get_adapter") as adapter:
                send = adapter.return_value.send
                send.side_effect = [denied(), response]
                self.assertEqual(self.orch.dispatch("api", "review", wait=True).event_type, event)
                self.assertEqual(send.call_count, 2)
                self.assertEqual(send.call_args.kwargs["history"][-1]["content"], "  blocked\n")
                self.assertEqual(self.store.get_session("api").external_session_id, "conv")

    def test_text_approval_alone_never_retries(self):
        self.orch.settings.permission_policy = "auto_fallback"
        with patch("voicepilot.orchestrator.get_adapter") as adapter:
            send = adapter.return_value.send
            send.return_value = AdapterResult(True, "权限待确认", "review",
                                              metadata={"denied_actions": []})
            item = self.orch.dispatch("api", "review", wait=True)
            self.assertEqual(item.event_type, EventType.APPROVAL_NEEDED)
            send.assert_called_once()

    def test_cli_disappears_without_switching_to_rest(self):
        self.orch.settings.permission_policy = "auto_fallback"
        blocked = '{"conversationId":"abc","denied_actions":["Bash"],"result":"blocked"}'
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test"}), \
                patch("voicepilot.adapters.antigravity.find_agy_binary", side_effect=["agy", None]), \
                patch("voicepilot.adapters.antigravity.subprocess.run",
                      return_value=subprocess.CompletedProcess([], 0, blocked, "")), \
                patch("voicepilot.adapters.antigravity.AntigravityAdapter._send_gemini_rest") as rest:
            item = self.orch.dispatch("api", "review", wait=True)
            rest.assert_not_called()
            self.assertEqual(item.event_type, EventType.ERROR)
            self.assertEqual(self.store.get_session("api").external_session_id, "abc")

    def test_inflight_retry_does_not_reserve_fifo_position(self):
        self.orch.settings.permission_policy = "auto_fallback"
        entered, release = Event(), Event()

        def send(session, prompt, **kwargs):
            if prompt == "first":
                return denied()
            if session.name == "api":
                entered.set()
                release.wait(3)
            return AdapterResult(True, "done", "done")

        with patch("voicepilot.orchestrator.get_adapter") as adapter:
            adapter.return_value.send.side_effect = send
            first = self.orch.dispatch("api", "first")
            self.assertTrue(entered.wait(2))
            try:
                self.orch.dispatch("web", "other").result(2)
            finally:
                release.set()
            first.result(3)
            self.assertEqual([i.session_name for i in self.store.peek_pending_inbox()], ["web", "api"])
