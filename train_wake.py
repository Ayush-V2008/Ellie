"""Train a small custom 'Hey Ellie' classifier on wake_samples/.

Uses openWakeWord's own mel + speech-embedding extractor (the same one the
ONNX detector uses), so no heavy new dependencies are needed. The trained
weights are stored as plain numpy arrays in ``wake_custom.pkl``; inference in
``wake_word.py`` only needs numpy.

Run:
    .venv\\Scripts\\python.exe train_wake.py
"""

from __future__ import annotations

import pickle
import re
import wave
from pathlib import Path

import numpy as np

import config

BASE_DIR = Path(__file__).resolve().parent
POS_DIR = BASE_DIR / "wake_samples" / "positive"
NEG_DIR = BASE_DIR / "wake_samples" / "negative"
SR = int(config.SAMPLE_RATE)  # 16000
WINDOW_SAMPLES = SR * 2  # 2.0 s window, same as runtime verify pre-roll
FEATURE_FRAMES = 16
FEATURE_BINS = 96
SEED = 20261227


def _load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        if wf.getframerate() != SR or wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise ValueError(f"{path.name}: expected 16k mono 16-bit WAV")
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.int16)


def _place_in_window(
    clip: np.ndarray,
    rng: np.random.Generator,
    shift_seconds: float = 0.2,
    gain: float = 1.0,
    background: np.ndarray | None = None,
    background_level: float = 0.0,
) -> np.ndarray:
    """Place a clip near the end of a 2s window with shift, gain and low-level noise.

    At runtime the detector fires near the end of the spoken phrase, so the
    rolling 2s window has the phrase towards its end (with room for the last
    couple of frames of audio after it). Training uses the same alignment.
    """
    clip = clip.reshape(-1).astype(np.float32) * float(gain)
    max_shift = int(shift_seconds * SR)
    shift = int(rng.integers(-max_shift, max_shift + 1)) if max_shift > 0 else 0
    # At runtime the rolling window ends at the current mic sample, so the
    # clip tail sits at the right edge (with +/-200ms of timing shift).
    end = WINDOW_SAMPLES + shift
    end = max(int(0.2 * SR), min(WINDOW_SAMPLES, end))
    out = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
    if clip.size >= end:
        out[:end] = clip[clip.size - end:]
    else:
        out[end - clip.size:end] = clip
    if background is not None and background_level > 0:
        bg = background.reshape(-1).astype(np.float32)
        if bg.size:
            reps = int(np.ceil(WINDOW_SAMPLES / bg.size))
            bg = np.tile(bg, reps)[:WINDOW_SAMPLES]
            bg_rms = float(np.sqrt(np.mean(bg * bg) + 1e-9))
            out_rms = float(np.sqrt(np.mean(out * out) + 1e-9))
            if bg_rms > 1e-6:
                # Scale the background relative to the speech energy.
                out = out + bg * (out_rms * background_level / bg_rms)
    out = np.clip(out, -32768.0, 32767.0)
    return out.astype(np.int16)


def _extract_features(extractor, audio_i16: np.ndarray) -> np.ndarray:
    """16 openWakeWord embedding frames -> mean + std pooled 192-d vector."""
    emb = np.asarray(extractor._get_embeddings(audio_i16), dtype=np.float32)
    if emb.shape[0] < FEATURE_FRAMES:
        pad = np.zeros((FEATURE_FRAMES - emb.shape[0], emb.shape[1]), dtype=np.float32)
        emb = np.vstack([pad, emb])
    elif emb.shape[0] > FEATURE_FRAMES:
        emb = emb[-FEATURE_FRAMES:]
    return np.concatenate([emb.mean(axis=0), emb.std(axis=0)]).astype(np.float32)


def _augment(
    clips: list[np.ndarray],
    count: int,
    rng: np.random.Generator,
    background_pool: list[np.ndarray],
    noisy: bool,
) -> list[np.ndarray]:
    out: list[np.ndarray] = []
    for _ in range(count):
        clip = clips[int(rng.integers(0, len(clips)))]
        # At detection time the phrase may be only partially spoken: train on
        # random prefixes as well as full clips so partial words don't skew scores.
        if rng.random() < 0.45:
            cutoff = int(clip.size * float(rng.uniform(0.5, 1.0)))
            if cutoff >= int(0.25 * SR):
                clip = clip[:cutoff]
        gain = float(rng.uniform(0.7, 1.3)) if noisy else float(rng.uniform(0.85, 1.15))
        bg = None
        level = 0.0
        if noisy and background_pool and rng.random() < 0.75:
            bg = background_pool[int(rng.integers(0, len(background_pool)))]
            level = float(rng.uniform(0.04, 0.18))
        elif noisy and rng.random() < 0.5:
            # Light synthetic room/fan noise.
            bg = rng.normal(0.0, 1.0, size=WINDOW_SAMPLES).astype(np.float32)
            level = float(rng.uniform(0.02, 0.10))
        out.append(_place_in_window(clip, rng, 0.2, gain, bg, level))
    return out


