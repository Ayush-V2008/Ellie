"""SenseVoice-Small speech-to-text via sherpa-onnx (CPU, int8) for wake verification.

The ONNX model + tokens are downloaded automatically into
``models/sense-voice/`` on first use if missing. Any failure raises
``SenseVoiceError`` with the concrete error; callers fall back to Whisper.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

import config

log = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<\|[^|]*\|>")


class SenseVoiceError(RuntimeError):
    """SenseVoice could not be downloaded, loaded, or run."""


class SenseVoiceSTT:
    def __init__(
        self,
        model_dir: Path | str | None = None,
        num_threads: int | None = None,
        language: str | None = None,
    ) -> None:
        self.model_dir = Path(
            model_dir
            if model_dir is not None
            else getattr(config, "SENSE_VOICE_MODEL_DIR", Path(config.BASE_DIR) / "models" / "sense-voice")
        )
        self.model_path = self.model_dir / "model.int8.onnx"
        self.tokens_path = self.model_dir / "tokens.txt"
        self.num_threads = int(
            num_threads
            if num_threads is not None
            else getattr(config, "SENSE_VOICE_NUM_THREADS", 2)
        )
        self.language = (
            language if language is not None else str(getattr(config, "SENSE_VOICE_LANGUAGE", "en"))
        )
        self._recognizer = None
        self._load_lock = threading.Lock()
        self._decode_lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        return self._recognizer is not None

    def _download_file(self, url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            log.info("Downloading SenseVoice model file %s -> %s", url, dest)
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 Ellie/1.0",
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(request, timeout=60) as response, open(tmp, "wb") as fh:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                next_log = 20 * 1024 * 1024
                while True:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    if done >= next_log:
                        pct = f" ({done * 100 / total:.0f}%)" if total else ""
                        log.info("SenseVoice download: %.1f MB%s", done / (1024 * 1024), pct)
                        next_log += 20 * 1024 * 1024
            if dest.exists() and dest.stat().st_size > 0:
                dest.unlink()
            tmp.replace(dest)
        except Exception as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise SenseVoiceError(
                f"download failed for {url}: {type(exc).__name__}: {exc}"
            ) from exc

    def ensure_model(self) -> tuple[Path, Path]:
        model_url = str(getattr(config, "SENSE_VOICE_MODEL_URL", ""))
        tokens_url = str(getattr(config, "SENSE_VOICE_TOKENS_URL", ""))
        if not self.model_path.exists():
            if not model_url:
                raise SenseVoiceError(f"model file missing: {self.model_path}")
            self._download_file(model_url, self.model_path)
        if not self.tokens_path.exists():
            if not tokens_url:
                raise SenseVoiceError(f"tokens file missing: {self.tokens_path}")
            self._download_file(tokens_url, self.tokens_path)
        return self.model_path, self.tokens_path

    def load(self):
        if self._recognizer is not None:
            return self._recognizer
        with self._load_lock:
            if self._recognizer is not None:
                return self._recognizer
            try:
                import sherpa_onnx
            except Exception as exc:
                raise SenseVoiceError(
                    f"sherpa-onnx import failed: {type(exc).__name__}: {exc}"
                ) from exc
            model_path, tokens_path = self.ensure_model()
            try:
                log.info(
                    "Loading SenseVoice-Small (int8, cpu, threads=%d) from %s ...",
                    self.num_threads,
                    model_path,
                )
                recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(model_path),
                    tokens=str(tokens_path),
                    num_threads=self.num_threads,
                    sample_rate=int(config.SAMPLE_RATE),
                    provider="cpu",
                    language=self.language,
                    use_itn=False,
                )
            except Exception as exc:
                raise SenseVoiceError(
                    f"SenseVoice recognizer init failed: {type(exc).__name__}: {exc}"
                ) from exc
            self._recognizer = recognizer
            log.info("SenseVoice-Small loaded.")
            return recognizer

    def transcribe(self, audio: np.ndarray) -> str:
        """Transcribe mono float32 16 kHz audio and return cleaned text."""
        recognizer = self.load()
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return ""
        try:
            with self._decode_lock:
                stream = recognizer.create_stream()
                stream.accept_waveform(int(config.SAMPLE_RATE), samples)
                recognizer.decode_stream(stream)
                result = stream.result
                text = getattr(result, "text", "") or ""
        except Exception as exc:
            raise SenseVoiceError(f"SenseVoice decode failed: {type(exc).__name__}: {exc}") from exc
        text = _TAG_RE.sub(" ", text)
        return " ".join(text.split()).strip()
