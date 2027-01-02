"""Smoke test: select the native Ellie voice through TTSPlayer and speak one line.

Run with the project venv:
    .venv\\Scripts\\python.exe scripts\\smoke_ellie_voice.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from tts import TTSPlayer  # noqa: E402

LINE = "Hey, it's good to hear your voice."


def main() -> int:
    print("config python:", config.ELLIE_VOICE_PYTHON)
    print(
        "assets:",
        {
            "sovits": config.ELLIE_VOICE_SOVITS_CKPT.is_file(),
            "gpt": config.ELLIE_VOICE_GPT_CKPT.is_file(),
            "ref": config.ELLIE_VOICE_REF_AUDIO.is_file(),
        },
    )
    player = TTSPlayer()
    print("gpu_before_mib:", round(player.get_vram_mib(), 1))
    events: list[str] = []
    player.set_error_listener(events.append)
    try:
        started = time.perf_counter()
        # This is exactly what a successful explicit switch does: select the
        # native engine and lock it until the next explicit switch or restart.
        player.set_voice_mode("ellie_voice", locked=True)
        ready = player.load_ellie_voice_and_wait(
            timeout=float(config.ELLIE_VOICE_READY_TIMEOUT_SECONDS)
        )
        load_wall = time.perf_counter() - started
        print(
            json.dumps(
                {
                    "event": "load",
                    "ready": ready,
                    "wall_seconds": round(load_wall, 3),
                    "state": player.ellie_voice_state,
                    "error": player.ellie_voice_error,
                    "info": player.ellie_voice_info,
                },
                indent=2,
                default=str,
            )
        )
        if not ready:
            print("SMOKE_FAIL: native voice did not load")
            return 1

        speak_started = time.perf_counter()
        completed = player.speak(LINE)
        speak_wall = time.perf_counter() - speak_started
        stats = dict(player.last_stats)
        print(
            json.dumps(
                {
                    "event": "speak",
                    "line": LINE,
                    "completed": completed,
                    "wall_seconds": round(speak_wall, 3),
                    "stats": stats,
                    "error_events": events,
                    "vram_after_mib": round(player.get_vram_mib(), 1),
                },
                indent=2,
                default=str,
            )
        )
        played = (
            completed
            and stats.get("engine") == "ellie_voice"
            and stats.get("first_audio_seconds") is not None
            and bool(stats.get("sentences"))
        )
        print("SMOKE_PLAYED:", played)
        return 0 if played else 1
    finally:
        player.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
