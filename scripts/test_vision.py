"""Verify screen vision triggers, JPEG compression, temp cleanup, and Gemini latency."""

from __future__ import annotations

import glob
import io
import os
from pathlib import Path
import sys
import tempfile
import time

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import assistant
from gemini_client import GeminiChat


def main() -> int:
    phrases = [
        "what's on my screen",
        "look at my screen",
        "read this",
        "what do you see",
        "yeh kya hai screen pe",
        "screen pe kya hai",
    ]
    for p in phrases:
        assert assistant.is_screen_vision_query(p), f"Failed trigger: {p!r}"
    assert not assistant.is_screen_vision_query("what time is it")
    print("PASS: All vision trigger phrases matched.")

    t0 = time.monotonic()
    data = assistant.capture_screen_jpeg(max_width=1280, quality=75)
    t1 = time.monotonic()
    img = Image.open(io.BytesIO(data))
    leftovers = glob.glob(os.path.join(tempfile.gettempdir(), "ellie_vision_*.jpg"))
    print(f"PASS: JPEG {img.width}x{img.height}, {len(data) // 1024} KB, capture={(t1 - t0) * 1000:.0f}ms, leftovers={len(leftovers)}")
    assert img.width <= 1280 and not leftovers

    chat = GeminiChat()
    t2 = time.monotonic()
    reply = chat.chat_with_image("What's on my screen right now?", data, mime_type="image/jpeg")
    t3 = time.monotonic()
    print(f"PASS: Gemini vision latency={t3 - t2:.2f}s, total={t3 - t0:.2f}s")
    print(f"Reply: {reply}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
