"""Speech-to-text backends: faster-whisper (default) and optional TinyASR."""

from __future__ import annotations

import gc
import importlib.util
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

import config

log = logging.getLogger(__name__)


class SpeechToTextError(RuntimeError):
    """Raised when an STT model cannot be loaded or run."""


@dataclass
class Transcript:
    text: str
    language: str = ""
    language_probability: float = 0.0
    no_speech_prob: float = 0.0


_INSTALLED_APPS_TTL_SECONDS = 300.0
_installed_apps_cache_at: float | None = None
_installed_apps_cache: list[str] = []


def _installed_app_names() -> list[str]:
    """Return display names of known + Start Menu installed apps (cached)."""
    global _installed_apps_cache_at, _installed_apps_cache
    now = time.monotonic()
    if _installed_apps_cache_at is not None and (now - _installed_apps_cache_at) < _INSTALLED_APPS_TTL_SECONDS:
        return list(_installed_apps_cache)

    names: list[str] = []
    try:
        from local_commands import COMMON_APPS, StartMenuIndex

        names.extend(spec.display_name for spec in COMMON_APPS.values())
        try:
            names.extend(entry.display_name for entry in StartMenuIndex().entries)
        except Exception:
            pass
    except Exception:
        pass

    cleaned: list[str] = []
    seen: set[str] = set()
    for name in names:
        label = " ".join(str(name or "").split())
        key = label.casefold()
        if not label or len(label) > 40 or key in seen:
            continue
        seen.add(key)
        cleaned.append(label)
        if len(cleaned) >= 24:
            break

    _installed_apps_cache_at = now
    _installed_apps_cache = cleaned
    return list(cleaned)


def build_initial_prompt(base: str | None = None) -> str:
    """Build Whisper's initial prompt, appending installed apps when available."""
    prompt = (base if base is not None else config.WHISPER_INITIAL_PROMPT).strip()
    if not prompt:
        prompt = "Open"
    lowered = prompt.casefold()
    extras = [name for name in _installed_app_names() if name.casefold() not in lowered]
    if extras:
        prompt = f"{prompt}, {', '.join(extras)}"
    return prompt


