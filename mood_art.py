"""Small ASCII portraits reflecting Ellie's conversational mood."""

from __future__ import annotations

import random
import re
import threading
from datetime import datetime

# Original hand-written portraits, kept as a fallback if the library cannot load.
_FALLBACK_MOOD_ART = {
    "playful": " /\\_/\\\n( o.o )\n > ^ <",
    "proud": " \\(^_^)/\n  /| |\\\n   / \\",
    "caring": "  .-.\n(o o)\n |=|\n __|__",
    "sleepy": " .-.__\n( -.- ) z\n /   \\",
    "annoyed": " .-.\n( -_- )\n /|__|\\\n  /  \\",
}

# Which animation loop plays for each mood (animations come from ascii_library).
_ANIMATION_FOR_MOOD = {
    "playful": "blink",
    "proud": "sparkle",
    "caring": "wave",
    "sleepy": "sleep",
    "annoyed": "blink",
}
ANIMATION_INTERVAL_MS = 900
DRAWING_PLACEHOLDER = "   .-.\n  ( .. )\n   /|\\\n drawing..."

try:
    import ascii_library as _library

    _LIBRARY_VARIANTS = {
        str(mood): [str(frame) for frame in frames if str(frame)]
        for mood, frames in _library.MOOD_ART.items()
        if frames
    }
    _LIBRARY_ANIMATIONS = {
        str(name): [str(frame) for frame in frames if str(frame)]
        for name, frames in _library.ANIMATIONS.items()
        if frames
    }
except Exception:  # noqa: BLE001 - library is optional; fall back to old art
    _LIBRARY_VARIANTS = {}
    _LIBRARY_ANIMATIONS = {}

# Per-mood variant pools (fallback moods get a single variant).
MOOD_VARIANTS = {mood: [art] for mood, art in _FALLBACK_MOOD_ART.items()}
for _mood, _variants in _LIBRARY_VARIANTS.items():
    if _variants:
        MOOD_VARIANTS[_mood] = list(_variants)

ANIMATIONS = dict(_LIBRARY_ANIMATIONS)

# Default/first portrait per mood; kept as a string for prompt/context callers.
MOOD_ART = {mood: variants[0] for mood, variants in MOOD_VARIANTS.items()}

_variant_lock = threading.Lock()
_last_variant_index: dict[str, int] = {}


def pick_mood_art(mood: str) -> str:
    """Pick a random portrait variant for the mood, never repeating immediately."""
    variants = MOOD_VARIANTS.get(mood) or MOOD_VARIANTS.get("playful") or list(MOOD_ART.values())
    if not variants:
        return ""
    if len(variants) == 1:
        return variants[0]
    with _variant_lock:
        last = _last_variant_index.get(mood, -1)
        choices = [index for index in range(len(variants)) if index != last]
        index = random.choice(choices)
        _last_variant_index[mood] = index
    return variants[index]


def animation_name_for_mood(mood: str) -> str | None:
    """Return the animation loop name associated with a mood, if available."""
    name = _ANIMATION_FOR_MOOD.get(mood)
    if name and name in ANIMATIONS:
        return name
    return None


def _frames_match_base(art: str, frames: list[str]) -> bool:
    """True only when every library frame is a tiny variation of the same portrait."""
    base_lines = art.splitlines()
    if not base_lines or not frames:
        return False
    total = sum(len(line) for line in base_lines)
    if total <= 0:
        return False
    for frame in frames:
        frame_lines = frame.splitlines()
        if len(frame_lines) != len(base_lines):
            return False
        if any(len(a) != len(b) for a, b in zip(frame_lines, base_lines)):
            return False
        same = sum(
            left_char == right_char
            for left_line, right_line in zip(base_lines, frame_lines)
            for left_char, right_char in zip(left_line, right_line)
        )
        if same / total < 0.7:
            return False
    return True


def _subtle_variation(name: str, art: str) -> str | None:
    """Create one tiny same-design variation (blink, breathe, twinkle, wave)."""
    if name == "blink":
        if len(re.findall(r"[oO0]", art)) >= 2:
            return re.sub(r"[oO0]", "-", art)
        if len(re.findall(r"\^", art)) >= 2:
            return re.sub(r"\^", "-", art)
        return None
    if name == "wave":
        if "\\o/" in art:
            return art.replace("\\o/", "/o\\")
        return None
    if name == "sleep":
        if re.search(r"[zZ]", art):
            return re.sub(r"[zZ]", lambda m: "Z" if m.group(0).islower() else "z", art)
        return None
    if name == "sparkle":
        if "*" in art:
            return art.replace("*", "+")
        return None
    return None


def animation_frames_for_mood(mood: str, art: str | None = None) -> list[str]:
    """Return frames for one portrait; never swaps to a different design."""
    base = art if art is not None else MOOD_ART.get(mood, "")
    if not base:
        return []
    name = _ANIMATION_FOR_MOOD.get(mood) or ""
    library_frames = ANIMATIONS.get(name, [])
    if library_frames and _frames_match_base(base, library_frames):
        return [base, *library_frames]
    variant = _subtle_variation(name, base)
    if variant and variant != base:
        return [base, variant]
    # No matching tiny variation: show the portrait static.
    return [base]


def display_frames_for_mood(mood: str, art: str) -> list[str]:
    """Frames for the content window: empty means show the portrait static."""
    frames = animation_frames_for_mood(mood, art)
    if len(frames) <= 1:
        return []
    if frames[0] != art:
        frames = [art, *frames]
    return frames

