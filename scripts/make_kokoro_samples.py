"""Download kokoro-onnx model (once) and generate kokoro_1/2/3.wav samples."""

from __future__ import annotations

import time
import urllib.request
from pathlib import Path

import soundfile as sf
from kokoro_onnx import Kokoro

ROOT = Path(__file__).resolve().parent.parent
MODEL_DIR = ROOT / "models" / "kokoro"
MODEL_DIR.mkdir(parents=True, exist_ok=True)

MODEL_FILE = MODEL_DIR / "kokoro-v1.0.onnx"
VOICES_FILE = MODEL_DIR / "voices-v1.0.bin"

BASE_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
TEXT = "Hey Ayush! It's Ellie. I can see your screen now, so no hiding your messy desktop from me!"
CANDIDATES = [
    ("kokoro_1.wav", "af_heart"),
    ("kokoro_2.wav", "af_bella"),
    ("kokoro_3.wav", "af_sky"),
]


def download(url: str, dest: Path) -> None:
    if dest.is_file() and dest.stat().st_size > 1000:
        print(f"Using cached {dest.name} ({dest.stat().st_size / 1e6:.1f} MB)")
        return
    print(f"Downloading {dest.name}...")
    t0 = time.monotonic()
    urllib.request.urlretrieve(url, str(dest))
    print(f"Downloaded {dest.name} ({dest.stat().st_size / 1e6:.1f} MB in {time.monotonic() - t0:.1f}s)")


def main() -> None:
    download(f"{BASE_URL}/kokoro-v1.0.onnx", MODEL_FILE)
    download(f"{BASE_URL}/voices-v1.0.bin", VOICES_FILE)

    total_mb = (MODEL_FILE.stat().st_size + VOICES_FILE.stat().st_size) / 1e6
    print(f"Total Kokoro model size: {total_mb:.1f} MB")

    t0 = time.monotonic()
    kokoro = Kokoro(str(MODEL_FILE), str(VOICES_FILE))
    print(f"Model load time: {time.monotonic() - t0:.2f}s")

    for filename, voice in CANDIDATES:
        ts = time.monotonic()
        samples, sr = kokoro.create(TEXT, voice=voice, speed=1.0, lang="en-us")
        out = ROOT / filename
        sf.write(str(out), samples, sr)
        print(f"{filename} = {voice} ({time.monotonic() - ts:.2f}s)")


if __name__ == "__main__":
    main()
