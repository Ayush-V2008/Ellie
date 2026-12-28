"""Speech-to-text using faster-whisper (base, int8, CPU)."""

from __future__ import annotations

import gc
import logging
import threading
import time
from dataclasses import dataclass

import numpy as np

import config

log = logging.getLogger(__name__)


class SpeechToTextError(RuntimeError):
    """Raised when the Whisper model cannot be loaded or run."""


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


class SpeechToText:
    """Lazy, thread-safe wrapper around faster-whisper.

    The first call to :meth:`load` (or :meth:`transcribe`) downloads the model
    (about 145 MB for ``base``) from Hugging Face and keeps it in memory.
    """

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
    ) -> Transcript:
        """Transcribe mono float32 audio sampled at 16 kHz.

        Language is always fixed to ``config.WHISPER_LANGUAGE`` ("en"); the
        ``language`` argument is accepted for backwards compatibility only.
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
