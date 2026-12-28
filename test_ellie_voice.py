"""Generate two Gemini TTS voice samples in Downloads: ellie_leda.wav & ellie_achernar.wav."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request
import wave

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
if not API_KEY:
    print("ERROR: GEMINI_API_KEY is missing from .env")
    sys.exit(1)

MODEL_ID = "gemini-2.5-flash-preview-tts"
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL_ID}:generateContent"

TEXT = (
    "Hey Ayush, listen to me. I'm Ellie. Study for just twenty minutes, "
    "and then we can play your game. Pinky promise."
)
STYLE = (
    "Soft, cute, young female voice. Gentle smile in voice, warm and affectionate, "
    "slightly slow, natural English. Not loud, not announcer-like, not romantic. "
    "Like a sweet best friend sitting nearby."
)
PROMPT = f"Read the following line in this style: {STYLE}\n\n\"{TEXT}\""

DOWNLOADS = Path.home() / "Downloads"
DOWNLOADS.mkdir(parents=True, exist_ok=True)

VOICES = [
    ("Leda", DOWNLOADS / "ellie_leda.wav"),
    ("Achernar", DOWNLOADS / "ellie_achernar.wav"),
]


def save_pcm_wav(path: Path, pcm_bytes: bytes, sample_rate: int = 24000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)


def main() -> int:
    for voice_name, out_path in VOICES:
        payload = {
            "contents": [{"parts": [{"text": PROMPT}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": voice_name,
                        }
                    }
                },
            },
        }
        req = urllib.request.Request(
            ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": API_KEY,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            print(f"ERROR ({voice_name}, HTTP {exc.code}): {body}")
            return 1
        except Exception as exc:
            print(f"ERROR ({voice_name}): {exc}")
            return 1

        audio_b64 = None
        for cand in data.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData")
                if inline and inline.get("data"):
                    audio_b64 = inline["data"]
                    break
            if audio_b64:
                break

        if not audio_b64:
            print(f"ERROR ({voice_name}): No audio data returned.")
            return 1

        save_pcm_wav(out_path, base64.b64decode(audio_b64), sample_rate=24000)
        size_kb = out_path.stat().st_size / 1024
        print(f"SAVED: {out_path} ({size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
