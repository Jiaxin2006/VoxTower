"""Exercise the real CLI, persistent inbox and adapter output boundaries."""

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from voicepilot.cli import main
from voicepilot.config import load_config
from voicepilot.mcp_server import MCPServer
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.store import StateStore


class PopFormatTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config.toml"
        self.db = self.root / "state.db"
        self.store = StateStore(self.db)
        self.raw = "  原文\n```python\n    print('x')\n```\n\n**结束**  "

    def pop(self, *args):
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(main(["--no-speak", "--config", str(self.path), "--db", str(self.db), *args]), 0)
            return out.getvalue()

    def enqueue(self, text):
        return self.store.enqueue_inbox("a", "mock", str(self.root), "reply", "口语摘要", text)

    def test_raw_flag_fifo_repeat_and_default_summary(self):
        self.path.write_text('pop_format = "summary"')
        first = self.enqueue(self.raw)
        self.enqueue("第二条原文")
        self.assertEqual(self.pop("next", "--raw"), self.raw)
        self.assertEqual(self.store.get_current_reading().id, first.id)
        self.assertEqual(self.pop("pop", "--repeat", "--raw"), self.raw)
        self.assertEqual(self.store.pending_count(), 1)
        summary = self.pop("next")
        self.assertIn("口语摘要", summary)
        self.assertNotIn("第二条原文", summary)

    def test_config_raw_and_mcp(self):
        self.path.write_text("[voicepilot]\npop_format='raw'")
        self.enqueue(self.raw + "\n\n")
        self.enqueue(self.raw)
        self.assertEqual(self.pop("pop"), self.raw + "\n\n")
        self.assertEqual(self.pop("next", "--details"), self.raw + "\n\n")
        orch = VoicePilotOrchestrator(self.store, load_config(self.path))
        self.addCleanup(orch.shutdown)
        result = MCPServer(orch)._tool_pop_inbox({})
        self.assertEqual(result["spoken_announcement"], self.raw)
        self.assertEqual(result["remaining_count"], 0)

    def test_cli_preserves_json_reply_whitespace(self):
        orch = VoicePilotOrchestrator(self.store, load_config(self.path))
        self.addCleanup(orch.shutdown)
        with patch("voicepilot.ratelimit.lock_directory", return_value=self.root / "locks"), \
                patch("shutil.which", return_value="fake"), patch("subprocess.run") as run:
            for provider in ("agy", "claude", "codex"):
                orch.register_session(provider, provider, str(self.root))
                reply = json.dumps({"type": "result", "result": self.raw})
                run.return_value = subprocess.CompletedProcess([], 0, reply, "")
                orch.dispatch(provider, "test", wait=True)
                self.assertEqual(self.pop("next", "--raw"), self.raw)

    def test_invalid_format(self):
        self.path.write_text("pop_format='unknown'")
        with self.assertRaises(ValueError):
            load_config(self.path)