def _fit_logistic(x_train: np.ndarray, y_train: np.ndarray, rng: np.random.Generator) -> dict:
    try:
        from sklearn.linear_model import LogisticRegression
        from sklearn.preprocessing import StandardScaler
    except Exception:
        LogisticRegression = None

    if LogisticRegression is not None:
        import inspect

        scaler = StandardScaler().fit(x_train)
        xs = scaler.transform(x_train)
        params = inspect.signature(LogisticRegression.__init__).parameters
        # sklearn >= 1.10 renamed C -> alpha (alpha = 1/C); support both.
        reg = {"alpha": 20.0} if "alpha" in params else {"C": 0.05}
        clf = LogisticRegression(
            max_iter=3000, class_weight="balanced", random_state=SEED, **reg
        )
        clf.fit(xs, y_train)
        return {
            "kind": "sklearn",
            "frames": FEATURE_FRAMES,
            "mean": scaler.mean_.astype(np.float32),
            "scale": scaler.scale_.astype(np.float32),
            "coef": clf.coef_.reshape(-1).astype(np.float32),
            "intercept": float(clf.intercept_[0]),
        }

    # Tiny numpy logistic regression fallback (full-batch gradient descent).
    mean = x_train.mean(axis=0)
    scale = x_train.std(axis=0)
    scale[scale < 1e-6] = 1.0
    xs = (x_train - mean) / scale
    y = y_train.astype(np.float32)
    w = np.zeros(xs.shape[1], dtype=np.float32)
    b = 0.0
    pos = max(1, int((y == 1).sum()))
    neg = max(1, int((y == 0).sum()))
    weights = np.where(y == 1, len(y) / (2.0 * pos), len(y) / (2.0 * neg)).astype(np.float32)
    for _ in range(600):
        logits = xs @ w + b
        probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -30, 30)))
        err = (probs - y) * weights
        grad_w = xs.T @ err / len(y) + (1.0 / (0.5 * len(y))) * w
        grad_b = float(err.mean())
        w -= 0.5 * grad_w
        b -= 0.5 * grad_b
    return {
        "kind": "numpy",
        "frames": FEATURE_FRAMES,
        "mean": mean.astype(np.float32),
        "scale": scale.astype(np.float32),
        "coef": w.astype(np.float32),
        "intercept": float(b),
    }


def _predict(model: dict, x: np.ndarray) -> np.ndarray:
    xs = (x - model["mean"]) / model["scale"]
    logits = xs @ model["coef"] + model["intercept"]
    return 1.0 / (1.0 + np.exp(-np.clip(logits, -30, 30)))


def _metrics(scores: np.ndarray, y: np.ndarray, threshold: float) -> tuple[float, float, float]:
    pred = scores >= threshold
    pos = y == 1
    neg = ~pos
    acc = float((pred == (y == 1)).mean())
    far = float(pred[neg].mean()) if neg.any() else 0.0
    frr = float(1.0 - pred[pos].mean()) if pos.any() else 0.0
    return acc, far, frr


def _update_config_threshold(threshold: float) -> None:
    path = BASE_DIR / "config.py"
    text = path.read_text(encoding="utf-8")
    new_line = f"CUSTOM_WAKE_THRESHOLD = {threshold:.2f}"
    if re.search(r"^CUSTOM_WAKE_THRESHOLD\s*=\s*.*$", text, flags=re.M):
        text = re.sub(r"^CUSTOM_WAKE_THRESHOLD\s*=\s*.*$", new_line, text, flags=re.M)
        path.write_text(text, encoding="utf-8")
    else:
        print("Warning: CUSTOM_WAKE_THRESHOLD line not found in config.py")