_CARE_RE = re.compile(
    r"\b(?:sad|stressed|overwhelmed|anxious|lonely|hurt|worried|scared|rough day|"
    r"feeling down|bad day|panic|grief|crying|upset)\b",
    re.IGNORECASE,
)
_PROUD_RE = re.compile(
    r"\b(?:proud|finished|completed|fixed|solved|nailed|won|passed|achieved|"
    r"made progress|got it working|shipped)\b",
    re.IGNORECASE,
)
_SLEEPY_RE = re.compile(
    r"\b(?:sleepy|exhausted|bedtime|going to sleep|need sleep|can't stay awake|"
    r"cannot stay awake|worn out)\b",
    re.IGNORECASE,
)
_ANNOYED_RE = re.compile(
    r"\b(?:ignored me|ignoring me|again\?|still procrastinating|procrastinating|"
    r"you forgot|you did it again|annoyed|frustrated|messing around)\b",
    re.IGNORECASE,
)


def classify_mood(user_text: str, reply: str, *, now: datetime | None = None) -> str:
    """Choose a lightweight companion mood from the current exchange and local time."""
    exchange = f"{user_text or ''}\n{reply or ''}"
    if _CARE_RE.search(exchange):
        return "caring"
    if _PROUD_RE.search(exchange):
        return "proud"
    if _ANNOYED_RE.search(exchange):
        return "annoyed"
    if _SLEEPY_RE.search(exchange):
        return "sleepy"
    local_now = now or datetime.now().astimezone()
    if local_now.hour >= 23 or local_now.hour < 5:
        return "sleepy"
    return "playful"


def mood_art_for(user_text: str, reply: str, *, now: datetime | None = None) -> str:
    """Return a random ASCII portrait variant for the exchange's detected mood."""
    return pick_mood_art(classify_mood(user_text, reply, now=now))


# ---------------------------------------------------------------------------
# Content-window state shared with the chat prompts (local only, no model call)
# ---------------------------------------------------------------------------
_current_mood = "playful"
_current_art = MOOD_ART["playful"]
_current_visible = False
_current_art_generated = False
_current_art_saveable = True


def set_current_art(
    mood: str,
    art: str,
    *,
    visible: bool = True,
    generated: bool = False,
    saveable: bool = True,
) -> None:
    """Record the latest portrait so chat context knows what Ellie drew."""
    global _current_mood, _current_art, _current_visible
    global _current_art_generated, _current_art_saveable
    _current_mood = mood if mood in MOOD_ART else "playful"
    _current_art = art or MOOD_ART[_current_mood]
    _current_visible = bool(visible)
    _current_art_generated = bool(generated)
    _current_art_saveable = bool(saveable)


def set_current_visible(visible: bool) -> None:
    global _current_visible
    _current_visible = bool(visible)


def current_art_snapshot() -> dict[str, object]:
    return {
        "mood": _current_mood,
        "art": _current_art,
        "visible": _current_visible,
        "generated": _current_art_generated,
        "saveable": _current_art_saveable,
    }


def current_art_context_line() -> str:
    """Describe the content window/mood for the system prompt of either brain."""
    state = "visible" if _current_visible else "hidden"
    return (
        "Your content window sits above your orb and can show ASCII portraits. "
        "You can draw through your local mood_art.py portraits; local code shows the "
        "chosen portrait in your content window. You have access to that window, so "
        "never say you have no hands or that you need a window to draw.\n"
        f"Current mood: {_current_mood}. Current content window: {state}. "
        f"Current portrait:\n{_current_art}"
    )


_PRAISE_WORD_PATTERN = (
    r"(?:nice|cute|good|wow|beautiful|achha|achcha|accha|acha|achhaa|"
    r"badhiya|badhiyaa|badhia|badiya|badiyaa|sundar|sundara|soondar)"
)
_PRAISE_RE = re.compile(rf"\b{_PRAISE_WORD_PATTERN}\b", re.IGNORECASE)
_PRAISE_NEGATIVE_RE = re.compile(
    r"\b(?:not\s+(?:nice|cute|good|beautiful)|no\s+good|bad\s+(?:art|drawing|picture)|"
    r"good\s+(?:morning|night|evening|afternoon|bye|luck)|sounds?\s+good|"
    r"good\s+(?:idea|point|question|to\s+go)|i'?m\s+good|i\s+am\s+good|"
    r"all\s+good|we'?re\s+good)\b",
    re.IGNORECASE,
)
_DIRECT_PRAISE_RE = re.compile(
    rf"\b(?:so|very|really|super|too|looks?|that'?s|it'?s|is|are|was|were)\s+"
    rf"{_PRAISE_WORD_PATTERN}\b|"
    r"\b(?:good\s+job|nice\s+work|nice\s+art|good\s+art|nice\s+drawing|good\s+drawing|"
    r"cute\s+art|cute\s+drawing|beautiful\s+(?:art|drawing|work)|well\s+done|"
    r"badhiya\s+(?:art|drawing|work)|sundar\s+(?:art|drawing))\b",
    re.IGNORECASE,
)


def is_praise_for_art(text: str) -> bool:
    """Local praise detector for art (includes Hinglish praise words)."""
    cleaned = " ".join((text or "").split())
    if not cleaned or _PRAISE_NEGATIVE_RE.search(cleaned):
        return False
    if _DIRECT_PRAISE_RE.search(cleaned):
        return True
    if len(cleaned.split()) <= 6 and _PRAISE_RE.search(cleaned):
        return True
    return False
