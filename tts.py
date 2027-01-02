"""Text-to-speech for Ellie: warm XTTS v2 voice clone, Edge TTS fallback.

The zero-shot XTTS v2 model is configured by ``voice_samples/voice_config.json``
(references 004, 010, 013, 018, 022; temperature 0.55). It runs in a persistent
worker process under the isolated ``.venv_xtts`` interpreter, loaded once at
startup and kept warm for the life of Ellie. Replies are split into sentences; each sentence gets a fresh random seed,
silence is trimmed, and sentence N+1 is synthesized while sentence N plays.

If XTTS fails for any reason (worker not ready, model error, generation error),
the error is reported to the UI callback and the remaining text is spoken with
Edge TTS (``en-IN-NeerjaNeural``). ``stop()`` can be called from any thread
(the wake-word listener uses it to interrupt Ellie mid-sentence).
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import queue
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from array import array
from pathlib import Path
from typing import Callable

import config

log = logging.getLogger(__name__)


# English-only TTS: always use the English voice regardless of reply text.
def detect_speech_language(text: str) -> str:
    """Kept for compatibility; English-only mode always returns ``'en'``."""
    return "en"


def voice_for_text(text: str) -> str:
    return config.VOICE_ENGLISH


def split_sentences(text: str) -> list[str]:
    """Split reply text into sentences for sequential synthesis.

    Sentence-ending punctuation runs (``.``/``!``/``?``, including ``...``) plus
    optional closing quotes/brackets end a sentence when followed by whitespace
    or end of text. Decimal numbers such as ``3.5`` are not split.
    """
    clean = " ".join((text or "").split()).strip()
    if not clean:
        return []
    parts: list[str] = []
    start = 0
    i = 0
    n = len(clean)
    closing = "\"')]}”’"
    while i < n:
        ch = clean[i]
        if ch in ".!?":
            j = i + 1
            while j < n and clean[j] in ".!?":
                j += 1
            while j < n and clean[j] in closing:
                j += 1
            if j >= n:
                i = j
                continue
            if clean[j].isspace():
                # Decimal like "3.5" never has whitespace right after the dot,
                # but guard independently in case of odd spacing.
                if ch == "." and i > 0 and clean[i - 1].isdigit() and j < n and clean[j].isdigit():
                    i += 1
                    continue
                segment = clean[start:j].strip()
                if segment:
                    parts.append(segment)
                while j < n and clean[j].isspace():
                    j += 1
                start = j
                i = j
                continue
        i += 1
    tail = clean[start:].strip()
    if tail:
        parts.append(tail)
    return parts or [clean]


XTTS_TRIM_PAD_MS = 50  # 50 ms per edge -> ~100 ms natural pause between sentences
XTTS_TRIM_THRESHOLD_RATIO = 0.02


def trim_wav_silence(
    path: Path,
    pad_ms: int = XTTS_TRIM_PAD_MS,
    threshold_ratio: float = XTTS_TRIM_THRESHOLD_RATIO,
) -> dict:
    """Trim leading/trailing silence from a PCM_16 mono WAV in place.

    Keeps ``pad_ms`` of silence on each edge so concatenated XTTS clips have a
    short natural pause instead of seconds of dead air. Returns timing info, or
    an empty dict if the file cannot be trimmed (the original is left intact).
    """
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            comptype = wf.getcomptype()
            raw = wf.readframes(wf.getnframes())
        if channels != 1 or sampwidth != 2 or comptype != "NONE" or not raw:
            return {}
        samples = array("h")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
        if not samples:
            return {}
        peak = max(max(samples), -min(samples))
        if peak <= 0:
            return {}
        threshold = max(64, int(peak * threshold_ratio))
        first = 0
        while first < len(samples) and abs(samples[first]) <= threshold:
            first += 1
        if first >= len(samples):
            return {}
        last = len(samples) - 1
        while last > first and abs(samples[last]) <= threshold:
            last -= 1
        pad = max(0, int(framerate * pad_ms / 1000.0))
        start = max(0, first - pad)
        end = min(len(samples), last + 1 + pad)
        core = samples[start:end]
        # Always leave the same pad at both edges, even when XTTS starts or
        # ends on speech, so back-to-back clips have ~100 ms of natural pause.
        missing_lead = pad - (first - start)
        missing_tail = pad - (end - (last + 1))
        if missing_lead > 0 or missing_tail > 0:
            trimmed = array("h", [0] * max(0, missing_lead))
            trimmed.extend(core)
            trimmed.extend([0] * max(0, missing_tail))
        else:
            trimmed = core
        if sys.byteorder == "big":
            trimmed.byteswap()
        tmp_path = path.with_name(path.stem + ".trim.wav")
        with wave.open(str(tmp_path), "wb") as out:
            out.setnchannels(channels)
            out.setsampwidth(sampwidth)
            out.setframerate(framerate)
            out.writeframes(trimmed.tobytes())
        os.replace(str(tmp_path), str(path))
        trailing_silence = len(samples) - 1 - last
        return {
            "lead_removed_ms": round(max(0, first - pad) * 1000.0 / framerate),
            "tail_removed_ms": round(max(0, trailing_silence - pad) * 1000.0 / framerate),
            "audio_seconds": round(len(trimmed) / float(framerate), 3),
        }
    except Exception as exc:  # noqa: BLE001
        log.debug("XTTS clip silence trim skipped: %s", exc)
        try:
            path.with_name(path.stem + ".trim.wav").unlink(missing_ok=True)
        except OSError:
            pass
        return {}


class TTSError(RuntimeError):
    """Speech output failed; message is safe to print/display."""


class XTTSUnavailable(RuntimeError):
    """XTTS synthesis failed; the caller should fall back to Edge TTS."""


class EllieVoiceUnavailable(RuntimeError):
    """GPT-SoVITS Ellie voice failed; the caller should fall back safely."""


def _make_tts_temp_dir() -> Path:
    """Create a private TTS temp dir under project data/, never in .venv_xtts.

    ``tempfile.mkdtemp()`` silently falls back to the current directory when
    TEMP/TMP is missing or not writable; from a venv-launched process that can
    land inside ``.venv_xtts``, where WAV writes fail. Use the project's own
    writable state area instead (with an explicit %TEMP% fallback).
    """
    base = Path(config.BASE_DIR) / "data" / "tts_temp"
    try:
        base.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="ellie_tts_", dir=str(base)))
    except OSError as exc:
        log.warning("Could not create TTS temp dir under %s: %s", base, exc)

    for variable in ("TEMP", "TMP"):
        candidate = os.getenv(variable)
        if not candidate:
            continue
        path = Path(candidate)
        if ".venv_xtts" in str(path).lower() or not path.is_dir():
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="ellie_tts_", dir=str(path)))
        except OSError:
            continue
    raise TTSError("No writable temporary directory is available for speech output.")


class _XTTSWorker:
    """Parent-side handle for a persistent TTS worker subprocess."""

    label = "XTTS"
    error_cls = XTTSUnavailable

    def __init__(self, python_exe: Path, script: Path, args: list[str], cwd: Path) -> None:
        self._python_exe = python_exe
        self._script = script
        self._args = list(args)
        self._cwd = cwd
        self._responses: "queue.Queue[dict]" = queue.Queue()
        self._stderr_tail: "collections.deque[str]" = collections.deque(maxlen=12)
        self._request_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._next_id = 0
        self._closed = False
        self.proc: subprocess.Popen[str] | None = None
        self.info: dict = {}

    # ----------------------------------------------------------- diagnostics
    def _stderr_hint(self, max_lines: int = 2) -> str:
        lines = [line for line in list(self._stderr_tail)[-max_lines:] if line]
        if not lines:
            return ""
        hint = " | ".join(lines)
        return f" [stderr: {hint[:280]}]"

    # -------------------------------------------------------------- threads
    def _read_stdout(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            self._responses.put({"event": "eof"})
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    log.debug("%s worker non-JSON stdout: %s", self.label, line[:300])
                    continue
                if isinstance(msg, dict):
                    self._responses.put(msg)
        except Exception as exc:  # noqa: BLE001
            if not self._closed:
                log.debug("%s worker stdout reader ended: %s", self.label, exc)
        finally:
            self._responses.put({"event": "eof"})

    def _read_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.rstrip()
                if not text:
                    continue
                self._stderr_tail.append(text)
                log.debug("%s worker: %s", self.label, text)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- start
    def start(self, timeout: float) -> None:
        env = os.environ.copy()
        env["COQUI_TOS_AGREED"] = "1"
        env["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env.setdefault("TOKENIZERS_PARALLELISM", "false")
        cmd = [str(self._python_exe), str(self._script), *self._args]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(self._cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=flags,
        )
        name = "ellie-voice" if self.label == "ellie_voice" else "xtts"
        threading.Thread(target=self._read_stdout, name=f"{name}-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"{name}-stderr", daemon=True).start()

        deadline = time.monotonic() + float(timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise self.error_cls(
                    f"{self.label} worker startup timed out after {float(timeout):.0f}s{self._stderr_hint()}"
                )
            try:
                msg = self._responses.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                if self.proc is not None and self.proc.poll() is not None and self._responses.empty():
                    code = self.proc.returncode
                    self.close()
                    raise self.error_cls(
                        f"{self.label} worker exited during startup (code {code}){self._stderr_hint()}"
                    )
                continue
            event = msg.get("event")
            if event == "ready":
                self.info = dict(msg)
                return
            if event == "startup_error":
                detail = f"{msg.get('error_type', 'Error')}: {msg.get('error', 'startup failed')}"
                self.close()
                raise self.error_cls(detail)
            if event == "eof":
                self.close()
                raise self.error_cls(f"{self.label} worker exited during startup{self._stderr_hint()}")

    # ---------------------------------------------------------------- synth
    def synth(self, text: str, out_path: Path, seed: int, timeout: float) -> dict:
        with self._request_lock:
            if self._closed or self.proc is None or self.proc.poll() is not None:
                raise self.error_cls(f"{self.label} worker is not running")
            if self.proc.stdin is None:
                raise self.error_cls(f"{self.label} worker stdin is unavailable")
            self._next_id += 1
            req_id = self._next_id
            payload = {
                "cmd": "synth",
                "id": req_id,
                "text": text,
                "out_path": str(out_path),
                "seed": int(seed),
            }
            try:
                self.proc.stdin.write(json.dumps(payload, ensure_ascii=True) + "\n")
                self.proc.stdin.flush()
            except Exception as exc:  # noqa: BLE001
                raise self.error_cls(
                    f"{self.label} worker write failed: {type(exc).__name__}: {exc}"
                ) from exc

            deadline = time.monotonic() + float(timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self.error_cls(
                        f"{self.label} generation timed out after {float(timeout):.0f}s"
                    )
                try:
                    msg = self._responses.get(timeout=min(remaining, 0.25))
                except queue.Empty:
                    if self.proc.poll() is not None and self._responses.empty():
                        code = self.proc.returncode
                        raise self.error_cls(
                            f"{self.label} worker exited during generation (code {code}){self._stderr_hint()}"
                        )
                    continue
                if msg.get("event") == "eof":
                    raise self.error_cls(
                        f"{self.label} worker exited during generation{self._stderr_hint()}"
                    )
                if msg.get("id") != req_id:
                    continue
                if not msg.get("ok"):
                    detail = f"{msg.get('error_type', 'Error')}: {msg.get('error', 'generation failed')}"
                    raise self.error_cls(f"{detail}{self._stderr_hint()}")
                return msg

    # ---------------------------------------------------------------- close
    def close(self) -> None:
        with self._close_lock:
            if self._closed and self.proc is None:
                return
            self._closed = True
            proc = self.proc
            self.proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:  # noqa: BLE001
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except Exception:  # noqa: BLE001
                        try:
                            proc.kill()
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            proc.wait(timeout=2.0)
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass


class _EllieVoiceWorker(_XTTSWorker):
    """Persistent GPT-SoVITS worker for Ellie's native voice."""

    label = "ellie_voice"
    error_cls = EllieVoiceUnavailable