class WhisperSpeechToText:
    """Lazy, thread-safe wrapper around faster-whisper.

    The first call to :meth:`load` (or :meth:`transcribe`) downloads the model
    (about 145 MB for ``base``) from Hugging Face and keeps it in memory.
    """

    backend_name = "whisper"

    def __init__(self) -> None:
        self._model = None
        self._load_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._last_used = 0.0

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def unload_if_idle(self, idle_seconds: float = 300.0) -> bool:
        """Unload Whisper if it has been idle for ``idle_seconds`` (frees ~140 MB)."""
        if self._model is None:
            return False
        if self._last_used <= 0.0 or (time.monotonic() - self._last_used) < idle_seconds:
            return False
        if not self._transcribe_lock.acquire(blocking=False):
            return False
        try:
            if self._model is None or (time.monotonic() - self._last_used) < idle_seconds:
                return False
            self._model = None
            gc.collect()
            log.info("Whisper model unloaded after %.0fs idle to free RAM.", idle_seconds)
            return True
        finally:
            self._transcribe_lock.release()

    def load(self):
        """Load the Whisper model once. Raises SpeechToTextError on failure."""
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                from faster_whisper import WhisperModel
            except Exception as exc:
                raise SpeechToTextError(
                    "faster-whisper is not installed. Run: pip install -r requirements.txt"
                ) from exc
            try:
                log.info(
                    "Loading Whisper model %r (device=%s, compute_type=%s)...",
                    config.WHISPER_MODEL,
                    config.WHISPER_DEVICE,
                    config.WHISPER_COMPUTE_TYPE,
                )
                self._model = WhisperModel(
                    config.WHISPER_MODEL,
                    device=config.WHISPER_DEVICE,
                    compute_type=config.WHISPER_COMPUTE_TYPE,
                )
                self._last_used = time.monotonic()
                log.info("Whisper model loaded.")
            except Exception as exc:
                self._model = None
                raise SpeechToTextError(
                    "Could not load the Whisper model "
                    f"'{config.WHISPER_MODEL}'. The first run needs internet to download it. "
                    f"Details: {exc}"
                ) from exc
        return self._model

    def transcribe(
        self,
        audio: np.ndarray,
        language: str | None = None,
        use_prompt: bool = True,
        prompt: str | None = None,
        no_speech_threshold: float | None = None,
        on_partial: Callable[[str], None] | None = None,
    ) -> Transcript:
        """Transcribe mono float32 audio sampled at 16 kHz.

        Language is always fixed to ``config.WHISPER_LANGUAGE`` ("en"); the
        ``language`` argument is accepted for backwards compatibility only.
        ``on_partial`` is accepted for backend API parity but Whisper emits
        only a final transcript here.
        """
        model = self.load()
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return Transcript("")
        peak = float(np.max(np.abs(samples))) if samples.size else 0.0
        if peak > 0.0:
            samples = samples * (0.9 / peak)

        if prompt is not None:
            initial_prompt = prompt
        elif use_prompt:
            initial_prompt = build_initial_prompt()
        else:
            initial_prompt = None

        options: dict = {
            "language": config.WHISPER_LANGUAGE,
            "initial_prompt": initial_prompt,
            "temperature": 0.0,
            "beam_size": config.WHISPER_BEAM_SIZE,
            "vad_filter": config.WHISPER_VAD_FILTER,
            "condition_on_previous_text": False,
            "without_timestamps": True,
        }
        if no_speech_threshold is not None:
            options["no_speech_threshold"] = float(no_speech_threshold)

        with self._transcribe_lock:
            self._last_used = time.monotonic()
            try:
                segments, info = model.transcribe(samples, **options)
                parts: list[str] = []
                no_speech_probs: list[float] = []
                for seg in segments:
                    if seg.text:
                        parts.append(seg.text.strip())
                    prob = getattr(seg, "no_speech_prob", None)
                    if prob is not None:
                        try:
                            no_speech_probs.append(float(prob))
                        except (TypeError, ValueError):
                            pass
                text = " ".join(parts).strip()
            except Exception as exc:
                raise SpeechToTextError(f"Speech recognition failed: {exc}") from exc

        text = " ".join(text.split())
        return Transcript(
            text=text,
            language=getattr(info, "language", "") or "",
            language_probability=float(getattr(info, "language_probability", 0.0) or 0.0),
            no_speech_prob=max(no_speech_probs) if no_speech_probs else 0.0,
        )


VALID_STT_BACKENDS = ("whisper", "tinyasr", "auto")


def resolve_stt_backend(value: str | None = None) -> str:
    """Normalize an STT backend name, safely defaulting unknown values to Whisper."""
    raw = (value if value is not None else getattr(config, "STT_BACKEND", "whisper"))
    name = str(raw or "").strip().lower()
    if not name:
        return "whisper"
    if name in VALID_STT_BACKENDS:
        return name
    log.warning(
        "Unknown STT_BACKEND %r; falling back to 'whisper'. Valid values: %s.",
        raw,
        ", ".join(VALID_STT_BACKENDS),
    )
    return "whisper"


def _tinyasr_words_to_text(words) -> str:
    """Join TinyASR words using their ``join`` spacing flag."""
    text = "".join(
        (" " if index and not getattr(word, "join", False) else "") + str(getattr(word, "text", ""))
        for index, word in enumerate(words)
    )
    return " ".join(text.split())