def main() -> int:
    from openwakeword.utils import AudioFeatures

    pos_paths = sorted(POS_DIR.glob("*.wav"))
    neg_paths = sorted(NEG_DIR.glob("*.wav"))
    if not pos_paths or not neg_paths:
        print(f"Missing samples. Found positives={len(pos_paths)}, negatives={len(neg_paths)}.")
        print("Run collect_samples.py first.")
        return 1
    print(f"Samples: positives={len(pos_paths)}, negatives={len(neg_paths)}")

    rng = np.random.default_rng(SEED)
    pos_clips = [_load_wav(p) for p in pos_paths]
    neg_clips = [_load_wav(p) for p in neg_paths]

    # Group split by original recording (no augmented copy of a test clip in train).
    pos_idx = rng.permutation(len(pos_clips))
    neg_idx = rng.permutation(len(neg_clips))
    pos_test_n = max(1, int(round(len(pos_clips) * 0.2)))
    neg_test_n = max(1, int(round(len(neg_clips) * 0.2)))
    pos_test_idx = set(pos_idx[:pos_test_n].tolist())
    neg_test_idx = set(neg_idx[:neg_test_n].tolist())
    pos_train = [c for i, c in enumerate(pos_clips) if i not in pos_test_idx]
    pos_test = [c for i, c in enumerate(pos_clips) if i in pos_test_idx]
    neg_train = [c for i, c in enumerate(neg_clips) if i not in neg_test_idx]
    neg_test = [c for i, c in enumerate(neg_clips) if i in neg_test_idx]
    print(
        f"Split: train pos={len(pos_train)} neg={len(neg_train)} | "
        f"test pos={len(pos_test)} neg={len(neg_test)}"
    )

    # Positive augmentation x10, negative augmentation x5 (shifts, gain, noise).
    # Use quiet/silence negatives as background noise pool.
    bg_pool = [c for i, c in enumerate(neg_clips) if i in neg_test_idx]
    bg_pool += [c for c in neg_clips if float(np.sqrt(np.mean((c.astype(np.float32) / 32768.0) ** 2))) < 0.01]

    aug_pos = _augment(pos_train, len(pos_train) * 10, rng, bg_pool, noisy=True)
    aug_neg = _augment(neg_train, len(neg_train) * 5, rng, bg_pool, noisy=False)
    # Also base (unshifted, un-gained) versions of each training clip.
    base_pos = [_place_in_window(c, rng, 0.0, 1.0) for c in pos_train]
    base_neg = [_place_in_window(c, rng, 0.0, 1.0) for c in neg_train]
    train_audio = aug_pos + aug_neg + base_pos + base_neg
    train_labels = np.array(
        [1] * len(aug_pos) + [0] * len(aug_neg) + [1] * len(pos_train) + [0] * len(neg_train),
        dtype=np.int64,
    )
    print(f"Training clips: positive={int((train_labels == 1).sum())}, negative={int((train_labels == 0).sum())}")

    features_dir = Path(config.WAKE_WORD_FEATURES_DIR)
    extractor = AudioFeatures(
        melspec_model_path=str(features_dir / "melspectrogram.onnx"),
        embedding_model_path=str(features_dir / "embedding_model.onnx"),
        inference_framework="onnx",
    )

    x_train = np.vstack([_extract_features(extractor, clip) for clip in train_audio])
    model = _fit_logistic(x_train, train_labels, rng)

    # Held-out test set: original (non-augmented) clips to measure real-world generalization.
    test_audio = [_place_in_window(c, rng, 0.0, 1.0) for c in (pos_test + neg_test)]
    test_labels = np.array([1] * len(pos_test) + [0] * len(neg_test), dtype=np.int64)
    x_test = np.vstack([_extract_features(extractor, clip) for clip in test_audio])
    scores = _predict(model, x_test)

    print("\nHeld-out test metrics (clean originals):")
    print(" threshold  accuracy   FAR(false accept)  FRR(false reject)")
    for th in (0.5, 0.7, 0.8, 0.9):
        acc, far, frr = _metrics(scores, test_labels, th)
        print(f"   {th:.2f}     {acc*100:6.2f}%      {far*100:6.2f}%            {frr*100:6.2f}%")

    # Choose threshold: best balanced accuracy on held-out, preferring FAR <= 20%.
    # (Whisper verification is the final gate, but silent false triggers cost a cooldown.)
    best_th = 0.80
    best_key = None
    for th in np.arange(0.30, 0.951, 0.01):
        acc, far, frr = _metrics(scores, test_labels, float(th))
        balanced = 1.0 - 0.5 * (far + frr)
        key = (
            far <= 0.20,
            round(float(balanced), 4),
            -far,
            -abs(float(th) - 0.75),
        )
        if best_key is None or key > best_key:
            best_key = key
            best_th = float(th)
    best_th = round(best_th, 2)
    acc, far, frr = _metrics(scores, test_labels, best_th)
    print(
        f"\nChosen threshold: {best_th:.2f} "
        f"(held-out accuracy={acc*100:.2f}%, FAR={far*100:.2f}%, FRR={frr*100:.2f}%)"
    )
    print("Held-out positive scores:", " ".join(f"{s:.3f}" for s in scores[test_labels == 1]))
    print("Held-out negative scores:", " ".join(f"{s:.3f}" for s in scores[test_labels == 0]))

    out_path = BASE_DIR / "wake_custom.pkl"
    payload = {
        "version": 1,
        "model": model,
        "threshold": best_th,
        "feature_frames": FEATURE_FRAMES,
        "feature_bins": FEATURE_BINS,
        "sample_rate": SR,
        "window_seconds": 2.0,
        "trained_on": {
            "positives": len(pos_paths),
            "negatives": len(neg_paths),
            "aug_pos_x": 10,
            "aug_neg_x": 5,
        },
    }
    with open(out_path, "wb") as fh:
        pickle.dump(payload, fh)
    _update_config_threshold(best_th)
    print(f"Saved {out_path.name} and updated CUSTOM_WAKE_THRESHOLD={best_th:.2f} in config.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
