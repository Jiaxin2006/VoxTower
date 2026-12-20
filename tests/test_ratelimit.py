"""Offline tests. Independent interpreters share only the temporary user directory."""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from threading import Event
from unittest.mock import patch

from voicepilot.adapters import get_adapter
from voicepilot.config import VoicePilotSettings, load_config
from voicepilot.models import EventType, Provider, SessionConfig
from voicepilot.orchestrator import VoicePilotOrchestrator
from voicepilot.ratelimit import DEFAULT_LIMITS, AdmissionError, ProviderLimiter, RateLimit
from voicepilot.store import StateStore


_WORKER = """
from pathlib import Path
import json, subprocess, sys, time
from unittest.mock import patch
from voicepilot.ratelimit import AdmissionError, Provider, ProviderLimiter, RateLimit

name, count, delay, duration, failure = sys.argv[1:]
limiter = ProviderLimiter(Provider.normalize(name), RateLimit(int(count), float(delay)))
def run(*args, **kwargs):
    start = time.monotonic()
    time.sleep(float(duration))
    print(json.dumps([start, time.monotonic()]), flush=True)
    return subprocess.CompletedProcess([], int(failure), '', 'invalid_grant' if int(failure) else '')

with patch('subprocess.run', run):
    print('ready', flush=True)
    sys.stdin.readline()
    try:
        limiter.run_cli(['fake'], timeout=8)
    except AdmissionError as exc:
        if '鉴权失败' not in str(exc):
            raise
        print('null')
"""


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, HOME=tmp.name, USERPROFILE=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.session = SessionConfig("a", Provider.ANTIGRAVITY, tmp.name)
        self.adapter = get_adapter("agy")
        self.adapter.limiter = ProviderLimiter(self.session.provider, RateLimit(1, 0))

    def workers(self, count, delay, duration, failure=0):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        procs = []
        for name in ("agy", "antigravity", "gemini", "agy"):
            p = subprocess.Popen(
                [sys.executable, "-c", _WORKER, name, str(count), str(delay), str(duration), str(failure)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
            )
            self.addCleanup(p.communicate)
            self.addCleanup(p.kill)
            procs.append(p)
        for p in procs:
            self.assertEqual(p.stdout.readline().strip(), "ready")
        for p in procs:
            p.stdin.write("\n")
            p.stdin.flush()
        results = []
        for p in procs:
            output, _ = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 0)
            results.append(json.loads(output))
        return results

    def test_process_slots_and_stagger(self):
        for count, delay, duration in [(1, 0, .04), (2, .08, .25)]:
            with self.subTest(count=count):
                intervals = sorted(self.workers(count, delay, duration))
                peak = max(sum(a <= start < b for a, b in intervals) for start, _ in intervals)
                self.assertEqual(peak, count)
                for (start, _), (following, _) in zip(intervals, intervals[1:]):
                    self.assertGreaterEqual(following - start, delay - .01)
        self.assertTrue((self.home / ".voicepilot/locks/antigravity.0.lock").exists())

    def test_cross_process_auth_breaker(self):
        self.assertEqual(self.workers(1, 0, .12, failure=1).count(None), 3)
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "ok", "")) as run:
            with self.assertRaises(AdmissionError):
                self.adapter.limiter.run_cli(["fake"], timeout=1)
            ProviderLimiter(Provider.CLAUDE).run_cli(["fake"], timeout=1)
            run.assert_called_once()

    def test_defaults_and_toml(self):
        self.assertEqual(DEFAULT_LIMITS[Provider.ANTIGRAVITY], RateLimit(1, 1.5))
        for provider in (Provider.CHATGPT, Provider.CLAUDE):
            self.assertEqual(DEFAULT_LIMITS[provider], RateLimit(2, .8))
        path = self.home / "config.toml"
        path.write_text('[voicepilot]\npermission_policy="auto_fallback"\n'
                        '[rate_limits.agy]\nconcurrency=3\ncooldown_sec=0.125\nuse_api_key=true\n')
        cfg = load_config(path)
        self.assertEqual(cfg.rate_limits[Provider.ANTIGRAVITY], RateLimit(3, .125, use_api_key=True))
        self.assertEqual(cfg.permission_policy, "auto_fallback")
        for option in ("concurrency=0", "cooldown_sec=nan", "max_retries=-1", 'use_api_key="true"'):
            path.write_text("[rate_limits.claude]\n" + option)
            with self.assertRaises(ValueError):
                load_config(path)

    def test_jittered_retry_then_success(self):
        attempts = []
        def run(*args, **kwargs):
            attempts.append(time.monotonic())
            error = ["HTTP 429", "HTTP 503", ""][len(attempts)-1]
            return subprocess.CompletedProcess([], int(bool(error)), '{"result":"401 logged out"}', error)

        with patch("voicepilot.adapters.antigravity.find_agy_binary", return_value="agy"), \
                patch("subprocess.run", side_effect=run), \
                patch("voicepilot.ratelimit.random.uniform", return_value=.04) as jitter:
            result = self.adapter.send(self.session, "test")
        self.assertTrue(result.ok)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(jitter.call_count, 2)
        self.assertGreaterEqual(attempts[1] - attempts[0], .038)
        self.assertGreaterEqual(attempts[2] - attempts[1], .078)

    def test_retry_budget_and_no_retry_on_permanent_error(self):
        with patch("voicepilot.ratelimit.random.uniform", return_value=.01), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "rate_limit_exceeded")) as run:
            self.adapter.limiter.run_cli(["fake"], timeout=1)
            self.assertEqual(run.call_count, 3)
            run.return_value = subprocess.CompletedProcess([], 1, "", "invalid model")
            self.adapter.limiter.run_cli(["fake"], timeout=1)
            self.assertEqual(run.call_count, 4)

    def test_auth_dominates_transient_and_stops_backlog(self):
        settings = VoicePilotSettings(auto_speak=False)
        settings.rate_limits[Provider.ANTIGRAVITY] = RateLimit(1, 0, auth_cooldown_sec=0)
        orch = VoicePilotOrchestrator(StateStore(self.home / "db"), settings, max_workers=1)
        self.addCleanup(orch.shutdown)
        for name in ("a", "b"):
            orch.register_session(name, "agy", str(self.home))
        entered, release = Event(), Event()
        def run(*args, **kwargs):
            entered.set()
            release.wait(3)
            return subprocess.CompletedProcess([], 0, '{"error":"logged out, HTTP 429"}', "")

        with patch("voicepilot.adapters.antigravity.find_agy_binary", return_value="agy"), \
                patch("subprocess.run", side_effect=run) as cli:
            first = orch.dispatch("a", "one")
            self.assertTrue(entered.wait(2))
            queued = [orch.dispatch(name, "two") for name in ("a", "b")]
            release.set()
            self.assertEqual(first.result(3).event_type, EventType.ERROR)
            for future in queued:
                self.assertIn("鉴权失败", future.result(3).raw_output)
            cli.assert_called_once()
            cli.side_effect = None
            cli.return_value = subprocess.CompletedProcess([], 0, "ok", "")
            self.assertEqual(orch.dispatch("b", "fresh", wait=True).event_type, EventType.REPLY)

    def test_auth_isolated_from_explicit_api_mode(self):
        with patch.dict(os.environ, GEMINI_API_KEY="dummy-key"), \
                patch("voicepilot.adapters.antigravity.find_agy_binary", return_value="agy"), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "401")) as run, \
                patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"candidates":[]}')) as http:
            self.assertFalse(self.adapter.send(self.session, "test").ok)
            self.assertFalse(self.adapter.send(self.session, "test").ok)
            run.assert_called_once()
            self.assertNotIn("GEMINI_API_KEY", run.call_args.kwargs["env"])
            http.assert_not_called()
            self.session.extra["use_api_key"] = True
            result = self.adapter.send(self.session, "test")
            self.assertTrue(result.ok)
            self.assertIsNone(result.external_session_id)
            self.assertEqual(http.call_args.args[0].get_header("X-goog-api-key"), "dummy-key")
            run.assert_called_once()

    def test_api_modes_never_launch_cli_even_without_key(self):
        path = self.home / "config.toml"
        for name, key, config in [
            ("agy", "GEMINI_API_KEY", "[voicepilot]\nuse_api_key=true"),
            ("codex", "OPENAI_API_KEY", "[rate_limits.chatgpt]\nuse_api_key=true"),
            ("claude", "ANTHROPIC_API_KEY", "[projects.a]\nagent='claude'\nuse_api_key=true"),
        ]:
            with self.subTest(provider=name), patch.dict(os.environ, {key: ""}), \
                    patch("subprocess.run") as run, patch("urllib.request.urlopen") as http:
                path.write_text(config)
                settings = load_config(path)
                orch = VoicePilotOrchestrator(StateStore(self.home / name), settings)
                self.addCleanup(orch.shutdown)
                extra = settings.sessions[0].extra if settings.sessions else {}
                orch.register_session("a", name, str(self.home), extra=extra)
                self.assertEqual(orch.dispatch("a", "one", wait=True).event_type, EventType.ERROR)
                http.assert_not_called()
                os.environ[key] = "fake"
                http.return_value = io.BytesIO(b'{}')
                self.assertEqual(orch.dispatch("a", "two", wait=True).event_type, EventType.REPLY)
                http.assert_called_once()
                run.assert_not_called()

    def test_http_backoff_and_auth_error_body(self):
        self.session.extra["use_api_key"] = True
        errors = [urllib.error.HTTPError("https://example.test", code, "failed", {}, io.BytesIO(body))
                  for code, body in [(503, b"unavailable"), (400, b"invalid_grant")]]
        with patch.dict(os.environ, GEMINI_API_KEY="fake"), \
                patch("voicepilot.ratelimit.random.uniform", return_value=.01), \
                patch("urllib.request.urlopen", side_effect=errors) as http:
            self.assertEqual(self.adapter.send(self.session, "task").raw_text, "invalid_grant")
            self.assertIn("鉴权失败", self.adapter.send(self.session, "task").raw_text)
            self.assertEqual(http.call_count, 2)

    def test_lock_error_fails_closed(self):
        (self.home / ".voicepilot").touch()
        with patch.dict(os.environ, GEMINI_API_KEY="fake"), \
                patch("voicepilot.adapters.antigravity.find_agy_binary", return_value="agy"), \
                patch("urllib.request.urlopen") as http, patch("subprocess.run") as cli:
            self.assertIn("限流锁", self.adapter.send(self.session, "test").error)
            cli.assert_not_called()
            http.assert_not_called()
