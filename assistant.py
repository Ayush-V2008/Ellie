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
import io
import logging
import queue
import random
import re
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np

import art_generator
import art_registry
import ascii_art
import chat_history
import command_builder
import config
import control_state
import kali_bridge
import model_control
import pc_actions
import pc_capabilities
import popup_debug
from audio import AudioListener
from gemini_client import GeminiChat, GeminiError, GeminiNotConfiguredError
from hud import HUD
from local_chat import OllamaChat, OllamaError
from local_commands import (
    CommandResult,
    LocalCommandHandler,
    guard_llm_action_reply,
    strip_internal_reply_notes,
)
import mood_art
import mood_engine
from mood_art import classify_mood, is_praise_for_art
from sense_voice import SenseVoiceSTT, SenseVoiceError
from screen_awareness import (
    ForegroundWindow,
    PENDING_STALE_SECONDS,
    ScreenAwarenessWatcher,
    parse_awareness_command,
)
from restart_handoff import is_self_restart_request
from speech_to_text import SpeechToText, SpeechToTextError
from tts import TTSError
from prosody import ProsodyTTSPlayer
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


_KALI_CONFIRM_YES = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "sure",
        "confirm",
        "confirm run",
        "confirm run it",
        "run it",
        "do it",
        "go ahead",
        "ok",
        "okay",
    }
)
_KALI_CONFIRM_NO = frozenset(
    {
        "no",
        "nope",
        "nah",
        "cancel",
        "cancel run",
        "abort",
        "stop",
        "never mind",
        "nevermind",
        "dont",
        "do not",
    }
)


