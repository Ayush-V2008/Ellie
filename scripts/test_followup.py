"""Automated tests for Ellie's 30-second follow-up listening window."""

from __future__ import annotations

import logging
from pathlib import Path
import sys
import time
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from assistant import is_dismiss_phrase
from audio import AudioListener

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> int:
    # 1) Config untouched for wake word + new FOLLOWUP_SECONDS=30
    assert config.WAKE_THRESHOLD == 0.85
    assert config.WAKE_WORD_CONSECUTIVE_FRAMES == 2
    assert config.WAKE_POST_TTS_COOLDOWN_SECONDS == 1.5
    assert config.WAKE_CANCEL_COOLDOWN_SECONDS == 3.0
    assert config.FOLLOWUP_SECONDS == 30.0
    print("PASS: Config verified (FOLLOWUP_SECONDS=30.0, wake settings untouched).")

    # 2) Dismiss phrase matching
    should_dismiss = [
        "stop",
        "Stop.",
        "that's all",
        "Thanks, that's all!",
        "go to sleep",
        "Okay Ellie, go to sleep",
        "bye ellie",
        "Bye, Ellie!",
    ]
    should_not_dismiss = [
        "what time is it",
        "stop the music",
        "tell me a joke about sleep",
        "what about tomorrow",
    ]
    for phrase in should_dismiss:
        assert is_dismiss_phrase(phrase), f"Expected dismiss: {phrase!r}"
    for phrase in should_not_dismiss:
        assert not is_dismiss_phrase(phrase), f"Did not expect dismiss: {phrase!r}"
    print("PASS: Dismiss phrase matching verified.")

    # 3) Follow-up timeout (returns cleanly without wake cooldown)
    cancels: list[tuple[int, str]] = []
    utterances: list[tuple[int, np.ndarray]] = []
    fu_speech: list[int] = []

    listener = AudioListener(
        on_wake=lambda s: 1,
        on_utterance=lambda g, a: utterances.append((g, a)),
        on_cancel=lambda g, r: cancels.append((g, r)),
        on_error=lambda m: None,
        on_followup_speech=lambda g: fu_speech.append(g),
    )

    orig_guard = config.FOLLOWUP_ECHO_GUARD_SECONDS
    config.FOLLOWUP_ECHO_GUARD_SECONDS = 0.05
    try:
        listener._begin_followup(generation=7, duration_seconds=0.3)
        silent = np.zeros(config.FRAME_SAMPLES, dtype=np.int16)
        listener._handle_record_frame(silent)
        assert not cancels and not fu_speech
        time.sleep(0.35)
        listener._handle_record_frame(silent)
        assert cancels == [(7, "followup_timeout")], f"Unexpected cancels: {cancels}"
        assert not listener._is_wake_muted(), "followup_timeout should not trigger wake cooldown"
        print("PASS: Follow-up silence timeout returns to wake mode cleanly (no wake cooldown).")

        # 4) Follow-up speech detection without wake word -> utterance recorded
        cancels.clear()
        utterances.clear()
        fu_speech.clear()
        listener._begin_followup(generation=8, duration_seconds=2.0)
        time.sleep(0.08)  # past echo guard
        loud = (np.ones(config.FRAME_SAMPLES, dtype=np.float32) * 0.15 * 32767).astype(np.int16)
        listener._handle_record_frame(loud)
        assert fu_speech == [8], f"Expected on_followup_speech(8), got {fu_speech}"
        for _ in range(5):
            listener._handle_record_frame(loud)
        # Send enough silence frames to complete utterance
        silence_frames = int(config.SILENCE_DURATION_SECONDS * config.SAMPLE_RATE // config.FRAME_SAMPLES) + 2
        for _ in range(silence_frames):
            listener._handle_record_frame(silent)
        assert len(utterances) == 1 and utterances[0][0] == 8, f"Expected 1 utterance for gen 8, got {utterances}"
        print("PASS: Follow-up speech captured without wake word and dispatched as utterance.")
    finally:
        config.FOLLOWUP_ECHO_GUARD_SECONDS = orig_guard

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
