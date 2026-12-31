"""Prosody pass for Ellie's XTTS voice.

This module keeps the locked H1 voice recipe untouched (references
004,010,013,018,022; temperature 0.55; seed 20261227) and adds a thin
preprocessing/playback layer around ``tts.TTSPlayer``:

* reply text is split into short spoken fragments (at most ~8 words) at commas,
  clause punctuation and conjunctions, while preserving sentence order;
* fragment boundaries get a short, explicit silence gap in the playback loop
  (120-200 ms), with slightly longer gaps after questions/exclamations;
* sentence-by-sentence prefetch/streaming in ``TTSPlayer.speak`` is preserved.

The existing ``tts.py`` file is intentionally left untouched; the new behavior
lives in ``ProsodyTTSPlayer`` which ``assistant.py`` uses for XTTS playback.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import re
import threading
from pathlib import Path
from typing import Callable, Iterator

import tts
from tts import TTSPlayer

# Locked H1 recipe. Do not change these values.
XTTS_LOCKED_REFS = ("004", "010", "013", "018", "022")
XTTS_LOCKED_TEMPERATURE = 0.55
XTTS_LOCKED_SEED = 20261227

MAX_FRAGMENT_WORDS = 8
FRAGMENT_GAP_MS = 150
SENTENCE_GAP_MS = 200
QUESTION_EXCLAMATION_GAP_MS = 240

_ORIGINAL_SPLIT_SENTENCES = tts.split_sentences
_ORIGINAL_TRIM_WAV_SILENCE = tts.trim_wav_silence

_CONJUNCTIONS = frozenset(
    {
        "and",
        "but",
        "or",
        "so",
        "because",
        "although",
        "though",
        "while",
        "whereas",
        "yet",
        "nor",
        "since",
        "unless",
        "until",
        "when",
        "whenever",
        "if",
    }
)
_CLOSERS = "\"')]}»”’"
_OPENERS = "\"'([{«“‘"
_WORD_RE = re.compile(r"^[\"'(\[{«“‘]*([A-Za-z']+)[,;:!?.!?\"')\]}»”’]*$")


@dataclass(frozen=True)
class TextFragment:
    """One spoken fragment and the pause that follows it in playback."""

    text: str
    gap_ms_after: int
    sentence_index: int


def _word_key(token: str) -> str | None:
    match = _WORD_RE.match(token)
    if not match:
        return None
    return match.group(1).casefold()


def _is_conjunction(token: str) -> bool:
    key = _word_key(token)
    return key in _CONJUNCTIONS if key else False


def _ends_clause_punctuation(token: str) -> bool:
    stripped = token.rstrip(_CLOSERS)
    return bool(stripped) and stripped[-1] in ",;:—–"


def _strip_terminal_punctuation(text: str) -> str:
    return text.rstrip().rstrip(_CLOSERS).rstrip()


def gap_ms_after(text: str, *, sentence_end: bool = False) -> int:
    """Return the pause (in ms) that should follow ``text``."""
    tail = _strip_terminal_punctuation(text)
    if tail.endswith(("?", "!")):
        return QUESTION_EXCLAMATION_GAP_MS
    if sentence_end or tail.endswith("."):
        return SENTENCE_GAP_MS
    return FRAGMENT_GAP_MS


def _split_long_chunk(chunk: list[str], limit: int) -> list[list[str]]:
    if len(chunk) <= limit:
        return [chunk]
    return [chunk[i : i + limit] for i in range(0, len(chunk), limit)]


def _split_sentence(sentence: str) -> list[str]:
    tokens = sentence.split()
    if not tokens:
        return []
    chunks: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if current and _is_conjunction(token):
            chunks.append(current)
            current = []
        current.append(token)
        if _ends_clause_punctuation(token):
            chunks.append(current)
            current = []
    if current:
        chunks.append(current)

    pieces: list[str] = []
    for chunk in chunks:
        for part in _split_long_chunk(chunk, MAX_FRAGMENT_WORDS):
            text = " ".join(part).strip()
            if text:
                pieces.append(text)
    return pieces


def split_fragments(text: str) -> list[TextFragment]:
    """Split reply text into short, ordered TTS fragments with pause hints."""
    clean = " ".join((text or "").split()).strip()
    if not clean:
        return []
    fragments: list[TextFragment] = []
    sentences = _ORIGINAL_SPLIT_SENTENCES(clean)
    for sentence_index, sentence in enumerate(sentences):
        pieces = _split_sentence(sentence)
        for piece_index, piece in enumerate(pieces):
            sentence_end = piece_index == len(pieces) - 1
            gap = gap_ms_after(piece, sentence_end=sentence_end)
            fragments.append(
                TextFragment(text=piece, gap_ms_after=gap, sentence_index=sentence_index)
            )
    if fragments:
        last = fragments[-1]
        fragments[-1] = TextFragment(
            text=last.text, gap_ms_after=0, sentence_index=last.sentence_index
        )
    return fragments


def split_fragment_texts(text: str) -> list[str]:
    """Compatibility splitter used by ``TTSPlayer.speak`` during prosody runs."""
    return [fragment.text for fragment in split_fragments(text)]


class _LockedSecrets:
    """Deterministic ``secrets`` proxy so every XTTS fragment uses the locked seed."""

    def randbelow(self, n: int) -> int:
        if n <= 0:
            raise ValueError("n must be positive")
        return (XTTS_LOCKED_SEED - 1) % int(n)


def _trim_wav_silence_no_pad(path: Path, pad_ms: int = 0, threshold_ratio=None) -> dict:
    kwargs = {}
    if threshold_ratio is not None:
        kwargs["threshold_ratio"] = threshold_ratio
    return _ORIGINAL_TRIM_WAV_SILENCE(path, pad_ms=0, **kwargs)


_PROSODY_PATCH_LOCK = threading.Lock()


@contextmanager
def _patched_tts_for_prosody(player: "ProsodyTTSPlayer") -> Iterator[None]:
    """Temporarily route TTSPlayer's splitter/trimming/seed through prosody."""
    with _PROSODY_PATCH_LOCK:
        old_split = tts.split_sentences
        old_trim = tts.trim_wav_silence
        old_secrets = tts.secrets

        def _split_for_player(text: str) -> list[str]:
            fragments = split_fragments(text)
            with player._prosody_state_lock():
                player._prosody_gaps = [f.gap_ms_after for f in fragments]
                player._prosody_gap_cursor = 0
                player._prosody_gap_by_path = {}
                player._prosody_pending_gap_ms = 0
            return [fragment.text for fragment in fragments]

        player._prosody_gap_active = True
        tts.split_sentences = _split_for_player
        tts.trim_wav_silence = _trim_wav_silence_no_pad
        tts.secrets = _LockedSecrets()  # type: ignore[assignment]
        try:
            yield
        finally:
            tts.split_sentences = old_split
            tts.trim_wav_silence = old_trim
            tts.secrets = old_secrets
            player._prosody_gap_active = False
            with player._prosody_state_lock():
                player._prosody_gaps = []
                player._prosody_gap_cursor = 0
                player._prosody_gap_by_path = {}
                player._prosody_pending_gap_ms = 0


