"""Cross-platform TTS playback and STT / dictation input engine for VoicePilot."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from typing import Any, List, Optional

try:
    import numpy as np  # type: ignore
    import sounddevice as sd  # type: ignore
    from faster_whisper import WhisperModel  # type: ignore

    _HAS_WHISPER_DEPS = True
except ImportError:
    np = None  # type: ignore
    sd = None  # type: ignore
    WhisperModel = None  # type: ignore
    _HAS_WHISPER_DEPS = False


class VoiceEngine:
    """Thread-safe sequential TTS speaker and voice/text input listener."""

    def __init__(
        self,
        tts_engine: str = "auto",
        rate: int = 205,
        voice: Optional[str] = None,
        stt_engine: str = "auto",
        dry_run: bool = False,
    ) -> None:
        self.tts_engine = (tts_engine or "auto").strip().lower()
        self.rate = int(rate)
        self.voice = voice.strip() if isinstance(voice, str) and voice.strip() else None
        self.stt_engine = (stt_engine or "auto").strip().lower()
        self.dry_run = bool(dry_run)

        self.spoken_history: List[str] = []
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._current_proc: Optional[subprocess.Popen[bytes]] = None
        self._whisper_model: Any = None

    def speak(self, text: str, block: bool = True) -> None:
        """Speak text aloud sequentially without overlapping concurrent utterances."""
        self.spoken_history.append(text)
        clean = text.strip()
        if self.dry_run or not clean:
            return

        if block:
            self._speak_serialized(clean)
        else:
            thread = threading.Thread(
                target=self._speak_serialized,
                args=(clean,),
                name="voicepilot-tts",
                daemon=True,
            )
            thread.start()

    def stop_speaking(self) -> None:
        """Immediately terminate any active TTS subprocess."""
        with self._proc_lock:
            proc = self._current_proc
            self._current_proc = None

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except OSError:
                pass

    def _run_tts_command(self, cmd: List[str]) -> bool:
        """Run a TTS command while tracking the active subprocess for interruption."""
        proc: Optional[subprocess.Popen[bytes]] = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with self._proc_lock:
                self._current_proc = proc
            proc.wait()
            return proc.returncode == 0
        except Exception:
            return False
        finally:
            with self._proc_lock:
                if self._current_proc is proc:
                    self._current_proc = None

    def _speak_serialized(self, text: str) -> None:
        """Hold playback lock so two items never talk over each other."""
        with self._lock:
            try:
                if self.tts_engine == "edge-tts":
                    if self._speak_edge_tts(text):
                        return

                if sys.platform == "darwin" and os.path.exists("/usr/bin/say"):
                    if self.tts_engine in ("auto", "say", "edge-tts"):
                        cmd = ["/usr/bin/say", "-r", str(self.rate)]
                        if self.voice:
                            cmd.extend(["-v", self.voice])
                        cmd.append(text)
                        if self._run_tts_command(cmd):
                            return

                if sys.platform.startswith("linux"):
                    if self._speak_linux(text):
                        return

                if sys.platform == "win32":
                    if self._speak_windows(text):
                        return

                if self.tts_engine == "auto" and shutil.which("edge-tts"):
                    self._speak_edge_tts(text)
            except Exception:
                # Never allow missing audio devices or headless environments to crash VoicePilot.
                return

    def _speak_edge_tts(self, text: str) -> bool:
        edge_bin = shutil.which("edge-tts")
        if not edge_bin:
            return False

        chosen_voice = self.voice or "zh-CN-XiaoxiaoNeural"
        delta_pct = int(round(((self.rate - 185) / 185.0) * 100))
        rate_arg = f"{delta_pct:+d}%"

        tmp_fd, tmp_mp3 = tempfile.mkstemp(prefix="voicepilot_tts_", suffix=".mp3")
        os.close(tmp_fd)
        try:
            gen_ok = self._run_tts_command(
                [
                    edge_bin,
                    "--voice",
                    chosen_voice,
                    f"--rate={rate_arg}",
                    "--text",
                    text,
                    "--write-media",
                    tmp_mp3,
                ]
            )
            if not gen_ok or not os.path.exists(tmp_mp3) or os.path.getsize(tmp_mp3) == 0:
                return False

            if sys.platform == "darwin" and os.path.exists("/usr/bin/afplay"):
                return self._run_tts_command(["/usr/bin/afplay", tmp_mp3])

            ffplay = shutil.which("ffplay")
            if ffplay:
                return self._run_tts_command(
                    [ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", tmp_mp3]
                )

            mpg123 = shutil.which("mpg123")
            if mpg123:
                return self._run_tts_command([mpg123, "-q", tmp_mp3])

            return False
        finally:
            try:
                if os.path.exists(tmp_mp3):
                    os.remove(tmp_mp3)
            except OSError:
                pass

    def _speak_linux(self, text: str) -> bool:
        if self.tts_engine in ("auto", "spd-say") and shutil.which("spd-say"):
            cmd = ["spd-say", "--wait", text]
            if self._run_tts_command(cmd):
                return True

        for binary in ("espeak-ng", "espeak"):
            if self.tts_engine in ("auto", "espeak", "espeak-ng") and shutil.which(binary):
                cmd = [binary, "-s", str(self.rate)]
                if self.voice:
                    cmd.extend(["-v", self.voice])
                else:
                    cmd.extend(["-v", "zh"])
                cmd.append(text)
                if self._run_tts_command(cmd):
                    return True
        return False

    def _speak_windows(self, text: str) -> bool:
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            return False
        escaped = text.replace("'", "''")
        ps_rate = max(-10, min(10, int(round((self.rate - 185) / 20.0))))
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {ps_rate}; "
        )
        if self.voice:
            escaped_voice = self.voice.replace("'", "''")
            script += f"$s.SelectVoice('{escaped_voice}'); "
        script += f"$s.Speak('{escaped}')"
        return self._run_tts_command([powershell, "-NoProfile", "-Command", script])

    def _should_use_whisper_mic(self) -> bool:
        if not _HAS_WHISPER_DEPS:
            return False
        if self.stt_engine == "whisper":
            return True
        if self.stt_engine == "auto" and os.environ.get("VOICEPILOT_USE_MIC", "").strip() == "1":
            return True
        return False

    def listen_once(
        self,
        prompt_text: str = "🎙️ 请说话（或直接输入指令，回车发送）: ",
    ) -> str:
        """Capture one voice or keyboard/dictation command from the user."""
        if self._should_use_whisper_mic():
            transcribed = self._listen_with_whisper(prompt_text)
            if transcribed is not None:
                return transcribed

        return input(prompt_text).strip()

    def _listen_with_whisper(self, prompt_text: str) -> Optional[str]:
        """Record push-to-talk audio until Enter (or return typed text directly if entered)."""
        assert _HAS_WHISPER_DEPS and sd is not None and np is not None and WhisperModel is not None

        sample_rate = 16000
        frames: List[Any] = []

        def _callback(indata: Any, _frame_count: int, _time_info: Any, _status: Any) -> None:
            frames.append(indata.copy())

        try:
            stream = sd.InputStream(
                samplerate=sample_rate,
                channels=1,
                dtype="float32",
                callback=_callback,
            )
        except Exception:
            return None

        try:
            with stream:
                typed = input(f"{prompt_text}[录音中，直接回车结束录音；或输入文字直接发送] ").strip()
        except (EOFError, KeyboardInterrupt):
            raise
        except Exception:
            return None

        if typed:
            return typed

        if not frames:
            return ""

        audio = np.concatenate(frames, axis=0).flatten()
        if audio.size < sample_rate * 0.25:
            return ""

        # Skip transcription if signal is near-total silence.
        if float(np.max(np.abs(audio))) < 1e-4:
            return ""

        tmp_fd, tmp_wav = tempfile.mkstemp(prefix="voicepilot_stt_", suffix=".wav")
        os.close(tmp_fd)
        try:
            pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
            with wave.open(tmp_wav, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm16.tobytes())

            if self._whisper_model is None:
                model_size = os.environ.get("VOICEPILOT_WHISPER_MODEL", "base").strip() or "base"
                self._whisper_model = WhisperModel(model_size, device="cpu", compute_type="int8")

            segments, _info = self._whisper_model.transcribe(
                tmp_wav,
                beam_size=3,
                vad_filter=True,
            )
            text = "".join(seg.text for seg in segments).strip()
            return text
        except Exception:
            return None
        finally:
            try:
                if os.path.exists(tmp_wav):
                    os.remove(tmp_wav)
            except OSError:
                pass
