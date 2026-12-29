"""A/B probe: old XTTS path vs prosody fragment/gap path.

Runs the same three lines through ``TTSPlayer.speak`` (old) and
``ProsodyTTSPlayer.speak`` (new), using the locked H1 voice recipe
(refs 004,010,013,018,022; temperature 0.55; seed 20261227). Playback is
captured offline to WAV files in ``debug/prosody_ab/`` so the first-audio
latency and audible gaps can be compared without needing speakers.
"""

from __future__ import annotations

import logging
import sys
import time
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import prosody
import tts
from prosody import ProsodyTTSPlayer, XTTS_LOCKED_REFS, XTTS_LOCKED_SEED, XTTS_LOCKED_TEMPERATURE
from tts import TTSPlayer

OUT_DIR = ROOT / "debug" / "prosody_ab"
SAMPLE_RATE = 24000
TEST_LINES = [
    "Hey Ayush, listen to me. I'm Ellie, and I'm really glad you're here.",
    "Study for just twenty minutes, and then we can play your game. Pinky promise!",
    "Wait, did that boss fight really take you nine tries? Nine whole tries!",
]

_capture: dict = {}


def _read_pcm(path: Path) -> tuple[bytes, int]:
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if channels != 1 or sampwidth != 2:
        raise RuntimeError(f"unexpected wav format {channels=} {sampwidth=} in {path}")
    return raw, rate


def _fake_play_file(player, path, stop_event, on_start=None):
    """Stand-in for playback: capture PCM, synthesize wall-clock gap, and pace it."""
    raw, rate = _read_pcm(Path(path))
    now = time.perf_counter()
    state = _capture
    if state["last_play_end"] is not None:
        elapsed = now - state["last_play_end"]
        # Old clips carry their silence in trimmed samples; new path sleeps an
        # explicit gap before calling this method. Preserve the wall-clock gap
        # that would be audible between clips.
        if elapsed > 0.01:
            state["chunks"].append(b"\x00\x00" * int(round(elapsed * rate)))
    if state["first_audio"] is None:
        state["first_audio"] = now - state["t0"]
    if on_start is not None:
        on_start()
    state["chunks"].append(raw)
    duration = len(raw) / 2.0 / float(rate)
    deadline = time.perf_counter() + duration
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        if stop_event.wait(remaining):
            return False
    state["last_play_end"] = time.perf_counter()
    return not stop_event.is_set()


def _write_wav(path: Path, chunks: list[bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"".join(chunks))


def _wait_ready(player) -> None:
    player.preload()
    if not player._xtts_ready_event.wait(timeout=float(config.XTTS_READY_TIMEOUT_SECONDS)):
        raise RuntimeError("XTTS worker did not become ready")
    player._ensure_xtts_ready()


def _run_path(label: str, player, *, force_locked_seed: bool) -> dict:
    global _capture
    timings: list[float] = []
    combined: list[bytes] = []
    _wait_ready(player)
    try:
        with patch.object(tts.TTSPlayer, "_play_file", _fake_play_file):
            for index, line in enumerate(TEST_LINES, start=1):
                _capture = {
                    "chunks": [],
                    "first_audio": None,
                    "t0": time.perf_counter(),
                    "last_play_end": None,
                }
                if force_locked_seed:
                    with patch.object(tts, "secrets", prosody._LockedSecrets()):
                        ok = player.speak(line)
                else:
                    ok = player.speak(line)
                if not ok:
                    raise RuntimeError(f"{label} speak failed for line {index}")
                first = _capture["first_audio"]
                if first is None:
                    raise RuntimeError(f"{label} produced no audio for line {index}")
                stats = dict(player.last_stats)
                stats_first = stats.get("first_audio_seconds")
                seeds = [
                    entry.get("seed")
                    for entry in stats.get("sentences", [])
                    if entry.get("engine") == "xtts"
                ]
                timings.append(float(first))
                print(
                    f"{label} line {index}: first_audio={first:.3f}s "
                    f"stats_first_audio={stats_first}s fragments={len(stats.get('sentences', []))} "
                    f"seeds={seeds}",
                    flush=True,
                )
                if seeds and any(seed != XTTS_LOCKED_SEED for seed in seeds):
                    raise RuntimeError(f"{label} line {index} used unexpected seeds: {seeds}")
                combined.append(b"".join(_capture["chunks"]))
                if index < len(TEST_LINES):
                    combined.append(b"\x00\x00" * int(SAMPLE_RATE * 0.25))
    finally:
        player.shutdown()
    out_path = OUT_DIR / f"{label.lower()}.wav"
    _write_wav(out_path, combined)
    print(f"{label} saved: {out_path}", flush=True)
    return {"timings": timings, "path": out_path}


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    if tuple(config.XTTS_REFERENCE_IDS) != XTTS_LOCKED_REFS:
        raise RuntimeError(
            f"refs changed: config={config.XTTS_REFERENCE_IDS!r} locked={XTTS_LOCKED_REFS!r}"
        )
    if float(config.XTTS_TEMPERATURE) != float(XTTS_LOCKED_TEMPERATURE):
        raise RuntimeError(
            f"temperature changed: {config.XTTS_TEMPERATURE!r} != {XTTS_LOCKED_TEMPERATURE!r}"
        )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(
        f"locked H1 voice: refs={list(XTTS_LOCKED_REFS)} "
        f"temperature={XTTS_LOCKED_TEMPERATURE} seed={XTTS_LOCKED_SEED}",
        flush=True,
    )

    old = _run_path("OLD", TTSPlayer(), force_locked_seed=True)
    new = _run_path("NEW", ProsodyTTSPlayer(), force_locked_seed=False)

    print("SUMMARY", flush=True)
    for index, (old_t, new_t) in enumerate(zip(old["timings"], new["timings"]), start=1):
        verdict = "ok" if new_t <= old_t + 0.05 else "REGRESSION"
        print(
            f"  line {index}: old={old_t:.3f}s new={new_t:.3f}s delta={new_t - old_t:+.3f}s {verdict}",
            flush=True,
        )
    print(f"  wavs: {old['path']} | {new['path']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