class ProsodyTTSPlayer(TTSPlayer):
    """TTSPlayer with XTTS fragment splitting and explicit playback gaps."""

    def _prosody_state_lock(self) -> threading.Lock:
        lock = getattr(self, "_prosody_gap_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._prosody_gap_lock = lock
        return lock

    def _uses_prosody(self) -> bool:
        should_use_xtts = getattr(self, "_should_use_xtts", None)
        if callable(should_use_xtts):
            return bool(should_use_xtts())
        if not getattr(self, "_xtts_enabled", False):
            return False
        selector = getattr(self, "_xtts_selected", None)
        if callable(selector):
            try:
                return bool(selector())
            except Exception:  # noqa: BLE001
                return False
        return True

    def speak(
        self,
        text: str,
        expected_epoch: int | None = None,
        voice: str | None = None,
    ) -> bool:
        if not self._uses_prosody():
            return super().speak(text, expected_epoch=expected_epoch, voice=voice)
        with _patched_tts_for_prosody(self):
            return super().speak(text, expected_epoch=expected_epoch, voice=voice)

    def _xtts_synth(self, worker, sentence: str, out_path: Path, seed: int) -> dict:
        if getattr(self, "_prosody_gap_active", False):
            with self._prosody_state_lock():
                gaps = getattr(self, "_prosody_gaps", [])
                cursor = int(getattr(self, "_prosody_gap_cursor", 0) or 0)
                if cursor < len(gaps):
                    gap = int(gaps[cursor])
                else:
                    gap = gap_ms_after(sentence, sentence_end=True)
                self._prosody_gap_cursor = cursor + 1
                self._prosody_gap_by_path[Path(out_path)] = gap
        return super()._xtts_synth(worker, sentence, out_path, seed)

    def _play_file(
        self,
        path: Path,
        stop_event: threading.Event,
        on_start: Callable[[], None] | None = None,
    ) -> bool:
        if not getattr(self, "_prosody_gap_active", False):
            return super()._play_file(path, stop_event, on_start)
        pending = int(getattr(self, "_prosody_pending_gap_ms", 0) or 0)
        if pending > 0:
            if stop_event.wait(pending / 1000.0):
                return False
            self._prosody_pending_gap_ms = 0
        ok = super()._play_file(path, stop_event, on_start)
        if ok and not stop_event.is_set():
            with self._prosody_state_lock():
                gap_after = int(
                    getattr(self, "_prosody_gap_by_path", {}).pop(Path(path), 0) or 0
                )
            self._prosody_pending_gap_ms = gap_after
        return ok