class TTSPlayer:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._epoch = 0
        self._stop_event = threading.Event()
        self._playing = False
        self._pygame = None
        self._mixer_ready = False
        self._closed = False
        self._temp_dir = _make_tts_temp_dir()

        # XTTS state: idle -> loading -> ready | failed
        self._xtts_enabled = bool(getattr(config, "XTTS_ENABLED", True))
        self._voice_mode = "xtts"
        self._voice_locked = False
        self._xtts_state = "idle"
        self._xtts_error: str | None = None
        self._xtts_info: dict = {}
        self._xtts_worker: _XTTSWorker | None = None
        self._xtts_ready_event = threading.Event()
        self._xtts_thread: threading.Thread | None = None
        self._error_listener: Callable[[str], None] | None = None
        self.last_stats: dict = {}
        self._xtts_loaded_once = False
        self._xtts_reload_pending = False
        self._xtts_load_gen = 0
        self._xtts_busy = 0
        # Reasons another workload currently needs VRAM (e.g. "qwen", "app:godot").
        self._vram_holders: set[str] = set()

        # Native Ellie voice (GPT-SoVITS v2Pro) state.
        self._ellie_enabled = bool(getattr(config, "ELLIE_VOICE_ENABLED", True))
        self._ellie_state = "idle"
        self._ellie_error: str | None = None
        self._ellie_info: dict = {}
        self._ellie_worker: _EllieVoiceWorker | None = None
        self._ellie_ready_event = threading.Event()
        self._ellie_thread: threading.Thread | None = None
        self._ellie_loaded_once = False
        self._ellie_reload_pending = False
        self._ellie_load_gen = 0
        self._ellie_busy = 0
        self._ellie_previous_mode = "xtts"

    # -------------------------------------------------------------- control
    @property
    def epoch(self) -> int:
        """Increment every time stop() is called. Used to cancel stale replies."""
        with self._lock:
            return self._epoch

    @property
    def xtts_info(self) -> dict:
        with self._lock:
            return dict(self._xtts_info)

    @property
    def xtts_state(self) -> str:
        with self._lock:
            return self._xtts_state

    @property
    def voice_mode(self) -> str:
        with self._lock:
            return self._voice_mode

    @property
    def voice_locked(self) -> bool:
        with self._lock:
            return self._voice_locked

    @property
    def ellie_voice_state(self) -> str:
        with self._lock:
            return self._ellie_state

    @property
    def ellie_voice_info(self) -> dict:
        with self._lock:
            return dict(self._ellie_info)

    @property
    def ellie_voice_error(self) -> str | None:
        with self._lock:
            return self._ellie_error

    def set_voice_mode(self, mode: str, *, locked: bool) -> None:
        normalized = str(mode or "").strip().lower()
        if normalized not in {"edge", "xtts", "ellie_voice"}:
            raise ValueError(f"unsupported voice mode: {mode!r}")
        with self._lock:
            if (
                normalized == "ellie_voice"
                and self._voice_mode != "ellie_voice"
                and self._voice_mode in {"edge", "xtts"}
            ):
                self._ellie_previous_mode = self._voice_mode
            self._voice_mode = normalized
            self._voice_locked = bool(locked)

    def _should_use_xtts(self) -> bool:
        with self._lock:
            return (
                self._xtts_enabled
                and self._voice_mode != "ellie_voice"
                and not (self._voice_mode == "edge" and self._voice_locked)
            )

    def _should_use_ellie_voice(self) -> bool:
        with self._lock:
            return self._ellie_enabled and self._voice_mode == "ellie_voice"

    def set_error_listener(self, callback: Callable[[str], None] | None) -> None:
        """Register a UI callback invoked when XTTS fails and Edge TTS is used."""
        self._error_listener = callback

    def _notify_engine_error(self, message: str) -> None:
        callback = self._error_listener
        if callback is None:
            return
        try:
            callback(message)
        except Exception:  # noqa: BLE001
            log.debug("TTS error listener failed", exc_info=True)

    def stop(self) -> None:
        """Interrupt synthesis or playback. Safe to call from any thread."""
        with self._lock:
            self._epoch += 1
            self._stop_event.set()
            self._stop_event = threading.Event()
            was_playing = self._playing
        if was_playing:
            self._mixer_stop()

    def _mixer_stop(self) -> None:
        pygame = self._pygame
        if pygame is None:
            return
        try:
            if pygame.mixer.get_init():
                pygame.mixer.music.stop()
        except Exception:  # noqa: BLE001
            pass

    def _detach_worker_locked(self) -> _XTTSWorker | None:
        """Detach the current XTTS worker (caller holds self._lock)."""
        worker = self._xtts_worker
        self._xtts_worker = None
        self._xtts_state = "idle"
        # Wake any speak() waiting on this load; it will re-check state and see idle.
        self._xtts_ready_event.set()
        self._xtts_info = {}
        self._xtts_thread = None
        return worker

    def unload_xtts(self) -> None:
        """Manually close the XTTS worker and free VRAM (no auto-reload)."""
        worker: _XTTSWorker | None = None
        with self._lock:
            self._xtts_load_gen += 1
            self._xtts_reload_pending = False
            worker = self._detach_worker_locked()
        if worker is not None:
            log.info("Unloading XTTS worker.")
            worker.close()

    # ------------------------------------------------------ Ellie voice warm
    def _ellie_detach_worker_locked(self) -> _EllieVoiceWorker | None:
        """Detach the current Ellie voice worker (caller holds self._lock)."""
        worker = self._ellie_worker
        self._ellie_worker = None
        self._ellie_state = "idle"
        self._ellie_ready_event.set()
        self._ellie_info = {}
        self._ellie_thread = None
        return worker

    def unload_ellie_voice(self) -> None:
        """Manually close the Ellie voice worker and free VRAM."""
        worker: _EllieVoiceWorker | None = None
        with self._lock:
            self._ellie_load_gen += 1
            self._ellie_reload_pending = False
            worker = self._ellie_detach_worker_locked()
        if worker is not None:
            log.info("Unloading Ellie voice worker.")
            try:
                worker.close()
            except Exception:  # noqa: BLE001
                pass

    def preload_ellie_voice(self) -> None:
        """Start loading the GPT-SoVITS worker once in the background."""
        if not self._ellie_enabled:
            return
        thread: threading.Thread | None = None
        with self._lock:
            if self._closed or self._ellie_state not in {"idle", "failed"}:
                return
            if self._vram_holders:
                self._ellie_reload_pending = True
                log.info(
                    "Ellie voice preload deferred; VRAM reserved for %s.",
                    ", ".join(sorted(self._vram_holders)),
                )
                return
            self._ellie_state = "loading"
            self._ellie_error = None
            self._ellie_ready_event.clear()
            self._ellie_load_gen += 1
            gen = self._ellie_load_gen
            thread = threading.Thread(
                target=self._ellie_start_worker,
                args=(gen,),
                name="ellie-voice-preload",
                daemon=True,
            )
            self._ellie_thread = thread
        thread.start()

    def load_ellie_voice_and_wait(self, timeout: float | None = None) -> bool:
        """Start or join Ellie voice loading and report whether it became ready."""
        if not self._ellie_enabled:
            return False
        with self._lock:
            if self._closed:
                return False
            state = self._ellie_state
        if state in {"idle", "failed"}:
            self.preload_ellie_voice()
        with self._lock:
            if self._ellie_state == "ready" and self._ellie_worker is not None:
                return True
            if self._ellie_state != "loading":
                return False
        wait_seconds = (
            float(config.ELLIE_VOICE_READY_TIMEOUT_SECONDS)
            if timeout is None
            else float(timeout)
        )
        if not self._ellie_ready_event.wait(timeout=max(0.0, wait_seconds)):
            return False
        with self._lock:
            return self._ellie_state == "ready" and self._ellie_worker is not None

    def _ellie_start_worker(self, gen: int) -> None:
        started = time.perf_counter()
        candidate: _EllieVoiceWorker | None = None
        failure: str | None = None
        info: dict = {}
        with self._lock:
            was_reload = bool(self._ellie_reload_pending and self._ellie_loaded_once)
        try:
            python_exe = Path(config.ELLIE_VOICE_PYTHON)
            script = Path(config.ELLIE_VOICE_WORKER_SCRIPT)
            repo = Path(config.ELLIE_VOICE_REPO)
            sovits_ckpt = Path(config.ELLIE_VOICE_SOVITS_CKPT)
            gpt_ckpt = Path(config.ELLIE_VOICE_GPT_CKPT)
            ref_audio = Path(config.ELLIE_VOICE_REF_AUDIO)
            bert_dir = Path(config.ELLIE_VOICE_BERT_DIR)
            hubert_dir = Path(config.ELLIE_VOICE_HUBERT_DIR)
            for label, path in (
                ("Ellie voice python", python_exe),
                ("Ellie voice worker script", script),
                ("GPT-SoVITS repo", repo),
                ("SoVITS checkpoint", sovits_ckpt),
                ("GPT checkpoint", gpt_ckpt),
                ("reference audio", ref_audio),
                ("BERT directory", bert_dir),
                ("HuBERT directory", hubert_dir),
            ):
                if not path.exists():
                    raise FileNotFoundError(f"{label} not found: {path}")
            args = [
                "--repo", str(repo),
                "--sovits", str(sovits_ckpt),
                "--gpt", str(gpt_ckpt),
                "--ref-audio", str(ref_audio),
                "--prompt-text", str(config.ELLIE_VOICE_PROMPT_TEXT),
                "--prompt-lang", str(config.ELLIE_VOICE_PROMPT_LANG),
                "--text-lang", str(config.ELLIE_VOICE_TEXT_LANG),
                "--bert-dir", str(bert_dir),
                "--hubert-dir", str(hubert_dir),
                "--device", "cuda",
                "--is-half",
                "--top-k", str(config.ELLIE_VOICE_TOP_K),
                "--top-p", str(config.ELLIE_VOICE_TOP_P),
                "--temperature", str(config.ELLIE_VOICE_TEMPERATURE),
                "--split-method", str(config.ELLIE_VOICE_TEXT_SPLIT_METHOD),
                "--batch-size", str(config.ELLIE_VOICE_BATCH_SIZE),
                "--speed-factor", str(config.ELLIE_VOICE_SPEED_FACTOR),
                "--repetition-penalty", str(config.ELLIE_VOICE_REPETITION_PENALTY),
            ]
            if not bool(config.ELLIE_VOICE_PARALLEL_INFER):
                args.append("--no-parallel-infer")
            candidate = _EllieVoiceWorker(python_exe, script, args, repo)
            with self._lock:
                if self._closed or gen != self._ellie_load_gen or self._ellie_state != "loading":
                    raise EllieVoiceUnavailable("startup cancelled")
                self._ellie_worker = candidate
            candidate.start(timeout=float(config.ELLIE_VOICE_STARTUP_TIMEOUT_SECONDS))
            info = dict(candidate.info)
            info["startup_seconds"] = round(time.perf_counter() - started, 2)
            info["was_reload"] = was_reload
        except Exception as exc:  # noqa: BLE001
            failure = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, EllieVoiceUnavailable):
                failure = str(exc)

        closed = False
        stale = False
        with self._lock:
            closed = self._closed
            stale = gen != self._ellie_load_gen or self._ellie_state != "loading"
            if failure is None and not closed and not stale and candidate is not None:
                self._ellie_worker = candidate
                self._ellie_info = info
                self._ellie_state = "ready"
                self._ellie_error = None
                self._ellie_loaded_once = True
                self._ellie_reload_pending = False
            elif not stale:
                self._ellie_state = "failed"
                self._ellie_error = failure or "Ellie voice unavailable"
                self._ellie_reload_pending = False
                if self._ellie_worker is candidate:
                    self._ellie_worker = None
            if not stale or closed:
                self._ellie_ready_event.set()
        if stale:
            if candidate is not None:
                try:
                    candidate.close()
                except Exception:  # noqa: BLE001
                    pass
            log.debug("Discarding stale Ellie voice startup result: %s", failure or "ok")
            return
        if failure is not None or closed:
            if candidate is not None:
                try:
                    candidate.close()
                except Exception:  # noqa: BLE001
                    pass
            if not closed:
                reason = failure or "Ellie voice unavailable"
                log.error("Ellie voice unavailable: %s - falling back to previous TTS.", reason)
                self._notify_engine_error(
                    f"Ellie voice unavailable: {reason} - using previous TTS"
                )
            else:
                log.debug("Ellie voice startup cancelled during shutdown: %s", failure)
        else:
            log.info(
                "Ellie voice ready in %.2fs (import=%ss, model load=%ss, peak=%s MiB).",
                info.get("startup_seconds"),
                info.get("import_seconds"),
                info.get("model_load_seconds"),
                info.get("vram_peak_allocated_mib"),
            )

    def _ensure_ellie_ready(self) -> _EllieVoiceWorker:
        if not self._ellie_enabled:
            raise EllieVoiceUnavailable("Ellie voice is disabled")
        with self._lock:
            if self._closed:
                raise EllieVoiceUnavailable("Speech output is closed")
            if self._vram_holders:
                raise EllieVoiceUnavailable(
                    "VRAM is reserved for " + ", ".join(sorted(self._vram_holders))
                )
            state = self._ellie_state
        if state == "idle":
            self.preload_ellie_voice()
        with self._lock:
            if self._ellie_state == "idle":
                raise EllieVoiceUnavailable(
                    "Ellie voice load deferred; VRAM is reserved for "
                    + ", ".join(sorted(self._vram_holders))
                )
            if self._ellie_state == "failed":
                # Do not silently retry a failed load on every reply; an explicit
                # switch to Ellie voice (or VRAM release after an unload) reloads.
                raise EllieVoiceUnavailable(self._ellie_error or "Ellie voice unavailable")
        if not self._ellie_ready_event.wait(
            timeout=float(config.ELLIE_VOICE_READY_TIMEOUT_SECONDS)
        ):
            raise EllieVoiceUnavailable(
                f"Ellie voice was not ready after {float(config.ELLIE_VOICE_READY_TIMEOUT_SECONDS):.0f}s"
            )
        with self._lock:
            if self._closed:
                raise EllieVoiceUnavailable("Speech output is closed")
            if self._ellie_state == "ready" and self._ellie_worker is not None:
                return self._ellie_worker
            raise EllieVoiceUnavailable(self._ellie_error or "Ellie voice unavailable")

    def _fail_ellie_voice(self, reason: str) -> None:
        worker: _EllieVoiceWorker | None
        with self._lock:
            worker = self._ellie_worker
            self._ellie_worker = None
            self._ellie_state = "failed"
            self._ellie_error = reason
            self._ellie_reload_pending = False
            self._ellie_load_gen += 1
            self._ellie_ready_event.set()
        if worker is not None:
            log.warning("Stopping Ellie voice worker after error: %s", reason)
            try:
                worker.close()
            except Exception:  # noqa: BLE001
                pass

    def _ellie_synth(
        self, worker: _EllieVoiceWorker, sentence: str, out_path: Path, seed: int
    ) -> dict:
        try:
            result = worker.synth(
                sentence,
                out_path,
                seed,
                timeout=float(config.ELLIE_VOICE_REQUEST_TIMEOUT_SECONDS),
            )
            if not out_path.is_file() or out_path.stat().st_size == 0:
                raise EllieVoiceUnavailable("Ellie voice returned no audio")
            return result
        except EllieVoiceUnavailable as exc:
            reason = str(exc) or "Ellie voice synthesis failed"
            self._fail_ellie_voice(reason)
            raise EllieVoiceUnavailable(reason) from exc
        except Exception as exc:  # noqa: BLE001
            reason = f"{type(exc).__name__}: {exc}"
            self._fail_ellie_voice(reason)
            raise EllieVoiceUnavailable(reason) from exc

    def acquire_vram(self, reason: str) -> bool:
        """Yield active TTS VRAM to another workload (Qwen, Godot/game).

        Registers ``reason`` as a VRAM holder. If XTTS or the native Ellie
        voice is ready and idle it is unloaded immediately; if it is mid-speech
        the unload happens at the end of the current reply. The unloaded engine
        stays down (fallback TTS is used) until every holder calls
        :meth:`release_vram`.
        """
        reason = str(reason or "gpu").strip() or "gpu"
        xtts_worker: _XTTSWorker | None = None
        ellie_worker: _EllieVoiceWorker | None = None
        xtts_aborted = False
        ellie_aborted = False
        released = False
        with self._lock:
            self._vram_holders.add(reason)
            if self._closed:
                return False
            ellie_enabled = bool(getattr(self, "_ellie_enabled", False))
            if not self._xtts_enabled and not ellie_enabled:
                return False
            if self._xtts_enabled:
                if self._xtts_state == "loading":
                    # Cancel the in-flight load; the startup thread will discard its
                    # result because the generation no longer matches.
                    self._xtts_reload_pending = True
                    self._xtts_load_gen += 1
                    xtts_worker = self._detach_worker_locked()
                    xtts_aborted = True
                    released = True
                elif self._xtts_state == "ready":
                    self._xtts_reload_pending = True
                    if self._xtts_busy > 0 or self._playing:
                        # Deferred until speak() finishes; the holder is recorded.
                        log.info("XTTS will be unloaded after speech for %s.", reason)
                        return False
                    self._xtts_load_gen += 1
                    xtts_worker = self._detach_worker_locked()
                    released = True
            if ellie_enabled:
                ellie_state = getattr(self, "_ellie_state", "idle")
                if ellie_state == "loading":
                    self._ellie_reload_pending = True
                    self._ellie_load_gen += 1
                    ellie_worker = self._ellie_detach_worker_locked()
                    ellie_aborted = True
                    released = True
                elif ellie_state == "ready":
                    self._ellie_reload_pending = True
                    if getattr(self, "_ellie_busy", 0) > 0 or self._playing:
                        log.info("Ellie voice will be unloaded after speech for %s.", reason)
                        return False
                    self._ellie_load_gen += 1
                    ellie_worker = self._ellie_detach_worker_locked()
                    released = True
        if xtts_worker is not None:
            before = self.get_vram_mib()
            log.info(
                "Releasing XTTS VRAM for %s (%s)...",
                reason,
                "aborting in-flight load" if xtts_aborted else "unloading worker",
            )
            xtts_worker.close()
            after = self.get_vram_mib()
            if before or after:
                log.info("VRAM after XTTS release for %s: %.0f -> %.0f MiB.", reason, before, after)
        if ellie_worker is not None:
            before = self.get_vram_mib()
            log.info(
                "Releasing Ellie voice VRAM for %s (%s)...",
                reason,
                "aborting in-flight load" if ellie_aborted else "unloading worker",
            )
            try:
                ellie_worker.close()
            except Exception:  # noqa: BLE001
                pass
            after = self.get_vram_mib()
            if before or after:
                log.info(
                    "VRAM after Ellie voice release for %s: %.0f -> %.0f MiB.",
                    reason,
                    before,
                    after,
                )
        return released

    def release_vram(self, reason: str) -> bool:
        """Release a VRAM hold; auto-reload the selected voice once no holders remain."""
        reason = str(reason or "gpu").strip() or "gpu"
        should_reload_xtts = False
        should_reload_ellie = False
        with self._lock:
            if reason not in self._vram_holders:
                return False
            self._vram_holders.discard(reason)
            if self._vram_holders or self._closed:
                return False
            ellie_enabled = bool(getattr(self, "_ellie_enabled", False))
            ellie_pending = (
                ellie_enabled
                and bool(getattr(self, "_ellie_reload_pending", False))
                and getattr(self, "_ellie_state", "idle") == "idle"
            )
            xtts_pending = (
                bool(self._xtts_enabled)
                and bool(self._xtts_reload_pending)
                and self._xtts_state == "idle"
            )
            mode = getattr(self, "_voice_mode", "xtts")
            if ellie_pending and (mode == "ellie_voice" or not xtts_pending):
                should_reload_ellie = True
            elif xtts_pending and mode != "ellie_voice":
                should_reload_xtts = True
        if should_reload_ellie:
            log.info("VRAM released by %s; auto-reloading Ellie voice.", reason)
            self.preload_ellie_voice()
            return True
        if should_reload_xtts:
            log.info("VRAM released by %s; auto-reloading XTTS.", reason)
            self.preload()
            return True
        return False

    @property
    def vram_holders(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._vram_holders))

    def get_vram_mib(self) -> float:
        """Return current GPU VRAM usage in MiB via nvidia-smi, or 0.0 if failed."""
        try:
            import subprocess
            res = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                encoding="utf-8",
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            return float(res.strip())
        except Exception:
            return 0.0

    # -------------------------------------------------------------- XTTS warm
    def preload(self) -> None:
        """Start loading the XTTS fp32 worker once in the background (idempotent)."""
        if not self._xtts_enabled:
            return
        thread: threading.Thread | None = None
        with self._lock:
            if self._closed or self._xtts_state not in {"idle", "failed"}:
                return
            if self._vram_holders:
                self._xtts_reload_pending = True
                log.info(
                    "XTTS preload deferred; VRAM reserved for %s.",
                    ", ".join(sorted(self._vram_holders)),
                )
                return
            self._xtts_state = "loading"
            self._xtts_error = None
            self._xtts_ready_event.clear()
            self._xtts_load_gen += 1
            gen = self._xtts_load_gen
            thread = threading.Thread(
                target=self._xtts_start_worker, args=(gen,), name="ellie-xtts-preload", daemon=True
            )
            self._xtts_thread = thread
        thread.start()

    def load_xtts_and_wait(self, timeout: float | None = None) -> bool:
        """Start or join XTTS loading and report whether the worker became ready."""
        if not self._xtts_enabled:
            return False
        with self._lock:
            if self._closed:
                return False
            state = self._xtts_state
        if state in {"idle", "failed"}:
            self.preload()
        with self._lock:
            if self._xtts_state == "ready" and self._xtts_worker is not None:
                return True
            if self._xtts_state != "loading":
                return False
        wait_seconds = (
            float(config.XTTS_READY_TIMEOUT_SECONDS) if timeout is None else float(timeout)
        )
        if not self._xtts_ready_event.wait(timeout=max(0.0, wait_seconds)):
            return False
        with self._lock:
            return self._xtts_state == "ready" and self._xtts_worker is not None

    def _xtts_start_worker(self, gen: int) -> None:
        started = time.perf_counter()
        candidate: _XTTSWorker | None = None
        failure: str | None = None
        info: dict = {}
        with self._lock:
            was_reload = bool(self._xtts_reload_pending and self._xtts_loaded_once)
        try:
            python_exe = Path(config.XTTS_PYTHON)
            script = Path(config.XTTS_WORKER_SCRIPT)
            config_path = Path(config.XTTS_VOICE_CONFIG_PATH)
            refs_dir = Path(config.XTTS_REFERENCE_DIR)
            if not python_exe.is_file():
                raise FileNotFoundError(f"XTTS python not found: {python_exe}")
            if not script.is_file():
                raise FileNotFoundError(f"XTTS worker script not found: {script}")
            if not config_path.is_file():
                raise FileNotFoundError(f"XTTS voice config not found: {config_path}")
            for ref_id in config.XTTS_REFERENCE_IDS:
                ref_file = refs_dir / f"ref_{ref_id}.wav"
                if not ref_file.is_file():
                    raise FileNotFoundError(f"XTTS reference not found: {ref_file}")
            args = [
                "--config",
                str(config_path),
                "--refs",
                ",".join(config.XTTS_REFERENCE_IDS),
                "--refs-dir",
                str(refs_dir),
                "--temperature",
                str(config.XTTS_TEMPERATURE),
                "--device",
                "cuda",
            ]
            candidate = _XTTSWorker(python_exe, script, args, Path(config.BASE_DIR))
            with self._lock:
                if self._closed or gen != self._xtts_load_gen or self._xtts_state != "loading":
                    raise XTTSUnavailable("startup cancelled")
                self._xtts_worker = candidate
            candidate.start(timeout=float(config.XTTS_STARTUP_TIMEOUT_SECONDS))
            info = dict(candidate.info)
            info["startup_seconds"] = round(time.perf_counter() - started, 2)
            info["was_reload"] = was_reload
        except Exception as exc:  # noqa: BLE001
            failure = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, XTTSUnavailable):
                failure = str(exc)

        closed = False
        stale = False
        with self._lock:
            closed = self._closed
            stale = gen != self._xtts_load_gen or self._xtts_state != "loading"
            if failure is None and not closed and not stale and candidate is not None:
                self._xtts_worker = candidate
                self._xtts_info = info
                self._xtts_state = "ready"
                self._xtts_error = None
                self._xtts_loaded_once = True
                self._xtts_reload_pending = False
            elif not stale:
                self._xtts_state = "failed"
                self._xtts_error = failure or "XTTS unavailable"
                self._xtts_reload_pending = False
                if self._xtts_worker is candidate:
                    self._xtts_worker = None
            if not stale or closed:
                self._xtts_ready_event.set()
        if stale:
            if candidate is not None:
                try:
                    candidate.close()
                except Exception:  # noqa: BLE001
                    pass
            log.debug("Discarding stale XTTS startup result: %s", failure or "ok")
            return
        if failure is not None or closed:
            if candidate is not None:
                try:
                    candidate.close()
                except Exception:  # noqa: BLE001
                    pass
            if not closed:
                reason = failure or "XTTS unavailable"
                log.error("XTTS unavailable: %s - falling back to Edge TTS.", reason)
                self._notify_engine_error(f"XTTS unavailable: {reason} - using Edge TTS")
            else:
                log.debug("XTTS startup cancelled during shutdown: %s", failure)
        elif info.get("was_reload"):
            log.info(
                "XTTS voice reloaded in %.2fs (model load=%ss, conditioning=%ss, refs=%s, temp=%s, peak=%s MiB).",
                info.get("startup_seconds"),
                info.get("model_load_seconds"),
                info.get("conditioning_seconds"),
                info.get("references"),
                info.get("temperature"),
                info.get("vram_peak_allocated_mib"),
            )
        else:
            log.info(
                "XTTS voice ready in %.2fs (model load=%ss, conditioning=%ss, refs=%s, temp=%s, peak=%s MiB).",
                info.get("startup_seconds"),
                info.get("model_load_seconds"),
                info.get("conditioning_seconds"),
                info.get("references"),
                info.get("temperature"),
                info.get("vram_peak_allocated_mib"),
            )

    def _ensure_xtts_ready(self) -> _XTTSWorker:
        if not self._xtts_enabled:
            raise XTTSUnavailable("XTTS is disabled")
        with self._lock:
            if self._closed:
                raise XTTSUnavailable("Speech output is closed")
            if self._vram_holders:
                raise XTTSUnavailable(
                    "VRAM is reserved for " + ", ".join(sorted(self._vram_holders))
                )
            state = self._xtts_state
        if state == "idle":
            self.preload()
        with self._lock:
            if self._xtts_state == "idle":
                raise XTTSUnavailable(
                    "XTTS load deferred; VRAM is reserved for "
                    + ", ".join(sorted(self._vram_holders))
                )
        if not self._xtts_ready_event.wait(timeout=float(config.XTTS_READY_TIMEOUT_SECONDS)):
            raise XTTSUnavailable(
                f"XTTS was not ready after {float(config.XTTS_READY_TIMEOUT_SECONDS):.0f}s"
            )
        with self._lock:
            if self._closed:
                raise XTTSUnavailable("Speech output is closed")
            if self._xtts_state == "ready" and self._xtts_worker is not None:
                return self._xtts_worker
            raise XTTSUnavailable(self._xtts_error or "XTTS unavailable")

    def _fail_xtts(self, reason: str) -> None:
        worker: _XTTSWorker | None
        with self._lock:
            worker = self._xtts_worker
            self._xtts_worker = None
            self._xtts_state = "failed"
            self._xtts_error = reason
            self._xtts_reload_pending = False
            self._xtts_load_gen += 1
            self._xtts_ready_event.set()
        if worker is not None:
            log.warning("Stopping XTTS worker after error: %s", reason)
            try:
                worker.close()
            except Exception:  # noqa: BLE001
                pass

    def _xtts_synth(self, worker: _XTTSWorker, sentence: str, out_path: Path, seed: int) -> dict:
        try:
            result = worker.synth(
                sentence,
                out_path,
                seed,
                timeout=float(config.XTTS_REQUEST_TIMEOUT_SECONDS),
            )
            if not out_path.is_file() or out_path.stat().st_size == 0:
                raise XTTSUnavailable("XTTS returned no audio")
            return result
        except XTTSUnavailable as exc:
            reason = str(exc) or "XTTS synthesis failed"
            self._fail_xtts(reason)
            raise XTTSUnavailable(reason) from exc
        except Exception as exc:  # noqa: BLE001
            reason = f"{type(exc).__name__}: {exc}"
            self._fail_xtts(reason)
            raise XTTSUnavailable(reason) from exc

    # --------------------------------------------------------------- pygame
    def _ensure_mixer(self):
        with self._lock:
            if self._closed:
                raise TTSError("Speech output is closed.")
            if self._mixer_ready and self._pygame is not None:
                return self._pygame
            os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
            try:
                import pygame  # noqa: WPS433 - lazy import keeps errors local
            except Exception as exc:
                raise TTSError(
                    "The pygame package is not installed. Run: pip install -r requirements.txt"
                ) from exc
            try:
                if not pygame.mixer.get_init():
                    pygame.mixer.init(frequency=24000, size=-16, channels=1, buffer=512)
            except Exception as exc:
                raise TTSError(f"Audio output could not be initialised: {exc}") from exc
            self._pygame = pygame
            self._mixer_ready = True
            return pygame

    def _play_file(self, path: Path, stop_event: threading.Event, on_start: Callable[[], None] | None = None) -> bool:
        """Play a synthesized audio file to completion. False if interrupted."""
        pygame = self._ensure_mixer()
        with self._lock:
            if stop_event.is_set() or self._closed:
                return False
            try:
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
            except Exception:  # noqa: BLE001
                pass
            try:
                pygame.mixer.music.load(str(path))
                pygame.mixer.music.play()
                self._playing = True
            except Exception as exc:  # noqa: BLE001
                self._playing = False
                raise TTSError(f"Audio playback failed: {exc}") from exc

        if on_start is not None:
            try:
                on_start()
            except Exception:  # noqa: BLE001
                pass
        try:
            while not stop_event.is_set():
                if not pygame.mixer.music.get_busy():
                    break
                if stop_event.wait(0.025):
                    break
        finally:
            with self._lock:
                self._playing = False
            try:
                if self._pygame is not None and self._pygame.mixer.get_init():
                    self._pygame.mixer.music.unload()
            except Exception:  # noqa: BLE001
                pass
        return not stop_event.is_set()

    # ------------------------------------------------------ Edge fallback
    @staticmethod
    async def _synthesize(text: str, voice: str, path: Path) -> None:
        import edge_tts

        communicate = edge_tts.Communicate(
            text,
            voice,
            rate=config.TTS_RATE,
            volume=config.TTS_VOLUME,
            pitch=config.TTS_PITCH,
        )
        await communicate.save(str(path))

    def _make_audio(self, text: str, voice: str, path: Path, stop_event: threading.Event) -> bool:
        """Download Edge speech to ``path``. Returns False if interrupted."""
        try:
            import edge_tts  # noqa: F401
        except Exception as exc:
            raise TTSError(
                "The edge-tts package is not installed. Run: pip install -r requirements.txt"
            ) from exc
        if stop_event.is_set():
            return False
        try:
            asyncio.run(asyncio.wait_for(self._synthesize(text, voice, path), timeout=config.TTS_TIMEOUT_SECONDS))
        except asyncio.TimeoutError as exc:
            raise TTSError("Text to speech timed out. Please check your internet connection.") from exc
        except Exception as exc:
            if stop_event.is_set():
                return False
            message = str(exc) or exc.__class__.__name__
            lower = message.lower()
            if any(token in lower for token in ("connect", "dns", "network", "timeout", "timed out", "ssl", "socket", "unreachable")):
                raise TTSError(
                    "Text to speech needs internet, but edge-tts could not connect. "
                    "Check your internet connection."
                ) from exc
            raise TTSError(f"Text to speech failed: {message[:160]}") from exc
        if stop_event.is_set():
            return False
        if not path.exists() or path.stat().st_size == 0:
            raise TTSError("Text to speech returned no audio.")
        return True

    # ----------------------------------------------------------------- speak
    def speak(self, text: str, expected_epoch: int | None = None, voice: str | None = None) -> bool:
        """Synthesize and play ``text``.

        Returns True when playback completed, False when it was interrupted.
        Raises TTSError on synthesis / audio-device failure.

        ``expected_epoch`` lets the caller cancel a stale reply: if stop() was
        called after the caller captured ``tts.epoch``, nothing is spoken.
        """
        clean = " ".join((text or "").split()).strip()
        if not clean:
            self.last_stats = {"text": "", "engine": None, "sentences": [], "completed": False}
            return False

        with self._lock:
            if self._closed:
                return False
            if expected_epoch is not None and expected_epoch != self._epoch:
                return False
            stop_event = self._stop_event

        start = time.perf_counter()
        sentences = split_sentences(clean)
        use_ellie = self._should_use_ellie_voice()
        use_xtts = self._should_use_xtts() if not use_ellie else False
        stats: dict = {
            "text": clean,
            "engine": "ellie_voice" if use_ellie else ("xtts" if use_xtts else "edge"),
            "sentences": [],
            "xtts_error": None,
            "ellie_error": None,
            "first_audio_seconds": None,
            "total_seconds": None,
            "completed": False,
        }
        completed = False
        next_index = 0

        def mark_audio_start() -> None:
            if stats["first_audio_seconds"] is None:
                stats["first_audio_seconds"] = round(time.perf_counter() - start, 3)

        def apply_xtts_info(info: dict) -> None:
            stats["model_load_seconds"] = info.get("model_load_seconds")
            stats["conditioning_seconds"] = info.get("conditioning_seconds")
            if info.get("was_reload"):
                stats["xtts_reload_seconds"] = info.get("startup_seconds")
            for key in ("vram_peak_allocated_mib", "vram_peak_reserved_mib"):
                value = info.get(key)
                if value is not None:
                    stats[key] = value

        def apply_ellie_info(info: dict) -> None:
            stats["model_load_seconds"] = info.get("model_load_seconds")
            stats["import_seconds"] = info.get("import_seconds")
            if info.get("was_reload"):
                stats["ellie_reload_seconds"] = info.get("startup_seconds")
            for key in ("vram_peak_allocated_mib", "vram_peak_reserved_mib"):
                value = info.get(key)
                if value is not None:
                    stats[key] = value

        try:
            if use_ellie:
                with self._lock:
                    self._ellie_busy += 1
                ellie_busy_released = False
                ellie_busy_lock = threading.Lock()
                ellie_state_lock = threading.Lock()
                ellie_producer_detached = False
                ellie_producer_done = False

                def release_ellie_busy() -> None:
                    nonlocal ellie_busy_released
                    with ellie_busy_lock:
                        if ellie_busy_released:
                            return
                        ellie_busy_released = True
                    ellie_worker_to_close: _EllieVoiceWorker | None = None
                    ellie_holders: tuple[str, ...] = ()
                    with self._lock:
                        self._ellie_busy = max(0, self._ellie_busy - 1)
                        if (
                            self._vram_holders
                            and self._ellie_busy == 0
                            and self._ellie_state == "ready"
                            and self._ellie_worker is not None
                        ):
                            self._ellie_reload_pending = True
                            self._ellie_load_gen += 1
                            ellie_worker_to_close = self._ellie_detach_worker_locked()
                            ellie_holders = tuple(sorted(self._vram_holders))
                    if ellie_worker_to_close is not None:
                        log.info(
                            "Ellie voice unloaded after speech for %s; will reload when VRAM is released.",
                            ", ".join(ellie_holders),
                        )
                        ellie_worker_to_close.close()

                ellie_cancel_event = threading.Event()
                ellie_prefetch: "queue.Queue[tuple]" = queue.Queue()
                ellie_permit = threading.Semaphore(0)
                ellie_producer: threading.Thread | None = None
                ellie_producer_started = False
                ellie_prev_play_end: float | None = None

                def ellie_drain_prefetch() -> None:
                    while True:
                        try:
                            queued = ellie_prefetch.get_nowait()
                        except queue.Empty:
                            break
                        if queued[0] == "item":
                            try:
                                queued[2]["path"].unlink(missing_ok=True)
                            except OSError:
                                pass

                def ellie_synth_sentence(idx: int) -> tuple[str, int, dict]:
                    sentence = sentences[idx]
                    seed = secrets.randbelow(2**31 - 1) + 1
                    out_path = self._temp_dir / f"ellie_voice_{os.getpid()}_{uuid.uuid4().hex}.wav"
                    t_gen = time.perf_counter()
                    try:
                        result = self._ellie_synth(ellie_worker, sentence, out_path, seed)
                    except EllieVoiceUnavailable:
                        try:
                            out_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    synth_end = time.perf_counter()
                    trim_info = trim_wav_silence(out_path)
                    entry = {
                        "text": sentence,
                        "engine": "ellie_voice",
                        "seed": seed,
                        "generate_seconds": round(synth_end - t_gen, 3),
                        "synth_seconds": result.get("seconds"),
                        "first_audio_worker_seconds": result.get("first_audio_seconds"),
                        "audio_seconds": trim_info.get("audio_seconds", result.get("audio_seconds")),
                        "synth_start": round(t_gen - start, 3),
                        "synth_end": round(synth_end - start, 3),
                    }
                    for key in ("vram_peak_allocated_mib", "vram_peak_reserved_mib"):
                        value = result.get(key)
                        if value is not None:
                            entry[key] = value
                    if trim_info:
                        entry["trim_lead_ms"] = trim_info.get("lead_removed_ms")
                        entry["trim_tail_ms"] = trim_info.get("tail_removed_ms")
                    return ("item", idx, {"entry": entry, "path": out_path})

                def ellie_producer_run() -> None:
                    try:
                        for idx in range(len(sentences)):
                            if idx > 0:
                                while not ellie_permit.acquire(timeout=0.05):
                                    if ellie_cancel_event.is_set() or stop_event.is_set():
                                        return
                            if ellie_cancel_event.is_set() or stop_event.is_set():
                                return
                            try:
                                msg = ellie_synth_sentence(idx)
                            except EllieVoiceUnavailable as exc:
                                if not (ellie_cancel_event.is_set() or stop_event.is_set()):
                                    ellie_prefetch.put(("error", idx, exc))
                                return
                            if ellie_cancel_event.is_set() or stop_event.is_set():
                                try:
                                    msg[2]["path"].unlink(missing_ok=True)
                                except OSError:
                                    pass
                                return
                            ellie_prefetch.put(msg)
                    finally:
                        call_release = False
                        with ellie_state_lock:
                            if ellie_producer_detached:
                                call_release = True
                            else:
                                ellie_producer_done = True
                        if call_release:
                            ellie_drain_prefetch()
                            release_ellie_busy()

                try:
                    try:
                        ellie_worker = self._ensure_ellie_ready()
                        info = dict(ellie_worker.info)
                        apply_ellie_info(info)
                        if info.get("was_reload"):
                            log.info(
                                "Ellie voice reloaded on demand in %.2fs before speech (model load=%ss, peak=%s MiB).",
                                time.perf_counter() - start,
                                info.get("model_load_seconds"),
                                info.get("vram_peak_allocated_mib"),
                            )

                        ellie_producer = threading.Thread(
                            target=ellie_producer_run,
                            name="ellie-voice-prefetch",
                            daemon=True,
                        )
                        ellie_producer.start()
                        ellie_producer_started = True

                        while next_index < len(sentences):
                            if stop_event.is_set() or ellie_cancel_event.is_set() or self._closed:
                                return False
                            msg = None
                            while msg is None:
                                if stop_event.is_set() or ellie_cancel_event.is_set() or self._closed:
                                    return False
                                try:
                                    msg = ellie_prefetch.get(timeout=0.05)
                                except queue.Empty:
                                    continue
                            kind, idx, payload = msg
                            if kind == "error":
                                next_index = idx
                                raise payload
                            ellie_permit.release()
                            entry = payload["entry"]
                            out_path: Path = payload["path"]
                            entry["play_start"] = None
                            entry["play_end"] = None
                            entry["gap_ms"] = None
                            stats["sentences"].append(entry)
                            for key in ("vram_peak_allocated_mib", "vram_peak_reserved_mib"):
                                value = entry.get(key)
                                if value is not None:
                                    prev = stats.get(key)
                                    stats[key] = value if prev is None else max(prev, value)
                            if stop_event.is_set() or ellie_cancel_event.is_set() or self._closed:
                                try:
                                    out_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                return False

                            def mark_ellie_play_start(entry: dict = entry) -> None:
                                entry["play_start"] = round(time.perf_counter() - start, 3)
                                mark_audio_start()

                            try:
                                ok = self._play_file(out_path, stop_event, mark_ellie_play_start)
                            finally:
                                try:
                                    out_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                            t_end = time.perf_counter()
                            entry["play_end"] = round(t_end - start, 3)
                            if entry.get("play_start") is not None:
                                if ellie_prev_play_end is None:
                                    entry["gap_ms"] = 0
                                else:
                                    entry["gap_ms"] = max(
                                        0,
                                        int(round((entry["play_start"] - ellie_prev_play_end) * 1000)),
                                    )
                                log.info(
                                    "Ellie voice sentence %d/%d timings: synth_start=%.3f synth_end=%.3f "
                                    "play_start=%.3f play_end=%.3f gap_ms=%d",
                                    idx + 1,
                                    len(sentences),
                                    entry["synth_start"],
                                    entry["synth_end"],
                                    entry["play_start"],
                                    entry["play_end"],
                                    entry["gap_ms"],
                                )
                                ellie_prev_play_end = entry["play_end"]
                            if not ok or stop_event.is_set() or ellie_cancel_event.is_set():
                                return False
                            next_index = idx + 1
                        stats["engine"] = "ellie_voice"
                        completed = True
                    except EllieVoiceUnavailable as exc:
                        reason = str(exc) or "Ellie voice unavailable"
                        stats["ellie_error"] = reason
                        previous = getattr(self, "_ellie_previous_mode", "xtts")
                        fallback_label = "XTTS" if previous == "xtts" else "Edge TTS"
                        log.warning(
                            "Ellie voice error (%s); falling back to %s for remaining text.",
                            reason,
                            fallback_label,
                        )
                        self._notify_engine_error(
                            f"Ellie voice error: {reason} - using {fallback_label}"
                        )
                        # Fall back to the engine used before Ellie voice when no
                        # audio has played yet; otherwise Edge handles the rest.
                        if previous == "xtts" and next_index == 0 and self._xtts_enabled:
                            use_xtts = True
                finally:
                    ellie_cancel_event.set()
                    with ellie_state_lock:
                        if ellie_producer_started and not ellie_producer_done:
                            ellie_producer_detached = True
                            ellie_release_here = False
                        else:
                            ellie_release_here = True
                    if ellie_release_here:
                        ellie_drain_prefetch()
                        release_ellie_busy()

            if not completed and use_xtts:
                with self._lock:
                    self._xtts_busy += 1
                busy_released = False
                busy_lock = threading.Lock()
                state_lock = threading.Lock()
                producer_detached = False
                producer_done = False

                def release_xtts_busy() -> None:
                    nonlocal busy_released
                    with busy_lock:
                        if busy_released:
                            return
                        busy_released = True
                    worker_to_close: _XTTSWorker | None = None
                    holders: tuple[str, ...] = ()
                    with self._lock:
                        self._xtts_busy = max(0, self._xtts_busy - 1)
                        if (
                            self._vram_holders
                            and self._xtts_busy == 0
                            and self._xtts_state == "ready"
                            and self._xtts_worker is not None
                        ):
                            self._xtts_reload_pending = True
                            self._xtts_load_gen += 1
                            worker_to_close = self._detach_worker_locked()
                            holders = tuple(sorted(self._vram_holders))
                    if worker_to_close is not None:
                        log.info(
                            "XTTS unloaded after speech for %s; will reload when VRAM is released.",
                            ", ".join(holders),
                        )
                        worker_to_close.close()

                cancel_event = threading.Event()
                prefetch: "queue.Queue[tuple]" = queue.Queue()
                permit = threading.Semaphore(0)
                producer: threading.Thread | None = None
                producer_started = False
                prev_play_end: float | None = None

                def drain_prefetch() -> None:
                    while True:
                        try:
                            queued = prefetch.get_nowait()
                        except queue.Empty:
                            break
                        if queued[0] == "item":
                            try:
                                queued[2]["path"].unlink(missing_ok=True)
                            except OSError:
                                pass

                def synth_sentence(idx: int) -> tuple[str, int, dict]:
                    sentence = sentences[idx]
                    seed = secrets.randbelow(2**31 - 1) + 1
                    out_path = self._temp_dir / f"xtts_{os.getpid()}_{uuid.uuid4().hex}.wav"
                    t_gen = time.perf_counter()
                    try:
                        result = self._xtts_synth(worker, sentence, out_path, seed)
                    except XTTSUnavailable:
                        try:
                            out_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    synth_end = time.perf_counter()
                    trim_info = trim_wav_silence(out_path)
                    entry = {
                        "text": sentence,
                        "engine": "xtts",
                        "seed": seed,
                        "temperature": result.get("temperature"),
                        "generate_seconds": round(synth_end - t_gen, 3),
                        "synth_seconds": result.get("seconds"),
                        "audio_seconds": trim_info.get("audio_seconds", result.get("audio_seconds")),
                        "synth_start": round(t_gen - start, 3),
                        "synth_end": round(synth_end - start, 3),
                    }
                    for key in ("vram_peak_allocated_mib", "vram_peak_reserved_mib"):
                        value = result.get(key)
                        if value is not None:
                            entry[key] = value
                    if trim_info:
                        entry["trim_lead_ms"] = trim_info.get("lead_removed_ms")
                        entry["trim_tail_ms"] = trim_info.get("tail_removed_ms")
                    return ("item", idx, {"entry": entry, "path": out_path})

                def producer_run() -> None:
                    try:
                        for idx in range(len(sentences)):
                            if idx > 0:
                                while not permit.acquire(timeout=0.05):
                                    if cancel_event.is_set() or stop_event.is_set():
                                        return
                            if cancel_event.is_set() or stop_event.is_set():
                                return
                            try:
                                msg = synth_sentence(idx)
                            except XTTSUnavailable as exc:
                                if not (cancel_event.is_set() or stop_event.is_set()):
                                    prefetch.put(("error", idx, exc))
                                return
                            if cancel_event.is_set() or stop_event.is_set():
                                try:
                                    msg[2]["path"].unlink(missing_ok=True)
                                except OSError:
                                    pass
                                return
                            prefetch.put(msg)
                    finally:
                        call_release = False
                        with state_lock:
                            if producer_detached:
                                call_release = True
                            else:
                                producer_done = True
                        if call_release:
                            drain_prefetch()
                            release_xtts_busy()

                try:
                    try:
                        worker = self._ensure_xtts_ready()
                        info = dict(worker.info)
                        apply_xtts_info(info)
                        if info.get("was_reload"):
                            log.info(
                                "XTTS reloaded on demand in %.2fs before speech (model load=%ss, peak=%s MiB).",
                                time.perf_counter() - start,
                                info.get("model_load_seconds"),
                                info.get("vram_peak_allocated_mib"),
                            )

                        producer = threading.Thread(
                            target=producer_run, name="ellie-xtts-prefetch", daemon=True
                        )
                        producer.start()
                        producer_started = True

                        while next_index < len(sentences):
                            if stop_event.is_set() or cancel_event.is_set() or self._closed:
                                return False
                            msg = None
                            while msg is None:
                                if stop_event.is_set() or cancel_event.is_set() or self._closed:
                                    return False
                                try:
                                    msg = prefetch.get(timeout=0.05)
                                except queue.Empty:
                                    continue
                            kind, idx, payload = msg
                            if kind == "error":
                                next_index = idx
                                raise payload
                            permit.release()  # let the producer synthesize idx+1 while idx plays
                            entry = payload["entry"]
                            out_path: Path = payload["path"]
                            entry["play_start"] = None
                            entry["play_end"] = None
                            entry["gap_ms"] = None
                            stats["sentences"].append(entry)
                            for key in ("vram_peak_allocated_mib", "vram_peak_reserved_mib"):
                                value = entry.get(key)
                                if value is not None:
                                    prev = stats.get(key)
                                    stats[key] = value if prev is None else max(prev, value)
                            if stop_event.is_set() or cancel_event.is_set() or self._closed:
                                try:
                                    out_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                return False

                            def mark_play_start(entry: dict = entry) -> None:
                                entry["play_start"] = round(time.perf_counter() - start, 3)
                                mark_audio_start()

                            try:
                                ok = self._play_file(out_path, stop_event, mark_play_start)
                            finally:
                                try:
                                    out_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                            t_end = time.perf_counter()
                            entry["play_end"] = round(t_end - start, 3)
                            if entry.get("play_start") is not None:
                                if prev_play_end is None:
                                    entry["gap_ms"] = 0
                                else:
                                    entry["gap_ms"] = max(
                                        0, int(round((entry["play_start"] - prev_play_end) * 1000))
                                    )
                                log.info(
                                    "TTS sentence %d/%d timings: synth_start=%.3f synth_end=%.3f "
                                    "play_start=%.3f play_end=%.3f gap_ms=%d",
                                    idx + 1,
                                    len(sentences),
                                    entry["synth_start"],
                                    entry["synth_end"],
                                    entry["play_start"],
                                    entry["play_end"],
                                    entry["gap_ms"],
                                )
                                prev_play_end = entry["play_end"]
                            if not ok or stop_event.is_set() or cancel_event.is_set():
                                return False
                            next_index = idx + 1
                        stats["engine"] = "xtts"
                        completed = True
                    except XTTSUnavailable as exc:
                        reason = str(exc) or "XTTS unavailable"
                        stats["xtts_error"] = reason
                        log.warning("XTTS error (%s); falling back to Edge TTS for remaining text.", reason)
                        self._notify_engine_error(f"XTTS error: {reason} - using Edge TTS")
                finally:
                    cancel_event.set()
                    with state_lock:
                        if producer_started and not producer_done:
                            producer_detached = True
                            release_here = False
                        else:
                            release_here = True
                    if release_here:
                        drain_prefetch()
                        release_xtts_busy()

            if not completed:
                remaining = " ".join(sentences[next_index:]) if next_index < len(sentences) else clean
                if not remaining:
                    return False
                stats["fallback_text"] = remaining
                path = self._temp_dir / f"speech_{os.getpid()}_{uuid.uuid4().hex}.mp3"
                try:
                    if not self._make_audio(remaining, config.VOICE_ENGLISH, path, stop_event):
                        return False
                    if not self._play_file(path, stop_event, mark_audio_start):
                        return False
                finally:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                stats["sentences"].append({"text": remaining, "engine": "edge"})
                stats["engine"] = "mixed" if next_index > 0 else "edge"
                completed = True

            log.info("Speaking via %s: %s", stats["engine"], clean)
            return True
        finally:
            stats["total_seconds"] = round(time.perf_counter() - start, 3)
            stats["completed"] = completed
            self.last_stats = stats

    # -------------------------------------------------------------- shutdown
    def shutdown(self) -> None:
        self.stop()
        with self._lock:
            self._closed = True
            self._xtts_load_gen += 1
            self._xtts_reload_pending = False
            pygame = self._pygame
            self._playing = False
            self._mixer_ready = False
            worker = self._xtts_worker
            self._xtts_worker = None
            self._xtts_state = "idle"
            self._xtts_ready_event.set()
            thread = self._xtts_thread
            self._ellie_load_gen += 1
            self._ellie_reload_pending = False
            ellie_worker = self._ellie_worker
            self._ellie_worker = None
            self._ellie_state = "idle"
            self._ellie_ready_event.set()
            ellie_thread = self._ellie_thread
        if worker is not None:
            try:
                worker.close()
            except Exception:  # noqa: BLE001
                pass
        if ellie_worker is not None:
            try:
                ellie_worker.close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        if (
            ellie_thread is not None
            and ellie_thread.is_alive()
            and ellie_thread is not threading.current_thread()
        ):
            ellie_thread.join(timeout=1.5)
        if pygame is not None:
            try:
                if pygame.mixer.get_init():
                    pygame.mixer.music.stop()
                    pygame.mixer.music.unload()
                    pygame.mixer.quit()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(self._temp_dir, ignore_errors=True)


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO)
    player = TTSPlayer()
    sample = " ".join(sys.argv[1:]) or "Hey, I'm Ellie. I'm ready to help."
    print(f"Language detected: {detect_speech_language(sample)} -> {voice_for_text(sample)}")
    try:
        player.preload()
        completed = player.speak(sample)
        print("Finished" if completed else "Interrupted")
        print(json.dumps(player.last_stats, indent=2))
    except TTSError as exc:
        print(f"TTS error: {exc}")
    finally:
        player.shutdown()
