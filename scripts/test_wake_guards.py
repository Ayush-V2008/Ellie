"""Unit test for Ellie's wake-word false-trigger fixes."""

from __future__ import annotations

import logging
from pathlib import Path
import sys
import time
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from wake_word import WakeWordDetector
from audio import AudioListener

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class _FakeModel:
    def __init__(self, scores: list[float]) -> None:
        self._scores = list(scores)
        self._idx = 0

    def predict(self, _samples):
        val = self._scores[self._idx]
        self._idx += 1
        return {"hey_ellie": val}

    def reset(self):
        pass


def main() -> int:
    # 1) Config values
    assert config.WAKE_THRESHOLD == 0.85, f"Expected 0.85, got {config.WAKE_THRESHOLD}"
    assert config.WAKE_WORD_THRESHOLD == 0.85
    assert config.WAKE_WORD_CONSECUTIVE_FRAMES == 2, f"Expected 2, got {config.WAKE_WORD_CONSECUTIVE_FRAMES}"
    assert config.WAKE_WORD_LOG_THRESHOLD == 0.60
    assert config.WAKE_POST_TTS_COOLDOWN_SECONDS == 1.5
    assert config.WAKE_CANCEL_COOLDOWN_SECONDS == 3.0
    print("PASS: Config defaults verified (threshold=0.85, frames=2, log=0.60, tts_cd=1.5s, cancel_cd=3.0s).")

    # 2) WakeWordDetector scoring & consecutive-frame logic
    det = WakeWordDetector()
    det._model = _FakeModel([
        0.742, 0.742,   # old false wake - must NOT trigger, must log
        0.930, 0.500,   # single spike - must NOT trigger
        0.929, 0.929,   # real 2-frame wake - MUST trigger
    ])
    det._score_key = "hey_ellie"
    frame = np.zeros(config.FRAME_SAMPLES, dtype=np.int16)

    results = [det.process(frame) for _ in range(6)]
    assert results == [False, False, False, False, False, True], f"Unexpected results: {results}"
    print("PASS: False wake (0.742x2) & single spike (0.930) blocked; real wake (0.929x2) triggered.")

    # 3) AudioListener speaking mute + post-TTS cooldown
    listener = AudioListener(lambda s: 1, lambda g, a: None, lambda g, r: None, lambda m: None)
    assert not listener._is_wake_muted()
    listener.set_speaking_muted(True)
    assert listener._is_wake_muted()
    listener.set_speaking_muted(False, cooldown_seconds=0.3)
    assert listener._is_wake_muted()
    time.sleep(0.35)
    assert not listener._is_wake_muted()
    print("PASS: Speaking mute + post-TTS cooldown verified.")

    # 4) Cancel/no-speech cooldown
    listener._generation = 1
    orig_cd = config.WAKE_CANCEL_COOLDOWN_SECONDS
    config.WAKE_CANCEL_COOLDOWN_SECONDS = 0.25
    try:
        listener._cancel_recording("no speech")
        assert listener._is_wake_muted()
        time.sleep(0.30)
        assert not listener._is_wake_muted()
    finally:
        config.WAKE_CANCEL_COOLDOWN_SECONDS = orig_cd
    print("PASS: Cancel/no-speech cooldown verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
