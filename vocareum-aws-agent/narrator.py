from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger("vocareum_agent.narrator")


class Narrator:
    """Non-blocking background-thread TTS narrator with pyttsx3, OS-native fallbacks, and console fallback."""

    def __init__(
        self,
        enabled: bool = True,
        rate: int = 185,
        voice: str = "",
        speak_fn: Optional[Callable[[str], None]] = None,
        # Speaking one sentence blocks the worker for its whole duration, so a short lag
        # silently dropped the following task intros. Status chatter is still bounded.
        max_lag_sec: float = 25.0,
    ) -> None:
        self.enabled = enabled
        self.rate = rate
        self.voice = voice.strip()
        self.max_lag_sec = max_lag_sec
        self._custom_speak_fn = speak_fn
        # Items are timestamped so speech that has fallen behind the run can be dropped instead
        # of played late, where it would describe a step that is no longer on screen.
        self._queue: queue.Queue[Optional[tuple[float, str]]] = queue.Queue()
        self._stop_event = threading.Event()
        self._engine = None
        self._backend_name = "console"
        self._worker: Optional[threading.Thread] = None

        if self.enabled:
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="vocareum-narrator-tts",
                daemon=True,
            )
            self._worker.start()

    def _init_backend(self) -> Callable[[str], None]:
        """Selects the safest available TTS backend on the worker thread."""
        if self._custom_speak_fn is not None:
            self._backend_name = "custom"
            return self._custom_speak_fn

        # On macOS, native `say` is non-blocking across threads and avoids AppKit main-thread loop deadlocks.
        if sys.platform == "darwin" and shutil.which("say"):
            self._backend_name = "macos_say"
            return self._speak_macos

        # Try pyttsx3 (Windows SAPI5, Linux espeak/nsss, or fallback)
        try:
            import pyttsx3  # type: ignore

            engine = pyttsx3.init()
            engine.setProperty("rate", self.rate)
            if self.voice:
                for v in engine.getProperty("voices") or []:
                    v_name = f"{getattr(v, 'name', '')} {getattr(v, 'id', '')}".lower()
                    if self.voice.lower() in v_name:
                        engine.setProperty("voice", v.id)
                        break
            self._engine = engine
            self._backend_name = "pyttsx3"
            return self._speak_pyttsx3
        except Exception as exc:
            logger.warning("pyttsx3 unavailable (%s); checking OS-native speech fallbacks.", exc)

        if sys.platform.startswith("win") and shutil.which("powershell"):
            self._backend_name = "windows_sapi"
            return self._speak_windows

        for linux_cmd in ("spd-say", "espeak-ng", "espeak"):
            if shutil.which(linux_cmd):
                self._backend_name = linux_cmd
                return lambda text, cmd=linux_cmd: self._speak_linux(cmd, text)

        logger.warning("No audio TTS backend available; falling back to console logging only.")
        self._backend_name = "console"
        return lambda text: None

    def _speak_pyttsx3(self, text: str) -> None:
        assert self._engine is not None
        self._engine.say(text)
        self._engine.runAndWait()

    def _speak_macos(self, text: str) -> None:
        cmd = ["say", "-r", str(self.rate)]
        if self.voice:
            cmd.extend(["-v", self.voice])
        cmd.append(text)
        subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)

    def _speak_windows(self, text: str) -> None:
        escaped = text.replace("'", "''")
        ps_rate = max(-10, min(10, int((self.rate - 180) / 20)))
        voice_select = ""
        if self.voice:
            v_esc = self.voice.replace("'", "''")
            voice_select = f"$s.SelectVoice('{v_esc}'); "
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {ps_rate}; {voice_select}$s.Speak('{escaped}');"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )

    def _speak_linux(self, cmd: str, text: str) -> None:
        args = [cmd]
        if cmd == "spd-say":
            if self.voice:
                args.extend(["-y", self.voice])
            args.extend(["-w", text])
        else:
            args.extend(["-s", str(self.rate)])
            if self.voice:
                args.extend(["-v", self.voice])
            args.append(text)
        subprocess.run(args, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)

    def _worker_loop(self) -> None:
        speak = self._init_backend()
        logger.debug("Narrator worker started using backend=%s", self._backend_name)
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue

            if item is None:
                self._queue.task_done()
                break

            queued_at, text = item
            age = time.monotonic() - queued_at
            if age > self.max_lag_sec:
                logger.info("Dropped narration that was %.0fs behind the run: %s", age, text)
                self._queue.task_done()
                continue

            try:
                speak(text)
            except Exception as exc:
                logger.warning("TTS playback error (falling back to log only): %s", exc)
            finally:
                self._queue.task_done()

        if self._engine is not None:
            try:
                self._engine.stop()
            except Exception:
                pass

    @staticmethod
    def format_message(action: str, reason: Optional[str] = None) -> str:
        clean_action = " ".join(action.split()).strip()
        if not reason:
            return clean_action
        clean_reason = " ".join(reason.split()).strip()
        if not clean_reason:
            return clean_action
        if not clean_action.endswith((".", "!", "?")):
            clean_action += "."
        return f"{clean_action} Why: {clean_reason}"

    def say(self, action: str, reason: Optional[str] = None) -> None:
        """Queues a message for non-blocking speech and logs it immediately."""
        message = self.format_message(action, reason)
        if not message:
            return
        logger.info("[NARRATOR] %s", message)
        if self.enabled and self._worker is not None and not self._stop_event.is_set():
            try:
                self._queue.put_nowait((time.monotonic(), message))
            except queue.Full:
                logger.debug("Narrator queue full; skipped speech for: %s", message)

    def clear(self) -> None:
        """Drops narration that has not been spoken yet, e.g. when moving to the next lab."""
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                return

    def flush(self, timeout: float = 5.0) -> None:
        """Waits briefly for queued speech items to complete without blocking indefinitely."""
        if not self.enabled or self._worker is None:
            return

        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.05)

    def close(self, wait_timeout: float = 2.0) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._queue.put(None)
            self._worker.join(timeout=wait_timeout)
        self._stop_event.set()

    def __enter__(self) -> "Narrator":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
