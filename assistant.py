"""Ellie orchestrator: wake/PTT -> Whisper -> local command or Gemini -> TTS.

Threading model
---------------
* Tk main thread: HUD (see hud.py / ellie.py).
* Audio listener thread: microphone, openWakeWord, push-to-talk and recording.
* Assistant worker thread: startup, transcription, local commands / Gemini, TTS.

The listener calls ``_on_wake`` synchronously. That increments a generation
number and immediately stops any TTS, so a second "Hey Ellie" (or F9)
interrupts Ellie and starts a fresh recording. Stale replies are dropped.
"""

from __future__ import annotations

import csv
import logging
import os
import queue
import re
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np

import config
import model_control
import popup_debug
from audio import AudioListener
from gemini_client import GeminiChat, GeminiError
from hud import HUD
from local_chat import OllamaChat, OllamaError
from local_commands import CommandResult, LocalCommandHandler, guard_llm_action_reply
from sense_voice import SenseVoiceSTT, SenseVoiceError
from speech_to_text import SpeechToText, SpeechToTextError
from tts import TTSPlayer, TTSError
from wake_aliases import parse_wake_alias

log = logging.getLogger(__name__)

_MISSING_KEY_SHORT = (
    "Gemini API key is missing. Add GEMINI_API_KEY to the .env file to enable chat. "
    "Local commands still work."
)

_DISMISS_EXACT = {
    "stop",
    "stop listening",
    "thats all",
    "that is all",
    "bye ellie",
    "bye",
    "goodbye ellie",
    "nevermind",
    "never mind",
    "dismiss",
}

_DISMISS_RE = re.compile(
    r"^(?:(?:ok|okay|alright|thanks|thank you|hey|ellie)\s+)*"
    r"(stop|stop listening|thats all|that is all|bye ellie|goodbye ellie)"
    r"(?:\s+(?:ellie|please|now|thanks|thank you))*$"
)


def is_dismiss_phrase(text: str) -> bool:
    """Return True if the user wants to end the follow-up window immediately."""
    cleaned = (text or "").lower().replace("’", "'").replace("'", "")
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return False
    return cleaned in _DISMISS_EXACT or bool(_DISMISS_RE.match(cleaned))


_VISION_PATTERNS = (
    r"\bwhat(?:'s|\s+is|\s+are)?\s+on\s+(?:my|the)\s+screen\b",
    r"\blook\s+at\s+(?:my|the)\s+screen\b",
    r"\blook\s+(?:at\s+)?(?:this|screen)\b",
    r"\bread\s+this\b",
    r"\bread\s+(?:my|the)\s+screen\b",
    r"\bwhat\s+do\s+you\s+see\b",
    r"\bcheck\s+(?:my|the)?\s*screen\b",
    r"\bcheck\s+this\b",
    r"\bsee\s+(?:my|the)\s+screen\b",
    r"\bdescribe\s+(?:my|the)\s+screen\b",
    r"\b(?:yeh|ye|kya)\s+kya\s+hai\s+screen\s+pe\b",
    r"\bscreen\s+pe\s+kya\s+hai\b",
    r"\bscreen\s+dekho\b",
    r"\bdekho\s+(?:my|the|ye|yeh)?\s*screen\b",
    r"\bscreen\s+padh\b",
    r"\bfix\s+this\s+error\b",
    r"\bwhat(?:'s|\s+is)\s+this\s+error\b",
)
_VISION_RE = re.compile("|".join(_VISION_PATTERNS), re.IGNORECASE)
_COMPLEX_QUESTION_RE = re.compile(
    r"\b(?:explain|why|solve|padhai|exam|code|coding|error)\w*", re.IGNORECASE
)
_VERIFY_HISTORY_LOCK = threading.Lock()
_TRANSCRIPT_REVIEW_SECONDS = 2.0


def _match_wake_verify_text(text: str) -> tuple[bool, str]:
    """Return whether the transcript starts with one of Ellie's supported aliases."""
    alias, _ = parse_wake_alias(text)
    return (True, "alias_match") if alias is not None else (False, "no_match")


def _verify_audio_stats(audio: np.ndarray) -> tuple[float, float, float]:
    """Return (rms, peak, voiced_seconds) for float32 mono 16 kHz audio."""
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    if data.size == 0:
        return 0.0, 0.0, 0.0
    peak = float(np.max(np.abs(data)))
    rms = float(np.sqrt(np.mean(data * data) + 1e-12))
    frame = max(1, int(config.SAMPLE_RATE * 0.02))  # 20 ms frames
    n = data.size // frame
    voiced_seconds = 0.0
    if n > 0:
        frames = data[: n * frame].reshape(n, frame)
        frame_rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
        threshold = float(getattr(config, "WAKE_VERIFY_VOICED_RMS", 0.015))
        voiced_seconds = float(np.count_nonzero(frame_rms >= threshold) * frame / config.SAMPLE_RATE)
    return rms, peak, voiced_seconds


def _normalize_verify_gain(audio: np.ndarray) -> tuple[np.ndarray, float]:
    """Boost quiet verify clips to a usable level without blowing up silence."""
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    if data.size == 0:
        return data, 1.0
    peak = float(np.max(np.abs(data)))
    if peak < 1e-5:
        return data, 1.0
    gain = min(0.9 / peak, 6.0)
    return np.clip(data * gain, -1.0, 1.0), gain


