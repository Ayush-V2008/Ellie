"""Microphone capture, wake-word loop, push-to-talk hotkey and silence recorder.

One sounddevice input stream feeds a single listener thread:

* While idle, every 80 ms frame goes to openWakeWord ("hey_ellie").
* On wake word (or F9 push-to-talk), ``on_wake(source)`` is called. The
  assistant interrupts any TTS there and returns a generation token.
* The listener buffers frames until speech starts, then stops after
  ``SILENCE_DURATION_SECONDS`` of silence (or ``MAX_RECORD_SECONDS`` overall),
  converts the audio to mono float32 at 16 kHz and calls ``on_utterance``.
* If no speech starts within ``COMMAND_START_TIMEOUT_SECONDS``, it cancels.
"""

from __future__ import annotations

from collections import deque
import ctypes
import logging
import queue
import re
import threading
import time
from typing import Callable

import numpy as np

import config
import popup_debug
from wake_word import WakeWordDetector

log = logging.getLogger(__name__)

WakeCallback = Callable[[str], int]
WakeVerifyCallback = Callable[[int, np.ndarray, float], None]
UtteranceCallback = Callable[[int, np.ndarray], None]
CancelCallback = Callable[[int, str], None]
ErrorCallback = Callable[[str], None]
ReadyCallback = Callable[[dict], None]

# Single-key global hotkeys resolved through Win32 GetAsyncKeyState. Polling
# needs no keyboard hooks, admin rights or extra packages, and works while any
# app (or the HUD) has focus.
_HOTKEY_SPECIAL = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "backspace": 0x08,
    "esc": 0x1B,
    "escape": 0x1B,
    "pause": 0x13,
    "capslock": 0x14,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "insert": 0x2D,
    "delete": 0x2E,
    "scrolllock": 0x91,
}


def resolve_hotkey_vk(name: str) -> int | None:
    """Map a config.HOTKEY name (e.g. 'f9', 'f8', 'pause', '0x78') to a VK code."""
    if not name:
        return None
    key = name.strip().lower()
    if key.startswith("0x"):
        try:
            value = int(key, 16)
            return value if 0 < value < 256 else None
        except ValueError:
            return None
    match = re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", key)
    if match:
        return 0x70 + int(match.group(1)) - 1
    if key in _HOTKEY_SPECIAL:
        return _HOTKEY_SPECIAL[key]
    if len(key) == 1 and (key.isalpha() or key.isdigit()):
        return ord(key.upper())
    return None


