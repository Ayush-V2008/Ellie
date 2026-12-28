"""Guided wake-word sample collector for Ellie (16 kHz mono WAV).

Run:
    .venv\\Scripts\\python.exe collect_samples.py

Collects:
  wake_samples/positive/pos_001.wav ... pos_060.wav  ("Hey Ellie" variations)
  wake_samples/negative/neg_001.wav ... neg_030.wav  (similar words / speech / noise)

Keys during a sample:
  SPACE / ENTER  record (before recording)
  s              skip current sample
  q              quit and save progress
After recording:
  ENTER / any    keep and continue
  r              retry/re-record current sample (overwrites it)
  s              keep current, skip next
"""

from __future__ import annotations

import re
import sys
import time
import wave
from pathlib import Path

import numpy as np

import config

SAMPLE_RATE = int(config.SAMPLE_RATE)  # same as Ellie: 16000
DURATION_SECONDS = 2.0
RECORD_SAMPLES = int(SAMPLE_RATE * DURATION_SECONDS)
BASE_DIR = Path(__file__).resolve().parent / "wake_samples"
POS_DIR = BASE_DIR / "positive"
NEG_DIR = BASE_DIR / "negative"
POSITIVE_TOTAL = 60
NEGATIVE_TOTAL = 30

POSITIVE_HINTS = [
    ("normal", 'Say "Hey Ellie" normally, relaxed pace.'),
    ("soft", 'Say "Hey Ellie" softly / quiet voice.'),
    ("loud", 'Say "Hey Ellie" loudly, like calling from another room.'),
    ("far", 'Step back / hold mic farther and say "Hey Ellie".'),
    ("fast", 'Say "Hey Ellie" fast.'),
    ("slow", 'Say "Hey Ellie" slowly, stretched out.'),
    ("sleepy", 'Say "Hey Ellie" sleepy / low-energy voice.'),
    ("annoyed", 'Say "Hey Ellie" annoyed / impatient.'),
]

# Similar-sounding words/phrases (NOT the exact wake phrase).
NEGATIVE_SIMILAR = [
    "hey",
    "hello",
    "hey alex",
    "elly",
    "ellie",
    "helly",
    "hey ali",
    "hayley",
    "hey lilly",
    "hey siri",
    "hey google",
    "hey jarvis",
    "hey alexa",
    "okay",
    "hey there",
]
NEGATIVE_SPEECH = [
    "what time is it",
    "open chrome",
    "play some music",
    "I am bored",
    "let's study",
    "tell me a joke",
    "good morning",
    "what's on my screen",
    "stop listening",
    "thank you",
]
NEGATIVE_NOISE = [
    ("silence", "Stay completely silent for 2 seconds."),
    ("fan noise", "Stay silent; let the room/fan noise be recorded."),
    ("background TV", "Stay silent; let background media/TV play."),
    ("typing/click", "Type or click softly, do not speak."),
    ("chair/movement", "Move/shift in your chair, do not speak."),
]


def _negative_items() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for phrase in NEGATIVE_SIMILAR:
        items.append((f'similar: "{phrase}"', f'Say "{phrase}" clearly.'))
    for phrase in NEGATIVE_SPEECH:
        items.append((f'speech: "{phrase}"', f'Say "{phrase}" like a normal request.'))
    for label, hint in NEGATIVE_NOISE:
        items.append((f"noise: {label}", hint))
    return items


def _get_key() -> str:
    """Return one lowercase key; Enter -> '\\r', Ctrl+C -> 'q'."""
    try:
        import msvcrt

        while True:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()
                continue
            if ch == "\x03":
                return "q"
            return ch.lower()
    except ImportError:
        try:
            return (input("> ").strip()[:1] or "\r").lower()
        except (EOFError, KeyboardInterrupt):
            return "q"


def _find_resume_index(folder: Path, prefix: str, total: int) -> int:
    """Return first missing 1-based index, or total+1 when complete."""
    existing = set()
    for path in folder.glob(f"{prefix}_*.wav"):
        match = re.fullmatch(rf"{prefix}_(\d+)\.wav", path.name)
        if match:
            existing.add(int(match.group(1)))
    for idx in range(1, total + 1):
        if idx not in existing:
            return idx
    return total + 1


def _existing_count(folder: Path, prefix: str, total: int) -> int:
    first_missing = _find_resume_index(folder, prefix, total)
    return min(first_missing - 1, total)


def _trim_silence(audio_i16: np.ndarray, sr: int) -> tuple[np.ndarray, float]:
    """Trim leading/trailing quiet frames, keeping 100 ms padding."""
    samples = audio_i16.reshape(-1).astype(np.int16)
    if samples.size == 0:
        return samples, 0.0
    data = samples.astype(np.float32) / 32768.0
    peak = float(np.sqrt(np.mean(data * data) + 1e-12))
    frame = max(1, int(sr * 0.02))  # 20 ms RMS frames
    n = samples.size // frame
    if n <= 0:
        return samples, peak
    frames = data[: n * frame].reshape(n, frame)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    loudest = float(rms.max())
    threshold = max(0.008, loudest * 0.08)
    active = np.flatnonzero(rms >= threshold)
    if active.size == 0:
        # Pure silence/fan-noise negative: keep the full 2s capture.
        return samples, peak
    pad = int(sr * 0.10)
    start = max(0, int(active[0]) * frame - pad)
    end = min(samples.size, (int(active[-1]) + 1) * frame + pad)
    if end - start < int(sr * 0.15):
        mid = (start + end) // 2
        start = max(0, mid - int(sr * 0.15))
        end = min(samples.size, start + int(sr * 0.30))
    return samples[start:end], peak