def _save_verify_clip(seq: int, audio: np.ndarray) -> Path:
    out_dir = Path(getattr(config, "VERIFY_CLIPS_DIR", Path(__file__).resolve().parent / "debug_clips"))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"seq{int(seq)}.wav"
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    pcm = np.clip(np.round(data * 32768.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(config.SAMPLE_RATE))
        wf.writeframes(pcm.tobytes())
    return path


def _append_verify_history(
    custom_score: float, transcript: str, accepted: bool, reason: str
) -> None:
    """Append every wake-verify attempt to debug_verify/verify_history.csv."""
    path = Path(
        getattr(config, "VERIFY_HISTORY_PATH", Path(__file__).resolve().parent / "debug_verify" / "verify_history.csv")
    )
    try:
        with _VERIFY_HISTORY_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_header = not path.exists() or path.stat().st_size == 0
            with path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                if write_header:
                    writer.writerow(
                        ["timestamp", "custom_score", "transcript", "accepted", "reason"]
                    )
                writer.writerow(
                    [
                        datetime.now().isoformat(timespec="seconds"),
                        f"{float(custom_score):.4f}",
                        transcript or "",
                        str(bool(accepted)),
                        reason,
                    ]
                )
    except Exception as exc:
        log.warning("Could not append verify history: %s", exc)


def is_screen_vision_query(text: str) -> bool:
    """Return True only for explicit user requests to look at the screen."""
    cleaned = (text or "").replace("’", "'")
    return bool(_VISION_RE.search(cleaned))


def capture_screen_jpeg(max_width: int = 1280, quality: int = 75) -> bytes:
    """Capture screen to a temp JPEG (max 1280px wide), read bytes, and always delete temp file."""
    from PIL import Image, ImageGrab

    tmp_path = None
    try:
        try:
            image = ImageGrab.grab(all_screens=False)
        except Exception:
            image = ImageGrab.grab()
        image = image.convert("RGB")
        if image.width > max_width:
            new_h = max(1, int(round(image.height * (max_width / image.width))))
            image = image.resize((max_width, new_h), Image.Resampling.LANCZOS)
        fd, tmp_path = tempfile.mkstemp(prefix="ellie_vision_", suffix=".jpg")
        os.close(fd)
        image.save(tmp_path, format="JPEG", quality=quality, optimize=True)
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class EllieAssistant:
    def __init__(
        self,
        hud: HUD,
        *,
        start_hidden: bool = False,
        on_paused_change: Callable[[bool], None] | None = None,
        on_mode_change: Callable[[str], None] | None = None,
    ) -> None:
        self.hud = hud
        self.start_hidden = start_hidden
        self._on_paused_change = on_paused_change
        self._on_mode_change = on_mode_change
        self.tts = TTSPlayer()
        self.tts.set_error_listener(self._on_tts_engine_error)
        self.stt = SpeechToText()
        self._verify_backend = str(getattr(config, "WAKE_VERIFY_BACKEND", "whisper")).strip().lower()
        self.sense_voice = SenseVoiceSTT() if self._verify_backend == "sensevoice" else None
        self.chat = GeminiChat()
        self.memory = self.chat.memory
        self.local_chat = OllamaChat()
        self.command_handler: LocalCommandHandler | None = None
        self.listener: AudioListener | None = None

        self._events: "queue.Queue[tuple]" = queue.Queue()
        self._gen_lock = threading.Lock()
        self._generation = 0
        self._paused = False
        self._toggle_hide_gen = 0
        self._shutdown = threading.Event()

        # Listener-startup handshake (written by listener thread, read by worker).
        self._listener_status_event = threading.Event()
        self._listener_info: dict | None = None
        self._listener_error: str | None = None

        self._worker = threading.Thread(target=self._run, name="ellie-worker", daemon=True)

    # ================================================================ lifecycle
    def start(self) -> None:
        self._worker.start()

    def request_stop(self) -> None:
        """Non-blocking stop request (safe from the HUD close handler / any thread)."""
        self._shutdown.set()
        try:
            self.tts.stop()
        except Exception:
            pass
        self._events.put(("shutdown",))

    def shutdown(self) -> None:
        """Stop listener/worker and release audio resources. Safe to call twice."""
        self.request_stop()
        listener = self.listener
        if listener is not None:
            try:
                listener.stop(timeout=2.0)
            except Exception:
                log.debug("Listener stop failed", exc_info=True)
        worker = self._worker
        if worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        try:
            self.tts.shutdown()
        except Exception:
            log.debug("TTS shutdown failed", exc_info=True)
        if config.MEMORY_ENABLED:
            self.memory.extract()
        log.info("Assistant stopped.")

    @property
    def is_paused(self) -> bool:
        with self._gen_lock:
            return self._paused

    def _notify_paused(self, paused: bool) -> None:
        if self._on_paused_change is not None:
            try:
                self._on_paused_change(paused)
            except Exception:
                log.debug("on_paused_change failed", exc_info=True)

    def _notify_mode_change(self, mode: str) -> None:
        if self._on_mode_change is not None:
            try:
                self._on_mode_change(mode)
            except Exception:
                log.debug("on_mode_change failed", exc_info=True)

    def set_model_mode(self, mode: str) -> str:
        """Persist and apply the model mode (used by tray menu and voice commands)."""
        normalized = model_control.set_mode(mode)
        self._notify_mode_change(normalized)
        return normalized

    @staticmethod
    def _mode_confirmation(mode: str) -> str:
        if mode == "gemini":
            return "Gemini mode on. I'll use Qwen if Gemini fails."
        if mode == "qwen":
            return "Qwen mode on. I'll only use Qwen."
        return "Auto mode on. I'll try Gemini first and use Qwen only if Gemini fails."

    def _log_model_reply(self, mode: str, backend: str, reason: str, started: float) -> int:
        latency_ms = int((time.perf_counter() - started) * 1000)
        log.info(
            "REPLY mode=%s backend=%s reason=%s latency_ms=%d",
            mode,
            backend or "none",
            reason,
            latency_ms,
        )
        return latency_ms

    def _flash_hud(self, duration: float = 1.5) -> None:
        """Briefly show HUD to confirm a toggle, then hide if still idle/paused."""
        with self._gen_lock:
            self._toggle_hide_gen += 1
            flash_gen = self._toggle_hide_gen
            wake_gen = self._generation
        self.hud.show("toggle_flash")

        def _hide_later() -> None:
            if self._shutdown.wait(duration):
                return
            with self._gen_lock:
                if flash_gen != self._toggle_hide_gen or wake_gen != self._generation:
                    return
            self.hud.hide()

        threading.Thread(target=_hide_later, name="ellie-hud-flash", daemon=True).start()

    def pause_listening(self, *, notify_hud: bool = True) -> None:
        with self._gen_lock:
            self._paused = True
            self._generation += 1
        try:
            self.tts.stop()
        except Exception:
            pass
        if self.listener is not None:
            self.listener.set_paused(True)
        self.hud.clear_followup_countdown()
        self.hud.set_status("Paused", "Paused — press Ctrl+Alt+E to resume")
        self._notify_paused(True)
        log.info("Listening paused.")
        if notify_hud:
            self._flash_hud(1.4)
        else:
            self.hud.hide()

    def resume_listening(self, *, notify_hud: bool = True) -> None:
        with self._gen_lock:
            self._paused = False
        if self.listener is not None:
            self.listener.set_paused(False)
        self.hud.set_status("Idle", self._base_listening_detail())
        self._notify_paused(False)
        log.info("Listening resumed.")
        if self.listener is not None:
            self.listener.resume_wake()
        if notify_hud:
            self._flash_hud(1.4)
        else:
            self.hud.hide()

    def toggle_listening(self) -> None:
        if self.is_paused:
            self.resume_listening(notify_hud=True)
        else:
            self.pause_listening(notify_hud=True)

    # ============================================================ helper methods
    def _current_gen(self) -> int:
        with self._gen_lock:
            return self._generation

    def _base_listening_detail(self) -> str:
        info = self._listener_info or {}
        wake_ok = bool(info.get("wake_word_ok"))
        hotkey_ok = bool(info.get("hotkey_ok"))
        hotkey = config.HOTKEY.upper()
        if wake_ok and hotkey_ok:
            return f"Say 'Hey {config.APP_NAME}' or press {hotkey}"
        if wake_ok:
            return f"Say 'Hey {config.APP_NAME}'"
        if hotkey_ok:
            return f"Press {hotkey} to talk"
        return "Audio is unavailable"

    def _restore_listening(self, gen: int | None = None, detail: str | None = None) -> None:
        if self._shutdown.is_set():
            return
        if gen is not None and gen != self._current_gen():
            return
        listener = self.listener
        if listener is not None:
            listener.resume_wake()
        self.hud.clear_followup_countdown()
        if self.is_paused:
            self.hud.set_status("Paused", "Paused — press Ctrl+Alt+E to resume")
            self.hud.hide()
            return
        self.hud.set_status("Idle", detail if detail is not None else self._base_listening_detail())
        self.hud.hide()

    def _start_followup(self, gen: int) -> None:
        if self._shutdown.is_set() or self.is_paused or gen != self._current_gen():
            return
        listener = self.listener
        if listener is None or not listener.is_alive:
            self._restore_listening(gen)
            return
        duration = float(config.FOLLOWUP_SECONDS)
        if duration <= 0.0:
            self._restore_listening(gen)
            return
        log.info("FOLLOWUP_START (duration=%.1fs, generation=%s).", duration, gen)
        popup_debug.event("FOLLOWUP_START", duration=duration, gen=gen)
        self.hud.set_status("Listening", f"Listening for follow-up... {int(duration)}s")
        self.hud.start_followup_countdown(duration)
        self.hud.show("followup_start")
        listener.start_followup(gen, duration_seconds=duration)

    def _on_followup_speech(self, gen: int) -> None:
        if gen != self._current_gen() or self._shutdown.is_set():
            return
        popup_debug.event("FOLLOWUP_SPEECH", gen=gen)
        self.hud.clear_followup_countdown()
        self.hud.set_status("Listening", "Listening...")
        self.hud.show("followup_speech")

    # ---------------------------------------------------------- listener callbacks
    def _on_wake(self, source: str) -> int:
        """Called on the listener thread when wake word / F9 fires."""
        with self._gen_lock:
            self._generation += 1
            gen = self._generation
        popup_debug.event("ON_WAKE", source=source, gen=gen)
        # Interrupt speech immediately; the worker's speak() call returns at once.
        self.tts.stop()
        self.hud.clear_followup_countdown()
        if source == "hotkey":
            detail = f"{config.HOTKEY.upper()} pressed - recording, speak now"
        else:
            detail = "Wake word heard - recording, speak now"
        self.hud.set_status("Listening", detail)
        self.hud.show("f9" if source == "hotkey" else "wake_word")
        print(f"\n[Ellie] {('Push-to-talk' if source == 'hotkey' else 'Wake word')} - listening...")
        return gen

    def _on_wake_verify(self, seq: int, audio, custom_score: float = 0.0) -> None:
        self._events.put(("wake_verify", seq, audio, float(custom_score)))

    def _handle_wake_verify(self, seq: int, audio, custom_score: float = 0.0) -> None:
        listener = self.listener
        if self._shutdown.is_set() or listener is None:
            return
        accepted = False
        reason = "error"
        text = ""
        no_speech_prob = 0.0
        backend = "sensevoice" if self._verify_backend == "sensevoice" else "whisper"
        stt_ok = False
        started = time.perf_counter()
        rms, peak, voiced_seconds = _verify_audio_stats(audio)
        verify_audio, gain = _normalize_verify_gain(audio)
        try:
            clip_path = _save_verify_clip(seq, verify_audio)
            log.info(
                "WAKE_VERIFY_AUDIO (seq=%s, file=%s, rms=%.4f, peak=%.3f, gain=%.2f, voiced_seconds=%.2f).",
                seq,
                clip_path,
                rms,
                peak,
                gain,
                voiced_seconds,
            )
        except Exception as exc:
            log.warning("WAKE_VERIFY_SAVE_ERROR (seq=%s): %s", seq, exc)

        if backend == "sensevoice" and self.sense_voice is not None:
            try:
                text = self.sense_voice.transcribe(verify_audio)
                text = " ".join((text or "").split()).strip()
                stt_ok = True
            except Exception as exc:
                # Fall back to Whisper verify; log the exact SenseVoice error.
                backend = "whisper_fallback"
                text = ""
                log.warning(
                    "SENSEVOICE_VERIFY_FAILED (seq=%s): %s: %s; falling back to Whisper.",
                    seq,
                    type(exc).__name__,
                    exc,
                )
                try:
                    result = self.stt.transcribe(
                        verify_audio,
                        language=str(getattr(config, "WAKE_VERIFY_LANGUAGE", "en")),
                        prompt=str(getattr(config, "WAKE_VERIFY_INITIAL_PROMPT", "Hey Ellie")),
                        no_speech_threshold=float(
                            getattr(config, "WAKE_VERIFY_NO_SPEECH_THRESHOLD", 0.2)
                        ),
                    )
                    text = " ".join((result.text or "").split()).strip()
                    no_speech_prob = float(getattr(result, "no_speech_prob", 0.0) or 0.0)
                    stt_ok = True
                except Exception as exc2:
                    reason = "error"
                    log.warning(
                        "WHISPER_VERIFY_FALLBACK_FAILED (seq=%s): %s: %s",
                        seq,
                        type(exc2).__name__,
                        exc2,
                    )
        else:
            try:
                result = self.stt.transcribe(
                    verify_audio,
                    language=str(getattr(config, "WAKE_VERIFY_LANGUAGE", "en")),
                    prompt=str(getattr(config, "WAKE_VERIFY_INITIAL_PROMPT", "Hey Ellie")),
                    no_speech_threshold=float(
                        getattr(config, "WAKE_VERIFY_NO_SPEECH_THRESHOLD", 0.2)
                    ),
                )
                text = " ".join((result.text or "").split()).strip()
                no_speech_prob = float(getattr(result, "no_speech_prob", 0.0) or 0.0)
                stt_ok = True
            except Exception as exc:
                reason = "error"
                log.warning(
                    "WHISPER_VERIFY_FAILED (seq=%s): %s: %s",
                    seq,
                    type(exc).__name__,
                    exc,
                )

        latency_ms = int((time.perf_counter() - started) * 1000)
        log.info(
            "WAKE_VERIFY_STT (seq=%s, backend=%s, latency_ms=%d, text=%r).",
            seq,
            backend,
            latency_ms,
            text,
        )
        if stt_ok:
            accepted, reason = _match_wake_verify_text(text)
            if accepted:
                alias, remainder = parse_wake_alias(text)
                log.info(
                    "WAKE_ALIAS_MATCH (source=verification, alias=%r, remainder=%r).",
                    alias,
                    remainder,
                )
        log.info(
            "WAKE_VERIFY (seq=%s, backend=%s, latency_ms=%d, text=%r, no_speech_prob=%.3f, "
            "custom_score=%.3f, voiced_seconds=%.2f, reason=%s, accepted=%s).",
            seq,
            backend,
            latency_ms,
            text,
            no_speech_prob,
            float(custom_score),
            voiced_seconds,
            reason,
            accepted,
        )
        popup_debug.set_context(
            last_wake_score=float(custom_score),
            last_custom_score=float(custom_score),
            last_transcript=text,
            last_verify=(
                f"seq={seq} accepted={accepted} reason={reason} text={text!r} "
                f"score={float(custom_score):.3f} voiced={voiced_seconds:.2f} "
                f"rms={rms:.4f} peak={peak:.3f}"
            ),
        )
        popup_debug.event(
            "WAKE_VERIFY_RESULT",
            seq=seq,
            accepted=accepted,
            reason=reason,
            text=text,
            score=float(custom_score),
            voiced_seconds=voiced_seconds,
            rms=rms,
            peak=peak,
            backend=backend,
        )
        _append_verify_history(float(custom_score), text, accepted, reason)
        if self._shutdown.is_set():
            return
        listener.submit_wake_verification(seq, accepted)

    def _on_utterance(self, gen: int, audio) -> None:
        self._events.put(("utterance", gen, audio))

    def submit_typed_command(self, text: str) -> None:
        command = " ".join((text or "").split()).strip()
        if not command or self._shutdown.is_set():
            return
        with self._gen_lock:
            self._generation += 1
            gen = self._generation
        self.tts.stop()
        self.hud.clear_followup_countdown()
        self._events.put(("typed_command", gen, command))

    def cancel_transcript_review(self, generation: int) -> None:
        if self._shutdown.is_set():
            return
        self._events.put(("transcript_review_cancel", int(generation)))

    def _queue_timer_done(self) -> None:
        if self._shutdown.is_set():
            return
        log.info("Timer completed; queueing spoken notification.")
        self._events.put(("timer_done",))

    def _on_cancel(self, gen: int, reason: str) -> None:
        self._events.put(("cancel", gen, reason))

    def _on_listener_error(self, message: str) -> None:
        self._listener_error = message
        self._events.put(("error", message))
        self._listener_status_event.set()

    def _on_listener_ready(self, info: dict) -> None:
        self._listener_info = info
        self._listener_status_event.set()

    # ================================================================== worker
    def _run(self) -> None:
        log.info("Worker started.")
        try:
            if not self._startup():
                return
            self._event_loop()
        except Exception:
            log.exception("Unexpected worker crash")
            print("[Ellie] Unexpected error in the assistant worker. See the log above. Restart Ellie.")
            self.hud.set_status("Error", "Unexpected error - see console. Restart Ellie.")
        finally:
            log.info("Worker finished.")

    def _preload_whisper(self) -> None:
        try:
            self.stt.load()
            log.info("Whisper STT preloaded in background.")
        except Exception as exc:
            log.warning("Whisper background preload failed: %s", exc)

    def _preload_sense_voice(self) -> None:
        try:
            self.sense_voice.load()
            log.info("SenseVoice verify STT preloaded in background.")
        except Exception as exc:
            log.warning(
                "SenseVoice background preload failed (%s: %s); wake verify will use Whisper fallback if needed.",
                type(exc).__name__,
                exc,
            )

    def _make_command_handler(self) -> LocalCommandHandler:
        tts = getattr(self, "tts", None)
        return LocalCommandHandler(
            on_timer_done=self._queue_timer_done,
            on_vram_needed=getattr(tts, "acquire_vram", None),
            on_vram_released=getattr(tts, "release_vram", None),
        )

    def _startup(self) -> bool:
        self.hud.set_status("Starting", "Starting up...")

        # 0) Warm the XTTS voice once in the background; Edge TTS is the fallback.
        try:
            self.tts.preload()
            log.info("XTTS voice preload started in background (fp32, stays resident).")
        except Exception as exc:  # noqa: BLE001
            log.error("XTTS preload could not start: %s", exc)

        # 1) Local command handler (Start Menu scan).
        startup_notes: list[str] = []
        try:
            self.command_handler = self._make_command_handler()
        except Exception as exc:
            self.command_handler = None
            log.exception("Could not initialize local commands")
            print(f"[Ellie] Local commands could not be initialized: {exc}")

        # 2) Whisper STT is lazy-loaded on first utterance and auto-unloaded after 5 min idle.
        log.info("Whisper STT set to lazy-load (model=%s); wake word stays resident.", config.WHISPER_MODEL)

        # 3) Chat backends: Gemini first, with explicit Qwen mode and error fallback.
        log.info(
            "Chat model mode=%s (Qwen url=%s, model=%s, timeout=%.1fs).",
            model_control.get_mode(),
            config.OLLAMA_URL,
            config.OLLAMA_MODEL,
            config.LOCAL_TIMEOUT_SECONDS,
        )
        if not self.chat.is_configured:
            log.warning("GEMINI_API_KEY is missing; Gemini is unavailable, Qwen remains available.")
            if model_control.get_mode() == "gemini":
                startup_notes.insert(
                    0,
                    "Ellie is ready, but the Gemini API key is missing. "
                    "Add GEMINI_API_KEY to the .env file; Qwen will be used if Gemini fails.",
                )
        else:
            try:
                self.chat.warm_up()
                log.info("Gemini chat enabled (model=%s).", self.chat.model_name)
            except GeminiError as exc:
                log.error("Gemini client setup failed: %s", exc)
                print(f"[Ellie] Gemini setup error: {exc}")
                startup_notes.insert(0, f"Gemini chat error: {exc}")

        if self._shutdown.is_set():
            return False

        # 4) Start microphone / wake-word / hotkey listener.
        self.hud.set_status("Starting", "Starting wake word and microphone...")
        self.listener = AudioListener(
            on_wake=self._on_wake,
            on_utterance=self._on_utterance,
            on_cancel=self._on_cancel,
            on_error=self._on_listener_error,
            on_ready=self._on_listener_ready,
            on_followup_speech=self._on_followup_speech,
            on_wake_verify=self._on_wake_verify,
        )
        self.listener.start()

        deadline = time.monotonic() + 180.0
        while not self._listener_status_event.wait(0.2):
            if self._shutdown.is_set():
                return False
            if self.listener is None or not self.listener.is_alive:
                self._fatal_audio_error(
                    "The audio listener stopped before it became ready. Check the console log."
                )
                return False
            if time.monotonic() > deadline:
                self._fatal_audio_error(
                    "Ellie took too long to start listening. The first run may be downloading "
                    "models; check your internet connection and restart Ellie."
                )
                return False

        info = self._listener_info
        if info is None:
            self._fatal_audio_error(
                self._listener_error
                or "I couldn't start the microphone or wake word engine. Close and restart Ellie."
            )
            return False

        if self._shutdown.is_set():
            return False

        # Wake detector is ready: preload Whisper in the background so first verify is instant.
        threading.Thread(
            target=self._preload_whisper, name="ellie-stt-preload", daemon=True
        ).start()
        if self.sense_voice is not None:
            threading.Thread(
                target=self._preload_sense_voice, name="ellie-sensevoice-preload", daemon=True
            ).start()

        # 5) Ready. Stay hidden when idle (silent startup when launched with --hidden).
        self._notify_paused(False)
        notes = list(startup_notes)
        if not info.get("wake_word_ok"):
            notes.append(
                f"The wake word is unavailable. Press {config.HOTKEY.upper()} to talk instead."
            )
        if not info.get("hotkey_ok"):
            notes.append(f"The global {config.HOTKEY.upper()} hotkey is unavailable; use the wake word.")
        has_warnings = bool(notes)
        if not notes:
            notes.append("Hey, I'm Ellie. What's up?")

        announcement = " ".join(notes)
        print(f"[Ellie] {announcement}")
        self.hud.set_reply(announcement)
        if self._shutdown.is_set():
            return False

        # Silent background startup: stay hidden and ready for "Hey Ellie" / F9.
        if self.start_hidden and not has_warnings:
            self._restore_listening(self._current_gen())
            log.info("Ellie ready in background (hidden until wake word or hotkey).")
            return True

        gen = self._current_gen()
        epoch = self.tts.epoch
        if gen != self._current_gen():
            return True
        self.hud.set_status("Speaking", "Tap the hotkey or say the wake word to interrupt")
        self.hud.show("startup")
        self._speak_with_wake_mute(announcement, epoch)
        self._restore_listening(gen)
        return True

    def _on_tts_engine_error(self, message: str) -> None:
        """Surface an XTTS failure in the log and the HUD while Edge TTS takes over."""
        text = " ".join(str(message or "").split())[:200]
        log.error("TTS engine error: %s", text)
        print(f"[Ellie] TTS engine error: {text}")
        if self._shutdown.is_set():
            return
        try:
            self.hud.set_status("Error", text[:160] or "XTTS error - using Edge TTS")
        except Exception:  # noqa: BLE001
            pass

    def _speak_with_wake_mute(self, text: str, epoch: int) -> None:
        """Speak TTS while muting wake detector (+ post-TTS cooldown) to prevent self-trigger."""
        listener = self.listener
        if listener is not None:
            listener.set_speaking_muted(True)
        try:
            self.tts.speak(text, expected_epoch=epoch)
        except TTSError as exc:
            print(f"[Ellie] Text-to-speech error: {exc}")
            if not self._shutdown.is_set():
                self.hud.set_status("Error", str(exc)[:160])
                self.hud.show("tts_error")
                self._shutdown.wait(1.8)
        finally:
            if listener is not None:
                listener.set_speaking_muted(False, cooldown_seconds=config.WAKE_POST_TTS_COOLDOWN_SECONDS)

    def _event_loop(self) -> None:
        last_idle_check = time.monotonic()
        while not self._shutdown.is_set():
            now = time.monotonic()
            if now - last_idle_check >= 15.0:
                last_idle_check = now
                try:
                    self.stt.unload_if_idle(300.0)
                except Exception:
                    log.debug("STT idle unload failed", exc_info=True)
            try:
                event = self._events.get(timeout=0.1)
            except queue.Empty:
                continue
            if self._shutdown.is_set():
                break
            kind = event[0]
            popup_debug.event(
                "ASSISTANT_EVENT",
                kind=kind,
                gen=event[1] if len(event) > 1 else None,
            )
            if kind == "wake_verify":
                try:
                    self._handle_wake_verify(
                        event[1], event[2], event[3] if len(event) > 3 else 0.0
                    )
                except Exception:
                    log.exception("Error while verifying wake word")
                    listener = self.listener
                    if listener is not None:
                        listener.submit_wake_verification(event[1], False)
            elif kind == "timer_done":
                message = "Timer done."
                self.hud.set_reply(message)
                self._speak_reply(message, self._current_gen())
            elif kind == "utterance":
                try:
                    self._process_utterance(event[1], event[2])
                except Exception as exc:
                    log.exception("Error while processing utterance")
                    print(f"[Ellie] Sorry, something went wrong while handling that: {exc}")
                    self.hud.set_status("Error", "Something went wrong - see console")
                    self._shutdown.wait(1.2)
                    self._restore_listening()
            elif kind == "typed_command":
                try:
                    log.info("Typed command received (chars=%d).", len(event[2]))
                    self._process_utterance(event[1], None, typed_text=event[2])
                except Exception as exc:
                    log.exception("Error while processing typed command")
                    print(f"[Ellie] Sorry, something went wrong while handling that: {exc}")
                    self.hud.set_status("Error", "Something went wrong - see console")
                    self._shutdown.wait(1.2)
                    self._restore_listening()
            elif kind == "transcript_review_cancel":
                if event[1] == self._current_gen():
                    log.info("Transcript review cancelled (generation=%s).", event[1])
                    self._restore_listening(event[1])
            elif kind == "cancel":
                if event[1] == self._current_gen():
                    reason = event[2]
                    if reason == "followup_timeout":
                        log.info("FOLLOWUP_TIMEOUT (generation=%s).", event[1])
                    elif reason == "paused":
                        log.info("FOLLOWUP_END (reason=paused, generation=%s).", event[1])
                    else:
                        log.info("Recording cancelled: %s", reason)
                    self._restore_listening(event[1])
            elif kind == "error":
                self._handle_runtime_error(event[1])
            elif kind == "shutdown":
                break

    # --------------------------------------------------------- fatal audio error
    def _fatal_audio_error(self, message: str) -> None:
        print(f"[Ellie] Audio error: {message}")
        self.hud.set_reply(message)
        self.hud.set_status("Error", "Audio unavailable. Fix the issue, then restart Ellie.")
        self.hud.show("audio_error")
        if self._shutdown.is_set():
            return
        epoch = self.tts.epoch
        self._speak_with_wake_mute(message, epoch)
        # Keep the HUD open on the error so the user can read it; close it to hide.

    def _handle_runtime_error(self, message: str) -> None:
        """E.g. wake word failed mid-session while F9 still works."""
        print(f"[Ellie] Audio error: {message}")
        self.hud.set_reply(message)
        gen = self._current_gen()
        epoch = self.tts.epoch
        if gen != self._current_gen() or self._shutdown.is_set():
            return
        self.hud.set_status("Error", "Audio listener problem - see console")
        self.hud.show("runtime_error")
        self._speak_with_wake_mute(message, epoch)
        if self._shutdown.is_set() or gen != self._current_gen():
            return
        listener = self.listener
        if listener is not None and listener.is_alive:
            # The listener is still alive (e.g. wake word engine failed): F9 works.
            listener.resume_wake()
            self.hud.set_status(
                "Idle", f"Press {config.HOTKEY.upper()} to talk (audio listener in fallback mode)"
            )
            self.hud.hide()
        else:
            self.hud.set_status("Error", "Audio listener stopped. Restart Ellie.")
            self.hud.show("runtime_error")

    # ------------------------------------------------------- utterance handling
    def _process_utterance(self, gen: int, audio, *, typed_text: str | None = None) -> None:
        if gen != self._current_gen():
            return

        if typed_text is None:
            self.hud.set_status("Thinking", "Transcribing...")
            try:
                transcript = self.stt.transcribe(audio)
            except SpeechToTextError as exc:
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                log.error("Speech recognition failed: %s", exc)
                print(f"[Ellie] Speech recognition error: {exc}")
                message = (
                    "Speech recognition is down. First run probably needs internet to grab "
                    "the model. Check the console and try again."
                )
                self.hud.set_reply(message)
                self._speak_reply(message, gen)
                return
            text = " ".join((transcript.text or "").split()).strip()
        else:
            text = " ".join(typed_text.split()).strip()
            self.hud.set_status("Thinking", "Processing typed command...")

        if gen != self._current_gen() or self._shutdown.is_set():
            return
        if not text:
            log.info("Empty transcript; returning to listening.")
            self.hud.set_reply("Hello? Didn't catch that. Try again.")
            self._restore_listening(gen)
            return

        alias, remainder = parse_wake_alias(text)
        if alias is not None:
            log.info(
                "WAKE_ALIAS_MATCH (source=utterance, alias=%r, remainder=%r).",
                alias,
                remainder,
            )
            popup_debug.event(
                "WAKE_ALIAS_MATCH",
                source="utterance",
                alias=alias,
                remainder=remainder,
            )
            if not remainder:
                self.hud.set_transcript(text, heard=typed_text is None)
                print(f"You: {text}")
                log.info("Wake alias had no command; opening follow-up listening window.")
                self._start_followup(gen)
                return
            text = remainder

        popup_debug.set_context(last_transcript=text)
        popup_debug.event("TRANSCRIPT", gen=gen, text=text)
        print(f"You: {text}")
        if typed_text is None:
            log.info("Transcript review started (generation=%s).", gen)
            self.hud.set_status("Listening", "Review transcript — auto-sends in 2 seconds")
            self.hud.review_transcript(text, gen, _TRANSCRIPT_REVIEW_SECONDS)
            return

        self.hud.set_transcript(text, heard=False)

        try:
            handled_memory, memory_reply = self.memory.handle_command(text)
        except Exception:
            log.exception("[memory] local profile command failed")
            handled_memory, memory_reply = False, ""
        if handled_memory:
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(memory_reply)
            print(f"Ellie (memory): {memory_reply}")
            self._speak_reply(memory_reply, gen)
            return

        # ---- DISMISS PHRASES: end follow-up immediately ----------------------
        if is_dismiss_phrase(text):
            log.info("FOLLOWUP_END (reason=dismiss, phrase=%r, generation=%s).", text, gen)
            with self._gen_lock:
                self._generation += 1
                new_gen = self._generation
            if self.listener is not None:
                self.listener.cancel_followup()
                self.listener.set_speaking_muted(False, cooldown_seconds=1.5)
                self.listener.resume_wake()
            self.hud.clear_followup_countdown()
            self.hud.set_reply("Okay, back to standby.")
            self.hud.set_status("Idle", "Standby — say 'Hey Ellie' or press F9")
            self.hud.hide()
            return

        # ---- MODEL MODE SWITCH (local, never calls a model) -------------------
        requested_mode = model_control.parse_mode_command(text)
        if requested_mode is not None:
            try:
                active_mode = self.set_model_mode(requested_mode)
            except Exception as exc:
                log.exception("Could not switch model mode")
                reply = f"Couldn't switch to {requested_mode} mode: {exc}"
            else:
                reply = self._mode_confirmation(active_mode)
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(reply)
            print(f"Ellie (mode): {reply}")
            self._speak_reply(reply, gen)
            return

        # ---- SCREEN VISION (explicit trigger only, temp JPEG deleted) --------
        if is_screen_vision_query(text):
            vision_mode = model_control.get_mode()
            if vision_mode == "qwen" or (
                vision_mode == "auto" and not model_control.is_online()
            ):
                if vision_mode == "qwen":
                    msg = (
                        "Qwen mode's on, and Qwen's blind to screens. "
                        "Switch to Gemini or auto."
                    )
                else:
                    msg = (
                        "I'm offline, so I can't see your screen. "
                        "Qwen can't see images either."
                    )
                log.info("VISION_SKIPPED (mode=%s, reason=%s).", vision_mode, "forced" if vision_mode == "qwen" else "offline")
                self.hud.set_reply(msg)
                self._speak_reply(msg, gen)
                return
            log.info("VISION_TRIGGER (generation=%s).", gen)
            if not self.chat.is_configured:
                msg = "No Gemini API key in the dot env file. I can't see your screen without it."
                self.hud.set_reply(msg)
                self._speak_reply(msg, gen)
                return
            self.hud.set_status("Looking", "Looking at your screen...")
            self.hud.show("vision")
            try:
                image_bytes = capture_screen_jpeg(max_width=1280, quality=75)
                log.info("VISION_CAPTURE_OK (bytes=%d, generation=%s).", len(image_bytes), gen)
                reply = self.chat.chat_with_image(text, image_bytes, mime_type="image/jpeg")
                log.info("VISION_REPLY_OK (chars=%d, generation=%s).", len(reply), gen)
            except Exception as exc:
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                log.error("VISION_ERROR (generation=%s): %s", gen, exc)
                fallback = "Wow. Asked me to look, then blindfolded me. Try again."
                self.hud.set_reply(fallback)
                self._speak_reply(fallback, gen)
                return
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(reply)
            print(f"Ellie (vision): {reply}")
            self._speak_reply(reply, gen)
            return

        # ---- LOCAL COMMANDS FIRST (never calls Gemini) ----------------------
        voice_cmd = model_control.parse_voice_command(text)
        if voice_cmd is not None:
            if voice_cmd == "unload":
                if self.tts._xtts_state == "idle":
                    reply = "Voice model is already unloaded."
                else:
                    vram_before = self.tts.get_vram_mib()
                    self.tts.unload_xtts()
                    vram_after = self.tts.get_vram_mib()
                    reply = f"Voice unloaded. VRAM: {vram_before:.0f}MB -> {vram_after:.0f}MB."
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                self.hud.set_reply(reply)
                self.hud.set_status("Idle", "Voice model unloaded")
                print(f"Ellie (voice): {reply}")
                self._speak_reply(reply, gen)
                return
            elif voice_cmd == "load":
                if self.tts._xtts_state == "ready":
                    reply = "Voice model is already loaded."
                else:
                    self.hud.set_status("Loading", "Loading voice model...")
                    self.tts.preload()
                    def _wait_for_voice():
                        if self.tts._xtts_ready_event.wait(timeout=60):
                            if self.tts._xtts_state == "ready":
                                self.hud.set_reply("Voice model ready.")
                                self.tts.speak("ready")
                    threading.Thread(target=_wait_for_voice, daemon=True).start()
                    reply = "Loading voice model now."
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                self.hud.set_reply(reply)
                self._speak_reply(reply, gen)
                return

        if self.command_handler is None:
            try:
                self.command_handler = self._make_command_handler()
            except Exception:
                log.exception("Local command handler unavailable")
                self.command_handler = None

        if self.command_handler is not None:
            self.hud.set_status("Thinking", "Running local command...")
            result: CommandResult = self.command_handler.handle(text)
            if result.handled:
                reply = " ".join((result.message or "Done.").split())
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                self.hud.set_reply(reply)
                print(f"Ellie (local): {reply}")
                self._speak_reply(reply, gen)
                return

        # ---- CHAT: Gemini first; Qwen is explicit or an error fallback -------
        started = time.perf_counter()
        mode = model_control.get_mode()

        def _ask_qwen() -> tuple[str | None, Exception | None]:
            target = "Asking Qwen..." if mode == "qwen" else "Asking Qwen fallback..."
            self.hud.set_status("Thinking", target)
            tts = getattr(self, "tts", None)
            acquire = getattr(tts, "acquire_vram", None)
            release = getattr(tts, "release_vram", None)
            if callable(acquire):
                try:
                    acquire("qwen")
                except Exception:  # noqa: BLE001
                    log.debug("Could not yield VRAM for Qwen", exc_info=True)
            try:
                qwen_reply = self.local_chat.chat(text, self.chat.history_messages())
                if not qwen_reply:
                    raise OllamaError("empty reply")
                self.chat.add_turn(text, qwen_reply)
                return qwen_reply, None
            except Exception as exc:
                log.warning("Qwen chat failed: %s", exc)
                return None, exc
            finally:
                if callable(release):
                    try:
                        release("qwen")
                    except Exception:  # noqa: BLE001
                        log.debug("Could not release VRAM after Qwen", exc_info=True)

        reply: str | None = None
        backend = ""
        reason = ""
        gemini_fallback_error: str | None = None

        if mode == "qwen":
            backend, reason = "qwen", "forced"
            reply, qwen_exc = _ask_qwen()
            if reply is None:
                self._log_model_reply(mode, backend, reason, started)
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                message = (
                    f"Qwen's not answering ({qwen_exc}). Qwen mode is forced, "
                    "so no Gemini. Check that Ollama is running."
                )
                log.error("Forced Qwen reply failed: %s", qwen_exc)
                print(f"[Ellie] Qwen error: {qwen_exc}")
                self.hud.set_reply(message)
                self._speak_reply(message, gen)
                return
        else:
            backend = "gemini"
            reason = "forced" if mode == "gemini" else "auto"
            self.hud.set_status("Thinking", "Asking Gemini...")
            try:
                reply = self.chat.chat(text)
            except GeminiError as exc:
                gemini_fallback_error = str(exc)
                log.warning("Gemini error: %s; using Qwen.", gemini_fallback_error)
                self.hud.set_status("Thinking", f"Gemini error: {gemini_fallback_error}; using Qwen.")
                backend, reason = "qwen", "fallback"
                reply, qwen_exc = _ask_qwen()
                if reply is None:
                    self._log_model_reply(mode, backend, reason, started)
                    if gen != self._current_gen() or self._shutdown.is_set():
                        return
                    message = f"Gemini error: {gemini_fallback_error}; using Qwen failed: {qwen_exc}"
                    log.error("Qwen fallback failed after Gemini error (%s): %s", gemini_fallback_error, qwen_exc)
                    print(f"[Ellie] Chat fallback error: {message}")
                    self.hud.set_reply(message)
                    self._speak_reply(message, gen)
                    return

        # Defense in depth: no LLM may claim a PC action that local code never ran.
        reply = guard_llm_action_reply(text, reply)
        try:
            self.memory.record_turn(text, reply, self.chat.history_messages())
        except Exception:
            log.exception("[memory] turn processing failed")

        latency_ms = self._log_model_reply(mode, backend, reason, started)
        log.info("BRAIN=%s latency_ms=%d", backend, latency_ms)
        if gen != self._current_gen() or self._shutdown.is_set():
            log.info(
                "Discarding stale %s reply (generation %s, current %s).",
                backend,
                gen,
                self._current_gen(),
            )
            return
        if gemini_fallback_error is not None:
            self.hud.set_reply(f"Gemini error: {gemini_fallback_error}; using Qwen.\n\n{reply}")
        else:
            self.hud.set_reply(reply)
        print(f"Ellie ({backend}): {reply}")
        self._speak_reply(reply, gen)

    # -------------------------------------------------------------- speak reply
    def _speak_reply(self, reply: str, gen: int) -> None:
        if gen != self._current_gen() or self._shutdown.is_set():
            return
        # Capture the TTS epoch before the final generation check. If a new wake
        # happens after this point, wake -> tts.stop() bumps the epoch and
        # speak(expected_epoch=epoch) refuses to play the stale reply.
        epoch = self.tts.epoch
        if gen != self._current_gen():
            return
        hotkey = config.HOTKEY.upper()
        popup_debug.event("SPEAK_START", gen=gen, chars=len(reply))
        self.hud.set_status("Speaking", f"Say 'Hey {config.APP_NAME}' or press {hotkey} to interrupt")
        self.hud.show("speaking")
        listener = self.listener
        if listener is not None:
            listener.set_speaking_muted(True)
        try:
            self.tts.speak(reply, expected_epoch=epoch)
        except TTSError as exc:
            print(f"[Ellie] Text-to-speech error: {exc}")
            if gen == self._current_gen() and not self._shutdown.is_set():
                self.hud.set_status("Error", str(exc)[:160])
                self.hud.show("tts_error")
                self._shutdown.wait(1.8)
                self._restore_listening(gen, f"Voice output unavailable - see console. {self._base_listening_detail()}")
            return
        finally:
            if listener is not None:
                listener.set_speaking_muted(False, cooldown_seconds=config.WAKE_POST_TTS_COOLDOWN_SECONDS)
        if self._shutdown.is_set() or gen != self._current_gen():
            return
        self._start_followup(gen)


if __name__ == "__main__":
    # The real entry point is ellie.py (it owns the Tk main thread).
    print("Run 'python ellie.py' to start Ellie with the HUD.")
