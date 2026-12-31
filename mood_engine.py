"""Persistent, gradual mood state for Ellie.

Reuses the existing ``mood_art`` classifiers for art-praise detection and for
the legacy ASCII portrait mood names, but keeps its own numeric state in the
existing runtime state folder (``data/mood_state.json``). No LLM involved.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

import config
import mood_art

log = logging.getLogger(__name__)

VALUES = ("valence", "energy", "loneliness", "boredom", "affection")
NEUTRAL = {
    "valence": 0.55,
    "energy": 0.55,
    "loneliness": 0.25,
    "boredom": 0.30,
    "affection": 0.50,
}
LABELS = (
    "happy",
    "sad",
    "lonely",
    "bored",
    "excited",
    "sleepy",
    "proud",
    "mischievous",
)
# Map the richer mood labels onto the legacy portrait labels in mood_art.
LEGACY_MOOD = {
    "happy": "playful",
    "excited": "playful",
    "mischievous": "playful",
    "bored": "playful",
    "proud": "proud",
    "sad": "caring",
    "lonely": "caring",
    "sleepy": "sleepy",
}
STATE_PATH = Path(config.BASE_DIR) / "data" / "mood_state.json"

_DECAY_PER_HOUR = {
    "valence": 0.09,
    "energy": 0.10,
    "loneliness": 0.10,
    "boredom": 0.14,
    "affection": 0.07,
}
SILENCE_GRACE_SECONDS = 30 * 60
LABEL_DWELL_SECONDS = 20.0
PROUD_WINDOW_SECONDS = 75.0

_SAD_TIRED_RE = re.compile(
    r"\b(?:sad|down|depressed|stressed|overwhelmed|anxious|lonely|tired|"
    r"exhausted|sleepy|worn out|rough day|bad day|heartbroken|crying|upset|"
    r"burnt out|burned out|can'?t sleep)\b",
    __import__("re").IGNORECASE,
)
_CARE_WORD_RE = re.compile(
    r"\b(?:thanks|thank you|thx|appreciate|love (?:it|you|this|that|the art)|"
    r"you'?re (?:the best|amazing|awesome|cute|sweet|great)|good (?:job|girl|work)|"
    r"well done|awesome|amazing|beautiful|cute|nice|great|wonderful|perfect|"
    r"pretty|gorgeous|lovely)\b",
    __import__("re").IGNORECASE,
)

_FEELING_BASE = {
    "happy": "I'm feeling happy and light",
    "sad": "I'm feeling a little sad and quiet",
    "lonely": "I'm feeling a bit lonely",
    "bored": "I'm feeling bored and restless",
    "excited": "I'm feeling excited and full of energy",
    "sleepy": "I'm feeling sleepy and winding down",
    "proud": "I'm feeling proud of myself",
    "mischievous": "I'm feeling mischievous and a little playful",
}


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _to_epoch(value: float | datetime | None, fallback: float) -> float:
    if value is None:
        return fallback
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value)


def _energy_target(hour: int) -> float:
    if 5 <= hour < 11:
        return 0.85
    if 11 <= hour < 17:
        return 0.68
    if 17 <= hour < 22:
        return 0.52
    return 0.22


def user_seems_sad_or_tired(texts: Iterable[str] | str | None) -> bool:
    """Cheap local check over the recent user lines; no LLM or sentiment model."""
    if texts is None:
        return False
    if isinstance(texts, str):
        texts = [texts]
    return any(_SAD_TIRED_RE.search(text or "") for text in texts)


class MoodEngine:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else STATE_PATH
        self._lock = threading.RLock()
        self._updated_at = time.time()
        self._last_interaction = self._updated_at
        self._last_art_at = 0.0
        self._label = "happy"
        self._label_since = self._updated_at
        self._last_scene: str | None = None
        self.values = dict(NEUTRAL)
        self._load()
        with self._lock:
            self._advance(time.time())

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001 - corrupt state -> neutral
            log.warning("MOOD_STATE read failed; using neutral mood: %s", exc)
            return
        if not isinstance(data, dict):
            return
        raw_values = data.get("values")
        if not isinstance(raw_values, dict):
            return
        for key in VALUES:
            try:
                self.values[key] = _clamp(float(raw_values.get(key, NEUTRAL[key])))
            except (TypeError, ValueError):
                self.values[key] = NEUTRAL[key]
        for attr, key in (
            ("_updated_at", "updated_at"),
            ("_last_interaction", "last_interaction_at"),
            ("_label_since", "label_since"),
        ):
            try:
                setattr(self, attr, float(data.get(key, getattr(self, attr))))
            except (TypeError, ValueError):
                pass
        try:
            self._last_art_at = float(data.get("last_art_at", 0.0))
        except (TypeError, ValueError):
            self._last_art_at = 0.0
        label = str(data.get("label") or "")
        if label in LABELS:
            self._label = label
        last_scene = data.get("last_scene")
        self._last_scene = str(last_scene) if last_scene else None

    def save(self) -> None:
        with self._lock:
            payload = {
                "values": {key: round(self.values[key], 4) for key in VALUES},
                "updated_at": self._updated_at,
                "last_interaction_at": self._last_interaction,
                "last_art_at": self._last_art_at,
                "label": self._label,
                "label_since": self._label_since,
                "last_scene": self._last_scene,
            }
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, self.path)
            except Exception as exc:  # noqa: BLE001 - never interrupt chat
                log.warning("MOOD_STATE write failed path=%s error=%s", self.path, exc)

    # ------------------------------------------------------------------ time
    def _advance(self, now: float) -> None:
        with self._lock:
            dt = max(0.0, now - self._updated_at)
            if dt <= 0:
                return
            hours = dt / 3600.0
            values = self.values
            for key, rate in _DECAY_PER_HOUR.items():
                values[key] += (NEUTRAL[key] - values[key]) * min(1.0, rate * hours)
            hour = datetime.fromtimestamp(now).hour
            target = _energy_target(hour)
            values["energy"] += (target - values["energy"]) * min(1.0, 0.5 * hours)
            if now - self._last_interaction > SILENCE_GRACE_SECONDS:
                values["loneliness"] = min(0.95, values["loneliness"] + 0.12 * hours)
                values["valence"] = max(0.15, values["valence"] - 0.04 * hours)
                values["boredom"] = min(0.95, values["boredom"] + 0.09 * hours)
            for key in VALUES:
                values[key] = _clamp(values[key])
            self._updated_at = now

    def _label_candidate(self, now: float) -> str:
        v = self.values
        if now - self._last_art_at < PROUD_WINDOW_SECONDS and v["valence"] >= 0.5:
            return "proud"
        if v["valence"] < 0.36 and v["loneliness"] > 0.45:
            return "lonely"
        if v["valence"] < 0.40:
            return "sad"
        if v["energy"] < 0.34 and v["valence"] < 0.72:
            return "sleepy"
        if v["boredom"] > 0.62:
            return "bored"
        if v["energy"] > 0.70 and v["valence"] > 0.62:
            return "excited"
        if v["valence"] > 0.72 and v["energy"] > 0.58:
            return "mischievous"
        if v["valence"] >= 0.52:
            return "happy"
        if v["loneliness"] > 0.50:
            return "lonely"
        return "bored"

    def mood_label(self, now: float | datetime | None = None) -> str:
        with self._lock:
            ts = _to_epoch(now, time.time())
            self._advance(ts)
            candidate = self._label_candidate(ts)
            if candidate != self._label:
                strong = candidate in ("proud", "lonely", "excited")
                if strong or ts - self._label_since >= LABEL_DWELL_SECONDS:
                    self._label = candidate
                    self._label_since = ts
            return self._label

    @property
    def legacy_mood(self) -> str:
        return LEGACY_MOOD.get(self.mood_label(), "playful")

    @property
    def last_scene(self) -> str | None:
        return self._last_scene

    def note_scene(self, name: str) -> None:
        with self._lock:
            self._last_scene = str(name)
            self.save()

    # ---------------------------------------------------------------- events
    def on_user_message(
        self, text: str, *, now: float | datetime | None = None
    ) -> str:
        with self._lock:
            ts = _to_epoch(now, time.time())
            self._advance(ts)
            v = self.values
            v["loneliness"] = _clamp(v["loneliness"] - 0.10)
            v["valence"] = _clamp(v["valence"] + 0.03)
            v["boredom"] = _clamp(v["boredom"] - 0.05)
            v["energy"] = _clamp(v["energy"] + 0.02)
            if mood_art.is_praise_for_art(text) or _CARE_WORD_RE.search(text or ""):
                v["valence"] = _clamp(v["valence"] + 0.06)
                v["affection"] = _clamp(v["affection"] + 0.10)
            self._last_interaction = ts
            label = self.mood_label(ts)
            self.save()
            return label

    def on_art_created(self, *, now: float | datetime | None = None) -> str:
        with self._lock:
            ts = _to_epoch(now, time.time())
            self._advance(ts)
            v = self.values
            v["valence"] = _clamp(v["valence"] + 0.05)
            v["energy"] = _clamp(v["energy"] + 0.02)
            v["affection"] = _clamp(v["affection"] + 0.02)
            self._last_art_at = ts
            label = self.mood_label(ts)
            self.save()
            return label

    def on_art_praised(self, *, now: float | datetime | None = None) -> str:
        with self._lock:
            ts = _to_epoch(now, time.time())
            self._advance(ts)
            v = self.values
            v["valence"] = _clamp(v["valence"] + 0.05)
            v["affection"] = _clamp(v["affection"] + 0.08)
            v["energy"] = _clamp(v["energy"] + 0.03)
            self._last_art_at = ts
            self._last_interaction = ts
            label = self.mood_label(ts)
            self.save()
            return label

    # --------------------------------------------------------------- reports
    def snapshot(self, now: float | datetime | None = None, *, save: bool = False) -> dict:
        with self._lock:
            ts = _to_epoch(now, time.time())
            self._advance(ts)
            label = self.mood_label(ts)
            if save:
                self.save()
            return {
                "label": label,
                "values": {key: round(self.values[key], 4) for key in VALUES},
            }

    def feeling_sentence(
        self, *, include_numbers: bool = False, now: float | datetime | None = None
    ) -> str:
        snap = self.snapshot(now, save=True)
        label = snap["label"]
        v = snap["values"]
        text = _FEELING_BASE.get(label, "I'm feeling steady") + "."
        if label in ("lonely", "sad"):
            extra = " Some company would help."
        elif label == "sleepy":
            extra = " I might drift off soon."
        elif label == "excited":
            extra = " I feel like doing something fun."
        elif label == "proud":
            extra = " I'm rather pleased with myself."
        elif label == "mischievous":
            extra = " I'm a little tempted to cause some harmless trouble."
        elif label == "bored":
            extra = " Maybe we could make something together."
        elif v["affection"] > 0.68:
            extra = " And I'm really glad you're here."
        else:
            extra = "."
        text += extra
        if not text.endswith("."):
            text += "."
        if include_numbers:
            text += (
                f" Numbers: valence {v['valence']:.2f}, energy {v['energy']:.2f},"
                f" loneliness {v['loneliness']:.2f}, boredom {v['boredom']:.2f},"
                f" affection {v['affection']:.2f}."
            )
        return text
