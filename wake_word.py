"""openWakeWord wrapper for the custom 'Hey Ellie' wake-word model (ONNX, CPU).

The classifier in ``wakewords/hey_ellie_v0.1.onnx`` was trained on
openWakeWord's mel-spectrogram + speech-embedding features (see README). It is
loaded through the standard openWakeWord runtime together with the shared
``melspectrogram.onnx`` and ``embedding_model.onnx`` feature extractors, which
are downloaded once into ``models/openwakeword`` if they are missing.
"""

from __future__ import annotations

import logging
import pickle
import time
from collections import deque
from pathlib import Path

import numpy as np

import config

log = logging.getLogger(__name__)


class WakeWordError(RuntimeError):
    """The wake-word model could not be prepared or loaded."""


class WakeWordDetector:
    """Low-CPU ONNX wake-word detector consuming 80 ms / 1280-sample frames."""

    def __init__(
        self,
        model_path: Path | str | None = None,
        features_dir: Path | str | None = None,
        threshold: float = config.WAKE_WORD_THRESHOLD,
        single_threshold: float = config.WAKE_SINGLE_THRESHOLD,
        pair_threshold: float = config.WAKE_PAIR_THRESHOLD,
        consecutive_frames: int = config.WAKE_WORD_CONSECUTIVE_FRAMES,
        debounce_seconds: float = config.WAKE_WORD_DEBOUNCE_SECONDS,
        log_threshold: float = config.WAKE_WORD_LOG_THRESHOLD,
        frame_samples: int = config.FRAME_SAMPLES,
    ) -> None:
        self.model_path = Path(model_path) if model_path is not None else Path(config.WAKE_WORD_MODEL_PATH)
        self.features_dir = Path(features_dir) if features_dir is not None else Path(config.WAKE_WORD_FEATURES_DIR)
        self.threshold = float(threshold)
        self.single_threshold = float(single_threshold)
        self.pair_threshold = float(pair_threshold)
        self.consecutive_frames = max(1, int(consecutive_frames))
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self.log_threshold = float(log_threshold)
        self.frame_samples = int(frame_samples)

        self._model = None
        self._score_key: str | None = None
        self._silence_features: np.ndarray | None = None
        self._streak = 0
        self._last_trigger = 0.0
        self.last_score = 0.0
        self.last_source = "jarvis"
        # Optional second trigger path: small numpy classifier trained in train_wake.py.
        self._custom_model: dict | None = None
        self._custom_threshold = float(config.CUSTOM_WAKE_THRESHOLD)
        self._custom_consecutive = max(1, int(config.CUSTOM_WAKE_CONSECUTIVE_FRAMES))
        self._custom_streak = 0
        self.last_custom_score = 0.0
        self._custom_window_samples = int(2.0 * config.SAMPLE_RATE)
        self._custom_ring: deque[np.ndarray] = deque(
            maxlen=max(1, int(np.ceil(self._custom_window_samples / self.frame_samples)))
        )

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def model_name(self) -> str:
        return self.model_path.stem

    def _feature_files(self) -> tuple[Path, Path]:
        return (
            self.features_dir / "melspectrogram.onnx",
            self.features_dir / "embedding_model.onnx",
        )

    def _ensure_features(self) -> tuple[Path, Path]:
        mel, embedding = self._feature_files()
        if mel.exists() and embedding.exists():
            return mel, embedding
        log.info("Downloading openWakeWord feature models to %s ...", self.features_dir)
        try:
            from openwakeword.utils import download_models

            self.features_dir.mkdir(parents=True, exist_ok=True)
            # model_names=[] downloads only the shared feature extractors (mel + embedding) and VAD.
            download_models(model_names=[], target_directory=str(self.features_dir))
        except Exception as exc:
            raise WakeWordError(
                "Could not download the openWakeWord feature models (first run needs internet). "
                f"Details: {exc}"
            ) from exc
        if not (mel.exists() and embedding.exists()):
            raise WakeWordError(f"openWakeWord feature model files are missing in {self.features_dir}")
        return mel, embedding

    def load(self) -> None:
        if self._model is not None:
            return
        try:
            from openwakeword.model import Model
        except Exception as exc:
            raise WakeWordError(
                "openWakeWord or onnxruntime is not installed. Run: pip install -r requirements.txt"
            ) from exc

        if not self.model_path.exists():
            raise WakeWordError(
                f"Wake word model file is missing: {self.model_path}. "
                "Restore wakewords/hey_ellie_v0.1.onnx to use 'Hey Ellie'."
            )
        mel, embedding = self._ensure_features()

        try:
            self._model = Model(
                wakeword_models=[str(self.model_path)],
                inference_framework="onnx",
                melspec_model_path=str(mel),
                embedding_model_path=str(embedding),
                ncpu=1,
            )
        except Exception as exc:
            self._model = None
            raise WakeWordError(f"Could not load the openWakeWord model: {exc}") from exc

        keys = list(getattr(self._model, "models", {}).keys())
        self._score_key = keys[0] if keys else None
        self._silence_features = self._build_silence_features()
        self._streak = 0
        self._last_trigger = 0.0
        self._load_custom_model()
        log.info(
            "Wake word detector ready (%s, single>=%.2f OR %d frames>=%.2f).",
            self.model_path.stem,
            self.single_threshold,
            self.consecutive_frames,
            self.pair_threshold,
        )

    def _load_custom_model(self) -> None:
        """Load wake_custom.pkl if enabled. Missing file is skipped silently."""
        self._custom_model = None
        if not getattr(config, "USE_CUSTOM_WAKE", False):
            return
        path = Path(getattr(config, "CUSTOM_WAKE_MODEL_PATH", Path("wake_custom.pkl")))
        if not path.exists():
            log.debug("Custom wake model not found at %s; skipping custom path.", path)
            return
        try:
            with open(path, "rb") as fh:
                payload = pickle.load(fh)
            model = payload.get("model") if isinstance(payload, dict) else None
            if not isinstance(model, dict) or "coef" not in model:
                raise ValueError("unexpected model format")
            self._custom_model = model
            self._custom_threshold = float(
                payload.get("threshold", getattr(config, "CUSTOM_WAKE_THRESHOLD", 0.8))
            )
            self._custom_streak = 0
            log.info(
                "Custom wake classifier loaded (%s, threshold=%.2f, frames=%d).",
                path.name,
                self._custom_threshold,
                self._custom_consecutive,
            )
        except Exception as exc:
            self._custom_model = None
            log.warning("Could not load custom wake model (%s); using ONNX detector only.", exc)

    def _custom_score(self) -> float:
        """Score the rolling 2s audio window with the same extractor used in training."""
        model = self._custom_model
        if model is None or self._model is None or not self._custom_ring:
            return 0.0
        pre = getattr(self._model, "preprocessor", None)
        if pre is None:
            return 0.0
        audio = np.concatenate(list(self._custom_ring)).astype(np.int16, copy=False)
        if audio.size < self._custom_window_samples:
            pad = np.zeros(self._custom_window_samples - audio.size, dtype=np.int16)
            audio = np.concatenate([pad, audio])
        elif audio.size > self._custom_window_samples:
            audio = audio[-self._custom_window_samples:]
        try:
            feats = np.asarray(pre._get_embeddings(audio), dtype=np.float32)
        except Exception:
            log.debug("Custom wake feature extraction failed", exc_info=True)
            return 0.0
        frames = int(model.get("frames", 16))
        if feats.ndim != 2 or feats.shape[1] != 96:
            return 0.0
        if feats.shape[0] < frames:
            pad = np.zeros((frames - feats.shape[0], feats.shape[1]), dtype=np.float32)
            feats = np.vstack([pad, feats])
        elif feats.shape[0] > frames:
            feats = feats[-frames:]
        # Same mean+std pooling as train_wake.py.
        x = np.concatenate([feats.mean(axis=0), feats.std(axis=0)]).astype(np.float32)
        mean = np.asarray(model["mean"], dtype=np.float32)
        scale = np.asarray(model["scale"], dtype=np.float32)
        coef = np.asarray(model["coef"], dtype=np.float32)
        if x.size != coef.size or mean.size != coef.size or scale.size != coef.size:
            return 0.0
        z = (x - mean) / np.where(scale < 1e-6, 1.0, scale)
        logit = float(np.dot(z, coef) + float(model.get("intercept", 0.0)))
        return float(1.0 / (1.0 + np.exp(-max(-30.0, min(30.0, logit)))))

    def _build_silence_features(self) -> np.ndarray | None:
        """Cached feature rows for room-noise silence (~6 s of low-level noise).

        openWakeWord's ``reset()`` fills its feature buffer with embeddings of
        *random* audio, which the custom classifier never saw in training. After
        every reset we swap that buffer for these realistic silence rows so the
        detector stays quiet until real speech arrives.
        """
        try:
            if not self.model_path.stem.lower().startswith("hey_ellie"):
                return None  # not the custom model: keep openWakeWord's default reset
            pre = getattr(self._model, "preprocessor", None)
            if pre is None:
                return None
            rng = np.random.default_rng(20261226)
            noise = rng.normal(0.0, 0.004, size=16000 * 6).astype(np.float32)
            noise_i16 = np.clip(np.round(noise * 32768.0), -32768, 32767).astype(np.int16)
            features = np.asarray(pre._get_embeddings(noise_i16), dtype=np.float32)
            if features.ndim == 2 and features.shape[1] == 96 and features.shape[0] >= 16:
                return features
        except Exception:
            log.debug("Could not build silence features", exc_info=True)
        return None

    def reset(self) -> None:
        """Clear audio/prediction buffers and the current trigger streak."""
        self._streak = 0
        self._custom_streak = 0
        self.last_score = 0.0
        self.last_custom_score = 0.0
        self._custom_ring.clear()
        if self._model is not None:
            try:
                self._model.reset()
                if self._silence_features is not None:
                    pre = getattr(self._model, "preprocessor", None)
                    if pre is not None:
                        pre.feature_buffer = self._silence_features.copy()
            except Exception:
                log.debug("Wake word reset failed", exc_info=True)

    def process(self, frame: np.ndarray) -> bool:
        """Feed one 1280-sample int16 frame. Returns True on a confirmed wake word."""
        if self._model is None:
            raise WakeWordError("WakeWordDetector.load() must be called first")
        samples = np.asarray(frame, dtype=np.int16).reshape(-1)
        if samples.size != self.frame_samples:
            raise WakeWordError(f"Expected {self.frame_samples} samples, got {samples.size}")

        self._custom_ring.append(samples.copy())
        try:
            scores = self._model.predict(samples)
        except Exception as exc:
            raise WakeWordError(f"Wake word inference failed: {exc}") from exc

        if isinstance(scores, dict) and scores:
            if self._score_key is not None and self._score_key in scores:
                score = float(scores[self._score_key])
            else:
                score = float(max(scores.values()))
        else:
            score = 0.0
        self.last_score = score

        # Trigger if 1 frame >= single_threshold OR N consecutive frames >= pair_threshold.
        base_triggered = False
        base_reason = ""
        if score >= self.single_threshold:
            base_triggered = True
            base_reason = f"single>={self.single_threshold:.2f}"
        elif score >= self.pair_threshold:
            self._streak += 1
            if self._streak >= self.consecutive_frames:
                base_triggered = True
                base_reason = f"pair {self._streak}/{self.consecutive_frames}>={self.pair_threshold:.2f}"
            else:
                log.info(
                    "Wake score=%.3f (pair streak=%d/%d >= %.2f - waiting for confirmation).",
                    score,
                    self._streak,
                    self.consecutive_frames,
                    self.pair_threshold,
                )
        else:
            self._streak = 0
            if score >= self.log_threshold:
                log.info(
                    "Wake score=%.3f (below pair=%.2f/single=%.2f, streak=0/%d).",
                    score,
                    self.pair_threshold,
                    self.single_threshold,
                    self.consecutive_frames,
                )

        # Second trigger path: custom classifier on the same 2s embedding window.
        custom_triggered = False
        custom_reason = ""
        custom_score = 0.0
        if self._custom_model is not None:
            custom_score = self._custom_score()
            self.last_custom_score = custom_score
            if custom_score >= self._custom_threshold:
                self._custom_streak += 1
                if self._custom_streak >= self._custom_consecutive:
                    custom_triggered = True
                    custom_reason = (
                        f"custom {self._custom_streak}/{self._custom_consecutive}"
                        f">={self._custom_threshold:.2f}"
                    )
                else:
                    log.info(
                        "Custom wake score=%.3f (streak=%d/%d >= %.2f - waiting for confirmation).",
                        custom_score,
                        self._custom_streak,
                        self._custom_consecutive,
                        self._custom_threshold,
                    )
            else:
                self._custom_streak = 0
                if custom_score >= max(0.05, self._custom_threshold - 0.15):
                    log.info(
                        "Custom wake score=%.3f (below threshold %.2f).",
                        custom_score,
                        self._custom_threshold,
                    )

        if not base_triggered and not custom_triggered:
            return False

        if custom_triggered and not base_triggered:
            source, final_score, reason = "custom", custom_score, custom_reason
        elif base_triggered and not custom_triggered:
            source, final_score, reason = "jarvis", score, base_reason
        else:
            source, final_score, reason = (
                ("custom", custom_score, custom_reason)
                if custom_score >= score
                else ("jarvis", score, base_reason)
            )

        now = time.monotonic()
        self._streak = 0
        self._custom_streak = 0
        self.last_score = final_score
        self.last_source = source
        if now - self._last_trigger < self.debounce_seconds:
            log.info(
                "Wake detected (source=%s, score=%.3f) suppressed by %.1fs debounce.",
                source,
                final_score,
                self.debounce_seconds,
            )
            return False
        self._last_trigger = now
        msg = f"Wake word detected (source={source}, score={final_score:.3f}, rule={reason})."
        log.info(msg)
        print(f"[Ellie] {msg}")
        return True
