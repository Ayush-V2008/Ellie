"""Generate 3 cheerful English voice_test_*.wav samples without changing Ellie's live voice."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import wave

import av
import edge_tts

TEXT = "Hey Ayush! It's Ellie. I can see your screen now, so no hiding your messy desktop from me!"
RATE = "+0%"
PITCH = "+2Hz"

CANDIDATES = [
    ("voice_test_1.wav", "en-US-AriaNeural"),
    ("voice_test_2.wav", "en-US-JennyNeural"),
    ("voice_test_3.wav", "en-US-AnaNeural"),
]

ROOT = Path(__file__).resolve().parent.parent


def mp3_to_wav(mp3_path: Path, wav_path: Path) -> None:
    container = av.open(str(mp3_path))
    stream = container.streams.audio[0]
    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=24000)
    frames_bytes = bytearray()
    for frame in container.decode(stream):
        for resampled in resampler.resample(frame):
            frames_bytes.extend(resampled.to_ndarray().tobytes())
    container.close()
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(bytes(frames_bytes))


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for filename, voice in CANDIDATES:
            mp3_path = tmp_dir / f"{filename}.mp3"
            wav_path = ROOT / filename
            comm = edge_tts.Communicate(TEXT, voice=voice, rate=RATE, pitch=PITCH)
            await comm.save(str(mp3_path))
            mp3_to_wav(mp3_path, wav_path)
            print(f"{filename} = {voice}")


if __name__ == "__main__":
    asyncio.run(main())