def _save_wav(path: Path, audio_i16: np.ndarray, sr: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(audio_i16.astype("<i2", copy=False).tobytes())


def _record(sd) -> np.ndarray:
    print("  Recording 2.0s...", flush=True)
    audio = sd.rec(RECORD_SAMPLES, samplerate=SAMPLE_RATE, channels=1, dtype="int16")
    sd.wait()
    return np.asarray(audio, dtype=np.int16).reshape(-1)


def _run_section(
    sd,
    label: str,
    items: list[tuple[str, str]],
    folder: Path,
    prefix: str,
) -> bool:
    """Collect one section. Returns False if user quit."""
    total = len(items)
    folder.mkdir(parents=True, exist_ok=True)
    idx = _find_resume_index(folder, prefix, total)
    existing = _existing_count(folder, prefix, total)
    print(f"\n=== {label} ({existing}/{total} already saved) ===")
    if idx > total:
        print(f"{label}: already complete ({total}/{total}).")
        return True

    while idx <= total:
        hint_key, instruction = items[idx - 1]
        target = folder / f"{prefix}_{idx:03d}.wav"
        done_before = _existing_count(folder, prefix, total)
        print(f"\n[{idx}/{total}] {label} | {hint_key} | saved so far: {done_before}")
        print(f"  {instruction}")

        while True:
            print("  SPACE/ENTER = record | s = skip | q = quit: ", end="", flush=True)
            key = _get_key()
            print()
            if key == "q":
                return False
            if key == "s":
                print(f"  Skipped {target.name}")
                idx += 1
                break
            if key in (" ", "\r", "\n"):
                break
            print("  Press SPACE/ENTER, s, or q.")

        if key == "s":
            continue

        try:
            audio = _record(sd)
        except Exception as exc:
            print(f"  Recording failed: {exc}")
            print("  Press SPACE/ENTER to try again, s to skip, q to quit.")
            continue

        trimmed, rms = _trim_silence(audio, SAMPLE_RATE)
        peak = float(np.max(np.abs(trimmed.astype(np.float32) / 32768.0))) if trimmed.size else 0.0
        _save_wav(target, trimmed, SAMPLE_RATE)
        print(
            f"  Saved {target.name}: {trimmed.size / SAMPLE_RATE:.2f}s, "
            f"peak={peak:.2f}, rms={rms:.3f}"
        )
        if rms < 0.01:
            print("  (very quiet — press r to retry if this was meant to be speech)")

        while True:
            print("  ENTER = next | r = retry this sample | s = skip next | q = quit: ", end="", flush=True)
            key = _get_key()
            print()
            if key == "q":
                return False
            if key == "r":
                try:
                    target.unlink()
                except OSError:
                    pass
                print(f"  Retrying {target.name}...")
                break
            if key == "s":
                idx += 1
                break
            idx += 1
            break
    return True


def main() -> int:
    print("Ellie wake-word sample collector")
    print(f"Output: {BASE_DIR}")
    print(f"Mic sample rate: {SAMPLE_RATE} Hz, duration: {DURATION_SECONDS:.1f}s per sample")
    try:
        import sounddevice as sd
    except Exception as exc:
        print(f"sounddevice is not installed or PortAudio failed: {exc}")
        return 1
    try:
        device = sd.query_devices(kind="input")
        print(f"Input device: {device.get('name', 'default')}")
        print(f"Channels: {device.get('max_input_channels', '?')}")
    except Exception as exc:
        print(f"No input device available: {exc}")
        return 1

    positives: list[tuple[str, str]] = []
    for i in range(1, POSITIVE_TOTAL + 1):
        hint_name, hint_text = POSITIVE_HINTS[(i - 1) % len(POSITIVE_HINTS)]
        positives.append((hint_name, hint_text))
    negatives = _negative_items()
    if len(negatives) != NEGATIVE_TOTAL:
        print(f"Internal error: expected {NEGATIVE_TOTAL} negatives, got {len(negatives)}")
        return 1

    try:
        if not _run_section(sd, "POSITIVE", positives, POS_DIR, "pos"):
            print("\nStopped by user; progress saved.")
            return 0
        if not _run_section(sd, "NEGATIVE", negatives, NEG_DIR, "neg"):
            print("\nStopped by user; progress saved.")
            return 0
    except KeyboardInterrupt:
        print("\nInterrupted; progress saved.")
        return 0

    print("\nDone.")
    print(f"  positives: {_existing_count(POS_DIR, 'pos', POSITIVE_TOTAL)}/{POSITIVE_TOTAL} in {POS_DIR}")
    print(f"  negatives: {_existing_count(NEG_DIR, 'neg', NEGATIVE_TOTAL)}/{NEGATIVE_TOTAL} in {NEG_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
