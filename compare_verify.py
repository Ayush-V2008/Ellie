"""Offline comparison: Whisper vs SenseVoice on debug_verify/*.wav clips.

Run:
    .venv\\Scripts\\python.exe compare_verify.py

Prints a table with file, whisper_text, sensevoice_text. Does not change the
live Ellie verify path.
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path
from typing import Iterable

import numpy as np

import config
from sense_voice import SenseVoiceSTT
from speech_to_text import WhisperSpeechToText

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DIR = Path(getattr(config, "DEBUG_VERIFY_DIR", BASE_DIR / "debug_verify"))


def _load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        if wf.getsampwidth() != 2:
            raise ValueError(f"{path.name}: expected 16-bit PCM, got {wf.getsampwidth() * 8}-bit")
        channels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
        rate = wf.getframerate()
    data = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    if rate != int(config.SAMPLE_RATE):
        # Linear resample to Ellie's 16 kHz rate.
        target = int(round(data.size * config.SAMPLE_RATE / rate))
        if target > 0:
            data = np.interp(
                np.linspace(0, data.size - 1, target), np.arange(data.size), data
            ).astype(np.float32)
    return data


def _whisper_verify_text(stt: WhisperSpeechToText, audio: np.ndarray) -> str:
    result = stt.transcribe(
        audio,
        language=str(getattr(config, "WAKE_VERIFY_LANGUAGE", "en")),
        prompt=str(getattr(config, "WAKE_VERIFY_INITIAL_PROMPT", "Hey Ellie")),
        no_speech_threshold=float(getattr(config, "WAKE_VERIFY_NO_SPEECH_THRESHOLD", 0.3)),
    )
    return " ".join((result.text or "").split()).strip()


def _format_table(rows: list[tuple[str, str, str]]) -> str:
    headers = ("file", "whisper_text", "sensevoice_text")
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) if rows else len(headers[i])
        for i in range(3)
    ]
    lines = [" | ".join(headers[i].ljust(widths[i]) for i in range(3))]
    lines.append("-+-".join("-" * widths[i] for i in range(3)))
    for row in rows:
        lines.append(" | ".join(row[i].ljust(widths[i]) for i in range(3)))
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        clips: list[Path] = []
        for raw in args:
            p = Path(raw)
            if p.is_dir():
                clips.extend(p.glob("*.wav"))
            else:
                clips.append(p)
        clips.sort(key=lambda p: p.name)
    else:
        clips = sorted(DEFAULT_DIR.glob("*.wav")) if DEFAULT_DIR.exists() else []
    directory = Path(args[0]) if args else DEFAULT_DIR
    print(f"Directory: {directory}")
    if not clips:
        print("(no .wav clips found)")
        print(_format_table([]))
        return 0

    # Instantiate Whisper explicitly: SpeechToText() follows STT_BACKEND and
    # would silently run TinyASR (mislabeled as Whisper) when .env selects it.
    whisper = WhisperSpeechToText()
    try:
        whisper.load()
    except Exception as exc:
        print(f"Whisper load error: {type(exc).__name__}: {exc}")
    sense = SenseVoiceSTT()
    sense_ok = True
    try:
        sense.load()
    except Exception as exc:
        sense_ok = False
        print(f"SenseVoice load error: {type(exc).__name__}: {exc}")

    rows: list[tuple[str, str, str]] = []
    for path in clips:
        try:
            audio = _load_wav(path)
        except Exception as exc:
            rows.append((path.name, f"<load error: {exc}>", ""))
            continue
        try:
            whisper_text = _whisper_verify_text(whisper, audio)
        except Exception as exc:
            whisper_text = f"<error: {type(exc).__name__}: {exc}>"
        if sense_ok:
            try:
                sv_text = sense.transcribe(audio)
            except Exception as exc:
                sv_text = f"<error: {type(exc).__name__}: {exc}>"
        else:
            sv_text = "<SenseVoice unavailable>"
        rows.append((path.name, whisper_text, sv_text))

    print(_format_table(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