class TinyASRSpeechToText:
    """Lazy, thread-safe CPU-only wrapper around the optional TinyASR package.

    TinyASR's Windows x64 wheel is optional and its package dependency range
    currently conflicts with Ellie's pinned PyAV for faster-whisper. Import or
    model failures are therefore surfaced honestly as :class:`SpeechToTextError`.
    """

    backend_name = "tinyasr"
    _CHUNK_BYTES = 5120  # 160 ms of 16 kHz mono signed 16-bit PCM

    def __init__(self) -> None:
        self._model = None
        self._module = None
        self._load_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._last_used = 0.0

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def unload_if_idle(self, idle_seconds: float = 300.0) -> bool:
        if self._model is None:
            return False
        if self._last_used <= 0.0 or (time.monotonic() - self._last_used) < idle_seconds:
            return False
        if not self._transcribe_lock.acquire(blocking=False):
            return False
        try:
            if self._model is None or (time.monotonic() - self._last_used) < idle_seconds:
                return False
            self._model = None
            self._module = None
            gc.collect()
            log.info("TinyASR model unloaded after %.0fs idle to free RAM.", idle_seconds)
            return True
        finally:
            self._transcribe_lock.release()

    def load(self):
        """Load the TinyASR model once. Raises SpeechToTextError on failure."""
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                import tinyasr
            except Exception as exc:
                raise SpeechToTextError(
                    "TinyASR backend is unavailable: the 'tinyasr' package is not installed "
                    "(Windows x64 wheel, Python 3.12+, optional). Details: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            try:
                log.info(
                    "Loading TinyASR model %r (threads=%s, offline=%s)...",
                    config.TINYASR_MODEL,
                    config.TINYASR_THREADS,
                    config.TINYASR_OFFLINE,
                )
                self._model = tinyasr.Model(
                    config.TINYASR_MODEL,
                    offline=bool(config.TINYASR_OFFLINE),
                    threads=int(config.TINYASR_THREADS),
                )
                self._module = tinyasr
                self._last_used = time.monotonic()
                log.info("TinyASR model loaded.")
            except Exception as exc:
                self._model = None
                self._module = None
                raise SpeechToTextError(
                    "Could not load the TinyASR model "
                    f"'{config.TINYASR_MODEL}'. The first run needs internet or a warm model cache; "
                    "TinyASR is CPU-only and its package currently has no English-only model "
                    "(using the multilingual en-es-it-pt model with language='en'). "
                    f"Details: {exc}"
                ) from exc
        return self._model

    def transcribe(
        self,
        audio: np.ndarray,
        language: str | None = None,
        use_prompt: bool = True,
        prompt: str | None = None,
        no_speech_threshold: float | None = None,
        on_partial: Callable[[str], None] | None = None,
    ) -> Transcript:
        """Transcribe mono float32 16 kHz audio through TinyASR's live stream API.

        Language is always fixed to English (``config.TINYASR_LANGUAGE``).
        ``on_partial`` receives draft text from TinyASR's Partial events when
        supplied; the returned transcript contains only committed final words.
        """
        model = self.load()
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return Transcript("", language=config.TINYASR_LANGUAGE)
        pcm = np.clip(samples, -1.0, 1.0)
        pcm_bytes = (pcm * 32767.0).astype("<i2").tobytes()
        module = self._module
        if module is None:
            raise SpeechToTextError("TinyASR backend is not loaded.")

        def collect(events, final_words: list, state: dict) -> None:
            for event in events:
                partial_cls = getattr(module, "Partial", None)
                commit_cls = getattr(module, "Commit", None)
                if partial_cls is not None and isinstance(event, partial_cls):
                    words = tuple(getattr(event, "open", ())) + tuple(getattr(event, "tail", ()))
                    draft = _tinyasr_words_to_text(words)
                    if on_partial is not None and draft != state.get("last_partial"):
                        state["last_partial"] = draft
                        on_partial(draft)
                elif commit_cls is not None and isinstance(event, commit_cls):
                    final_words.extend(tuple(getattr(event, "words", ())))

        with self._transcribe_lock:
            self._last_used = time.monotonic()
            final_words: list = []
            state: dict = {"last_partial": None}
            try:
                with model.stream(language=config.TINYASR_LANGUAGE) as stream:
                    for offset in range(0, len(pcm_bytes), self._CHUNK_BYTES):
                        chunk = pcm_bytes[offset : offset + self._CHUNK_BYTES]
                        collect(stream.push(chunk), final_words, state)
                    collect(stream.finish(), final_words, state)
            except Exception as exc:
                raise SpeechToTextError(f"TinyASR speech recognition failed: {exc}") from exc

        return Transcript(
            text=_tinyasr_words_to_text(final_words),
            language=config.TINYASR_LANGUAGE,
            language_probability=1.0,
            no_speech_prob=0.0,
        )


def _tinyasr_importable() -> bool:
    try:
        return importlib.util.find_spec("tinyasr") is not None
    except (ImportError, ValueError, AttributeError):
        return False


def _new_backend(name: str):
    if name == "tinyasr":
        return TinyASRSpeechToText()
    return WhisperSpeechToText()


class AutoSpeechToText:
    """Prefer TinyASR when installed, falling back to Whisper on failure."""

    backend_name = "auto"

    def __init__(self) -> None:
        self._preferred = "tinyasr" if _tinyasr_importable() else "whisper"
        self._fallback = "whisper" if self._preferred == "tinyasr" else "tinyasr"
        self._active = _new_backend(self._preferred)
        self._active_name = self._preferred
        self._fallback_impl = None
        self._fallback_count = 0
        self._using_fallback = False

    @property
    def is_loaded(self) -> bool:
        return self._active.is_loaded

    @property
    def fallback_count(self) -> int:
        return self._fallback_count

    @property
    def resolved_backend(self) -> str:
        return self._active_name

    def _switch_to_fallback(self, exc: SpeechToTextError) -> None:
        log.warning(
            "STT backend %s failed (%s); falling back to %s.",
            self._active_name,
            exc,
            self._fallback,
        )
        if self._fallback_impl is None:
            self._fallback_impl = _new_backend(self._fallback)
        self._active = self._fallback_impl
        self._active_name = self._fallback
        self._using_fallback = True
        self._fallback_count += 1

    def load(self):
        try:
            return self._active.load()
        except SpeechToTextError as exc:
            if self._using_fallback:
                raise
            self._switch_to_fallback(exc)
            try:
                return self._active.load()
            except SpeechToTextError as exc2:
                raise SpeechToTextError(
                    f"All STT backends failed: {self._preferred}: {exc}; {self._fallback}: {exc2}"
                ) from exc2

    def unload_if_idle(self, idle_seconds: float = 300.0) -> bool:
        return self._active.unload_if_idle(idle_seconds)

    def transcribe(
        self,
        audio: np.ndarray,
        language: str | None = None,
        use_prompt: bool = True,
        prompt: str | None = None,
        no_speech_threshold: float | None = None,
        on_partial: Callable[[str], None] | None = None,
    ) -> Transcript:
        kwargs = {
            "language": language,
            "use_prompt": use_prompt,
            "prompt": prompt,
            "no_speech_threshold": no_speech_threshold,
            "on_partial": on_partial,
        }
        try:
            return self._active.transcribe(audio, **kwargs)
        except SpeechToTextError as exc:
            if self._using_fallback:
                raise
            self._switch_to_fallback(exc)
            try:
                return self._active.transcribe(audio, **kwargs)
            except SpeechToTextError as exc2:
                raise SpeechToTextError(
                    f"All STT backends failed: {self._preferred}: {exc}; {self._fallback}: {exc2}"
                ) from exc2


class SpeechToText:
    """Config-selected speech-to-text facade (Whisper by default)."""

    def __init__(self, backend: str | None = None) -> None:
        self.backend = resolve_stt_backend(backend)
        if self.backend == "auto":
            self._impl = AutoSpeechToText()
        else:
            self._impl = _new_backend(self.backend)

    @property
    def backend_name(self) -> str:
        return getattr(self._impl, "backend_name", self.backend)

    @property
    def is_loaded(self) -> bool:
        return self._impl.is_loaded

    def unload_if_idle(self, idle_seconds: float = 300.0) -> bool:
        return self._impl.unload_if_idle(idle_seconds)

    def load(self):
        return self._impl.load()

    def transcribe(
        self,
        audio: np.ndarray,
        language: str | None = None,
        use_prompt: bool = True,
        prompt: str | None = None,
        no_speech_threshold: float | None = None,
        on_partial: Callable[[str], None] | None = None,
    ) -> Transcript:
        return self._impl.transcribe(
            audio,
            language=language,
            use_prompt=use_prompt,
            prompt=prompt,
            no_speech_threshold=no_speech_threshold,
            on_partial=on_partial,
        )


def _self_test() -> None:
    """Run a tiny real transcription test if faster-whisper is installed."""
    import time

    stt = SpeechToText()
    started = time.time()
    stt.load()
    print(f"Model loaded in {time.time() - started:.1f}s")
    result = stt.transcribe(np.zeros(config.SAMPLE_RATE, dtype=np.float32))
    print(f"Silence transcript: {result.text!r} (language={result.language!r})")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _self_test()