class AudioListener:
    def __init__(
        self,
        on_wake: WakeCallback,
        on_utterance: UtteranceCallback,
        on_cancel: CancelCallback,
        on_error: ErrorCallback,
        on_ready: ReadyCallback | None = None,
        on_followup_speech: Callable[[int], None] | None = None,
        on_wake_verify: WakeVerifyCallback | None = None,
    ) -> None:
        self._on_wake = on_wake
        self._on_utterance = on_utterance
        self._on_cancel = on_cancel
        self._on_error = on_error
        self._on_ready = on_ready
        self._on_followup_speech = on_followup_speech
        self._on_wake_verify = on_wake_verify

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._wake_paused = threading.Event()
        self._verify_lock = threading.Lock()
        self._verify_seq = 0
        self._verify_active_seq = 0
        self._verify_waiting = False
        self._verify_result: tuple[int, bool] | None = None
        self._verify_custom_score = 0.0
        self._speaking_muted = threading.Event()
        self._mute_lock = threading.Lock()
        self._wake_cooldown_until = 0.0
        self._was_wake_muted = False
        self._ptt_event = threading.Event()
        self._followup_lock = threading.Lock()
        self._pending_followup: tuple[int, float] | None = None
        self._cancel_followup_flag = False
        self._queue: "queue.Queue[np.ndarray]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stream = None
        self._health_lock = threading.Lock()
        self._ready = False
        self._startup_complete = False
        self._startup_failed = False
        self._last_loop_heartbeat = 0.0
        self._last_audio_callback = 0.0
        self._hotkey_vk: int | None = None
        self._hotkey_was_down = False
        self._ww: WakeWordDetector | None = None

        # Rolling pre-detection mic audio for wake-word verification.
        ring_frames = max(
            1,
            int(
                np.ceil(
                    float(config.WAKE_VERIFY_PREROLL_SECONDS)
                    * config.SAMPLE_RATE
                    / config.FRAME_SAMPLES
                )
            ),
        )
        self._wake_ring_frames = ring_frames
        self._wake_ring: deque[np.ndarray] = deque(maxlen=ring_frames)

        # Recording state (touched only by the listener thread).
        self._recording = False
        self._verify_mode = False
        self._verify_buffers: list[np.ndarray] = []
        self._verify_post_frames = 0
        self._followup_mode = False
        self._followup_deadline = 0.0
        self._preroll: deque[np.ndarray] = deque(maxlen=4)  # ~320ms pre-roll for follow-up
        self._generation: int | None = None
        self._buffers: list[np.ndarray] = []
        self._total_samples = 0
        self._recording_start = 0.0
        self._ignore_until = 0.0
        self._speech_started = False
        self._speech_samples = 0
        self._silence_samples = 0
        self._ambient_rms = 0.006

        self._last_hotkey = 0.0
        self._last_callback_warning = 0.0

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="ellie-audio", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        with self._health_lock:
            self._ready = False
        self._ptt_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_healthy(self) -> bool:
        now = time.monotonic()
        with self._health_lock:
            return (
                self._ready
                and now - self._last_loop_heartbeat <= 5.0
                and now - self._last_audio_callback <= 5.0
                and self.is_alive
            )

    @property
    def startup_complete(self) -> bool:
        with self._health_lock:
            return self._startup_complete

    @property
    def startup_failed(self) -> bool:
        with self._health_lock:
            return self._startup_failed

    @property
    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    @property
    def is_recording(self) -> bool:
        return bool(self._recording)

    @property
    def is_user_speaking(self) -> bool:
        """True while recording/verifying the user's voice."""
        return bool(self._recording or self._verify_waiting)

    @property
    def is_speaking_muted(self) -> bool:
        """True while Ellie is speaking with the wake detector muted."""
        return self._speaking_muted.is_set()

    def start_followup(self, generation: int, duration_seconds: float | None = None) -> None:
        """Enter follow-up listening mode for ``duration_seconds`` (no wake word needed)."""
        duration = float(config.FOLLOWUP_SECONDS if duration_seconds is None else duration_seconds)
        with self._followup_lock:
            self._cancel_followup_flag = False
            self._pending_followup = (int(generation), max(0.5, duration))

    def cancel_followup(self) -> None:
        """Cancel any active or pending follow-up listening window."""
        with self._followup_lock:
            self._pending_followup = None
            self._cancel_followup_flag = True

    def resume_wake(self) -> None:
        """Return to idle wake listening after an active flow finishes."""
        with self._verify_lock:
            self._verify_waiting = False
            self._verify_result = None
        self._verify_mode = False
        self._verify_buffers = []
        self._verify_post_frames = 0
        self._wake_paused.clear()
        self._wake_ring.clear()

    def submit_wake_verification(self, seq: int, accepted: bool) -> None:
        """Worker hands back the wake-verification decision to the listener loop."""
        with self._verify_lock:
            if not self._verify_waiting or seq != self._verify_active_seq:
                return
            self._verify_result = (int(seq), bool(accepted))

    def set_paused(self, paused: bool) -> None:
        popup_debug.event("AUDIO_SET_PAUSED", paused=bool(paused))
        if paused:
            self._pause_event.set()
            self._ptt_event.clear()
            self.cancel_followup()
        else:
            self._pause_event.clear()
            self._ptt_event.clear()
            if self._ww is not None:
                try:
                    self._ww.reset()
                except Exception:
                    pass

    def set_speaking_muted(self, muted: bool, cooldown_seconds: float = 0.0) -> None:
        """Mute wake word detector while Ellie is speaking + cooldown after TTS ends."""
        if muted:
            self._speaking_muted.set()
            with self._mute_lock:
                self._wake_cooldown_until = max(self._wake_cooldown_until, time.monotonic())
        else:
            if cooldown_seconds > 0.0:
                with self._mute_lock:
                    self._wake_cooldown_until = max(
                        self._wake_cooldown_until, time.monotonic() + float(cooldown_seconds)
                    )
            self._speaking_muted.clear()
        if self._ww is not None:
            try:
                self._ww.reset()
            except Exception:
                pass

    def _is_wake_muted(self) -> bool:
        if self._speaking_muted.is_set():
            return True
        with self._mute_lock:
            return time.monotonic() < self._wake_cooldown_until

    # -------------------------------------------------------------- sounddevice
    def _audio_callback(self, indata, frames, time_info, status) -> None:
        if self._stop_event.is_set():
            return
        with self._health_lock:
            self._last_audio_callback = time.monotonic()
        if status:
            now = time.monotonic()
            if now - self._last_callback_warning > 5.0:
                self._last_callback_warning = now
                log.warning("Microphone status: %s", status)
        try:
            self._queue.put(indata.copy())
        except Exception:
            pass

    def _notify_error(self, message: str) -> None:
        with self._health_lock:
            self._startup_complete = True
            if not self._ready:
                self._startup_failed = True
        try:
            self._on_error(message)
        except Exception:
            log.exception("on_error callback failed")

    def _notify_ready(self, info: dict) -> None:
        with self._health_lock:
            self._startup_complete = True
            self._ready = True
        if self._on_ready is None:
            return
        try:
            self._on_ready(info)
        except Exception:
            log.exception("on_ready callback failed")

    # -------------------------------------------------------------------- run
    def _run(self) -> None:
        stream = None
        ready_info: dict = {
            "wake_word_ok": False,
            "hotkey_ok": False,
            "wake_error": "",
            "hotkey_error": "",
        }
        try:
            # 1) Wake word (failure is non-fatal: push-to-talk still works).
            try:
                detector = WakeWordDetector()
                detector.load()
                self._ww = detector
                ready_info["wake_word_ok"] = True
            except Exception as exc:
                self._ww = None
                ready_info["wake_error"] = str(exc)
                log.warning("Wake word unavailable: %s", exc)

            if self._stop_event.is_set():
                return

            # 2) Microphone.
            try:
                import sounddevice as sd
            except Exception as exc:
                self._notify_error(
                    "The sounddevice package is not installed or PortAudio could not load. "
                    "Run: pip install -r requirements.txt"
                )
                log.error("sounddevice import failed: %s", exc)
                return

            try:
                sd.query_devices(kind="input")
            except Exception as exc:
                self._notify_error(
                    "No microphone was found. Connect or enable a microphone, check Windows "
                    f"privacy settings, then restart Ellie. Details: {exc}"
                )
                log.error("No input device: %s", exc)
                return

            try:
                stream = sd.InputStream(
                    samplerate=config.SAMPLE_RATE,
                    channels=1,
                    dtype="int16",
                    blocksize=config.FRAME_SAMPLES,
                    callback=self._audio_callback,
                )
                stream.start()
                self._stream = stream
            except Exception as exc:
                self._notify_error(
                    "I couldn't open the microphone. It may be in use by another app or disabled. "
                    f"Details: {exc}"
                )
                log.error("Could not open microphone stream: %s", exc)
                return

            # 3) Global push-to-talk fallback (polled in _loop via GetAsyncKeyState).
            self._hotkey_vk = resolve_hotkey_vk(config.HOTKEY)
            self._hotkey_was_down = False
            if self._hotkey_vk is not None:
                ready_info["hotkey_ok"] = True
            else:
                ready_info["hotkey_error"] = (
                    f"Unsupported HOTKEY value {config.HOTKEY!r} in config.py "
                    "(use a single key such as 'f9', 'f8' or 'pause')"
                )
                log.warning("Push-to-talk hotkey unavailable: %s", ready_info["hotkey_error"])

            if self._stop_event.is_set():
                return

            if not ready_info["wake_word_ok"] and not ready_info["hotkey_ok"]:
                self._notify_error(
                    "Neither wake word nor push-to-talk could start. "
                    f"Wake word: {ready_info['wake_error'] or 'failed'}. "
                    f"Hotkey: {ready_info['hotkey_error'] or 'failed'}."
                )
                return

            if not ready_info["wake_word_ok"]:
                print("[Ellie] Wake word unavailable; press "
                      f"{config.HOTKEY.upper()} to talk. ({ready_info['wake_error']})")
            if not ready_info["hotkey_ok"]:
                print("[Ellie] Global hotkey unavailable; wake word still works. "
                      f"({ready_info['hotkey_error']})")

            self._notify_ready(ready_info)
            self._loop()
        except Exception as exc:  # keep failures inside the thread readable
            log.exception("Audio listener crashed")
            self._notify_error(f"The audio listener stopped unexpectedly: {exc}")
        finally:
            with self._health_lock:
                if not self._stop_event.is_set():
                    self._startup_failed = True
                self._ready = False
                self._startup_complete = True
            self._hotkey_vk = None
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
            self._stream = None
            self._ww = None

    # ---------------------------------------------------------------- hotkey
    def _poll_hotkey(self) -> None:
        """Detect a press edge of the configured global hotkey (Windows only)."""
        vk = self._hotkey_vk
        if vk is None:
            return
        try:
            down = bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:
            return
        if down and not self._hotkey_was_down:
            popup_debug.event(
                "F9_EDGE_DOWN",
                vk=vk,
                paused=self._pause_event.is_set(),
                recording=self._recording,
                verify_mode=self._verify_mode,
                since_last=time.monotonic() - self._last_hotkey,
            )
            self._hotkey_pressed()
        self._hotkey_was_down = down

    def _hotkey_pressed(self) -> None:
        if self._pause_event.is_set():
            popup_debug.event("HOTKEY_IGNORED", reason="paused")
            return
        now = time.monotonic()
        if now - self._last_hotkey < config.HOTKEY_DEBOUNCE_SECONDS:
            popup_debug.event("HOTKEY_IGNORED", reason="debounce", delta=now - self._last_hotkey)
            return
        if self._recording:
            popup_debug.event("HOTKEY_IGNORED", reason="recording")
            return
        self._last_hotkey = now
        popup_debug.event("HOTKEY_ACCEPTED", hotkey=config.HOTKEY.upper())
        popup_debug.set_context(last_hotkey=f"F9 accepted at {time.time():.3f}")
        log.info("Push-to-talk pressed (%s).", config.HOTKEY.upper())
        self._ptt_event.set()

    # ------------------------------------------------------------------ loop
    def _loop(self) -> None:
        while not self._stop_event.is_set():
            with self._health_lock:
                self._last_loop_heartbeat = time.monotonic()
            if self._pause_event.is_set():
                if self._verify_mode or self._verify_waiting:
                    with self._verify_lock:
                        self._verify_waiting = False
                        self._verify_result = None
                    self._verify_mode = False
                    self._verify_buffers = []
                    self._verify_post_frames = 0
                    self._wake_ring.clear()
                if self._recording:
                    self._cancel_recording("paused")
                # Drain queued microphone frames while paused so resuming starts fresh.
                try:
                    self._queue.get(timeout=0.05)
                except queue.Empty:
                    pass
                continue

            self._poll_hotkey()
            # Handle pending follow-up start / cancel requests from assistant thread.
            cancel_fu = False
            pending_fu = None
            with self._followup_lock:
                if self._cancel_followup_flag:
                    cancel_fu = True
                    self._cancel_followup_flag = False
                if self._pending_followup is not None:
                    pending_fu = self._pending_followup
                    self._pending_followup = None

            if cancel_fu and self._recording and self._followup_mode:
                self._discard_recording()

            if pending_fu is not None and not self._pause_event.is_set() and not self._speaking_muted.is_set():
                fu_gen, fu_duration = pending_fu
                self._begin_followup(fu_gen, fu_duration)

            # Apply the wake-word verification decision from the assistant worker.
            with self._verify_lock:
                verify_result = self._verify_result
                self._verify_result = None
                verify_active = (
                    verify_result is not None
                    and self._verify_waiting
                    and verify_result[0] == self._verify_active_seq
                )
                if verify_active:
                    self._verify_waiting = False
            if verify_active and verify_result is not None:
                v_seq, v_accepted = verify_result
                popup_debug.event("WAKE_VERIFY_DECISION", seq=v_seq, accepted=v_accepted)
                if v_accepted:
                    log.info("Wake verification accepted (seq=%s); starting command recording.", v_seq)
                    self._begin_recording("wake")
                else:
                    self._silent_wake_cooldown(v_seq)

            if not self._recording and self._ptt_event.is_set():
                self._ptt_event.clear()
                self._begin_recording("hotkey")

            try:
                block = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if self._stop_event.is_set():
                break

            frame = np.asarray(block, dtype=np.int16).reshape(-1)
            if frame.size == 0:
                continue

            if self._verify_mode:
                self._handle_verify_post_frame(frame)
                continue

            if self._recording:
                self._handle_record_frame(frame)
                continue

            self._update_ambient(frame)
            if self._ww is None or frame.size != config.FRAME_SAMPLES:
                continue

            # Skip wake-word inference while active (TTS/recording/follow-up/Gemini) or in cooldown.
            if self._wake_paused.is_set() or self._speaking_muted.is_set():
                self._wake_ring.clear()
                self._was_wake_muted = True
                continue
            if self._is_wake_muted():
                # Keep filling pre-roll during cooldown so the next phrase is not clipped.
                self._wake_ring.append(frame.copy())
                self._was_wake_muted = True
                continue
            if self._was_wake_muted:
                self._was_wake_muted = False
                try:
                    self._ww.reset()
                except Exception:
                    pass

            self._wake_ring.append(frame.copy())
            try:
                detected = self._ww.process(frame)
            except Exception as exc:
                log.exception("Wake word inference failed; disabling wake word for this session")
                self._ww = None
                self._notify_error(
                    f"The wake word engine stopped working ({exc}). Press {config.HOTKEY.upper()} to talk."
                )
                continue
            if detected:
                self._begin_wake_verify()

    # -------------------------------------------------------------- recording
    def _verify_postroll_frame_target(self) -> int:
        return max(
            1,
            int(
                round(
                    float(config.WAKE_VERIFY_POSTROLL_SECONDS)
                    * config.SAMPLE_RATE
                    / config.FRAME_SAMPLES
                )
            ),
        )

    def _begin_wake_verify(self) -> None:
        buffers = list(self._wake_ring)
        self._wake_ring.clear()
        # Guarantee a fixed pre-roll even at startup / right after unmute.
        if len(buffers) < self._wake_ring_frames:
            pad = np.zeros(config.FRAME_SAMPLES, dtype=np.int16)
            buffers = [pad.copy() for _ in range(self._wake_ring_frames - len(buffers))] + buffers
        # Capture detector metadata BEFORE reset() clears last_score/custom score.
        source = getattr(self._ww, "last_source", "?") if self._ww is not None else "?"
        score = float(getattr(self._ww, "last_score", 0.0)) if self._ww is not None else 0.0
        custom_score = (
            float(getattr(self._ww, "last_custom_score", 0.0)) if self._ww is not None else 0.0
        )
        with self._verify_lock:
            self._verify_seq += 1
            self._verify_active_seq = self._verify_seq
            self._verify_result = None
            self._verify_waiting = False
            seq = self._verify_seq
        self._verify_custom_score = custom_score
        self._wake_paused.set()
        if self._ww is not None:
            try:
                self._ww.reset()
            except Exception:
                pass
        if not buffers:
            self._silent_wake_cooldown(seq)
            return
        self._verify_buffers = buffers
        self._verify_post_frames = 0
        self._verify_mode = True
        popup_debug.set_context(
            last_wake_score=score,
            last_custom_score=custom_score,
            last_verify=f"candidate seq={seq} source={source} score={score:.3f} custom={custom_score:.3f}",
        )
        popup_debug.event(
            "WAKE_CANDIDATE",
            seq=seq,
            source=source,
            score=score,
            custom_score=custom_score,
            frames=len(buffers),
        )
        log.info(
            "Wake candidate (source=%s, score=%.3f, custom_score=%.3f): pre-roll %.2fs captured (seq=%s, frames=%d); collecting %d post-roll frames.",
            source,
            score,
            custom_score,
            sum(b.size for b in buffers) / config.SAMPLE_RATE,
            seq,
            len(buffers),
            self._verify_postroll_frame_target(),
        )

    def _handle_verify_post_frame(self, frame: np.ndarray) -> None:
        self._verify_buffers.append(frame.copy())
        self._verify_post_frames += 1
        target = self._verify_postroll_frame_target()
        if self._verify_post_frames < target:
            return
        buffers = self._verify_buffers
        post_frames = self._verify_post_frames
        self._verify_buffers = []
        self._verify_post_frames = 0
        self._verify_mode = False
        with self._verify_lock:
            seq = self._verify_active_seq
            self._verify_waiting = True
        audio_i16 = np.concatenate(buffers).astype(np.int16, copy=False)
        audio = audio_i16.astype(np.float32) / 32768.0
        log.info(
            "Wake verification audio captured (seq=%s, total=%.2fs, post_roll_frames=%d); transcribing.",
            seq,
            audio.size / config.SAMPLE_RATE,
            post_frames,
        )
        if self._stop_event.is_set():
            return
        if self._on_wake_verify is None:
            with self._verify_lock:
                self._verify_waiting = False
            self._silent_wake_cooldown(seq)
            return
        try:
            self._on_wake_verify(seq, audio, self._verify_custom_score)
        except Exception:
            log.exception("on_wake_verify callback failed")
            self.submit_wake_verification(seq, False)

    def _silent_wake_cooldown(self, seq: int) -> None:
        cooldown = float(config.WAKE_VERIFY_COOLDOWN_SECONDS)
        with self._mute_lock:
            self._wake_cooldown_until = max(
                self._wake_cooldown_until, time.monotonic() + cooldown
            )
        self._verify_mode = False
        self._verify_buffers = []
        self._verify_post_frames = 0
        self._wake_paused.clear()
        self._wake_ring.clear()
        self._was_wake_muted = True
        popup_debug.event("WAKE_VERIFY_REJECTED_COOLDOWN", seq=seq, cooldown=cooldown)
        log.info(
            "Wake verification rejected (seq=%s); silent cooldown %.1fs.",
            seq,
            cooldown,
        )

    def _begin_recording(self, source: str) -> None:
        popup_debug.event("BEGIN_RECORDING", source=source, paused=self._pause_event.is_set())
        with self._verify_lock:
            self._verify_waiting = False
            self._verify_result = None
        self._verify_mode = False
        self._verify_buffers = []
        self._verify_post_frames = 0
        self._wake_ring.clear()
        self._wake_paused.set()
        self._ptt_event.clear()
        try:
            generation = int(self._on_wake(source))
        except Exception:
            log.exception("on_wake callback failed")
            generation = -1
        self._generation = generation
        self._recording = True
        self._followup_mode = False
        self._followup_deadline = 0.0
        self._buffers = []
        self._total_samples = 0
        now = time.monotonic()
        self._recording_start = now
        self._ignore_until = now + (config.WAKE_TAIL_IGNORE_SECONDS if source == "wake" else 0.0)
        self._speech_started = False
        self._speech_samples = 0
        self._silence_samples = 0
        if self._ww is not None:
            self._ww.reset()
        log.info("Recording started (%s, generation=%s).", source, generation)

    def _begin_followup(self, generation: int, duration_seconds: float) -> None:
        now = time.monotonic()
        self._wake_paused.set()
        self._wake_ring.clear()
        self._generation = generation
        self._recording = True
        self._followup_mode = True
        self._followup_deadline = now + float(duration_seconds)
        self._buffers = []
        self._preroll.clear()
        self._total_samples = 0
        self._recording_start = now
        self._ignore_until = now + float(config.FOLLOWUP_ECHO_GUARD_SECONDS)
        self._speech_started = False
        self._speech_samples = 0
        self._silence_samples = 0
        if self._ww is not None:
            self._ww.reset()

    def _discard_recording(self) -> tuple[int | None, list[np.ndarray]]:
        generation = self._generation
        buffers = self._buffers
        self._recording = False
        self._followup_mode = False
        self._followup_deadline = 0.0
        self._generation = None
        self._buffers = []
        self._preroll.clear()
        self._total_samples = 0
        self._speech_started = False
        self._speech_samples = 0
        self._silence_samples = 0
        self._ignore_until = 0.0
        if self._ww is not None:
            self._ww.reset()
        return generation, buffers

    def _cancel_recording(self, reason: str) -> None:
        generation, _ = self._discard_recording()
        if reason in ("no speech", "too short", "too long without speech"):
            cooldown = float(config.WAKE_CANCEL_COOLDOWN_SECONDS)
            with self._mute_lock:
                self._wake_cooldown_until = max(self._wake_cooldown_until, time.monotonic() + cooldown)
            log.info(
                "Recording cancelled (%s, generation=%s); wake word cooldown %.1fs.",
                reason,
                generation,
                cooldown,
            )
        else:
            log.info("Recording cancelled (%s, generation=%s).", reason, generation)
        if generation is not None and not self._stop_event.is_set():
            try:
                self._on_cancel(generation, reason)
            except Exception:
                log.exception("on_cancel callback failed")

    def _finish_recording(self) -> None:
        generation = self._generation
        buffers = self._buffers
        speech_samples = self._speech_samples
        total_samples = self._total_samples
        self._discard_recording()
        if generation is None or not buffers:
            return
        min_samples = int(config.MIN_SPEECH_SECONDS * config.SAMPLE_RATE)
        if speech_samples < min_samples:
            log.info("Recording discarded (too short: %.2fs voiced).", speech_samples / config.SAMPLE_RATE)
            if not self._stop_event.is_set():
                try:
                    self._on_cancel(generation, "too short")
                except Exception:
                    log.exception("on_cancel callback failed")
            return
        audio_i16 = np.concatenate(buffers).astype(np.int16, copy=False)
        audio = audio_i16.astype(np.float32) / 32768.0
        log.info(
            "Recording finished: %.2fs audio (%.2fs voiced, generation=%s).",
            total_samples / config.SAMPLE_RATE,
            speech_samples / config.SAMPLE_RATE,
            generation,
        )
        if not self._stop_event.is_set():
            try:
                self._on_utterance(generation, audio)
            except Exception:
                log.exception("on_utterance callback failed")

    def _handle_record_frame(self, frame: np.ndarray) -> None:
        now = time.monotonic()

        # In follow-up mode, wait quietly without buffering until speech starts (or timeout).
        if self._followup_mode and not self._speech_started:
            if now >= self._followup_deadline:
                self._cancel_recording("followup_timeout")
                return
            if now < self._ignore_until:
                return
            self._preroll.append(frame.copy())
            rms = self._rms(frame)
            threshold = self._followup_threshold()
            if rms >= threshold:
                self._speech_started = True
                self._recording_start = now
                self._buffers = list(self._preroll)
                self._total_samples = sum(b.size for b in self._buffers)
                self._preroll.clear()
                self._speech_samples = frame.size
                self._silence_samples = 0
                log.info("FOLLOWUP_SPEECH (generation=%s, rms=%.4f, threshold=%.4f).", self._generation, rms, threshold)
                if self._on_followup_speech is not None and self._generation is not None:
                    try:
                        self._on_followup_speech(self._generation)
                    except Exception:
                        log.debug("on_followup_speech callback failed", exc_info=True)
            else:
                self._update_ambient(frame)
            return

        self._buffers.append(frame.copy())
        self._total_samples += frame.size

        # Ignore the tail of the wake word itself for speech-start detection.
        if now < self._ignore_until:
            if now - self._recording_start >= config.COMMAND_START_TIMEOUT_SECONDS:
                self._cancel_recording("no speech")
            elif self._total_samples >= int(config.MAX_RECORD_SECONDS * config.SAMPLE_RATE):
                self._cancel_recording("no speech")
            return

        rms = self._rms(frame)
        threshold = self._silence_threshold()
        if rms >= threshold:
            self._speech_started = True
            self._speech_samples += frame.size
            self._silence_samples = 0
        elif self._speech_started:
            self._silence_samples += frame.size

        elapsed = now - self._recording_start

        if not self._speech_started and elapsed >= config.COMMAND_START_TIMEOUT_SECONDS:
            self._cancel_recording("no speech")
            return

        silence_limit = int(config.SILENCE_DURATION_SECONDS * config.SAMPLE_RATE)
        max_samples = int(config.MAX_RECORD_SECONDS * config.SAMPLE_RATE)
        if self._speech_started and (self._silence_samples >= silence_limit or self._total_samples >= max_samples):
            self._finish_recording()
            return
        if self._total_samples >= max_samples:
            self._cancel_recording("too long without speech")

    # ------------------------------------------------------------- audio maths
    @staticmethod
    def _rms(frame_i16: np.ndarray) -> float:
        data = frame_i16.astype(np.float32) / 32768.0
        return float(np.sqrt(np.mean(np.square(data)) + 1e-12))

    def _update_ambient(self, frame_i16: np.ndarray) -> None:
        rms = self._rms(frame_i16)
        if rms < 0.04:
            self._ambient_rms = 0.98 * self._ambient_rms + 0.02 * min(rms, 0.02)
            self._ambient_rms = min(max(self._ambient_rms, 0.0005), 0.02)

    def _silence_threshold(self) -> float:
        threshold = max(config.SILENCE_RMS_THRESHOLD, self._ambient_rms * config.NOISE_FLOOR_MULTIPLIER)
        return min(max(threshold, 0.006), 0.08)

    def _followup_threshold(self) -> float:
        """Follow-up speech must be clearly above the ambient noise floor."""
        threshold = max(
            float(config.FOLLOWUP_MIN_RMS),
            self._ambient_rms * float(config.FOLLOWUP_NOISE_MULTIPLIER),
        )
        return min(max(threshold, 0.012), 0.10)


if __name__ == "__main__":
    # Quick live meter: prints whether openWakeWord fires and dumps recording stats.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    def _wake(source: str) -> int:
        print(f">>> WAKE ({source})")
        return 1

    def _utt(gen: int, audio: np.ndarray) -> None:
        print(f">>> UTTERANCE gen={gen} duration={len(audio) / config.SAMPLE_RATE:.2f}s peak={np.abs(audio).max():.3f}")

    def _cancel(gen: int, reason: str) -> None:
        print(f">>> CANCELLED gen={gen}: {reason}")

    listener = AudioListener(_wake, _utt, _cancel, lambda msg: print(f">>> ERROR: {msg}"), lambda info: print(f">>> READY: {info}"))
    listener.start()
    try:
        while listener.is_alive:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        listener.stop()