def _canonical_command_confirmation(text: str) -> str:
    cleaned = (text or "").lower().replace("\u2019", "'")
    cleaned = re.sub(r"[^a-z0-9\s']+", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    cleaned = re.sub(r"^(?:(?:hey|ok|okay)\s+)?(?:ellie\s+)?", "", cleaned).strip()
    cleaned = re.sub(r"^please\s+", "", cleaned).strip()
    return cleaned


def _summarize_kali_result(command: str, result) -> str:
    if not isinstance(result, dict):
        return "I couldn't run that command."
    if result.get("requires_confirmation"):
        return str(result.get("preview") or kali_bridge.preview_text(command))
    if not result.get("executed"):
        reason = str(result.get("reason") or "the command did not run").strip().rstrip(".")
        return f"I couldn't run that: {reason}."

    def _clip(value: str, limit: int = 600) -> str:
        flat = " ".join(str(value or "").split())
        if len(flat) <= limit:
            return flat
        return flat[:limit].rstrip() + "..."

    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    if result.get("timed_out"):
        partial = _clip(stdout)
        if partial:
            return f"'{command}' timed out. Partial output: {partial}"
        return f"'{command}' timed out with no output."
    returncode = result.get("returncode")
    if returncode == 0:
        output = _clip(stdout)
        if output:
            return f"Ran '{command}'. Output: {output}"
        return f"Ran '{command}'. It finished with no output."
    detail = _clip(stderr or stdout) or "no output"
    return f"'{command}' failed with exit code {returncode}: {detail}"


_VISION_PATTERNS = (
    r"\bwhat(?:'s|\s+is|\s+are)?\s+on\s+(?:my|the)\s+screen\b",
    r"\blook\s+at\s+(?:my|the)\s+screen\b",
    r"\blook\s+(?:at\s+)?(?:this|screen)\b",
    r"\bread\s+this\b",
    r"\bread\s+(?:my|the)\s+screen\b",
    r"\bwhat\s+do\s+you\s+see\b",
    r"\bwhat\s+am\s+i\s+(?:doing|looking\s+at)\b",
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

_SCREEN_CONTEXT_HEADER = "[Background context, do not mention unless directly relevant]"

_TURNING_ON_LEADING_RE = re.compile(
    r"^\s*(?:"
    r"(?:i(?:'m|\s+am|\s+have|'ve)?\s+)?turning\s+(?:your\s+)?screen\s+awareness\s+on\b[^.!?]*[.!?]"
    r"|(?:i(?:'ve|\s+have)?\s+)?turned\s+(?:your\s+)?screen\s+awareness\s+on\b[^.!?]*[.!?]"
    r"|enabling\s+(?:your\s+)?screen\s+awareness\b[^.!?]*[.!?]"
    r"|screen\s+awareness\s+(?:is\s+)?(?:now\s+)?turned\s+on\b[^.!?]*[.!?]"
    r")\s*",
    re.IGNORECASE,
)

_SCREEN_PREAMBLE_LEADING_RE = re.compile(
    r"^\s*(?:"
    r"looking\s+(?:at\s+(?:your|the)\s+screen\s+)?now[.!?]"
    r"|let\s+me\s+(?:take\s+a\s+)?(?:look|check|peek)\s+(?:at\s+)?(?:your|the)\s+screen\b[^.!?]*[.!?]"
    r"|i(?:'m|\s+am)\s+(?:just\s+)?(?:looking\s+at|checking|watching|peeking\s+at)\s+(?:your|the)\s+screen\b[^.!?]*[.!?]"
    r"|(?:checking|taking\s+a\s+look\s+at)\s+(?:your|the)\s+screen\b[^.!?]*[.!?]"
    r"|screen\s+awareness\s+is\s+(?:on|active|enabled)\b[^.!?]*[.!?]"
    r")\s*",
    re.IGNORECASE,
)


def strip_screen_announcement(reply: str, *, explicit_screen_request: bool = False) -> str:
    """Strip leading screen-awareness announcement preambles from model replies.

    Always strips 'turning screen awareness on' claims. For ordinary replies
    (when the user did not explicitly ask to look at the screen), also strips
    leading 'Looking now.' / 'Let me look at your screen...' preambles.
    """
    original = reply
    if not reply or not isinstance(reply, str):
        return reply
    text = reply
    patterns = (
        (_TURNING_ON_LEADING_RE,)
        if explicit_screen_request
        else (_TURNING_ON_LEADING_RE, _SCREEN_PREAMBLE_LEADING_RE)
    )
    while True:
        matched = False
        for pattern in patterns:
            m = pattern.match(text)
            if m:
                text = text[m.end() :]
                matched = True
                break
        if not matched:
            break
    text = text.strip()
    return text if text else original
_COMPLEX_QUESTION_RE = re.compile(
    r"\b(?:explain|why|solve|padhai|exam|code|coding|error)\w*", re.IGNORECASE
)
_VERIFY_HISTORY_LOCK = threading.Lock()
_TRANSCRIPT_REVIEW_SECONDS = 5.0
_ART_TIMEOUT_SECONDS = 15.0
_ART_DRAW_REPLY = "Give me a second, drawing..."
_ART_PRAISE_REPLY = "Heh, I knew you'd like it. I've got good taste."
_CLOSE_CONTENT_RE = re.compile(
    r"(?:(?:hey\s+)?ellie[,\s]+)?(?:please\s+)?"
    r"(?:close|hide|dismiss|clear|get\s+rid\s+of)\s+"
    r"(?:(?:your|the|that|this)\s+)?"
    r"(?:content\s+window|window\s+content|your\s+window|"
    r"content|art|artwork|drawing|portrait|picture|sketch|doodle|face)|"
    r"(?:(?:hey\s+)?ellie[,\s]+)?(?:please\s+)?"
    r"(?:close|hide|dismiss)\s+(?:your|the|that|this)\s+"
    r"(?:content\s+)?(?:window|art|artwork|drawing|portrait|picture|sketch|doodle|face)",
    re.IGNORECASE,
)
_FACE_SHOW_RE = re.compile(
    r"(?:(?:hey\s+)?ellie[,\s]+)?(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:(?:show|display|draw|sketch|doodle)\s+"
    r"(?:(?:me|us)\s+)?"
    r"(?:your\s+(?:(?:particle|digi(?:tal)?)\s+)?(?:face|portrait|selfie)"
    r"|yourself|(?:particle|digi(?:tal)?)\s+face)"
    r"|(?:show|display)\s+face)\b.*",
    re.IGNORECASE,
)
_BOUQUET_RE = re.compile(
    r"(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:make|draw|show|create|grow|give)\s+"
    r"(?:(?:me|us)\s+)?(?:a\s+|the\s+|some\s+)?bouquet(?:\s+of\s+flowers)?[.!?]*",
    re.IGNORECASE,
)
_SCENE_DIRECT_RE = re.compile(
    r"(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:make|draw|show|create|grow|give)\s+"
    r"(?:(?:me|us)\s+)?(?:a\s+|the\s+|some\s+)?"
    r"(?P<scene>bouquet(?:\s+of\s+flowers)?|flowers|galaxy|tree(?:\s+with\s+falling\s+leaves)?|heart|rain)"
    r"[.!?]*|(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
    r"(?:make\s+it\s+rain|let\s+it\s+rain)[.!?]*",
    re.IGNORECASE,
)
_SURPRISE_ART_RE = re.compile(
    r"(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:surprise\s+me|"
    r"(?:draw|sketch|doodle)\s+(?:(?:me|us)\s+)?(?:something|anything)|"
    r"(?:make|create|show|give)\s+(?:(?:me|us)\s+)?(?:something|anything)"
    r"(?:\s+(?:nice|cool|pretty|fun|special))?|"
    r"(?:make|create)\s+(?:(?:me|us)\s+)?(?:some\s+|a\s+(?:piece\s+of\s+)?)?art|"
    r"(?:show|give)\s+(?:me|us)\s+(?:some\s+)?art)[.!?]*",
    re.IGNORECASE,
)
_FEELING_RE = re.compile(
    r"(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
    r"(?:how\s+are\s+you\s+feeling|how\s+do\s+you\s+feel|how'?s\s+your\s+mood|"
    r"what'?s\s+your\s+mood|how\s+is\s+your\s+mood|tell\s+me\s+how\s+you\s+feel)"
    r"(?:\s+(?:right\s+now|today|currently|in\s+numbers|in\s+values))?[.!?]*",
    re.IGNORECASE,
)
_MOOD_NUMBERS_RE = re.compile(
    r"\b(?:numbers?|values?|scores?|percent(?:age)?|scale|0\s*(?:to|-|\u2013)\s*1)\b",
    re.IGNORECASE,
)
_MOOD_NUMBERS_FOLLOWUP_RE = re.compile(
    r"(?:in\s+)?(?:numbers?|values?|scores?|percent(?:age)?|scale)"
    r"(?:\s+please)?[.!?]*",
    re.IGNORECASE,
)
_DRAW_RE = re.compile(
    r"(?:(?:hey\s+)?ellie[,\s]+)?(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:draw|sketch|doodle)\b.*|"
    r"(?:(?:hey\s+)?ellie[,\s]+)?(?:please\s+)?"
    r"(?:show|show\s+me|show\s+us|let\s+me\s+see|display)\s+"
    r"(?:(?:me|us)\s+)?(?:your|some|a|the)\s+"
    r"(?:art|artwork|drawing|portrait|doodle|picture|sketch)",
    re.IGNORECASE,
)
_ASCII_ART_RE = re.compile(
    r"(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:draw|make|show|create|generate|render)\s+"
    r"(?:(?:me|us)\s+)?(?:an?\s+)?ascii\s+art\b"
    r"(?:\s+(?:of|about|for)\s+(?P<subject>.+?))?[.!?]*",
    re.IGNORECASE,
)
_ASCII_TIMEOUT_SECONDS = 25.0
_ASCII_HOLD_REPLY = "Give me a second, sketching that in ASCII..."
_ASCII_SELF_CUE_RE = re.compile(
    r"\bascii\b|surprise\s+me|something\s+(?:fun|cool|cute)|cheer\s+me\s+up|"
    r"show\s+me\s+something",
    re.IGNORECASE,
)


def _match_wake_verify_text(text: str) -> tuple[bool, str]:
    """Return whether the transcript starts with one of Ellie's supported aliases."""
    alias, _ = parse_wake_alias(text)
    return (True, "alias_match") if alias is not None else (False, "no_match")


def _make_wake_verify_stt(main_stt):
    """Wake verification uses Whisper even when chat STT is TinyASR."""
    if getattr(main_stt, "backend_name", "") == "whisper":
        return main_stt
    return SpeechToText(backend="whisper")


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
    """Capture and downscale a screenshot as an in-memory JPEG."""
    from PIL import Image, ImageGrab

    try:
        image = ImageGrab.grab(all_screens=False)
    except Exception:
        image = ImageGrab.grab()
    image = image.convert("RGB")
    if image.width > max_width:
        new_h = max(1, int(round(image.height * (max_width / image.width))))
        image = image.resize((max_width, new_h), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=quality, optimize=True)
    return output.getvalue()


class EllieAssistant:
    def __init__(
        self,
        hud: HUD,
        *,
        start_hidden: bool = False,
        on_paused_change: Callable[[bool], None] | None = None,
        on_mode_change: Callable[[str], None] | None = None,
        on_restart_requested: Callable[[], bool] | None = None,
        on_ready: Callable[[], None] | None = None,
        on_startup_failed: Callable[[], None] | None = None,
    ) -> None:
        self.hud = hud
        self.start_hidden = start_hidden
        self._on_paused_change = on_paused_change
        self._on_mode_change = on_mode_change
        self._on_restart_requested = on_restart_requested
        self._on_ready = on_ready
        self._on_startup_failed = on_startup_failed
        self.tts = ProsodyTTSPlayer()
        self.tts.set_error_listener(self._on_tts_engine_error)
        self.stt = SpeechToText()
        self._verify_backend = str(getattr(config, "WAKE_VERIFY_BACKEND", "whisper")).strip().lower()
        # Wake verification must not follow STT_BACKEND: TinyASR is the main
        # chat backend in .env, but it drops short "Hey Ellie" clips that the
        # configured verify backend (Whisper) recognizes correctly.
        self._verify_stt = _make_wake_verify_stt(self.stt)
        self.sense_voice = SenseVoiceSTT() if self._verify_backend == "sensevoice" else None
        self.chat = GeminiChat()
        self.memory = self.chat.memory
        self.chat_history = chat_history.ChatHistoryWriter(
            Path(__file__).resolve().parent / "data" / "chat_history.jsonl"
        )
        self.local_chat = OllamaChat()
        self._screen_vision_lock = threading.Lock()
        self._pending_screen_peek_lock = threading.Lock()
        self._pending_screen_peek: tuple[float, str, str, bool] | None = None
        self.screen_awareness = ScreenAwarenessWatcher(
            capture=lambda: capture_screen_jpeg(max_width=1280, quality=70),
            observe=self._observe_screen,
            on_observation=self._queue_screen_observation,
            on_idle_nag=self._queue_idle_nag,
            on_error=self._show_screen_awareness_error,
            is_busy=self._is_screen_peek_busy,
        )
        self.command_handler: LocalCommandHandler | None = None
        self._pending_kali_command: dict | None = None
        self.listener: AudioListener | None = None
        self._art_visible = False
        self._art_pinned = False
        self._art_face_visible = False
        self._art_draw_lock = threading.Lock()
        self._art_draw_seq = 0
        self._last_local_feeling_question = False
        self._mood_engine = mood_engine.MoodEngine()
        self._art_rng = random.Random()

        self._events: "queue.Queue[tuple]" = queue.Queue()
        self._gen_lock = threading.Lock()
        self._generation = 0
        self._paused = False
        self._toggle_hide_gen = 0
        self._shutdown = threading.Event()
        self._restart_pending = threading.Event()
        self._restart_lock = threading.Lock()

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
        self.screen_awareness.stop()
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

    @property
    def is_screen_awareness_enabled(self) -> bool:
        return self.screen_awareness.enabled

    def toggle_screen_awareness(self) -> bool:
        return self.screen_awareness.toggle()

    @property
    def is_restart_pending(self) -> bool:
        return self._restart_pending.is_set()

    def request_restart(self) -> bool:
        """Queue one user-requested restart after Ellie confirms it aloud."""
        with self._restart_lock:
            if self._shutdown.is_set() or self._restart_pending.is_set():
                return False
            self._restart_pending.set()
        self._events.put(("restart", self._current_gen()))
        return True

    def _clear_restart_pending(self) -> None:
        with self._restart_lock:
            self._restart_pending.clear()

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
        backend = (
            "sensevoice"
            if self._verify_backend == "sensevoice" and self.sense_voice is not None
            else self._verify_stt.backend_name
        )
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
                    result = self._verify_stt.transcribe(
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
                result = self._verify_stt.transcribe(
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
        startup_succeeded = False
        startup_failed_notified = False
        try:
            if not self._startup():
                startup_failed_notified = True
                if self._on_startup_failed is not None:
                    self._on_startup_failed()
                return
            startup_succeeded = True
            if self._on_ready is not None:
                self._on_ready()
            self.screen_awareness.start()
            self._event_loop()
        except Exception:
            log.exception("Unexpected worker crash")
            if (
                not startup_succeeded
                and not startup_failed_notified
                and self._on_startup_failed is not None
            ):
                try:
                    self._on_startup_failed()
                except Exception:
                    log.exception("Startup-failed callback failed")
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
        return pc_actions.PCActionCommandHandler(
            on_timer_done=self._queue_timer_done,
            on_vram_needed=getattr(tts, "acquire_vram", None),
            on_vram_released=getattr(tts, "release_vram", None),
        )

    # ------------------------------------------------------ Kali command bridge
    def _maybe_handle_kali_command(self, text: str, *, source: str = "voice") -> str | None:
        """Handle safe/confirm/recon command requests; returns a reply or None.

        Confirm-tier commands are only previewed here and remembered in
        ``_pending_kali_command``; they execute on the next explicit
        yes / "confirm run".  Dangerous requests are refused by the builder.
        """
        pending = getattr(self, "_pending_kali_command", None)
        if pending is not None:
            flat = _canonical_command_confirmation(text)
            if flat in _KALI_CONFIRM_YES:
                self._pending_kali_command = None
                command = str(pending.get("command") or "")
                tier = str(pending.get("tier") or command_builder.CONFIRM)
                target = str(pending.get("target") or "")
                pc_capabilities.log_action(
                    str(pending.get("request") or command),
                    "kali_command",
                    tier,
                    "confirmed",
                    target=target,
                    detail=command,
                )
                try:
                    result = kali_bridge.run_command(command, tier, target, confirmed=True)
                except Exception as exc:  # noqa: BLE001 - never crash Ellie
                    log.exception("Kali command execution failed")
                    return f"I couldn't run that: {exc}"
                return _summarize_kali_result(command, result)
            if flat in _KALI_CONFIRM_NO:
                self._pending_kali_command = None
                command = str(pending.get("command") or "")
                target = str(pending.get("target") or "")
                pc_capabilities.log_action(
                    str(pending.get("request") or command),
                    "kali_command",
                    str(pending.get("tier") or command_builder.CONFIRM),
                    "cancelled",
                    target=target,
                    detail=command,
                )
                return "Cancelled. I didn't run anything."
            # Any other utterance clears the stale approval so it can never fire
            # later by accident.
            self._pending_kali_command = None

        if not command_builder.is_command_request(text):
            return None
        try:
            built = command_builder.build_command(text)
        except Exception as exc:  # noqa: BLE001 - builder must not crash Ellie
            log.exception("Command builder failed")
            return f"I couldn't build a safe command: {exc}"

        command = str(built.get("command") or "")
        tier = str(built.get("tier") or command_builder.SAFE)
        target = str(built.get("target") or "")
        if not built.get("allowed"):
            reason = str(built.get("reason") or "that request isn't allowed").rstrip(".")
            if tier == command_builder.DANGEROUS:
                return f"I won't run that: {reason}."
            return f"I can't run that: {reason}."

        if tier == command_builder.SAFE:
            pc_capabilities.log_action(
                text, "kali_command", tier, "started", target=target, detail=command
            )
            try:
                result = kali_bridge.run_command(command, tier, target)
            except Exception as exc:  # noqa: BLE001 - never crash Ellie
                log.exception("Kali command execution failed")
                return f"I couldn't run that: {exc}"
            return _summarize_kali_result(command, result)

        # Confirm tier (or anything non-safe): preview only until confirmation.
        self._pending_kali_command = {
            "request": text,
            "command": command,
            "tier": tier,
            "target": target,
            "source": source,
        }
        pc_capabilities.log_action(
            text, "kali_command", tier, "confirm_prompt", target=target, detail=command
        )
        return kali_bridge.preview_text(command)

    # ------------------------------------------------------------ content window
    def _art_lock(self) -> threading.Lock:
        lock = getattr(self, "_art_draw_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._art_draw_lock = lock
        return lock

    def _next_art_draw_seq(self) -> int:
        with self._art_lock():
            seq = int(getattr(self, "_art_draw_seq", 0)) + 1
            self._art_draw_seq = seq
            return seq

    def _invalidate_art_draw(self) -> None:
        self._next_art_draw_seq()

    def _is_current_art_draw(self, seq: int) -> bool:
        with self._art_lock():
            return int(getattr(self, "_art_draw_seq", 0)) == seq

    def _is_shutting_down(self) -> bool:
        shutdown = getattr(self, "_shutdown", None)
        return bool(shutdown is not None and shutdown.is_set())

    def _show_mood_art(self, user_text: str, reply: str) -> None:
        # Pinned content is never replaced, even if a newer portrait is requested.
        if getattr(self, "_art_pinned", False):
            return
        if self._maybe_self_ascii_art(user_text, reply):
            return
        self._invalidate_art_draw()
        mood = classify_mood(user_text, reply)
        art = mood_art.pick_mood_art(mood)
        frames = mood_art.display_frames_for_mood(mood, art)
        self._art_visible = True
        mood_art.set_current_art(
            mood, art, visible=True, generated=False, saveable=True
        )
        log.info("ART_SHOW mood=%s source=reply", mood)
        self._art_face_visible = False
        self.hud.show_content_text(
            art, frames=frames, interval_ms=mood_art.ANIMATION_INTERVAL_MS
        )

    def _local_show_face(self) -> tuple[str, bool]:
        if getattr(self, "_art_pinned", False):
            return "Your picture is pinned, so I left it up.", True
        self._invalidate_art_draw()
        self._art_visible = True
        self._art_face_visible = True
        mood_art.set_current_art(
            "playful",
            "[Particle face portrait]",
            visible=True,
            generated=False,
            saveable=False,
        )
        log.info("ART_SHOW mood=playful source=particle_face")
        self.hud.show_content_face()
        return "There's my face, made of particles. Hope you like it.", True

    def _local_draw_art(self, text: str) -> tuple[str, bool]:
        if getattr(self, "_art_pinned", False):
            return "Your picture is pinned, so I left it up.", True
        self._invalidate_art_draw()
        mood = classify_mood(text, "")
        art = mood_art.pick_mood_art(mood)
        frames = mood_art.display_frames_for_mood(mood, art)
        self._art_visible = True
        mood_art.set_current_art(
            mood, art, visible=True, generated=False, saveable=True
        )
        log.info("ART_SHOW mood=%s source=draw", mood)
        self._art_face_visible = False
        self.hud.show_content_text(
            art, frames=frames, interval_ms=mood_art.ANIMATION_INTERVAL_MS
        )
        return "There, drew you a fresh one. Don't stare too long.", True

    def _local_show_bouquet(self) -> tuple[str, bool]:
        if getattr(self, "_art_pinned", False):
            return "Your picture is pinned, so I left it up.", True
        self._invalidate_art_draw()
        self._art_visible = True
        self._art_face_visible = False
        mood_art.set_current_art(
            "playful",
            "[Procedural bouquet scene]",
            visible=True,
            generated=False,
            saveable=False,
        )
        log.info("SCENE_SHOW name=bouquet source=procedural")
        self.hud.show_content_scene("bouquet")
        engine = self._mood()
        if engine is not None:
            engine.on_art_created()
        return "Here's a bouquet, growing just for you.", True

    def _mood(self):
        return getattr(self, "_mood_engine", None)

    def _art_random(self) -> random.Random:
        rng = getattr(self, "_art_rng", None)
        if rng is None:
            rng = random.Random()
            self._art_rng = rng
        return rng

    def _local_feeling(self, text: str) -> tuple[str, bool]:
        engine = self._mood()
        if engine is None:
            return "I'm feeling steady and glad you asked.", True
        include_numbers = bool(_MOOD_NUMBERS_RE.search(text or ""))
        return engine.feeling_sentence(include_numbers=include_numbers), True

    def _local_show_scene(
        self, scene: str, params: dict | None, reply: str
    ) -> tuple[str, bool]:
        if getattr(self, "_art_pinned", False):
            return "Your picture is pinned, so I left it up.", True
        self._invalidate_art_draw()
        engine = self._mood()
        legacy = "playful"
        if engine is not None:
            legacy = mood_engine.LEGACY_MOOD.get(engine.mood_label(), "playful")
        self._art_visible = True
        self._art_face_visible = False
        mood_art.set_current_art(
            legacy,
            f"[Procedural {scene} scene]",
            visible=True,
            generated=False,
            saveable=False,
        )
        log.info("SCENE_SHOW name=%s params=%s source=procedural", scene, params or {})
        if params:
            self.hud.show_content_scene(scene, params)
        else:
            self.hud.show_content_scene(scene)
        if engine is not None:
            engine.on_art_created()
        return reply, True

    def _recent_user_lines(self, limit: int = 4) -> list[str]:
        try:
            messages = self.chat.history_messages()
        except Exception:  # noqa: BLE001 - optional history
            return []
        if not isinstance(messages, (list, tuple)):
            return []
        lines = []
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "user":
                lines.append(str(message.get("text") or ""))
        return lines[-limit:]

    def _local_surprise_art(self) -> tuple[str, bool]:
        engine = self._mood()
        rng = self._art_random()
        if engine is None:
            label, last_scene = "happy", None
        else:
            label = engine.mood_label()
            last_scene = engine.last_scene
        selection_label = label
        if (
            engine is not None
            and label in ("happy", "proud", "mischievous", "excited")
            and engine.values["affection"] > 0.70
            and last_scene != "heart"
        ):
            selection_label = "affection"
        user_low = mood_engine.user_seems_sad_or_tired(self._recent_user_lines())
        comfort = bool(user_low and rng.random() < 0.25)
        scene = art_registry.choose_scene(
            selection_label, rng, last_scene=last_scene, comfort=comfort
        )
        params = art_registry.params_for(scene, selection_label, rng, comfort=comfort)
        reply = art_registry.line_for(
            scene, selection_label, comfort=comfort, params=params, rng=rng
        )
        log.info(
            "SCENE_PICK mood=%s scene=%s comfort=%s params=%s last=%s",
            selection_label,
            scene,
            comfort,
            params,
            last_scene,
        )
        if engine is not None:
            engine.note_scene(scene)
        return self._local_show_scene(scene, params, reply)

    # ---------------------------------------------------------- ASCII art (Gemini)
    @staticmethod
    def _extract_ascii_subject(text: str) -> str | None:
        flat = " ".join((text or "").split())
        match = _ASCII_ART_RE.fullmatch(flat)
        if not match:
            return None
        subject = (match.group("subject") or "").strip().strip("\"'").strip()
        return subject or "Ellie's current mood"

    def _ascii_cache_dir(self):
        return getattr(self, "_ascii_cache_dir_override", None)

    def _show_ascii_art(self, art: ascii_art.AsciiArt, mood: str, source: str) -> None:
        self._art_visible = True
        self._art_face_visible = False
        mood_art.set_current_art(
            mood,
            f"{art.title}\n{art.frames[0]}",
            visible=True,
            generated=source != "cache",
            saveable=True,
        )
        log.info(
            "ASCII_ART_SHOW source=%s subject=%r title=%r frames=%d fps=%s",
            source,
            art.subject,
            art.title,
            len(art.frames),
            art.fps,
        )
        self.hud.show_content_ascii_frames(art.title, list(art.frames), art.fps)

    def _start_ascii_art(self, text: str, subject: str) -> str:
        """Handle a user ASCII-art request; cache first, then Gemini in background."""
        if getattr(self, "_art_pinned", False):
            return "Your picture is pinned, so I left it up."
        self._invalidate_art_draw()
        mood = classify_mood(text, "")
        cache_dir = self._ascii_cache_dir()
        cached = ascii_art.load_cached(subject, cache_dir=cache_dir)
        if cached is not None:
            self._show_ascii_art(cached, mood, "cache")
            return f"Here's the ASCII art of {subject}. I had that one saved."

        chat = getattr(self, "chat", None)
        if chat is None or not bool(getattr(chat, "is_configured", False)):
            log.warning(
                "ASCII_ART missing Gemini API key; cannot generate subject=%r", subject
            )
            return (
                "I can't draw ASCII art right now because my Gemini API key isn't "
                "set up. Add GEMINI_API_KEY to the .env file and try again."
            )

        with self._art_lock():
            seq = int(getattr(self, "_art_draw_seq", 0)) + 1
            self._art_draw_seq = seq
        self._art_visible = True
        mood_art.set_current_art(
            mood,
            mood_art.DRAWING_PLACEHOLDER,
            visible=True,
            generated=False,
            saveable=False,
        )
        log.info("ASCII_ART_START mood=%s subject=%r", mood, subject)
        self._art_face_visible = False
        self.hud.show_content_text(mood_art.DRAWING_PLACEHOLDER)
        worker = threading.Thread(
            target=self._ascii_worker,
            args=(seq, subject, mood),
            name="ellie-ascii",
            daemon=True,
        )
        worker.start()
        return _ASCII_HOLD_REPLY

    def _generate_ascii_sync(self, subject: str) -> tuple[ascii_art.AsciiArt, str]:
        """Check cache, then ask Gemini; validate, retry once with feedback, save cache."""
        cache_dir = self._ascii_cache_dir()
        cached = ascii_art.load_cached(subject, cache_dir=cache_dir)
        if cached is not None:
            return cached, "cache"

        chat = getattr(self, "chat", None)
        if chat is None or not bool(getattr(chat, "is_configured", False)):
            raise GeminiNotConfiguredError("Gemini API key is missing.")

        deadline = time.monotonic() + _ASCII_TIMEOUT_SECONDS
        prompt = ascii_art.build_prompt(subject)
        last_error = "invalid ASCII art"
        for attempt in range(1, 3):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ascii_art.AsciiArtError("ASCII art request timed out")
            try:
                raw = self._run_with_timeout(
                    lambda p=prompt: chat.generate_art(
                        p,
                        system_instruction=ascii_art.ASCII_SYSTEM_INSTRUCTION,
                        max_output_tokens=4096,
                        temperature=0.6,
                    ),
                    remaining,
                )
            except GeminiNotConfiguredError:
                raise
            except GeminiError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ascii_art.AsciiArtError(str(exc)) from exc
            valid, art, reason = ascii_art.parse_ascii_art(raw, subject=subject)
            if valid and art is not None:
                ascii_art.save_cache(art, cache_dir=cache_dir)
                return art, "gemini_generated"
            last_error = reason
            log.warning(
                "ASCII_ART invalid attempt=%d subject=%r reason=%s raw=%r",
                attempt,
                subject,
                reason,
                str(raw)[:200],
            )
            if attempt < 2:
                prompt = ascii_art.build_prompt(subject, error=reason)
        raise ascii_art.AsciiArtError(last_error)

    def _ascii_worker(self, seq: int, subject: str, mood: str) -> None:
        try:
            art, source = self._generate_ascii_sync(subject)
        except GeminiNotConfiguredError as exc:
            log.warning("ASCII_ART missing Gemini API key: %s", exc)
            self._ascii_fail(
                seq,
                "I can't draw ASCII art right now because my Gemini API key isn't set up.",
            )
            return
        except GeminiError as exc:
            log.warning("ASCII_ART Gemini request failed: %s", exc)
            self._ascii_fail(seq, "I couldn't reach Gemini to draw that ASCII art.")
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("ASCII_ART generation failed: %s", exc)
            self._ascii_fail(
                seq,
                "I couldn't get a clean ASCII drawing of that. I'll skip it for now.",
            )
            return

        if self._is_shutting_down() or not self._is_current_art_draw(seq):
            log.info("ASCII_ART discarded stale result (seq=%s source=%s)", seq, source)
            return
        if getattr(self, "_art_pinned", False) or not getattr(self, "_art_visible", False):
            log.info(
                "ASCII_ART discarded hidden/pinned result (pinned=%s visible=%s)",
                getattr(self, "_art_pinned", False),
                getattr(self, "_art_visible", False),
            )
            return
        self._show_ascii_art(art, mood, source)

    def _ascii_fail(self, seq: int, message: str) -> None:
        if self._is_shutting_down() or not self._is_current_art_draw(seq):
            return
        if getattr(self, "_art_pinned", False) or not getattr(self, "_art_visible", False):
            return
        self._art_visible = False
        self._art_face_visible = False
        mood_art.set_current_visible(False)
        try:
            self.hud.clear_content()
        except Exception:  # noqa: BLE001
            log.debug("Could not clear placeholder content", exc_info=True)
        log.warning("ASCII_ART_FAILED %s", message)
        self._speak_async_notice(message)

    def _speak_async_notice(self, message: str) -> None:
        """Best-effort spoken failure notice from a background worker."""
        try:
            hud = getattr(self, "hud", None)
            if hud is not None:
                hud.set_reply(message)
            speak = getattr(self, "_speak_reply", None)
            current_gen = getattr(self, "_current_gen", None)
            if callable(speak) and callable(current_gen) and getattr(self, "tts", None) is not None:
                speak(message, current_gen())
        except Exception:  # noqa: BLE001
            log.exception("Could not speak ASCII art failure notice")

    def _maybe_self_ascii_art(self, user_text: str, reply: str) -> bool:
        """Occasionally initiate ASCII art from mood/conversation, unless pinned."""
        if getattr(self, "_art_pinned", False):
            return False
        combined = f"{user_text or ''} {reply or ''}"
        if not _ASCII_SELF_CUE_RE.search(combined):
            return False
        mood = classify_mood(user_text, reply)
        if mood not in ("playful", "proud", "excited", "happy") and "ascii" not in combined.lower():
            return False
        subject = f"a {mood} little star"
        self._start_ascii_art("", subject)
        return True

    def _start_self_draw(self, text: str) -> str:
        """Show a placeholder at once and generate Ellie's own portrait in background."""
        if getattr(self, "_art_pinned", False):
            return "Your picture is pinned, so I left it up."
        mood = classify_mood(text, "")
        topic = art_generator.extract_draw_topic(text)
        big = art_generator.is_big_art_request(text, topic)
        self._invalidate_art_draw()
        with self._art_lock():
            seq = int(getattr(self, "_art_draw_seq", 0)) + 1
            self._art_draw_seq = seq
        self._art_visible = True
        mood_art.set_current_art(
            mood,
            mood_art.DRAWING_PLACEHOLDER,
            visible=True,
            generated=False,
            saveable=False,
        )
        log.info("ART_DRAW_START mood=%s topic=%r big=%s", mood, topic, big)
        self._art_face_visible = False
        self.hud.show_content_text(mood_art.DRAWING_PLACEHOLDER)
        worker = threading.Thread(
            target=self._self_art_worker,
            args=(seq, mood, topic, big),
            name="ellie-art",
            daemon=True,
        )
        worker.start()
        return _ART_DRAW_REPLY

    def _self_art_worker(
        self, seq: int, mood: str, topic: str, big: bool = False
    ) -> None:
        try:
            art, source = self._generate_self_art_sync(mood, topic, big=big)
        except Exception:
            log.exception("ART_GEN worker failed; using library art")
            art, source = None, "library_fallback"
        if self._is_shutting_down() or not self._is_current_art_draw(seq):
            log.info("ART_GEN discarded stale result (seq=%s source=%s)", seq, source)
            return
        if getattr(self, "_art_pinned", False) or not getattr(self, "_art_visible", False):
            log.info(
                "ART_GEN discarded hidden/pinned result (pinned=%s visible=%s)",
                getattr(self, "_art_pinned", False),
                getattr(self, "_art_visible", False),
            )
            return
        if art:
            self._art_visible = True
            self._art_face_visible = False
            mood_art.set_current_art(
                mood, art, visible=True, generated=True, saveable=True
            )
            log.info("ART_GENERATED source=%s mood=%s big=%s", source, mood, big)
            # Generated art is shown static: no animation frames.
            if big:
                self.hud.show_content_text(art, big=True)
            else:
                self.hud.show_content_text(art)
            return
        if big:
            fallback = art_generator.BIG_ART_SAMPLES[0]
            self._art_visible = True
            self._art_face_visible = False
            mood_art.set_current_art(
                mood, fallback, visible=True, generated=False, saveable=True
            )
            log.info("ART_FALLBACK mood=%s source=%s big=True", mood, source)
            self.hud.show_content_text(fallback, big=True)
            return
        fallback = mood_art.pick_mood_art(mood)
        frames = mood_art.display_frames_for_mood(mood, fallback)
        self._art_visible = True
        self._art_face_visible = False
        mood_art.set_current_art(
            mood, fallback, visible=True, generated=False, saveable=True
        )
        log.info("ART_FALLBACK mood=%s source=%s", mood, source)
        self.hud.show_content_text(
            fallback, frames=frames, interval_ms=mood_art.ANIMATION_INTERVAL_MS
        )

    @staticmethod
    def _run_with_timeout(fn: Callable[[], str], timeout: float) -> str:
        result: "queue.Queue[tuple[bool, object]]" = queue.Queue(maxsize=1)

        def runner() -> None:
            try:
                result.put((True, fn()))
            except Exception as exc:  # noqa: BLE001
                result.put((False, exc))

        thread = threading.Thread(target=runner, name="ellie-art-call", daemon=True)
        thread.start()
        try:
            ok, value = result.get(timeout=max(0.05, float(timeout)))
        except queue.Empty as exc:
            raise TimeoutError(f"art model timed out after {timeout:.1f}s") from exc
        if ok:
            return str(value)
        raise value  # type: ignore[misc]

    def _ask_art_model(self, brain: str, prompt: str, timeout: float) -> str:
        if brain == "qwen":
            return self._run_with_timeout(lambda: self._qwen_art_call(prompt, timeout), timeout)
        return self._run_with_timeout(
            lambda: self.chat.generate_art(
                prompt,
                system_instruction=art_generator.ART_SYSTEM_PROMPT,
            ),
            timeout,
        )

    def _qwen_art_call(self, prompt: str, timeout: float) -> str:
        tts = getattr(self, "tts", None)
        acquire = getattr(tts, "acquire_vram", None)
        release = getattr(tts, "release_vram", None)
        if callable(acquire):
            try:
                acquire("qwen")
            except Exception:  # noqa: BLE001
                log.debug("Could not yield VRAM for Qwen art", exc_info=True)
        try:
            return self.local_chat.generate_art(
                prompt,
                system=art_generator.ART_SYSTEM_PROMPT,
                timeout=timeout,
            )
        finally:
            if callable(release):
                try:
                    release("qwen")
                except Exception:  # noqa: BLE001
                    log.debug("Could not release VRAM after Qwen art", exc_info=True)

    def _generate_self_art_sync(
        self, mood: str, topic: str, *, big: bool = False
    ) -> tuple[str | None, str]:
        """Ask the current brain for art; validate, retry once, then fall back."""
        deadline = time.monotonic() + _ART_TIMEOUT_SECONDS
        if big:
            examples = art_generator.big_art_examples()
        else:
            examples = art_generator.examples_for_mood(mood)
        prompt = art_generator.build_art_prompt(mood, topic, examples, big=big)
        mode = model_control.get_mode()
        brains = ["qwen"] if mode == "qwen" else ["gemini", "qwen"]
        brain_index = 0
        attempts = 0
        last_error = "invalid art"
        while attempts < 2 and brain_index < len(brains):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning("ART_GEN timeout after %.1fs", _ART_TIMEOUT_SECONDS)
                last_error = "timeout"
                break
            brain = brains[brain_index]
            try:
                raw = self._ask_art_model(brain, prompt, remaining)
            except Exception as exc:  # noqa: BLE001
                log.warning("ART_GEN brain=%s request failed: %s", brain, exc)
                last_error = str(exc)
                brain_index += 1
                continue
            valid, cleaned, reason = art_generator.validate_art(raw, big=big)
            if valid:
                return cleaned, f"{brain}_generated"
            attempts += 1
            last_error = reason
            log.warning(
                "ART_GEN invalid attempt=%d brain=%s big=%s reason=%s raw=%r",
                attempts,
                brain,
                big,
                reason,
                str(raw)[:200],
            )
            if attempts < 2:
                prompt = art_generator.build_art_prompt(
                    mood, topic, examples, big=big, error=reason
                )
        log.info("ART_GEN fallback to library (reason=%s)", last_error)
        return None, "library_fallback"

    def _local_close_content(self) -> tuple[str, bool]:
        self._invalidate_art_draw()
        was_face = bool(getattr(self, "_art_face_visible", False))
        was_pinned = bool(getattr(self, "_art_pinned", False))
        self._art_visible = False
        self._art_pinned = False
        self._art_face_visible = False
        mood_art.set_current_visible(False)
        if was_face and not was_pinned:
            log.info("ART_HIDE mood=playful source=particle_face")
            self.hud.hide_content_face()
        else:
            self.hud.clear_content()
        return "Closed my content window.", True

    def _maybe_handle_local_content_intent(self, text: str) -> str | None:
        """Handle draw / face / close-content locally without calling a chat model."""
        flat = " ".join((text or "").lower().split())
        if _CLOSE_CONTENT_RE.fullmatch(flat):
            reply, _ = self._local_close_content()
            return reply
        if _FACE_SHOW_RE.fullmatch(flat):
            reply, _ = self._local_show_face()
            return reply
        if _FEELING_RE.fullmatch(flat):
            self._last_local_feeling_question = True
            reply, _ = self._local_feeling(text)
            return reply
        if _MOOD_NUMBERS_FOLLOWUP_RE.fullmatch(flat):
            had_feeling_question = getattr(self, "_last_local_feeling_question", False)
            self._last_local_feeling_question = False
            if had_feeling_question:
                reply, _ = self._local_feeling(text)
                return reply
        if _SURPRISE_ART_RE.fullmatch(flat):
            reply, _ = self._local_surprise_art()
            return reply
        if _BOUQUET_RE.fullmatch(flat):
            reply, _ = self._local_show_bouquet()
            return reply
        direct_scene = _SCENE_DIRECT_RE.fullmatch(flat)
        if direct_scene is not None:
            scene = (direct_scene.groupdict().get("scene") or "rain").strip()
            if scene.startswith("bouquet") or scene == "flowers":
                reply, _ = self._local_show_bouquet()
                return reply
            if scene.startswith("tree"):
                scene = "tree"
            params = art_registry.default_params(scene)
            reply = art_registry.SCENES[scene]["default_line"]
            reply, _ = self._local_show_scene(scene, params, reply)
            return reply
        ascii_subject = self._extract_ascii_subject(text)
        if ascii_subject is not None:
            return self._start_ascii_art(text, ascii_subject)
        if _DRAW_RE.fullmatch(flat):
            return self._start_self_draw(text)
        return None

    def _save_current_art_to_collection(self, reason: str) -> None:
        snapshot = mood_art.current_art_snapshot()
        if not snapshot.get("saveable"):
            return
        art = str(snapshot.get("art") or "")
        if not art.strip():
            return
        try:
            saved = art_generator.save_art_to_collection(
                str(snapshot.get("mood") or "playful"), art
            )
            if saved:
                log.info(
                    "ART_COLLECTION_SAVED reason=%s mood=%s",
                    reason,
                    snapshot.get("mood"),
                )
        except Exception:  # noqa: BLE001
            log.exception("Could not save art collection entry (%s)", reason)

    def _maybe_handle_art_praise(self, text: str) -> str | None:
        if not getattr(self, "_art_visible", False):
            return None
        if getattr(self, "_art_pinned", False):
            log.info("ART_PRAISE ignored because art is pinned: %r", text)
            return None
        if not is_praise_for_art(text):
            return None
        log.info("ART_PRAISE_DISMISS text=%r", text)
        self._save_current_art_to_collection("praise")
        engine = self._mood()
        if engine is not None:
            engine.on_art_praised()
        self._invalidate_art_draw()
        self._art_visible = False
        self._art_face_visible = False
        mood_art.set_current_visible(False)
        self.hud.dismiss_content()
        return _ART_PRAISE_REPLY

    def handle_content_state_event(self, event: str, value: object) -> None:
        """Keep Python's art state in sync with the WPF content window."""
        if event == "content_pin":
            self._art_pinned = bool(value)
            self._invalidate_art_draw()
            if self._art_pinned:
                self._save_current_art_to_collection("pin")
            log.info("ART_STATE pin=%s", self._art_pinned)
        elif event == "content_shown":
            self._art_visible = True
            mood_art.set_current_visible(True)
            log.info("ART_STATE visible=True")
        elif event == "content_closed":
            self._invalidate_art_draw()
            self._art_pinned = False
            self._art_visible = False
            self._art_face_visible = False
            mood_art.set_current_visible(False)
            log.info("ART_STATE visible=False")

    def _startup(self) -> bool:
        # PC control is always OFF until explicitly enabled by voice/typed switch.
        try:
            control_state.reset_on_startup()
        except Exception:
            log.exception("Could not reset PC control state on startup")
        self._sync_voice_hud()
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

    def _observe_screen(self, image_bytes: bytes, window_title: str) -> str:
        if not self.screen_awareness.enabled:
            return "SKIP"
        with self._screen_vision_lock:
            return self.chat.observe_screen(image_bytes, window_title)

    def _is_screen_peek_busy(self) -> bool:
        """True while the user/Ellie is speaking or transcript review is open."""
        shutdown = getattr(self, "_shutdown", None)
        if shutdown is not None and shutdown.is_set():
            return True
        listener = getattr(self, "listener", None)
        if listener is not None:
            if bool(getattr(listener, "is_user_speaking", False)):
                return True
            if bool(getattr(listener, "is_speaking_muted", False)):
                return True
        tts = getattr(self, "tts", None)
        if tts is not None:
            if bool(getattr(tts, "is_speaking", False)):
                return True
            if bool(getattr(tts, "_playing", False)):
                return True
            try:
                if int(getattr(tts, "_xtts_busy", 0) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        hud = getattr(self, "hud", None)
        if hud is not None:
            review_open = getattr(hud, "is_transcript_review_open", False)
            if callable(review_open):
                try:
                    review_open = review_open()
                except Exception:
                    log.debug("Transcript review state check failed", exc_info=True)
                    review_open = False
            if review_open:
                return True
            if getattr(hud, "_review_generation", None) is not None:
                return True
            if getattr(hud, "_review_pending", None) is not None:
                return True
        return False

    def _queue_screen_observation(self, observation: str, window: ForegroundWindow) -> None:
        if self._shutdown.is_set() or not self.screen_awareness.enabled:
            return
        self._events.put(
            ("screen_observation", self._current_gen(), observation, window.title, False)
        )

    def _queue_idle_nag(self, window: ForegroundWindow) -> None:
        if self._shutdown.is_set() or not self.screen_awareness.enabled:
            return
        self._events.put(
            ("screen_observation", self._current_gen(), "", window.title, True)
        )

    def _defer_screen_observation(
        self, observation: str, window_title: str, idle_nag: bool
    ) -> None:
        with self._pending_screen_peek_lock:
            self._pending_screen_peek = (
                time.monotonic(),
                observation,
                window_title,
                idle_nag,
            )

    def _flush_pending_screen_peek(self) -> None:
        lock = getattr(self, "_pending_screen_peek_lock", None)
        if lock is None:
            return
        with lock:
            pending = self._pending_screen_peek
        if pending is None:
            return
        created_at, observation, window_title, idle_nag = pending
        now = time.monotonic()
        if now - created_at > PENDING_STALE_SECONDS:
            with lock:
                if self._pending_screen_peek is pending:
                    self._pending_screen_peek = None
            log.info(
                "SCREEN_PEEK_DROP reason=stale age=%.1f trigger=event",
                now - created_at,
            )
            return
        if self._is_screen_peek_busy():
            return
        with lock:
            if self._pending_screen_peek is pending:
                self._pending_screen_peek = None
        self._handle_screen_observation(
            self._current_gen(), observation, window_title, idle_nag
        )

    def _show_screen_awareness_error(self, message: str) -> None:
        if self._shutdown.is_set():
            return
        self.hud.set_status("Error", "Screen awareness paused after a Gemini error.")
        self.hud.set_reply(message)
        self.hud.show("screen_awareness_error")

    def _handle_screen_observation(
        self, gen: int, observation: str, window_title: str, idle_nag: bool
    ) -> None:
        if (
            self._shutdown.is_set()
            or gen != self._current_gen()
            or not self.screen_awareness.enabled
        ):
            return
        if self._is_screen_peek_busy():
            log.info("SCREEN_PEEK_SKIP reason=busy trigger=event")
            self._defer_screen_observation(observation, window_title, idle_nag)
            return
        if idle_nag:
            prompt = (
                f"{_SCREEN_CONTEXT_HEADER} Foreground window '{window_title}' has stayed "
                "unchanged for 45 minutes. Make one gentle, short teasing companion comment in "
                "English. Do not claim to know what the user did or assume they were unproductive."
            )
        else:
            prompt = (
                f"{_SCREEN_CONTEXT_HEADER} {observation} "
                f"Foreground window title: '{window_title}'. React with one short, teasing "
                "companion comment in English. Do not claim more than the observation supports."
            )
        self.hud.set_status("Thinking", "Reacting to what I noticed...")
        try:
            reply = self.chat.chat(prompt)
        except GeminiError as exc:
            self.screen_awareness.report_error(exc)
            return
        if gen != self._current_gen() or self._shutdown.is_set():
            return
        reply = strip_screen_announcement(reply, explicit_screen_request=False)
        self.hud.set_reply(reply)
        source = "proactive" if idle_nag else "screen_peek"
        user_note = f"[{window_title}] {observation}".strip() if observation else f"[{window_title}] idle"
        self._log_chat_exchange(user_note, reply, source)
        self._show_mood_art(prompt, reply)
        print(f"Ellie (screen awareness): {reply}")
        self.hud.show("screen_awareness")
        self._speak_reply(reply, gen)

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
            self._flush_pending_screen_peek()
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
                self._log_chat_exchange("Timer done", message, "proactive")
                self._speak_reply(message, self._current_gen())
            elif kind == "screen_observation":
                try:
                    self._handle_screen_observation(
                        event[1], event[2], event[3], event[4]
                    )
                except Exception:
                    log.exception("Error while processing a screen-awareness observation")
            elif kind == "restart":
                try:
                    self._handle_restart_request(event[1])
                except Exception as exc:
                    self._clear_restart_pending()
                    log.exception("Error while processing restart request")
                    try:
                        self.hud.set_reply(f"I couldn't complete the restart: {exc}")
                        self.hud.set_status("Error", "Restart failed; Ellie is still running.")
                        self._restore_listening(self._current_gen())
                    except Exception:
                        log.exception("Could not recover the assistant after restart failure")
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

    # ------------------------------------------------------ manual voice switch
    def _sync_voice_hud(self) -> None:
        setter = getattr(self.hud, "set_voice_status", None)
        if not callable(setter):
            return
        try:
            setter(self.tts.voice_mode, bool(self.tts.voice_locked))
        except Exception:  # noqa: BLE001
            log.debug("Could not sync voice mode to HUD", exc_info=True)

    def _speak_voice_transition_line(self, text: str, gen: int) -> None:
        if self._shutdown.is_set() or gen != self._current_gen():
            return
        epoch = self.tts.epoch
        if gen != self._current_gen():
            return
        self.hud.set_reply(text)
        print(f"Ellie (voice): {text}")
        hotkey = config.HOTKEY.upper()
        self.hud.set_status("Speaking", f"Say 'Hey {config.APP_NAME}' or press {hotkey} to interrupt")
        self.hud.show("speaking")
        self._speak_with_wake_mute(text, epoch)

    def _handle_voice_switch_command(
        self, requested: str, gen: int, *, user_text: str = "", source: str = "voice"
    ) -> None:
        current = self.tts.voice_mode
        log.info(
            "VOICE_SWITCH requested=%s current=%s locked=%s",
            requested,
            current,
            bool(self.tts.voice_locked),
        )
        popup_debug.event(
            "VOICE_SWITCH",
            requested=requested,
            current=current,
            locked=bool(self.tts.voice_locked),
        )
        ellie_state = getattr(self.tts, "ellie_voice_state", "idle")
        already_active = requested == current and (
            (requested != "xtts" or self.tts.xtts_state == "ready")
            and (requested != "ellie_voice" or ellie_state == "ready")
        )
        if already_active:
            if requested == "edge":
                reply = "Already on Edge."
            elif requested == "ellie_voice":
                reply = "I'm already using my own voice."
            else:
                reply = "I'm already in my real voice."
            self.hud.set_reply(reply)
            print(f"Ellie (voice): {reply}")
            if user_text:
                self._log_chat_exchange(user_text, reply, source)
            self._speak_reply(reply, gen)
            return
        if requested == "edge":
            self._voice_switch_to_edge(gen, user_text=user_text, source=source)
        elif requested == "ellie_voice":
            self._voice_switch_to_ellie_voice(gen, user_text=user_text, source=source)
        else:
            self._voice_switch_to_xtts(gen, user_text=user_text, source=source)

    def _voice_switch_to_edge(self, gen: int, *, user_text: str = "", source: str = "voice") -> None:
        # a. Flush/cancel the current TTS sentence queue.
        try:
            self.tts.stop()
        except Exception:  # noqa: BLE001
            log.debug("TTS stop failed before Edge switch", exc_info=True)

        # b. Speak in XTTS and wait until playback finishes.
        reply = "Fine. Switching to Edge, freeing your GPU."
        self._speak_voice_transition_line(reply, gen)
        if user_text:
            self._log_chat_exchange(user_text, reply, source)

        # c. Only after speech finishes, unload GPU TTS workers and free VRAM.
        vram_before = self.tts.get_vram_mib()
        try:
            self.tts.unload_xtts()
        except Exception:  # noqa: BLE001
            log.exception("VOICE_SWITCH failed to unload XTTS")
        try:
            unload_ellie = getattr(self.tts, "unload_ellie_voice", None)
            if callable(unload_ellie):
                unload_ellie()
        except Exception:  # noqa: BLE001
            log.exception("VOICE_SWITCH failed to unload Ellie voice")
        vram_after = self.tts.get_vram_mib()
        log.info(
            "VOICE_SWITCH edge; GPU TTS workers unloaded (VRAM %.0f -> %.0f MiB).",
            vram_before,
            vram_after,
        )

        # d. Lock voice mode to Edge (RAM only).
        self.tts.set_voice_mode("edge", locked=True)
        self._sync_voice_hud()
        # e. Future replies use the existing Edge TTS path via TTSPlayer.voice_mode.
        if self._shutdown.is_set():
            return
        self._start_followup(gen)

    def _voice_switch_to_xtts(self, gen: int, *, user_text: str = "", source: str = "voice") -> None:
        # a. Flush/cancel the current TTS sentence queue.
        try:
            self.tts.stop()
        except Exception:  # noqa: BLE001
            log.debug("TTS stop failed before XTTS switch", exc_info=True)

        came_from_ellie = self.tts.voice_mode == "ellie_voice"

        # b. Speak in the current voice (Edge or Ellie) before switching.
        self._speak_voice_transition_line("Loading my real voice, give me a sec.", gen)
        if self._shutdown.is_set():
            return

        # c. Release the native Ellie worker before loading XTTS to avoid two
        # GPU models resident at once.
        if came_from_ellie:
            try:
                unload_ellie = getattr(self.tts, "unload_ellie_voice", None)
                if callable(unload_ellie):
                    unload_ellie()
            except Exception:  # noqa: BLE001
                log.exception("VOICE_SWITCH failed to unload Ellie voice before XTTS")
            self.tts.set_voice_mode("edge", locked=True)
            self._sync_voice_hud()

        # d. Load/warm XTTS with the existing worker loader and voice_config.json.
        self.hud.set_status("Loading", "Loading XTTS voice...")
        self._sync_voice_hud()
        try:
            loaded = self.tts.load_xtts_and_wait(
                timeout=float(config.XTTS_READY_TIMEOUT_SECONDS)
            )
        except Exception:  # noqa: BLE001
            log.exception("VOICE_SWITCH failed while loading XTTS")
            loaded = False
        if not loaded:
            log.error("VOICE_SWITCH xtts failed; staying locked on Edge.")
            if not self._shutdown.is_set() and gen == self._current_gen():
                if not came_from_ellie:
                    self.tts.set_voice_mode("edge", locked=True)
                reply = "I couldn't load my real voice. Staying on Edge."
                self._sync_voice_hud()
                self._speak_voice_transition_line(reply, gen)
                if user_text:
                    self._log_chat_exchange(user_text, reply, source)
                self._sync_voice_hud()
                self._start_followup(gen)
            return

        # e. Unlock in XTTS mode (RAM only).
        self.tts.set_voice_mode("xtts", locked=False)
        self._sync_voice_hud()

        # f. Speak the confirmation in XTTS.
        reply = "Back. Missed me?"
        self._speak_voice_transition_line(reply, gen)
        if user_text:
            self._log_chat_exchange(user_text, reply, source)
        self._start_followup(gen)

    def _voice_switch_to_ellie_voice(
        self, gen: int, *, user_text: str = "", source: str = "voice"
    ) -> None:
        # a. Flush/cancel the current TTS sentence queue.
        try:
            self.tts.stop()
        except Exception:  # noqa: BLE001
            log.debug("TTS stop failed before Ellie voice switch", exc_info=True)

        current_mode = self.tts.voice_mode
        previous_mode = (
            current_mode
            if current_mode in {"edge", "xtts"}
            else getattr(self.tts, "_ellie_previous_mode", "xtts")
        )
        if previous_mode not in {"edge", "xtts"}:
            previous_mode = "xtts"

        # b. Speak the transition line in the current voice before unloading it.
        self._speak_voice_transition_line("Give me a sec, I'm bringing up my own voice.", gen)
        if self._shutdown.is_set():
            return

        # c. Free the previous GPU voice before loading GPT-SoVITS.
        self.hud.set_status("Loading", "Loading Ellie voice...")
        vram_before = self.tts.get_vram_mib()
        try:
            self.tts.unload_xtts()
        except Exception:  # noqa: BLE001
            log.exception("VOICE_SWITCH failed to unload XTTS before Ellie voice")
        try:
            loaded = self.tts.load_ellie_voice_and_wait(
                timeout=float(config.ELLIE_VOICE_READY_TIMEOUT_SECONDS)
            )
        except Exception:  # noqa: BLE001
            log.exception("VOICE_SWITCH failed while loading Ellie voice")
            loaded = False
        vram_after = self.tts.get_vram_mib()
        log.info(
            "VOICE_SWITCH ellie_voice load %s (VRAM %.0f -> %.0f MiB).",
            "ready" if loaded else "failed",
            vram_before,
            vram_after,
        )
        if not loaded:
            reason = getattr(self.tts, "ellie_voice_error", None) or "unknown error"
            log.error("VOICE_SWITCH ellie_voice failed: %s; falling back.", reason)
            if current_mode == "ellie_voice":
                # A retry from a previously failed Ellie selection must restore
                # the prior voice so the failure reply can actually be spoken.
                self.tts.set_voice_mode(previous_mode, locked=previous_mode == "edge")
            if not self._shutdown.is_set() and gen == self._current_gen():
                fallback_label = "XTTS" if previous_mode == "xtts" else "Edge"
                reply = f"I couldn't load my own voice. Staying on {fallback_label}."
                self._sync_voice_hud()
                self._speak_voice_transition_line(reply, gen)
                if user_text:
                    self._log_chat_exchange(user_text, reply, source)
                self._sync_voice_hud()
                self._start_followup(gen)
            return

        # d. Lock in the native Ellie voice until an explicit switch or restart.
        self.tts.set_voice_mode("ellie_voice", locked=True)
        self._sync_voice_hud()

        # e. Speak the confirmation in Ellie's own voice.
        reply = "There. This is my own voice now."
        self._speak_voice_transition_line(reply, gen)
        if user_text:
            self._log_chat_exchange(user_text, reply, source)
        self._start_followup(gen)

    # ------------------------------------------------------- utterance handling
    def _process_utterance(self, gen: int, audio, *, typed_text: str | None = None) -> None:
        if gen != self._current_gen():
            return

        source = "typed" if typed_text is not None else "voice"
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
                self._log_chat_exchange(text, message, source)
                self._speak_reply(message, gen)
                return
            text = " ".join((transcript.text or "").split()).strip()
        else:
            text = " ".join(typed_text.split()).strip()
            self.hud.set_status("Executing", "Processing typed command...")

        if gen != self._current_gen() or self._shutdown.is_set():
            return
        if not text:
            log.info("Empty transcript; returning to listening.")
            self.hud.set_reply("Hello? Didn't catch that. Try again.")
            self._restore_listening(gen)
            return

        alias, remainder = parse_wake_alias(text)
        # Manual voice switches can look like wake aliases ("ellie voice").
        # Keep those intact for the shared switch check below instead of
        # stripping "ellie" and sending the bare remainder to the brain.
        raw_voice_switch = (
            model_control.parse_voice_switch_command(text) is not None
            or model_control.parse_voice_command(text) is not None
        )
        if alias is not None and not raw_voice_switch:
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

        if not _MOOD_NUMBERS_FOLLOWUP_RE.fullmatch(text.lower().strip()):
            self._last_local_feeling_question = False
        popup_debug.set_context(last_transcript=text)
        popup_debug.event("TRANSCRIPT", gen=gen, text=text)
        print(f"You: {text}")
        if typed_text is None:
            log.info("Transcript review started (generation=%s).", gen)
            self.hud.set_status("Reviewing", "Review transcript — auto-sends in 5 seconds")
            self.hud.review_transcript(text, gen, _TRANSCRIPT_REVIEW_SECONDS)
            return

        self.hud.set_transcript(text, heard=False)

        if is_self_restart_request(text):
            self.request_restart()
            return

        try:
            handled_memory, memory_reply = self.memory.handle_command(text)
        except Exception:
            log.exception("[memory] local profile command failed")
            handled_memory, memory_reply = False, ""
        if handled_memory:
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(memory_reply)
            self._log_chat_exchange(text, memory_reply, source)
            print(f"Ellie (memory): {memory_reply}")
            self._speak_reply(memory_reply, gen)
            return

        # ---- LOCAL ART PRAISE: Ellie closes her unpinned art proudly -------
        praise_reply = self._maybe_handle_art_praise(text)
        if praise_reply is not None:
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(praise_reply)
            self._log_chat_exchange(text, praise_reply, source)
            print(f"Ellie (art): {praise_reply}")
            self._speak_reply(praise_reply, gen)
            return

        # ---- KALI COMMAND BUILDER (safe auto-run / confirm / block) ----------
        kali_reply = self._maybe_handle_kali_command(text, source=source)
        if kali_reply is not None:
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(kali_reply)
            self._log_chat_exchange(text, kali_reply, source)
            print(f"Ellie (kali): {kali_reply}")
            self._speak_reply(kali_reply, gen)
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

        # ---- MANUAL VOICE SWITCH (local, never calls a model) -----------------
        requested_voice = model_control.parse_voice_switch_command(text)
        if requested_voice is not None:
            self._handle_voice_switch_command(
                requested_voice, gen, user_text=text, source=source
            )
            return
        legacy_voice_cmd = model_control.parse_voice_command(text)
        if legacy_voice_cmd is not None:
            self._handle_voice_switch_command(
                "edge" if legacy_voice_cmd == "unload" else "xtts",
                gen,
                user_text=text,
                source=source,
            )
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
            self._log_chat_exchange(text, reply, source)
            print(f"Ellie (mode): {reply}")
            self._speak_reply(reply, gen)
            return

        # ---- SCREEN AWARENESS TOGGLE (local, never calls a model) -------------
        awareness_request = parse_awareness_command(text)
        if awareness_request is not None:
            enabled = self.screen_awareness.set_enabled(awareness_request)
            reply = (
                "Screen awareness is on. I'll quietly notice when your screen changes. "
                "Say 'stop watching' to turn it off."
                if enabled
                else "Screen awareness is off. I won't capture your screen. "
                "Say 'watch again' to turn it back on."
            )
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(reply)
            self._log_chat_exchange(text, reply, source)
            print(f"Ellie (screen awareness): {reply}")
            self._speak_reply(reply, gen)
            return

        # ---- SCREEN VISION (explicit request, in-memory JPEG only) ------------
        if is_screen_vision_query(text):
            log.info("VISION_TRIGGER (generation=%s).", gen)
            one_shot_consent = not self.screen_awareness.enabled
            try:
                window, image_bytes, gate_message = self.screen_awareness.capture_for_user(
                    consent=one_shot_consent
                )
            except Exception as exc:
                log.error("VISION_CAPTURE_ERROR (generation=%s): %s", gen, exc)
                if isinstance(exc, GeminiError):
                    self.screen_awareness.report_error(exc)
                else:
                    self.hud.set_status("Error", "Could not capture the screen.")
                    self.hud.set_reply(str(exc))
                    self._log_chat_exchange(text, str(exc), source)
                    self.hud.show("screen_awareness_error")
                self._speak_reply(str(exc), gen)
                return
            if window is None or image_bytes is None:
                msg = gate_message or "I couldn't safely capture the screen."
                log.info("VISION_SKIPPED (reason=%s).", msg)
                self.hud.set_reply(msg)
                self._log_chat_exchange(text, msg, source)
                self._speak_reply(msg, gen)
                return
            if not self.screen_awareness.enabled and not one_shot_consent:
                msg = "Screen awareness was turned off, so I discarded that screenshot."
                self.hud.set_reply(msg)
                self._log_chat_exchange(text, msg, source)
                self._speak_reply(msg, gen)
                return
            self.hud.set_status("Looking", "Looking at your screen...")
            self.hud.show("vision")
            try:
                log.info("VISION_CAPTURE_OK (bytes=%d, generation=%s).", len(image_bytes), gen)
                with self._screen_vision_lock:
                    reply = self.chat.chat_with_image(
                        text,
                        image_bytes,
                        mime_type="image/jpeg",
                        window_title=window.title,
                    )
                reply = strip_screen_announcement(reply, explicit_screen_request=True)
                self.screen_awareness.report_success()
                log.info("VISION_REPLY_OK (chars=%d, generation=%s).", len(reply), gen)
            except Exception as exc:
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                log.error("VISION_ERROR (generation=%s): %s", gen, exc)
                if isinstance(exc, GeminiError):
                    self.screen_awareness.report_error(exc)
                else:
                    self.hud.set_status("Error", "Gemini screen request failed.")
                    self.hud.set_reply(str(exc))
                    self.hud.show("screen_awareness_error")
                self._speak_reply(getattr(exc, "spoken", str(exc)), gen)
                return
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(reply)
            self._log_chat_exchange(text, reply, source)
            print(f"Ellie (vision): {reply}")
            self._speak_reply(reply, gen)
            return

        # Mood reacts locally to every user turn (no model call).
        engine = self._mood()
        if engine is not None:
            try:
                engine.on_user_message(text)
            except Exception:  # noqa: BLE001 - mood must never break chat
                log.exception("Mood update failed")

        # ---- LOCAL CONTENT WINDOW COMMANDS (draw / close) -------------------
        content_reply = self._maybe_handle_local_content_intent(text)
        if content_reply is not None:
            if gen != self._current_gen() or self._shutdown.is_set():
                return
            self.hud.set_reply(content_reply)
            self._log_chat_exchange(text, content_reply, source)
            print(f"Ellie (local): {content_reply}")
            self._speak_reply(content_reply, gen)
            return

        # ---- LOCAL COMMANDS FIRST (never calls Gemini) ----------------------
        if self.command_handler is None:
            try:
                self.command_handler = self._make_command_handler()
            except Exception:
                log.exception("Local command handler unavailable")
                self.command_handler = None

        if self.command_handler is not None:
            self.hud.set_status("Executing", "Running local command...")
            result: CommandResult = self.command_handler.handle(text, source=source)
            if result.handled:
                reply = " ".join(
                    strip_internal_reply_notes(result.message or "Done.").split()
                )
                if gen != self._current_gen() or self._shutdown.is_set():
                    return
                if result.action:
                    set_last = getattr(self.hud, "set_last_action", None)
                    if callable(set_last):
                        try:
                            set_last(f"{result.action}: {reply}")
                        except Exception:  # noqa: BLE001 - HUD text must not break actions
                            log.debug("Could not set HUD last action", exc_info=True)
                self.hud.set_reply(reply)
                self._log_chat_exchange(text, reply, source)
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
                self._log_chat_exchange(text, message, source)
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
        reply = strip_screen_announcement(reply, explicit_screen_request=False)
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
        self._show_mood_art(text, reply)
        self._log_chat_exchange(text, reply, source)
        print(f"Ellie ({backend}): {reply}")
        self._speak_reply(reply, gen)

    # -------------------------------------------------------------- speak reply
    def _log_chat_exchange(self, user_text: str, reply: str, source: str) -> None:
        """Single central hook for persisting a finished exchange."""
        writer = getattr(self, "chat_history", None)
        if writer is None:
            return
        try:
            writer.append_exchange(user_text, reply, source)
        except Exception as exc:  # noqa: BLE001 - never interrupt chat
            log.warning("CHAT_HISTORY_WRITE_FAILED error=%s", exc)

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

    def _handle_restart_request(self, gen: int) -> None:
        if gen != self._current_gen() or self._shutdown.is_set():
            self._clear_restart_pending()
            return

        line = "Okay, quick reboot. Try not to miss me too much."
        self.hud.set_reply(line)
        self.hud.set_status("Speaking", "Restarting after my confirmation...")
        self.hud.show("speaking")
        listener = self.listener
        if listener is not None:
            listener.set_speaking_muted(True)
        epoch = self.tts.epoch
        try:
            completed = self.tts.speak(line, expected_epoch=epoch)
        except Exception as exc:
            log.exception("Restart confirmation could not be spoken")
            self.hud.set_reply(f"I couldn't confirm the restart aloud: {exc}")
            self.hud.set_status("Error", "Restart cancelled because voice confirmation failed.")
            completed = False
        finally:
            if listener is not None:
                listener.set_speaking_muted(
                    False, cooldown_seconds=config.WAKE_POST_TTS_COOLDOWN_SECONDS
                )

        if not completed or gen != self._current_gen() or self._shutdown.is_set():
            self._clear_restart_pending()
            if not self._shutdown.is_set():
                self._restore_listening(self._current_gen())
            return

        try:
            started = (
                self._on_restart_requested is not None
                and self._on_restart_requested()
            )
        except Exception:
            log.exception("Could not begin the restart handoff")
            self.hud.set_reply("I couldn't start the restart, so I stayed right here.")
            started = False
        if not started:
            self._clear_restart_pending()
            if self._on_restart_requested is None:
                self.hud.set_reply("I couldn't start the restart, so I stayed right here.")
            self.hud.set_status("Error", "Restart handoff could not start.")
            self._restore_listening(self._current_gen())


if __name__ == "__main__":
    # The real entry point is ellie.py (it owns the Tk main thread).
    print("Run 'python ellie.py' to start Ellie with the HUD.")
